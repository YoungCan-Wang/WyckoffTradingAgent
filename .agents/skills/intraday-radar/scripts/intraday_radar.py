#!/usr/bin/env python3
"""Full-market 5-minute intraday radar (09:30-15:00 BJT, 7,807 instruments) with 4-tier Feishu alerts."""

from __future__ import annotations

import argparse
import gzip
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT_DIR = Path(__file__).resolve().parent
for _p in (str(REPO_ROOT), str(SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from telegraph_catalysts import is_risk_blocked  # noqa: E402

from core.candidate_metadata import code6 as _code6  # noqa: E402
from utils.feishu_report_card import build_report_card_elements, report_card_template  # noqa: E402
from utils.trading_clock import CN_TZ, cn_today, is_a_share_trading_day  # noqa: E402

STATE_PATH = Path("/tmp/wyckoff_intraday_radar_state.json")
WS_CACHE_PATH = Path("/tmp/wyckoff_tickflow_ws_cache.json")
ALERT_LOG_PATH = Path.home() / ".wyckoff" / "radar_alerts.jsonl"
TURNOVER_DIR = Path.home() / ".wyckoff" / "intraday_turnover"
MAINLINE_ANCHORS_PATH = Path.home() / ".wyckoff" / "mainline_anchors.json"
_LAST_ALERT_RECORDS: list[dict[str, Any]] = []
COOLDOWN_SECONDS = 1800
HOLDING_STOP_COOLDOWN_SECONDS = 86400
L1_INTERVAL_SECONDS = 1740
MAX_BASELINE_GAP_SECONDS = 900
MAX_TRAJECTORY_FRAMES = 7
MAX_TRACE_AGE_DAYS = 3
MIN_BREADTH_COVERAGE_RATIO = 0.90


def load_env_file() -> None:
    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def resolve_lark_open_id(explicit_id: str | None = None) -> str:
    if explicit_id and explicit_id.strip():
        return explicit_id.strip()
    env_id = os.environ.get("FEISHU_USER_OPEN_ID", "").strip()
    if env_id:
        return env_id
    res = subprocess.run(["lark-cli", "auth", "status"], capture_output=True, text=True, check=False)
    if res.returncode == 0 and res.stdout.strip():
        try:
            data = json.loads(res.stdout)
            return str(((data.get("identities") or {}).get("user") or {}).get("openId") or "").strip()
        except Exception:
            return ""
    return ""


def resolve_lark_chat_id(explicit_chat_id: str | None = None) -> str:
    """Resolve dedicated Feishu group chat_id when FEISHU_RADAR_CHAT_ID is configured."""
    if explicit_chat_id and explicit_chat_id.strip():
        return explicit_chat_id.strip()
    return os.environ.get("FEISHU_RADAR_CHAT_ID", "").strip()


def _normalize_holding_symbol(raw: str) -> str:
    """Map portfolio 6-digit codes to TickFlow quote keys (.SH/.SZ/.BJ)."""
    s = str(raw or "").strip().upper()
    if not s:
        return ""
    if "." in s and len(s.split(".", 1)[0]) == 6:
        return s
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) != 6:
        return s
    if digits.startswith(("0", "1", "2", "3")):
        return f"{digits}.SZ"
    if digits.startswith(("4", "8", "9")):
        return f"{digits}.BJ"
    return f"{digits}.SH"


def parse_holdings_arg(raw_list: list[str] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for item in raw_list or []:
        parts = [p.strip() for p in item.split(":") if p.strip()]
        if len(parts) >= 3:
            sym = _normalize_holding_symbol(parts[0]) or parts[0]
            cfg: dict[str, Any] = {"cost": float(parts[1]), "stop": float(parts[2])}
            for extra in parts[3:]:
                up = extra.upper()
                digits = extra.replace("-", "")
                if up in ("DEF", "ATK"):
                    cfg["role"] = up
                elif len(digits) == 8 and digits.isdigit():
                    cfg["buy_date"] = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
            out[sym] = cfg
    return out


def _is_t1_locked(cfg: dict[str, Any], now_ts: float) -> bool:
    b_str = str(cfg.get("buy_date") or "")
    return len(b_str) == 10 and datetime.fromtimestamp(now_ts, tz=CN_TZ).date().isoformat() <= b_str


def is_cn_trading_session(now: datetime | None = None) -> bool:
    dt = now.astimezone(CN_TZ) if now else datetime.now(CN_TZ)
    if not is_a_share_trading_day(dt.date()):
        return False
    hm = (dt.hour, dt.minute)
    return (9, 25) <= hm <= (11, 35) or (12, 55) <= hm <= (15, 5)


def is_a_share(sym: str) -> bool:
    if sym.endswith(".SH"):
        return sym[:2] in ("60", "68")
    if sym.endswith(".SZ"):
        return sym[:2] in ("00", "30")
    return sym.endswith(".BJ") and len(sym) == 9 and sym[:6].isdigit()


def is_etf(sym: str) -> bool:
    if sym.endswith(".SH"):
        return sym[:2] in ("51", "56", "58")
    return sym.endswith(".SZ") and sym[:2] == "15"


def _parse_trace_date(latest: Path, data: dict[str, Any]) -> date | None:
    raw = str(data.get("trade_date") or "").strip().replace("-", "")
    if len(raw) != 8 or not raw.isdigit():
        stem = latest.name.replace("review_trace_", "").split(".")[0].replace("-", "")
        raw = stem if len(stem) == 8 and stem.isdigit() else ""
    if not raw:
        return None
    return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))


def _trading_days_since(trace_date: date, today: date) -> int:
    if today <= trace_date:
        return 0
    if (today - trace_date).days > 25:
        return (today - trace_date).days
    cur = trace_date
    count = 0
    while cur < today:
        cur = cur + timedelta(days=1)
        if is_a_share_trading_day(cur):
            count += 1
    return count


def _load_sibling_springboards(trace_file: Path, trace_date: date | None) -> set[str]:
    springboards: set[str] = set()
    if trace_date is None:
        return springboards
    ymd = trace_date.strftime("%Y%m%d")
    rec_file = trace_file.parent / f"recommendation_tracking_{ymd}.json"
    if not rec_file.exists():
        return springboards
    try:
        payload = json.loads(rec_file.read_text(encoding="utf-8"))
        rec_date = str(payload.get("recommend_date") or ymd).replace("-", "")
        if rec_date != ymd:
            return springboards
        for row in payload.get("rows", []):
            if row.get("springboard_combo") == "A+B+C" or row.get("springboard_grade") == "A+B+C":
                normalized = _code6(row.get("code"))
                if normalized:
                    springboards.add(normalized)
    except Exception:
        return springboards
    return springboards


def _collect_trace_candidates(trace_path: str | None, trace_dirs: list[str] | None) -> list[Path]:
    if trace_path:
        p = Path(trace_path).expanduser()
        return [p] if p.exists() else []
    by_name: dict[str, Path] = {}
    for raw_dir in trace_dirs or [str(Path.home() / ".wyckoff" / "traces"), "/tmp", str(REPO_ROOT / "data")]:
        base = Path(raw_dir).expanduser()
        if base.exists():
            for p in base.rglob("review_trace_*.json.gz"):
                by_name[p.name] = p
    return [by_name[k] for k in sorted(by_name)]


def _auto_fetch_latest_trace(target_dir: Path) -> bool:
    try:
        res = subprocess.run(
            [
                "gh",
                "run",
                "list",
                "--workflow",
                "wyckoff_funnel.yml",
                "--status",
                "success",
                "-L",
                "1",
                "--json",
                "databaseId",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return False
        runs = json.loads(res.stdout)
        run_id = str((runs[0] if runs else {}).get("databaseId") or "").strip()
        if not run_id:
            return False
        target_dir.mkdir(parents=True, exist_ok=True)
        marker = target_dir / f".fetched_run_{run_id}"
        if marker.exists():
            return False
        dl = subprocess.run(
            ["gh", "run", "download", run_id, "-p", "daily-job-artifacts-*", "-D", str(target_dir)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if dl.returncode == 0:
            marker.write_text(run_id, encoding="utf-8")
            return True
    except Exception:
        return False
    return False


def _parse_trace_symbols(data: dict[str, Any], springboards: set[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    raw_syms = data.get("symbols", {})
    entries = (
        raw_syms.items()
        if isinstance(raw_syms, dict)
        else ((s.get("symbol", ""), s) for s in raw_syms if isinstance(s, dict))
    )
    for raw_key, s in entries:
        if not isinstance(s, dict):
            continue
        code = _code6(raw_key or s.get("symbol", ""))
        if not code:
            continue
        raw_ch = s.get("l2_channels") or s.get("l2_channel") or []
        chans = (
            [c.strip() for c in raw_ch.split("+") if c.strip()]
            if isinstance(raw_ch, str)
            else [str(c).strip() for c in raw_ch if str(c).strip()]
        )
        entry_obj = s.get("entry") if isinstance(s.get("entry"), dict) else {}
        entry_type = str(entry_obj.get("entry_type") or "")
        stage = str(s.get("stage") or "")
        is_sb = (
            code in springboards
            or entry_type == "launchpad"
            or "启动平台" in str(s.get("reason") or "")
            or bool(s.get("is_springboard"))
        )
        out[code] = {
            "name": s.get("name", ""),
            "sector": s.get("sector", ""),
            "rps": float(s.get("rps_fast") or 0.0),
            "l2_eligible": bool(s.get("l2_eligible")),
            "l3_eligible": bool(s.get("l3_eligible")),
            "is_candidate": stage == "候选池已捕获",
            "stage": stage,
            "risk_signal": str(s.get("risk_signal") or ""),
            "risk_reason": str(s.get("reason") or ""),
            "l3_score": float(s.get("layer3_quality_score") or 0.0),
            "shadow_score": float(s.get("shadow_score") or 0.0),
            "shadow_lane": str(s.get("shadow_lane") or ""),
            "channels": chans,
            "is_springboard": is_sb,
        }
    return out


def _merge_multi_day_l2_maps(daily_maps: list[dict[str, dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    if not daily_maps:
        return {}
    latest = {k: dict(v) for k, v in daily_maps[-1].items()}
    if len(daily_maps) == 1:
        for info in latest.values():
            info["streak_days"] = 0 if is_risk_blocked(info) else int(bool(info.get("l2_eligible")))
            info.setdefault("funnel_tag", "")
        return latest
    priors = daily_maps[:-1]
    n_days = len(daily_maps)
    for code, info in latest.items():
        if is_risk_blocked(info):
            info["streak_days"] = 0
            info["funnel_tag"] = ""
            continue
        p_rows = [m[code] for m in priors if code in m]
        if not p_rows:
            info["streak_days"] = int(bool(info.get("l2_eligible")))
            info["funnel_tag"] = ""
            continue
        chans_s = "+".join(info.get("channels") or [])
        is_pre = info.get("shadow_lane") == "pre_breakout"
        is_main = "主升" in chans_s
        core_now = bool(
            (info.get("l2_eligible") or is_pre)
            and (info.get("l3_eligible") or info.get("is_candidate") or is_pre or is_main)
        )
        core_priors = sum(
            1
            for p in p_rows
            if (not is_risk_blocked(p)) and p.get("l2_eligible") and (p.get("l3_eligible") or p.get("is_candidate"))
        )
        l2_priors = sum(1 for p in p_rows if (not is_risk_blocked(p)) and p.get("l2_eligible"))
        cand_all = bool(info.get("l2_eligible") and info.get("is_candidate")) and all(
            (not is_risk_blocked(p)) and p.get("l2_eligible") and p.get("is_candidate") for p in p_rows
        )
        info["streak_days"] = (core_priors + 1) if core_now else 0
        info["funnel_tag"] = ""
        if cand_all:
            info["funnel_tag"] = f"🏆{n_days}日候选连入"
        elif core_now and core_priors >= 1:
            info["funnel_tag"] = f"🔥{core_priors + 1}日L2+L3连入"
        elif core_now and l2_priors == 0 and not info.get("is_springboard") and not is_main and not is_pre:
            # Reject isolated T-1 single-day dry-vol/accum impulse entrants with zero T-2/T-3 L2 history
            info["t1_isolated_spike"] = True
            info["l3_eligible"] = False
            info["is_candidate"] = False
            info["streak_days"] = 0
            info["funnel_tag"] = "⚠️T-1单日新进"
        elif not core_now and float(info.get("rps") or 0.0) <= 75.0:
            p_last = p_rows[-1]
            was_strong = (not is_risk_blocked(p_last)) and (
                bool(p_last.get("l2_eligible") and p_last.get("is_candidate")) or (core_priors >= len(p_rows))
            )
            if was_strong:
                info["l2_eligible"] = True
                info["is_candidate"] = True
                if not info.get("channels"):
                    info["channels"] = list(p_last.get("channels") or ["地量蓄势"])
                info["t2_shakeout_recall"] = True
                info["streak_days"] = core_priors
                info["funnel_tag"] = "♻️T-2洗盘回流"
    return latest


def load_wyckoff_l2_map(
    trace_path: str | None = None,
    trace_dirs: list[str] | None = None,
    max_age_days: int | None = MAX_TRACE_AGE_DAYS,
    auto_fetch: bool | None = None,
) -> dict[str, dict[str, Any]]:
    do_fetch = (trace_path is None and trace_dirs is None) if auto_fetch is None else auto_fetch
    default_trace_dir = Path(trace_dirs[0]).expanduser() if trace_dirs else Path.home() / ".wyckoff" / "traces"
    candidates = _collect_trace_candidates(trace_path, trace_dirs)
    if not candidates and do_fetch and _auto_fetch_latest_trace(default_trace_dir):
        candidates = _collect_trace_candidates(trace_path, trace_dirs)
    if not candidates:
        print(
            "[WARN] No review_trace_*.json.gz found; Wyckoff L3/L4 and sector resonance are disabled.",
            file=sys.stderr,
        )
        return {}
    latest = candidates[-1]
    with gzip.open(latest, "rt", encoding="utf-8") as f:
        data = json.load(f)
    t_date = _parse_trace_date(latest, data)
    if max_age_days is not None and t_date is not None and _trading_days_since(t_date, cn_today()) > max_age_days:
        if do_fetch and _auto_fetch_latest_trace(default_trace_dir):
            candidates = _collect_trace_candidates(trace_path, trace_dirs)
            latest = candidates[-1]
            with gzip.open(latest, "rt", encoding="utf-8") as f:
                data = json.load(f)
            t_date = _parse_trace_date(latest, data)
        if t_date is not None and _trading_days_since(t_date, cn_today()) > max_age_days:
            print(
                f"[WARN] Ignoring stale review_trace {latest.name} (trade_date={t_date}); "
                "Wyckoff L3/L4 and sector resonance are disabled.",
                file=sys.stderr,
            )
            return {}
    daily_maps: list[dict[str, dict[str, Any]]] = []
    for p in candidates[-3:]:
        try:
            p_data = data if p == latest else json.loads(gzip.open(p, "rt", encoding="utf-8").read())
            p_date = _parse_trace_date(p, p_data)
            if t_date and p_date and _trading_days_since(p_date, t_date) > MAX_TRACE_AGE_DAYS:
                continue
            daily_maps.append(_parse_trace_symbols(p_data, _load_sibling_springboards(p, p_date)))
        except Exception:
            continue
    return _merge_multi_day_l2_maps(
        daily_maps or [_parse_trace_symbols(data, _load_sibling_springboards(latest, t_date))]
    )


def compute_quote_metrics(q: dict[str, Any]) -> dict[str, Any] | None:
    last_p = float(q.get("last_price") or 0.0)
    prev_c = float(q.get("prev_close") or 0.0)
    vol = float(q.get("volume") or 0.0)
    amt = float(q.get("amount") or 0.0)
    if last_p <= 0 or prev_c <= 0:
        return None
    pct = (last_p / prev_c - 1.0) * 100.0
    ext = q.get("ext") or {}
    name = ext.get("name") or q.get("name") or ""
    raw_vwap = amt / vol if vol > 0 else last_p
    if 0.5 < (raw_vwap / last_p) < 1.5:
        vwap = raw_vwap
    elif 0.5 < (raw_vwap / 100.0 / last_p) < 1.5:
        vwap = raw_vwap / 100.0
    else:
        vwap = (float(q.get("high") or last_p) + float(q.get("low") or last_p) + last_p) / 3.0
    vwap_dev = (last_p / vwap - 1.0) * 100.0 if vwap > 0 else 0.0
    high_p = max(float(q.get("high") or last_p), last_p)
    low_p = min(float(q.get("low") or last_p), last_p) if float(q.get("low") or 0.0) > 0 else last_p
    open_p = float(q.get("open") or prev_c)
    upper_wick_pct = (high_p - last_p) / high_p * 100.0 if high_p > 0 else 0.0
    amp_pct = (high_p - low_p) / prev_c * 100.0 if prev_c > 0 else 0.0
    open_pct = (open_p / prev_c - 1.0) * 100.0 if prev_c > 0 else 0.0
    high_pct = (high_p / prev_c - 1.0) * 100.0 if prev_c > 0 else 0.0
    return {
        "symbol": q.get("symbol", ""),
        "name": name,
        "last": last_p,
        "prev_close": prev_c,
        "pct": pct,
        "amt_yi": amt / 1e8,
        "vwap": vwap,
        "vwap_dev": vwap_dev,
        "upper_wick_pct": upper_wick_pct,
        "amp_pct": amp_pct,
        "open_pct": open_pct,
        "high_pct": high_pct,
    }


def _check_cooldown(cooldowns: dict[str, float], key: str, now_ts: float, window: int = COOLDOWN_SECONDS) -> bool:
    if key in cooldowns and now_ts - float(cooldowns[key]) < window:
        return False
    cooldowns[key] = now_ts
    return True


def _is_fresh_gap(prev_ts: float, curr_ts: float) -> bool:
    if prev_ts <= 0 or curr_ts < prev_ts:
        return False
    gap = curr_ts - prev_ts
    if gap <= MAX_BASELINE_GAP_SECONDS:
        return True
    prev_dt = datetime.fromtimestamp(prev_ts, tz=CN_TZ)
    curr_dt = datetime.fromtimestamp(curr_ts, tz=CN_TZ)
    is_lunch_bridge = (11, 20) <= (prev_dt.hour, prev_dt.minute) <= (11, 36) and (12, 55) <= (
        curr_dt.hour,
        curr_dt.minute,
    ) <= (13, 12)
    return is_lunch_bridge and gap <= 6300


def _is_fresh_baseline(prev_state: dict[str, Any], today_str: str, now_ts: float) -> bool:
    if prev_state.get("date") != today_str or not prev_state.get("quotes"):
        return False
    return _is_fresh_gap(float(prev_state.get("ts") or 0.0), now_ts)


def _extract_valid_trajectory(prev_state: dict[str, Any], today_str: str, now_ts: float) -> list[dict[str, Any]]:
    if prev_state.get("date") != today_str:
        return []
    raw_hist = prev_state.get("history") or []
    if not raw_hist:
        if _is_fresh_baseline(prev_state, today_str, now_ts):
            q_map = {
                s: [float(v.get("pct") or 0.0), float(v.get("amt_yi") or 0.0)]
                for s, v in (prev_state.get("quotes") or {}).items()
                if isinstance(v, dict)
            }
            return [
                {"ts": float(prev_state.get("ts") or 0.0), "sh_pct": 0.0, "cy_pct": 0.0, "med_pct": 0.0, "q": q_map}
            ]
        return []
    valid_rev: list[dict[str, Any]] = []
    next_ts = now_ts
    for frame in reversed(raw_hist):
        f_ts = float(frame.get("ts") or 0.0)
        if not _is_fresh_gap(f_ts, next_ts):
            break
        valid_rev.append(frame)
        next_ts = f_ts
        if len(valid_rev) >= MAX_TRAJECTORY_FRAMES:
            break
    valid_rev.reverse()
    return valid_rev


def _build_trajectory_frame(
    curr_quotes: dict[str, dict[str, Any]],
    now_ts: float,
    holdings: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    sh_m = compute_quote_metrics(curr_quotes.get("000001.SH", {}))
    cy_m = compute_quote_metrics(curr_quotes.get("399006.SZ", {}))
    a_pcts: list[float] = []
    parsed: list[tuple[str, dict[str, Any]]] = []
    for sym, q in curr_quotes.items():
        m = compute_quote_metrics(q)
        if not m:
            continue
        parsed.append((sym, m))
        if is_a_share(sym):
            a_pcts.append(m["pct"])
    keep_all = len(parsed) <= 300
    h_syms = set(holdings or {})
    q_map: dict[str, list[float]] = {}
    for sym, m in parsed:
        if keep_all or sym in h_syms or sym in ("000001.SH", "399001.SZ", "399006.SZ") or m["amt_yi"] >= 0.30:
            q_map[sym] = [round(m["pct"], 2), round(m["amt_yi"], 2), round(m["vwap_dev"], 2)]
    return {
        "ts": now_ts,
        "sh_pct": round(sh_m["pct"], 2) if sh_m else 0.0,
        "cy_pct": round(cy_m["pct"], 2) if cy_m else 0.0,
        "med_pct": round(statistics.median(a_pcts), 2) if a_pcts else 0.0,
        "q": q_map,
    }


def holdings_missing_quote_symbols(
    holdings: dict[str, dict[str, float]],
    curr_quotes: dict[str, dict[str, Any]],
) -> list[str]:
    """Holdings with no usable TickFlow row this frame (stop/plunge would be skipped)."""
    return [sym for sym in holdings if not compute_quote_metrics(curr_quotes.get(sym, {}))]


def _format_holding_line(sym: str, m: dict[str, Any], dpct: float, cfg: dict[str, Any], tag: str) -> str:
    cost = float(cfg.get("cost", 0.0))
    stop = float(cfg.get("stop", 0.0))
    role = str(cfg.get("role") or "")
    role_prefix = f"[{'🛡️防守' if role == 'DEF' else '⚔️进攻'}] " if role in ("DEF", "ATK") else ""
    pnl_pct = (m["last"] / cost - 1.0) * 100.0 if cost > 0 else 0.0
    cost_part = f" | 成本 {cost:.2f} ({pnl_pct:+.2f}%)" if cost > 0 else ""
    ratchet = (
        f" 🛡️[浮盈>=4%·建议止损上移保本线{cost:.2f}]"
        if cost > 0 and pnl_pct >= 4.0 and (stop <= 0 or stop < cost) and "破止损" not in tag
        else ""
    )
    vwap_status = "🟢均线上" if m["last"] >= m["vwap"] else "🔴均线水下"
    return (
        f"- {role_prefix}**{sym} {m['name']}**：现价 **{m['last']:.2f} ({m['pct']:+.2f}%)**{cost_part} | "
        f"均价 {m['vwap']:.2f} ({vwap_status} {m['vwap_dev']:+.2f}%) | 5m涨速 {dpct:+.2f}% | 额 {m['amt_yi']:.2f}亿{tag}{ratchet}"
    )


def classify_market_regime(red_count: int, total_active: int, d_red: int = 0) -> tuple[str, str]:
    """Layer 1 climate switch: DEFENSIVE (<38%), CAUTIOUS (38%~55%), ATTACK (>=55%)."""
    if total_active < 100:
        return "ATTACK", ""
    red_ratio = red_count / max(total_active, 1)
    if red_ratio < 0.38:
        return (
            "DEFENSIVE",
            f"🚦 **【气候定性：❄️ 防守躲熊态（红盘率 {red_ratio * 100:.1f}% < 38%）】** "
            "已自动关闭 L3 个股进攻短信，仅保留持仓止损守护，握住现金不接飞刀。",
        )
    if red_ratio < 0.55:
        return (
            "CAUTIOUS",
            f"🚦 **【气候定性：🟡 结构分化态（红盘率 {red_ratio * 100:.1f}%）】** "
            "仅观察 Top 主线 ETF 及 3 日连续 L2+L3 低偏离（VWAP<=+1.8%）稳健中军，严禁追高。",
        )
    pulse = f"（5m广度 {d_red:+d} 家）" if abs(d_red) >= 300 else ""
    return (
        "ATTACK",
        f"🚦 **【气候定性：🟢 顺势进攻态（红盘率 {red_ratio * 100:.1f}% >= 55%）】**{pulse} "
        "广度共振确认，聚焦去重主线 ETF 与 L2+L3 中军均线承接买点（VWAP>+2.5%仍禁追高）。",
    )


def _is_wyckoff_steady_core(info: dict[str, Any], rps_v: float, chans: str) -> bool:
    if is_risk_blocked(info):
        return False
    main_rise = bool(info.get("l2_eligible") and "主升" in chans and 55.0 <= rps_v <= 88.0)
    pre_brk = bool(info.get("shadow_lane") == "pre_breakout" and 50.0 <= rps_v <= 88.0)
    accum = bool(
        info.get("l2_eligible")
        and (info.get("l3_eligible") or info.get("is_candidate"))
        and ("地量" in chans or "吸筹" in chans)
        and rps_v <= 80.0
    )
    return main_rise or pre_brk or accum


def _check_holding_profit_locks(
    sym: str,
    m: dict[str, Any],
    cfg: dict[str, Any],
    cooldowns: dict[str, float],
    now_ts: float,
    now_hm: str,
    l2_alerts: list[str],
    alert_records: list[dict[str, Any]],
    *,
    chip_regime: str = "",
    index_gap_up: bool = False,
    prev_vwap_dev: float | None = None,
) -> str:
    """Capture A-share morning gap-up exits & 2-frame VWAP rollover profit locks (avoiding hairline stop-hunts)."""
    is_atk = cfg.get("role") != "DEF"
    if (
        is_atk
        and "09:30" <= now_hm <= "09:50"
        and chip_regime != "WASHOUT_FIRST_DAY"
        and m["pct"] >= 3.5
        and (chip_regime == "CHIP_DUMP_LOCK" or index_gap_up or m["open_pct"] >= 1.8)
    ):
        cd_key, cd_win, kind = f"L2:holding_morning_trim:{sym}", 7200, "holding_morning_trim"
        tag = " 🟡早盘冲高>=3.5%·借高开优先止盈/做T兑现"
        msg = (
            f"- 🟡 **【老仓高开兑现】{sym} {m['name']}** 早盘冲高 **{m['pct']:+.2f}%**"
            f"（开盘 {m['open_pct']:+.2f}%，现价 {m['last']:.2f}），借利好高开优先分批止盈/做T兑现"
        )
        extra = {"pct": round(m["pct"], 2), "open_pct": round(m["open_pct"], 2)}
    elif (
        is_atk
        and "09:35" <= now_hm <= "14:30"
        and m["high_pct"] >= 3.5
        and m["last"] < m["vwap"]
        and m["upper_wick_pct"] >= 1.5
        and m["pct"] > -1.5
    ):
        confirmed_roll = (m["vwap_dev"] <= -0.45) or (prev_vwap_dev is not None and prev_vwap_dev < 0.0)
        if not confirmed_roll:
            return " 👀微破均线观察(防刺破洗盘·看下帧承接)"
        cd_key, cd_win, kind = f"L2:holding_rollover:{sym}", 7200, "holding_spike_rollover"
        tag = " 🟡冲高回落破均线·果断锁利防回吐"
        msg = (
            f"- 🟡 **【老仓冲高破均线锁利】{sym} {m['name']}** 日内冲高 **+{m['high_pct']:.2f}%** 后"
            f"跌破均线 {m['vwap']:.2f}（现价 {m['last']:.2f} {m['pct']:+.2f}%），果断锁利防单边回吐"
        )
        extra = {"pct": round(m["pct"], 2), "high_pct": round(m["high_pct"], 2), "vwap": round(m["vwap"], 3)}
    elif m["vwap_dev"] > 3.0:
        cd_key, cd_win, kind = f"L2:holding_t0:{sym}", COOLDOWN_SECONDS, "holding_t0_high"
        tag = " 🟡偏离均线>3%可做T高抛"
        msg = f"- 🟡 **【持仓做T高抛】{sym} {m['name']}** 现价 {m['last']:.2f} 偏离均线 +{m['vwap_dev']:.2f}%"
        extra = {"vwap_dev": round(m["vwap_dev"], 2)}
    else:
        return ""
    if _check_cooldown(cooldowns, cd_key, now_ts, window=cd_win):
        l2_alerts.append(msg)
        alert_records.append({"ts": now_ts, "level": "L2", "kind": kind, "symbol": sym, "last": m["last"], **extra})
    return tag


def _evaluate_holdings(
    curr_quotes: dict[str, dict[str, Any]],
    prev_q: dict[str, dict[str, float]],
    has_baseline: bool,
    holdings: dict[str, dict[str, float]],
    cooldowns: dict[str, float],
    now_ts: float,
    alert_records: list[dict[str, Any]],
    *,
    chip_regime: str = "",
    history: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[str], list[str], list[str]]:
    lines: list[str] = []
    l2_alerts: list[str] = []
    l3_alerts: list[str] = []
    l4_alerts: list[str] = []
    now_hm = datetime.fromtimestamp(now_ts, tz=CN_TZ).strftime("%H:%M")
    sh_m = compute_quote_metrics(curr_quotes.get("000001.SH", {}))
    cy_m = compute_quote_metrics(curr_quotes.get("399006.SZ", {}))
    index_gap_up = bool((sh_m and sh_m["open_pct"] >= 0.35) or (cy_m and cy_m["open_pct"] >= 0.80))
    last_hist_q = (history[-1].get("q") or {}) if history else {}
    for sym, cfg in holdings.items():
        m = compute_quote_metrics(curr_quotes.get(sym, {}))
        if not m:
            continue
        prev_s = prev_q.get(sym) if has_baseline else None
        dpct = m["pct"] - prev_s["pct"] if prev_s else 0.0
        h_row = last_hist_q.get(sym)
        prev_vd = float(h_row[2]) if isinstance(h_row, (list, tuple)) and len(h_row) >= 3 else None
        stop = float(cfg.get("stop", 0.0))
        tag = ""
        if _is_t1_locked(cfg, now_ts):
            tag = (
                " 🔒[今日T+1锁仓·免电话打扰(明早解锁处理)]"
                if (stop > 0 and m["last"] <= stop)
                else " 🔒[今日T+1锁仓·免打扰]"
            )
            lines.append(_format_holding_line(sym, m, dpct, cfg, tag))
            continue
        if stop > 0 and m["last"] <= stop:
            tag = " 🔴破止损!"
            # Kind-scoped key: must not share L4:{sym} with springboard breakout (86400s would mute stop phone).
            if _check_cooldown(cooldowns, f"L4:holding_stop:{sym}", now_ts, window=HOLDING_STOP_COOLDOWN_SECONDS):
                l4_alerts.append(f"🔴 **【L4 破位止损】{sym} {m['name']}** 跌破止损 {stop}（现价 {m['last']:.2f}）")
                alert_records.append(
                    {
                        "ts": now_ts,
                        "level": "L4",
                        "kind": "holding_stop",
                        "symbol": sym,
                        "last": m["last"],
                        "stop": stop,
                    }
                )
        elif dpct <= -2.0 and m["last"] < m["vwap"]:
            tag = " 🟠急跌!"
            if _check_cooldown(cooldowns, f"L3:holding_plunge:{sym}", now_ts):
                l3_alerts.append(f"🟠 **【持仓急跌】{sym} {m['name']}** 5m 急跌 {dpct:.2f}% 且跌破均线 {m['vwap']:.2f}")
                alert_records.append(
                    {
                        "ts": now_ts,
                        "level": "L3",
                        "kind": "holding_plunge",
                        "symbol": sym,
                        "last": m["last"],
                        "dpct_5m": round(dpct, 2),
                    }
                )
        else:
            tag = _check_holding_profit_locks(
                sym,
                m,
                cfg,
                cooldowns,
                now_ts,
                now_hm,
                l2_alerts,
                alert_records,
                chip_regime=chip_regime,
                index_gap_up=index_gap_up,
                prev_vwap_dev=prev_vd,
            )
        lines.append(_format_holding_line(sym, m, dpct, cfg, tag))
    return lines, l2_alerts, l3_alerts, l4_alerts


def _scan_equities_and_etfs(
    curr_quotes: dict[str, dict[str, Any]],
    prev_q: dict[str, dict[str, float]],
    has_baseline: bool,
    l2_map: dict[str, dict[str, Any]],
    red_ratio: float,
    coverage_ok: bool,
    cooldowns: dict[str, float],
    now_ts: float,
    alert_records: list[dict[str, Any]],
    red_count: int | None = None,
    total_active: int = 0,
    chip_regime: str = "",
) -> dict[str, list[str]]:
    buckets: dict[str, list[str]] = defaultdict(list)
    sector_surges: dict[str, list[str]] = defaultdict(list)
    sector_leaders: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for sym, q in curr_quotes.items():
        if "ST" in str((q.get("ext") or {}).get("name", "")):
            continue
        m = compute_quote_metrics(q)
        if not m:
            continue
        prev_s = prev_q.get(sym) if has_baseline else None
        dpct = m["pct"] - prev_s["pct"] if prev_s else 0.0
        damt = m["amt_yi"] - prev_s["amt_yi"] if prev_s else 0.0
        if is_etf(sym) and m["amt_yi"] >= 0.5:
            if dpct >= 1.0 and m["last"] >= m["vwap"]:
                buckets["etf_up"].append(
                    f"- **{sym} {m['name']}**：{m['last']:.3f} ({m['pct']:+.2f}%) | 5m **+{dpct:.2f}%** | 均 {m['vwap']:.3f} | 额 {m['amt_yi']:.2f}亿"
                )
            elif dpct <= -1.0 and m["last"] < m["vwap"]:
                buckets["etf_down"].append(
                    f"- **{sym} {m['name']}**：{m['last']:.3f} ({m['pct']:+.2f}%) | 5m **{dpct:.2f}%** | 均 {m['vwap']:.3f} | 额 {m['amt_yi']:.2f}亿"
                )
            continue
        if not is_a_share(sym):
            continue
        info = l2_map.get(sym[:6], {})
        sec = info.get("sector", "")
        chans = "+".join(info.get("channels", []))
        rps_v = float(info.get("rps") or 0.0)
        if (
            sec
            and _is_wyckoff_steady_core(info, rps_v, chans)
            and rps_v >= 12.0
            and 1.5 <= m["pct"] <= 6.8
            and 0.0 <= m["vwap_dev"] <= 2.0
            and m["amt_yi"] >= 1.5
            and m.get("upper_wick_pct", 0.0) <= 1.2
        ):
            sector_leaders[sec].append(
                (
                    m["amt_yi"],
                    f"`{sym[:6]}` {m['name']}({m['last']:.2f} {m['pct']:+.1f}%·{chans or info.get('shadow_lane', '')})",
                )
            )
        if dpct >= 2.5 and damt >= 0.30 and m["last"] >= m["vwap"]:
            is_steady = (
                not is_risk_blocked(info)
                and bool(info.get("l2_eligible") or info.get("shadow_lane") == "pre_breakout")
                and rps_v <= 88.0
                and m["pct"] <= 6.8
                and m.get("amp_pct", 0.0) <= 6.5
            )
            style_tag = "🟢L2稳健" if is_steady else "⚠️妖股/高位勿追"
            buckets["stock_up"].append(
                f"- **{sym} {m['name']}** [{style_tag}]：{m['last']:.2f} ({m['pct']:+.2f}%) | 5m急涨 **+{dpct:.2f}%** (+{damt:.2f}亿) | 均 {m['vwap']:.2f}"
            )
            if sec:
                sector_surges[sec].append(f"{sym} {m['name']}")
        elif dpct <= -2.5 and m["amt_yi"] >= 1.0:
            buckets["stock_down"].append(
                f"- **{sym} {m['name']}**：{m['last']:.2f} ({m['pct']:+.2f}%) | 5m急跌 **{dpct:.2f}%** | 均 {m['vwap']:.2f} ⚠️"
            )
        regime, _ = classify_market_regime(red_count or 0, total_active)
        _check_wyckoff_signals(
            sym,
            m,
            dpct,
            damt,
            info,
            red_ratio,
            coverage_ok,
            cooldowns,
            now_ts,
            buckets,
            alert_records,
            regime=regime,
            chip_regime=chip_regime,
        )
    _prepend_sector_resonances(
        sector_surges,
        sector_leaders,
        l2_map,
        cooldowns,
        now_ts,
        buckets,
        alert_records,
        red_count=red_count,
        total_active=total_active,
    )
    return buckets


def _prepend_sector_resonances(
    sector_surges: dict[str, list[str]],
    sector_leaders: dict[str, list[tuple[float, str]]],
    l2_map: dict[str, dict[str, Any]],
    cooldowns: dict[str, float],
    now_ts: float,
    buckets: dict[str, list[str]],
    alert_records: list[dict[str, Any]],
    red_count: int | None = None,
    total_active: int = 0,
) -> None:
    sec_totals: dict[str, int] = defaultdict(int)
    for meta in l2_map.values():
        s_name = str(meta.get("sector") or "")
        if s_name:
            sec_totals[s_name] += 1
    ranked_surges = sorted(
        sector_surges.items(),
        key=lambda kv: (len(kv[1]) / max(sec_totals.get(kv[0], 30), 10), len(kv[1])),
        reverse=True,
    )
    freeze_note = (
        f" ⚠️[高相关性冰点(红{red_count}家)：防半小时回吐，仅观察不追高]"
        if total_active >= 100 and red_count is not None and red_count < 1000
        else ""
    )
    sector_events: list[str] = []
    for sec, members in ranked_surges:
        if len(members) >= 3 and _check_cooldown(cooldowns, f"L2:sec:{sec}", now_ts):
            top_l2 = [x[1] for x in sorted(sector_leaders.get(sec, []), key=lambda t: -t[0])[:2]]
            l2_suffix = f" 👉 🎯同板块L2稳健中军：{'、'.join(top_l2)}" if top_l2 else ""
            sector_events.append(
                f"- 🟡 **【{sec} 板块5m共振】** {len(members)} 只个股同时急涨：{', '.join(members[:4])}{l2_suffix}{freeze_note}"
            )
            alert_records.append(
                {"ts": now_ts, "level": "L2", "kind": "sector_resonance", "sector": sec, "count": len(members)}
            )
    if sector_events:
        buckets["l2_events"] = sector_events + buckets["l2_events"]


def _check_wyckoff_signals(
    sym: str,
    m: dict[str, Any],
    dpct: float,
    damt: float,
    info: dict[str, Any],
    red_ratio: float,
    coverage_ok: bool,
    cooldowns: dict[str, float],
    now_ts: float,
    buckets: dict[str, list[str]],
    alert_records: list[dict[str, Any]],
    *,
    regime: str = "ATTACK",
    chip_regime: str = "",
) -> None:
    # L4 springboard is identity-based (A+B+C / launchpad); must NOT be gated by l2_eligible or upper_wick_pct.
    chans = "+".join(info.get("channels", []))
    if (
        info.get("is_springboard")
        and coverage_ok
        and red_ratio > 0.80
        and dpct >= 2.5
        and 2.8 <= m["pct"] <= 6.0
        and 0.0 <= m["vwap_dev"] <= 2.0
        and damt >= 0.30
    ):
        if _check_cooldown(cooldowns, f"L4:springboard:{sym}", now_ts):
            buckets["l4"].append(
                f"🔴 **【L4 满级起跳板突破】{sym} {m['name']}** [{info.get('sector', '')}]：{m['last']:.2f} ({m['pct']:+.2f}%) | 5m +{dpct:.2f}% (+{damt:.2f}亿) | 均 {m['vwap']:.2f}"
            )
            alert_records.append(
                {
                    "ts": now_ts,
                    "level": "L4",
                    "kind": "springboard_breakout",
                    "symbol": sym,
                    "name": m["name"],
                    "sector": info.get("sector", ""),
                    "last": round(m["last"], 3),
                    "pct": round(m["pct"], 2),
                    "dpct_5m": round(dpct, 2),
                    "vwap": round(m["vwap"], 3),
                    "vwap_dev": round(m["vwap_dev"], 2),
                    "amt_yi": round(m["amt_yi"], 2),
                }
            )
        return
    _check_wyckoff_ignition(
        sym,
        m,
        dpct,
        damt,
        info,
        chans,
        cooldowns,
        now_ts,
        buckets,
        alert_records,
        regime=regime,
        chip_regime=chip_regime,
    )


def _check_wyckoff_ignition(
    sym: str,
    m: dict[str, Any],
    dpct: float,
    damt: float,
    info: dict[str, Any],
    chans: str,
    cooldowns: dict[str, float],
    now_ts: float,
    buckets: dict[str, list[str]],
    alert_records: list[dict[str, Any]],
    *,
    regime: str = "ATTACK",
    chip_regime: str = "",
) -> None:
    rps_val = float(info.get("rps") or 0.0)
    if float(m.get("upper_wick_pct", 0.0)) > 2.0 or not _is_wyckoff_steady_core(info, rps_val, chans):
        return
    now_hm = datetime.fromtimestamp(now_ts, tz=CN_TZ).strftime("%H:%M")
    has_streak = int(info.get("streak_days") or 0) >= 2
    max_vwap_dev = 1.8 if regime == "CAUTIOUS" else 2.0
    is_steady_push = (
        now_hm >= "10:30"
        and 24.0 <= rps_val <= 88.0
        and float(m.get("upper_wick_pct", 0.0)) <= 1.0
        and float(m.get("amp_pct", 0.0)) <= 5.5
        and dpct >= 1.2
        and damt >= (0.20 if has_streak else 0.25)
        and m["amt_yi"] >= (1.5 if has_streak else 1.8)
    )
    is_standard_ign = dpct >= 1.8 and damt >= 0.30 and m["amt_yi"] >= 1.0
    if not (
        float(m.get("amp_pct", 0.0)) <= 6.5
        and float(m.get("open_pct", 0.0)) >= -2.0
        and (is_standard_ign or is_steady_push)
        and 2.5 <= m["pct"] <= 6.8
        and 0.0 <= m["vwap_dev"] <= max_vwap_dev
    ):
        return
    f_tag = f" [{info['funnel_tag']}]" if info.get("funnel_tag") else ""
    chip_locked = chip_regime == "CHIP_DUMP_LOCK" and now_hm < "14:35"
    # Abolish negative-expectancy L3 5m equity chase SMS (16.2% T+1 open / 32.4% T+1 close win across 37 live trades); keep strictly L1 obs.
    if now_hm < "10:30":
        obs_key, obs_note = f"L1:pre1030_obs:{sym}", "⏳[待10:30验钞观察]"
    elif chip_locked:
        obs_key, obs_note = f"L1:chip_lock_obs:{sym}", "💣[T+1筹码兑现期禁追·转观察]"
    elif regime == "DEFENSIVE":
        obs_key, obs_note = f"L1:defensive_obs:{sym}", "❄️[防守气候禁追·转观察]"
    else:
        obs_key = f"L1:pulse_obs:{sym}"
        obs_note = f"{'🎯稳健中军加速 ' if (is_steady_push and not is_standard_ign) else ''}👀[单点急拉禁追尖峰·回踩均线站稳跟主力]"
    if _check_cooldown(cooldowns, obs_key, now_ts):
        buckets["l1_obs"].append(
            f"- **{sym} {m['name']}** [{info.get('sector', '')}]：**{m['last']:.2f} ({m['pct']:+.2f}%)** | "
            f"5m **+{dpct:.2f}%** (+{damt:.2f}亿) | 均 {m['vwap']:.2f} {obs_note} | {chans or info.get('shadow_lane', '')}{f_tag} RPS={rps_val:.0f}"
        )


def _hm_to_minutes(hm: str) -> int:
    parts = hm.split(":")
    return int(parts[0]) * 60 + int(parts[1]) if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() else -1


def _normalize_market_hm(hm: str) -> str:
    if "11:30" < hm < "12:59":
        return "11:30"
    if hm > "15:00":
        return "15:00"
    return hm


def _read_turnover_points(path: Path) -> dict[str, float]:
    points: dict[str, float] = {}
    if not path.exists():
        return points
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            points[str(row["hm"])] = float(row["tot_amt_yi"])
        except Exception:
            continue
    return points


def update_and_compare_turnover(
    today_date: date,
    now_hm: str,
    tot_amt_yi: float,
    index_ok: bool,
    turnover_dir: Path | None = None,
) -> str:
    if not index_ok or tot_amt_yi <= 0:
        return "两市成交：数据缺口（缺少上证或深成指完整报价）"
    if turnover_dir is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return f"两市成交 {tot_amt_yi:.0f} 亿（同时刻对比：无基准）"
    eff_hm = _normalize_market_hm(now_hm)
    base_dir = turnover_dir or TURNOVER_DIR
    base_dir.mkdir(parents=True, exist_ok=True)
    today_file = base_dir / f"turnover_{today_date.strftime('%Y%m%d')}.jsonl"
    today_pts = _read_turnover_points(today_file)
    if eff_hm not in today_pts:
        with open(today_file, "a", encoding="utf-8") as f:
            f.write(json.dumps({"hm": eff_hm, "tot_amt_yi": round(tot_amt_yi, 2)}, ensure_ascii=False) + "\n")
        today_pts[eff_hm] = tot_amt_yi
    pm_part = ""
    if eff_hm >= "13:00":
        am_candidates = [v for k, v in today_pts.items() if "11:25" <= k < "13:00"]
        if am_candidates:
            pm_part = f" | 13:00至今 {max(0.0, tot_amt_yi - am_candidates[-1]):.0f}亿"
    prev_files = sorted(p for p in base_dir.glob("turnover_*.jsonl") if p.name < today_file.name)
    if not prev_files:
        return f"两市成交 {tot_amt_yi:.0f} 亿（同时刻对比：无基准）{pm_part}"
    prev_file = prev_files[-1]
    raw_ymd = prev_file.stem.replace("turnover_", "")
    bench_date = f"{raw_ymd[:4]}-{raw_ymd[4:6]}-{raw_ymd[6:8]}" if len(raw_ymd) == 8 and raw_ymd.isdigit() else raw_ymd
    prev_pts = _read_turnover_points(prev_file)
    now_min = _hm_to_minutes(eff_hm)
    best_hm, best_gap = "", 999
    for k in prev_pts:
        gap = abs(_hm_to_minutes(k) - now_min)
        if gap <= 10 and gap < best_gap:
            best_hm, best_gap = k, gap
    if not best_hm or prev_pts[best_hm] <= 0:
        return f"两市成交 {tot_amt_yi:.0f} 亿（同时刻对比：无基准）{pm_part}"
    prev_amt = prev_pts[best_hm]
    diff_pct = (tot_amt_yi / prev_amt - 1.0) * 100.0
    return f"两市成交 {tot_amt_yi:.0f} 亿（较 {bench_date} {best_hm} {prev_amt:.0f}亿 {diff_pct:+.1f}%）{pm_part}"


def append_alert_records(
    records: list[dict[str, Any]],
    log_path: Path | None = None,
    sent: bool = True,
    msg_id: str | None = None,
) -> None:
    if not records or (log_path is None and os.environ.get("PYTEST_CURRENT_TEST")):
        return
    target = log_path or ALERT_LOG_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        today_str = cn_today().isoformat()
        now_hm = datetime.now(CN_TZ).strftime("%H:%M")
        with open(target, "a", encoding="utf-8") as f:
            for rec in records:
                payload = {"date": today_str, "hm": now_hm, **rec, "sent": sent, "msg_id": msg_id}
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception:
        return


def _compute_breadth_and_coverage(
    curr_quotes: dict[str, dict[str, Any]],
    prev_q: dict[str, dict[str, float]],
    has_baseline: bool,
) -> tuple[int, int, int, float, bool, str]:
    curr_a: dict[str, float] = {}
    red_count, green_count = 0, 0
    for sym, q in curr_quotes.items():
        if not is_a_share(sym):
            continue
        m = compute_quote_metrics(q)
        if m:
            curr_a[sym] = m["pct"]
            red_count += int(m["pct"] > 0)
            green_count += int(m["pct"] < 0)
    total_active = max(red_count + green_count, 1)
    red_ratio = red_count / total_active
    if not has_baseline:
        return red_count, green_count, 0, red_ratio, True, ""
    prev_a = {s: float(v["pct"]) for s, v in prev_q.items() if is_a_share(s) and isinstance(v, dict) and "pct" in v}
    common = set(curr_a).intersection(prev_a)
    prev_n, curr_n = len(prev_a), len(curr_a)
    if prev_n > 0 and len(common) < MIN_BREADTH_COVERAGE_RATIO * prev_n:
        gap_msg = (
            f"⚠️ **数据缺口：本帧只回来 {curr_n} 只 A 股（上一帧 {prev_n} 只，共同有效 {len(common)} 只 < 90%），"
            "已跳过广度与情绪骤变判定。**"
        )
        return red_count, green_count, 0, red_ratio, False, gap_msg
    d_red = sum(1 for s in common if curr_a[s] > 0) - sum(1 for s in common if prev_a[s] > 0)
    return red_count, green_count, d_red, red_ratio, True, ""


def _build_index_thermometer(curr_quotes: dict[str, dict[str, Any]], sh_pct: float, sz_pct: float) -> str:
    cy_m = compute_quote_metrics(curr_quotes.get("399006.SZ", {}))
    cy_part = f" 创业板 {cy_m['pct']:+.2f}%" if cy_m else ""
    a_pcts = [
        m["pct"] for sym, q in curr_quotes.items() if is_a_share(sym) and (m := compute_quote_metrics(q)) is not None
    ]
    med_part = f"（全A中位数 {statistics.median(a_pcts):+.2f}%）" if a_pcts else ""
    return f"上证 {sh_pct:+.2f}% 深成指 {sz_pct:+.2f}%{cy_part}{med_part}"


def _format_index_open_drift(curr_quotes: dict[str, dict[str, Any]]) -> str:
    sh = curr_quotes.get("000001.SH", {})
    if float(sh.get("open") or 0.0) <= 0:
        return ""
    sh_m = compute_quote_metrics(sh)
    if not sh_m:
        return ""
    sh_open = float(sh_m["open_pct"])
    sh_drift = float(sh_m["pct"]) - sh_open
    if sh_open >= 0.35 and sh_drift <= -0.25:
        return (
            f"🧭 **大盘高开验钞**：上证开盘 **{sh_open:+.2f}%** → 现 **{sh_m['pct']:+.2f}%**"
            f"（较开盘 **{sh_drift:+.2f}%** ⚠️ **高开回落防骗炮**：10:30前勿盲目追高开票，防守红利仓勿在分流低点误砍）"
        )
    if sh_open <= -0.20 and sh_drift >= 0.25:
        return (
            f"🧭 **大盘承接定性**：上证开盘 **{sh_open:+.2f}%** → 现 **{sh_m['pct']:+.2f}%**"
            f"（较开盘 **{sh_drift:+.2f}%** 🟢 **低开高走强承接**）"
        )
    return ""


def _is_unrolled_preopen_snapshot(curr_quotes: dict[str, dict[str, Any]], now_dt: datetime) -> tuple[bool, float]:
    """Detect prior-day unrolled snapshots between 09:15 and 09:29 BJT via index turnover."""
    if not ((9, 15) <= (now_dt.hour, now_dt.minute) < (9, 30)):
        return False, 0.0
    sh_amt = float((curr_quotes.get("000001.SH") or {}).get("amount") or 0.0) / 1e8
    sz_amt = float((curr_quotes.get("399001.SZ") or {}).get("amount") or 0.0) / 1e8
    tot = sh_amt + sz_amt
    if tot > 500.0:
        return True, tot
    return False, 0.0


def save_closing_mainline_anchors(
    today_str: str,
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    anchors_path: Path | None = None,
) -> None:
    from telegraph_catalysts import rank_deduplicated_theme_etfs, rank_intraday_rs_leaders

    target = anchors_path or MAINLINE_ANCHORS_PATH
    etf_anchors = [
        {"symbol": r["symbol"], "name": r["name"], "kind": "ETF", "theme": r["theme"], "close_pct": round(r["pct"], 2)}
        for r in rank_deduplicated_theme_etfs(curr_quotes, min_amt_yi=1.0, top_n=2)
    ]
    stock_cands: list[tuple[float, dict[str, Any]]] = []
    seen_s: set[str] = set()
    for r in rank_intraday_rs_leaders(curr_quotes, l2_map, top_n=4):
        seen_s.add(r["symbol"])
        stock_cands.append(
            (
                r["amt_yi"] + 30.0,
                {
                    "symbol": r["symbol"],
                    "name": r["name"],
                    "kind": r["tag"],
                    "theme": r["sector"],
                    "close_pct": round(r["pct"], 2),
                },
            )
        )
    for sym, q in curr_quotes.items():
        if sym in seen_s or not is_a_share(sym):
            continue
        info = l2_map.get(sym[:6], {})
        m = compute_quote_metrics(q)
        eligible = info.get("l2_eligible") or info.get("shadow_lane") == "pre_breakout"
        if not m or not eligible or m["amt_yi"] < 3.0 or not (2.0 <= m["pct"] <= 8.5) or m["vwap_dev"] < 0:
            continue
        stock_cands.append(
            (
                m["amt_yi"] + int(info.get("streak_days") or 0) * 3.0,
                {
                    "symbol": sym,
                    "name": info.get("name") or m["name"],
                    "kind": "L2中军",
                    "theme": info.get("sector", ""),
                    "close_pct": round(m["pct"], 2),
                },
            )
        )
    stock_cands.sort(key=lambda x: -x[0])
    items = etf_anchors + [x[1] for x in stock_cands[:4]]
    if not items:
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"trade_date": today_str, "anchors": items}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        return


def scan_next_day_lps_pullbacks(
    today_str: str,
    now_hm: str,
    curr_quotes: dict[str, dict[str, Any]],
    prev_q: dict[str, dict[str, float]],
    has_baseline: bool,
    red_ratio: float | None,
    anchors_path: Path | None = None,
    chip_regime: str = "",
    daily_bars: dict[str, list[dict[str, Any]]] | None = None,
    capital: tuple[float, float | None] | None = None,
) -> str:
    if (
        not ("09:40" <= now_hm <= "11:30")
        or (red_ratio is not None and red_ratio < 0.38)
        or (chip_regime == "CHIP_DUMP_LOCK" and now_hm < "10:30")
    ):
        return ""
    src = anchors_path or MAINLINE_ANCHORS_PATH
    if not src.exists():
        return ""
    try:
        payload = json.loads(src.read_text(encoding="utf-8"))
    except Exception:
        return ""
    anchor_date = str(payload.get("trade_date") or "")
    if not anchor_date or anchor_date >= today_str:
        return ""
    from telegraph_catalysts import board_stop_pct, check_symbol_chip_overhang, format_order_sizing_plan

    hits: list[str] = []
    for item in payload.get("anchors") or []:
        sym = str(item.get("symbol") or "")
        m = compute_quote_metrics(curr_quotes.get(sym, {}))
        if not m:
            continue
        if daily_bars and check_symbol_chip_overhang(m["last"], daily_bars.get(sym), sym):
            continue
        dpct = (m["pct"] - float((prev_q.get(sym) or {}).get("pct") or 0.0)) if has_baseline else 0.0
        vd = m["vwap_dev"]
        standard_lps = -0.35 <= vd <= 1.30
        shallow_lps = 1.30 < vd <= 1.85 and dpct >= 0.0 and m["pct"] >= 0.5
        if (
            -1.8 <= m["pct"] <= 2.8
            and (standard_lps or shallow_lps)
            and m["last"] >= float((curr_quotes.get(sym) or {}).get("open") or m["last"]) * 0.997
        ):
            lps_lbl = "🎯浅回踩抢筹(未摸均线即托住)" if shallow_lps else "🎯均线分歧承接"
            vwap_p = m["vwap"]
            buy_lo, buy_hi = vwap_p, vwap_p * 1.008
            fmt = ".3f" if is_etf(sym) else ".2f"
            stop_px = m["last"] * (1.0 - board_stop_pct(sym) / 100.0)
            tier = "CORE_ETF" if is_etf(sym) else "CORE_STOCK"
            size_txt = format_order_sizing_plan(sym, buy_lo, buy_hi, stop_px, capital, tier=tier)
            size_part = f" | {size_txt}" if size_txt else ""
            hits.append(
                f"- **[{item.get('kind', '')}·{item.get('theme', '')}] `{sym}` {item.get('name', '')}**："
                f"现价 **{m['last']:{fmt}} ({m['pct']:+.2f}%)** | 🎯建议买入区间 **{buy_lo:{fmt}}~{buy_hi:{fmt}}** | "
                f"VWAP乖离 **{vd:+.2f}%** | 5m {dpct:+.2f}% {lps_lbl}{size_part}"
            )
    return (
        (f"**🎯 次日主线分歧回踩承接窗（LPS，锚定 {anchor_date} 强势主线）**\n" + "\n".join(hits[:4])) if hits else ""
    )


def _format_rs_late_picks(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]] | None,
    top_n: int = 2,
    capital: tuple[float, float | None] | None = None,
) -> list[str]:
    if not l2_map:
        return []
    from telegraph_catalysts import _resolve_vwap, board_stop_pct, format_order_sizing_plan, rank_intraday_rs_leaders

    out: list[str] = []
    for r in rank_intraday_rs_leaders(curr_quotes, l2_map, top_n=top_n):
        last = r["last"]
        vwap = _resolve_vwap(curr_quotes.get(r["symbol"]) or {}, last)
        buy_lo = max(vwap, last * 0.995)
        buy_hi = max(buy_lo, last * 1.003)
        stop_pct = board_stop_pct(r["symbol"])
        stop_px = last * (1.0 - stop_pct / 100.0)
        size_txt = format_order_sizing_plan(r["symbol"], buy_lo, buy_hi, stop_px, capital, tier="SATELLITE")
        size_part = f" | {size_txt}" if size_txt else ""
        out.append(
            f"- **[{r['tag']}·{r['sector']}] `{r['symbol']}` {r['name']}**："
            f"现价 **{last:.2f} ({r['pct']:+.2f}%)** | 🎯建议买入区间 **{buy_lo:.2f}~{buy_hi:.2f}** | "
            f"VWAP乖离 **{r['vwap_dev']:+.2f}%** | 上影 {r['upper_wick_pct']:.2f}% | 额 {r['amt_yi']:.1f}亿 | "
            f"🛑-{stop_pct:g}%硬止损 **{stop_px:.2f}** | 🛡️+4%保本 **{last * 1.04:.2f}**{size_part}"
        )
    return out


def _select_late_day_etfs(
    curr_quotes: dict[str, dict[str, Any]],
    red_count: int,
    total_active: int,
    daily_bars: dict[str, list[dict[str, Any]]] | None,
    capital: tuple[float, float | None] | None = None,
) -> tuple[list[tuple[float, float, str]], bool]:
    from telegraph_catalysts import (
        check_etf_heavyweight_divergence,
        compute_etf_nav_metrics,
        format_order_sizing_plan,
        rank_deduplicated_theme_etfs,
    )

    raw_leaders = rank_deduplicated_theme_etfs(curr_quotes, min_amt_yi=1.5, top_n=6)
    top1_pct = raw_leaders[0]["pct"] if raw_leaders else 0.0
    red_ratio_val = red_count / max(total_active, 1)
    cands = [{"sym": r["symbol"], "label": r["theme"], "name": r["name"]} for r in raw_leaders]
    seen = {c["sym"] for c in cands}
    for sym, fallback_nm in (
        ("159915.SZ", "创业板ETF易方达"),
        ("512100.SH", "中证1000ETF南方"),
        ("588000.SH", "科创50ETF华夏"),
    ):
        if sym not in seen and sym in curr_quotes:
            ext_name = str(
                (curr_quotes[sym].get("ext") or {}).get("name") or curr_quotes[sym].get("name") or fallback_nm
            )
            cands.append({"sym": sym, "label": "宽基成长", "name": ext_name})
    picked: list[tuple[float, float, str]] = []
    blocked_sub = False
    for item in cands:
        q = curr_quotes.get(item["sym"], {})
        m = compute_quote_metrics(q)
        bars = (daily_bars or {}).get(item["sym"]) or []
        overhead = max((b["high"] for b in bars[:-1]), default=0.0) if len(bars) >= 2 else 0.0
        max_wick = 0.8 if (overhead > 0 and m and m["last"] >= overhead * 0.99) else 1.2
        pre = float(q.get("prev_close") or 0.0)
        nav_pct, prev_prem_pct, nav_badge = compute_etf_nav_metrics(m["last"], pre, bars) if m else (0.0, 0.0, "")
        eff_pct = max(m["pct"], nav_pct) if (m and prev_prem_pct >= 0.45) else (m["pct"] if m else 0.0)
        if (
            not m
            or m["amt_yi"] < 1.5
            or not (1.0 <= eff_pct <= 6.5 and 0.0 <= m["vwap_dev"] <= 2.2 and m["upper_wick_pct"] <= max_wick)
        ):
            continue
        if check_etf_heavyweight_divergence(item["sym"], item["label"], curr_quotes):
            blocked_sub = True
            continue
        if item["label"] != "宽基成长" and top1_pct >= 4.5 and red_ratio_val < 0.68 and m["pct"] < top1_pct * 0.50:
            blocked_sub = True
            continue
        last = m["last"]
        buy_lo = max(m["vwap"], last * 0.996)
        buy_hi = max(buy_lo, last * 1.003)
        stop_px = last * 0.97
        size_txt = format_order_sizing_plan(item["sym"], buy_lo, buy_hi, stop_px, capital, tier="CORE_ETF")
        size_part = f" | {size_txt}" if size_txt else ""
        line = (
            f"- **[{item['label']}] `{item['sym']}` {item['name']}**："
            f"现价 **{last:.3f} ({m['pct']:+.2f}%)**{nav_badge} | 🎯建议买入区间 **{buy_lo:.3f}~{buy_hi:.3f}** | "
            f"VWAP乖离 **{m['vwap_dev']:+.2f}%** | 上影 {m['upper_wick_pct']:.2f}% | 额 {m['amt_yi']:.1f}亿 | "
            f"🛑-3%硬止损 **{stop_px:.3f}** | 🛡️+4%保本 **{last * 1.04:.3f}**{size_part}"
        )
        picked.append((eff_pct, m["amt_yi"], line))
    picked.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return picked, blocked_sub


def build_late_day_decision_card(
    curr_quotes: dict[str, dict[str, Any]],
    red_count: int,
    total_active: int,
    daily_bars: dict[str, list[dict[str, Any]]] | None = None,
    l2_map: dict[str, dict[str, Any]] | None = None,
    capital: tuple[float, float | None] | None = None,
) -> str:
    """Layer 3 closing-hour gate: allow ETF entry on broad attack plus verified RS core stocks."""
    regime, _ = classify_market_regime(red_count, total_active)
    if regime == "DEFENSIVE":
        return (
            "🛑 **【14:40 尾盘明牌决策：今日不开新仓 · 握纯现金/511360】**"
            "（红盘率低于 38% 防守线，拒绝在泥沙俱下日接飞刀）"
        )
    rs_lines = _format_rs_late_picks(curr_quotes, l2_map, top_n=2, capital=capital)
    if regime != "ATTACK" or (total_active > 0 and (red_count / max(total_active, 1)) < 0.55):
        base = (
            "🛑 **【14:40 尾盘明牌决策：今日不开新仓 · 握纯现金/511360】**"
            "（当前红盘率未达 55% 顺势进攻线，拒绝勉强交易）"
        )
        return (
            f"{base}\n\n**🛡️ 【分歧市逆势锁筹真中军观察（仅限<=20%观察仓·平开站稳VWAP）】**\n" + "\n".join(rs_lines)
            if rs_lines
            else base
        )
    cy_m = compute_quote_metrics(curr_quotes.get("399006.SZ", {}))
    sh_m = compute_quote_metrics(curr_quotes.get("000001.SH", {}))
    if cy_m and sh_m and cy_m["upper_wick_pct"] > 1.2 and sh_m["upper_wick_pct"] > 1.2:
        return (
            "🛑 **【14:40 尾盘明牌决策：今日不开新仓 · 留现金等分歧】**"
            f"（上证上影 {sh_m['upper_wick_pct']:.2f}% / 创业板上影 {cy_m['upper_wick_pct']:.2f}% > 1.2%，防尾盘冲高回落）"
        )
    picked, blocked_sub = _select_late_day_etfs(curr_quotes, red_count, total_active, daily_bars, capital=capital)
    if not picked:
        if blocked_sub:
            return "🛑 **【14:40 尾盘明牌决策：今日不开新仓 · 宁缺毋滥禁买后排平替】**（前排正主偏离过高且后排跟风/重仓股背离，拒绝硬凑次选标的）"
        return "🛑 **【14:40 尾盘明牌决策：今日不开新仓 · 留现金等分歧】**（主线偏离过高或上影过长，不追高潮尾盘）"
    out = "**🎯 【14:40 尾盘明牌决策卡：顺势可介入主线 ETF（次日享 T+1 主动权）】**\n" + "\n".join(
        r[2] for r in picked[:2]
    )
    if rs_lines:
        out += "\n\n**🏆 【14:40 尾盘抗跌主升/百亿中军备选（<=20%卫星仓·次日享T+1主动权）】**\n" + "\n".join(rs_lines)
    return out


def _resolve_chip_context(
    curr_quotes: dict[str, dict[str, Any]],
    today_str: str,
    red_ratio: float,
    fetch_bars: bool,
    daily_bars: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[str, str, dict[str, list[dict[str, Any]]]]:
    from telegraph_catalysts import (
        evaluate_t1_chip_regime,
        fetch_daily_chip_bars,
        fetch_etf_prev_navs,
        rank_deduplicated_theme_etfs,
    )

    bars_map = dict(daily_bars) if daily_bars is not None else {}
    if daily_bars is None and fetch_bars:
        etf_syms = [r["symbol"] for r in rank_deduplicated_theme_etfs(curr_quotes, min_amt_yi=0.5, top_n=6)]
        target_etfs = ["510300.SH", "159915.SZ", "512100.SH", "588000.SH", *etf_syms]
        bars_map = fetch_daily_chip_bars(["000001.SH", "399006.SZ", *target_etfs], today_str)
        for sym, nav in fetch_etf_prev_navs(target_etfs, today_str).items():
            if bars_map.get(sym):
                bars_map[sym][-1]["prev_nav"] = nav
    chip_regime, chip_banner = evaluate_t1_chip_regime(curr_quotes, bars_map, red_ratio=red_ratio)
    return chip_regime, chip_banner, bars_map


def _prepend_intraday_entry_cards(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    daily_bars: dict[str, list[dict[str, Any]]] | None,
    red_ratio: float | None,
    chip_regime: str,
    now_hm: str,
    ts: float,
    cooldowns: dict[str, float],
    buckets: dict[str, list[str]],
    alert_records: list[dict[str, Any]],
    build_washout_fn: Any,
    build_strike_fn: Any,
    capital: tuple[float, float | None] | None = None,
) -> None:
    """Emit immediate morning washout or intraday main-force strike cards without waiting for 14:40."""
    if chip_regime == "WASHOUT_FIRST_DAY" and "09:45" <= now_hm <= "10:35":
        washout_card = build_washout_fn(curr_quotes, daily_bars, red_ratio, capital=capital)
        if washout_card:
            buckets["mainlines"].insert(0, washout_card)
    if chip_regime != "CHIP_DUMP_LOCK" and "09:50" <= now_hm < "14:35" and (red_ratio or 0.0) >= 0.58:
        strike_card = build_strike_fn(
            curr_quotes, l2_map, daily_bars=daily_bars, red_ratio=red_ratio, chip_regime=chip_regime, capital=capital
        )
        if strike_card:
            buckets["mainlines"].insert(0, strike_card)
            if _check_cooldown(cooldowns, "L2:main_force_strike_open", ts, window=7200):
                buckets["l2_events"].insert(
                    0,
                    f"- 🚀 **【盘中主力进攻确认·开放即时跟庄窗】** 全A红盘率 {(red_ratio or 0.0) * 100:.1f}% >= 58%，"
                    "主力广度共振已成，已生成盘中顺势出击标的（不必死等14:40）！",
                )
                alert_records.append(
                    {
                        "ts": ts,
                        "level": "L2",
                        "kind": "main_force_strike",
                        "red_ratio": round((red_ratio or 0.0) * 100, 1),
                    }
                )


def _enrich_mainline_and_telegraph(
    curr_quotes: dict[str, dict[str, Any]],
    prev_q: dict[str, dict[str, float]],
    has_baseline: bool,
    l2_map: dict[str, dict[str, Any]],
    cooldowns: dict[str, float],
    ts: float,
    buckets: dict[str, list[str]],
    alert_records: list[dict[str, Any]],
    fetch_telegraph: bool = False,
    turnover_dir: Path | None = None,
    red_count: int | None = None,
    green_count: int | None = None,
    d_red: int | None = None,
    red_ratio: float | None = None,
    anchors_path: Path | None = None,
    late_decision: bool = False,
    chip_regime: str = "",
    daily_bars: dict[str, list[dict[str, Any]]] | None = None,
    history: list[dict[str, Any]] | None = None,
    capital: tuple[float, float | None] | None = None,
    holdings: dict[str, dict[str, Any]] | None = None,
) -> None:
    try:
        from telegraph_catalysts import (
            build_intraday_main_force_strike_card,
            build_morning_washout_card,
            detect_confirmed_mainline_alerts,
            detect_policy_bazooka_alerts,
            scan_intraday_trajectory_flows,
            scan_live_telegraph_catalysts,
            summarize_call_auction_mainlines,
            summarize_dividend_seesaw,
            summarize_national_team_etfs,
            summarize_theme_etf_leadership,
            summarize_top_sector_mainlines,
            summarize_zero_bias_l2_leaders,
        )

        drift_note = _format_index_open_drift(curr_quotes)
        if drift_note:
            buckets["warnings"].append(drift_note)
        now_dt = datetime.fromtimestamp(ts, tz=CN_TZ)
        now_hm = now_dt.strftime("%H:%M")
        nt_summary, nt_l2_alert = summarize_national_team_etfs(
            curr_quotes,
            prev_q,
            has_baseline,
            now_dt=now_dt,
            turnover_dir=turnover_dir,
            red_count=red_count,
            green_count=green_count,
            d_red=d_red,
        )
        if nt_l2_alert and _check_cooldown(cooldowns, "L2:nt_etf_surge", ts):
            buckets["l2_events"].insert(0, nt_l2_alert)
            alert_records.append({"ts": ts, "level": "L2", "kind": "national_team_etf_surge"})
        if now_hm >= "09:45":
            for theme_key, ml_md, ml_rec in detect_confirmed_mainline_alerts(
                curr_quotes, l2_map, mkt_red_ratio=red_ratio, now_hm=now_hm
            ):
                if _check_cooldown(cooldowns, f"L2:mainline_formed:{theme_key}", ts, window=10800):
                    buckets["l2_events"].insert(0, ml_md)
                    alert_records.append({"ts": ts, "level": "L2", "kind": "mainline_formed", **ml_rec})
        if "09:25" <= now_hm <= "10:15":
            auction_summary = summarize_call_auction_mainlines(curr_quotes, l2_map, top_n=3)
            if auction_summary:
                buckets["mainlines"].append(auction_summary)
        mainline_summary = summarize_top_sector_mainlines(curr_quotes, l2_map)
        if mainline_summary:
            buckets["mainlines"].append(mainline_summary)
        flow_md, flow_alerts = scan_intraday_trajectory_flows(curr_quotes, l2_map, history, now_hm=now_hm)
        for f_key, f_md, f_rec in flow_alerts:
            if _check_cooldown(cooldowns, f"L2:flow_trend:{f_key}", ts, window=7200):
                buckets["l2_events"].insert(0, f_md)
                alert_records.append({"ts": ts, "level": "L2", "kind": "flow_trend", **f_rec})
        if flow_md:
            buckets["mainlines"].append(flow_md)
        etf_lead = summarize_theme_etf_leadership(
            curr_quotes, red_ratio=red_ratio, now_hm=now_hm, chip_regime=chip_regime, daily_bars=daily_bars
        )
        if etf_lead:
            buckets["mainlines"].append(etf_lead)
        _prepend_intraday_entry_cards(
            curr_quotes,
            l2_map,
            daily_bars,
            red_ratio,
            chip_regime,
            now_hm,
            ts,
            cooldowns,
            buckets,
            alert_records,
            build_morning_washout_card,
            build_intraday_main_force_strike_card,
            capital=capital,
        )
        lps_block = scan_next_day_lps_pullbacks(
            now_dt.date().isoformat(),
            now_hm,
            curr_quotes,
            prev_q,
            has_baseline,
            red_ratio,
            anchors_path=anchors_path,
            chip_regime=chip_regime,
            daily_bars=daily_bars,
            capital=capital,
        )
        if lps_block:
            buckets["mainlines"].append(lps_block)
        zero_bias_summary = summarize_zero_bias_l2_leaders(curr_quotes, l2_map)
        if zero_bias_summary:
            buckets["mainlines"].append(zero_bias_summary)
        if now_hm >= "09:25":
            for p_md, p_rec in detect_policy_bazooka_alerts(cooldowns=cooldowns, now_ts=ts):
                buckets["l2_events"].insert(0, p_md)
                alert_records.append({"ts": ts, "level": "L2", **p_rec})
        if nt_summary:
            buckets["mainlines"].append(nt_summary)
        seesaw_line = summarize_dividend_seesaw(curr_quotes, red_ratio=red_ratio)
        if seesaw_line:
            buckets["mainlines"].append(seesaw_line)
        if now_hm >= "14:55" and (red_count or 0) + (green_count or 0) >= 100 and (red_ratio or 0.0) >= 0.50:
            save_closing_mainline_anchors(now_dt.date().isoformat(), curr_quotes, l2_map, anchors_path=anchors_path)
        if late_decision or ("14:35" <= now_hm <= "14:52"):
            late_card = build_late_day_decision_card(
                curr_quotes,
                red_count or 0,
                (red_count or 0) + (green_count or 0),
                daily_bars=daily_bars,
                l2_map=l2_map,
                capital=capital,
            )
            if late_card:
                buckets["mainlines"].insert(0, late_card)
        if fetch_telegraph:
            buckets["telegraph"].extend(
                scan_live_telegraph_catalysts(
                    l2_map,
                    curr_quotes,
                    window_minutes=30,
                    max_items=4,
                    pages=1,
                    cooldowns=cooldowns,
                    now_ts=ts,
                    now_hm=now_hm,
                    red_ratio=red_ratio,
                )
            )
            if not os.environ.get("PYTEST_CURRENT_TEST"):
                from fuyao_radar_bridge import fetch_intraday_fuyao_pulse, format_intraday_fuyao_block

                fuyao_md = format_intraday_fuyao_block(
                    fetch_intraday_fuyao_pulse(holdings or {}, l2_map, date_iso=now_dt.date().isoformat()),
                    holdings or {},
                )
                if fuyao_md:
                    buckets["mainlines"].append(fuyao_md)
    except Exception as exc:
        print(f"[WARN] Mainline/telegraph enrichment failed: {exc}", file=sys.stderr)
        buckets["warnings"].append(f"⚠️ **主线/电报扩展模块异常：{exc}**")


def _is_active_intraday_minute(now_dt: datetime) -> bool:
    hm = (now_dt.hour, now_dt.minute)
    return (9, 35) <= hm <= (11, 28) or (13, 5) <= hm <= (14, 58)


def _detect_stale_quote_feed(
    curr_quotes: dict[str, dict[str, Any]],
    prev_state: dict[str, Any],
    has_baseline: bool,
    now_dt: datetime,
    now_ts: float,
) -> bool:
    if not has_baseline or not _is_active_intraday_minute(now_dt):
        return False
    prev_ts = float(prev_state.get("ts") or 0.0)
    if now_ts - prev_ts < 210:
        return False
    prev_q = prev_state.get("quotes") or {}
    sh_amt = float((curr_quotes.get("000001.SH") or {}).get("amount") or 0.0) / 1e8
    sz_amt = float((curr_quotes.get("399001.SZ") or {}).get("amount") or 0.0) / 1e8
    prev_tot = float((prev_q.get("000001.SH") or {}).get("amt_yi") or 0.0) + float(
        (prev_q.get("399001.SZ") or {}).get("amt_yi") or 0.0
    )
    curr_tot = sh_amt + sz_amt
    return curr_tot > 500.0 and prev_tot > 500.0 and abs(curr_tot - prev_tot) < 0.05


def _fetch_sina_holding_quotes(symbols: list[str]) -> dict[str, dict[str, Any]]:
    if not symbols:
        return {}
    sina_pairs = []
    for sym in symbols:
        code, _, ex = sym.partition(".")
        if ex in ("SH", "SZ", "BJ") and len(code) == 6:
            sina_pairs.append((sym, f"{ex.lower()}{code}"))
    if not sina_pairs:
        return {}
    try:
        req = urllib.request.Request(
            "https://hq.sinajs.cn/list=" + ",".join(sc for _, sc in sina_pairs),
            headers={"Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0"},
        )
        raw = urllib.request.urlopen(req, timeout=4.0).read().decode("gbk", errors="ignore")
    except Exception as exc:
        print(f"[WARN] Sina holding fallback failed: {exc}", file=sys.stderr)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for (sym, _), line in zip(sina_pairs, raw.strip().splitlines()):
        if '"' not in line:
            continue
        p = line.split('"', 1)[1].rsplit('"', 1)[0].split(",")
        if len(p) >= 10 and float(p[3] or 0.0) > 0 and float(p[2] or 0.0) > 0:
            out[sym] = {
                "symbol": sym,
                "name": p[0],
                "open": float(p[1] or p[2]),
                "prev_close": float(p[2]),
                "last_price": float(p[3]),
                "high": float(p[4] or p[3]),
                "low": float(p[5] or p[3]),
                "volume": float(p[8] or 0.0),
                "amount": float(p[9] or 0.0),
            }
    return out


def _record_missing_holding_gaps(
    holdings: dict[str, dict[str, Any]],
    curr_quotes: dict[str, dict[str, Any]],
    cooldowns: dict[str, float],
    ts: float,
    buckets: dict[str, list[str]],
    alert_records: list[dict[str, Any]],
) -> None:
    missing_holdings = holdings_missing_quote_symbols(holdings, curr_quotes)
    if not missing_holdings:
        return
    joined = ", ".join(missing_holdings[:8])
    more = f" 等{len(missing_holdings)}只" if len(missing_holdings) > 8 else ""
    buckets["warnings"].append(f"⚠️ **持仓行情缺口：{joined}{more} 本帧无有效报价，止损/急跌/做T 监控已跳过这些标的**")
    fresh_gap = [sym for sym in missing_holdings if _check_cooldown(cooldowns, f"L2:holding_quote_gap:{sym}", ts)]
    if fresh_gap:
        gap_joined = ", ".join(fresh_gap[:8])
        gap_more = f" 等{len(fresh_gap)}只" if len(fresh_gap) > 8 else ""
        buckets["l2_events"].insert(
            0, f"- 🟡 **【持仓行情缺口】** {gap_joined}{gap_more} 无报价，破位止损电话本帧无法判定"
        )
        alert_records.append({"ts": ts, "level": "L2", "kind": "holding_quote_gap", "symbols": fresh_gap})


def analyze_snapshot_diff(
    curr_quotes: dict[str, dict[str, Any]],
    prev_state: dict[str, Any],
    l2_map: dict[str, dict[str, Any]],
    holdings: dict[str, dict[str, Any]],
    now_ts: float | None = None,
    turnover_dir: Path | None = None,
    alert_log_path: Path | None = None,
    fetch_telegraph: bool = False,
    anchors_path: Path | None = None,
    late_decision: bool = False,
    daily_bars: dict[str, list[dict[str, Any]]] | None = None,
    capital: tuple[float, float | None] | None = None,
) -> tuple[str, str, str, int, dict[str, float]]:
    ts = now_ts if now_ts is not None else time.time()
    today_date = cn_today()
    today_str = today_date.isoformat()
    has_baseline = _is_fresh_baseline(prev_state, today_str, ts)
    prev_q = prev_state.get("quotes", {}) if has_baseline else {}
    valid_history = _extract_valid_trajectory(prev_state, today_str, ts)
    cooldowns: dict[str, float] = dict(prev_state.get("cooldowns", {})) if prev_state.get("date") == today_str else {}
    now_dt = datetime.fromtimestamp(ts, tz=CN_TZ)
    unrolled_preopen, stale_amt = _is_unrolled_preopen_snapshot(curr_quotes, now_dt)
    if unrolled_preopen:
        _LAST_ALERT_RECORDS[:] = []
        return (
            "L1",
            f"【L1】{now_dt.strftime('%H:%M')} 盘前竞价待切换：数据源仍为昨收({stale_amt:.0f}亿)",
            f"⚠️ **盘前未清零保护已激活**：当前早于 09:30 且两市成交额仍显示昨收量级（{stale_amt:.0f}亿 > 500亿阈值），"
            "已跳过本帧持仓止损冷却与 5m 异动判定，待 09:30 正式开盘建立干净基线。",
            0,
            cooldowns,
        )
    sh, sz = curr_quotes.get("000001.SH", {}), curr_quotes.get("399001.SZ", {})
    sh_m, sz_m = compute_quote_metrics(sh), compute_quote_metrics(sz)
    sh_amt, sz_amt = float(sh.get("amount") or 0.0) / 1e8, float(sz.get("amount") or 0.0) / 1e8
    index_ok = sh_m is not None and sz_m is not None and sh_amt > 0 and sz_amt > 0
    tot_amt_yi = (sh_amt + sz_amt) if index_ok else 0.0
    sh_pct, sz_pct = (sh_m["pct"] if sh_m else 0.0), (sz_m["pct"] if sz_m else 0.0)
    red_count, green_count, d_red, red_ratio, coverage_ok, gap_msg = _compute_breadth_and_coverage(
        curr_quotes, prev_q, has_baseline
    )
    chip_regime, chip_banner, bars_map = _resolve_chip_context(
        curr_quotes, now_dt.date().isoformat(), red_ratio, fetch_telegraph, daily_bars
    )
    alert_records: list[dict[str, Any]] = []
    h_lines, h_l2, h_l3, h_l4 = _evaluate_holdings(
        curr_quotes,
        prev_q,
        has_baseline,
        holdings,
        cooldowns,
        ts,
        alert_records,
        chip_regime=chip_regime,
        history=valid_history,
    )
    buckets = _scan_equities_and_etfs(
        curr_quotes,
        prev_q,
        has_baseline,
        l2_map,
        red_ratio,
        coverage_ok,
        cooldowns,
        ts,
        alert_records,
        red_count=red_count,
        total_active=red_count + green_count,
        chip_regime=chip_regime,
    )
    buckets["l2_events"] = h_l2 + buckets["l2_events"]
    buckets["l3"], buckets["l4"] = h_l3 + buckets["l3"], h_l4 + buckets["l4"]
    _, regime_banner = classify_market_regime(red_count, red_count + green_count, d_red=d_red)
    if regime_banner:
        buckets["warnings"].append(regime_banner)
    if chip_banner:
        buckets["warnings"].append(chip_banner)
    if _detect_stale_quote_feed(curr_quotes, prev_state, has_baseline, now_dt, ts):
        buckets["warnings"].append(
            "⚠️ **行情源疑似冻盘：交易时段两市成交额较上一帧零增长，持仓已启用新浪实时行情兜底守护。**"
        )
    _record_missing_holding_gaps(holdings, curr_quotes, cooldowns, ts, buckets, alert_records)
    if gap_msg:
        buckets["warnings"].append(gap_msg)
    if not index_ok and ("000001.SH" in curr_quotes or "399001.SZ" in curr_quotes or len(curr_quotes) >= 50):
        buckets["warnings"].append("⚠️ **指数数据缺口：缺少 000001.SH 或 399001.SZ 完整报价，两市成交额暂不合并计算。**")
    _enrich_mainline_and_telegraph(
        curr_quotes,
        prev_q,
        has_baseline,
        l2_map,
        cooldowns,
        ts,
        buckets,
        alert_records,
        fetch_telegraph=fetch_telegraph,
        turnover_dir=turnover_dir,
        red_count=red_count,
        green_count=green_count,
        d_red=d_red,
        red_ratio=red_ratio,
        anchors_path=anchors_path,
        late_decision=late_decision,
        chip_regime=chip_regime,
        daily_bars=bars_map,
        history=valid_history,
        capital=capital,
        holdings=holdings,
    )
    if coverage_ok and abs(d_red) >= 400 and _check_cooldown(cooldowns, "L2:breadth", ts):
        buckets["l2_events"].insert(
            0,
            f"- 🟡 **【市场情绪5m骤变】** 红盘家数 5 分钟变化 **{d_red:+d} 家**（当前红 {red_count} / 绿 {green_count}）",
        )
        alert_records.append({"ts": ts, "level": "L2", "kind": "breadth_shock", "d_red": d_red, "red": red_count})
    now_hm = now_dt.strftime("%H:%M")
    turnover_summary = update_and_compare_turnover(today_date, now_hm, tot_amt_yi, index_ok, turnover_dir=turnover_dir)
    _LAST_ALERT_RECORDS[:] = alert_records
    if alert_log_path is not None:
        append_alert_records(alert_records, log_path=alert_log_path, sent=True, msg_id="direct_call")
    index_thermo = _build_index_thermometer(curr_quotes, sh_pct, sz_pct)
    level = _determine_alert_level(buckets)
    title, body = _format_card(
        level,
        tot_amt_yi,
        index_ok,
        turnover_summary,
        index_thermo,
        red_count,
        green_count,
        d_red,
        h_lines,
        buckets,
        bool(l2_map),
        late_decision=late_decision,
    )
    return level, title, body, red_count, cooldowns


def _determine_alert_level(buckets: dict[str, list[str]]) -> str:
    if buckets["l4"]:
        return "L4"
    if buckets["l3"]:
        return "L3"
    if buckets["l2_events"]:
        return "L2"
    return "L1"


def _build_urgent_focus_banner(
    level: str,
    now_hm: str,
    amt_tag: str,
    red_count: int,
    green_count: int,
    d_red: int,
    buckets: dict[str, list[str]],
) -> tuple[str, str]:
    default_title = f"【{level}】{now_hm} 5m全市场雷达：{amt_tag} | 红{red_count}/绿{green_count} ({d_red:+d})"
    if level not in ("L2", "L3", "L4"):
        return default_title, ""
    primary = buckets["l4"] if level == "L4" else (buckets["l3"] if level == "L3" else buckets["l2_events"])
    if not primary:
        return default_title, ""
    raw_first = primary[0].lstrip("- ").replace("*", "").replace("`", "").strip()
    short_first = raw_first.split("：")[0] if "：" in raw_first else raw_first[:38]
    title = f"【{level} 加急焦点】{now_hm} {short_first} | {amt_tag}"
    if "破位止损" in raw_first:
        hint = "持仓股触及止损线，请结合大盘跷跷板与分时均价线（VWAP）反抽力度决定去留。"
    elif "起跳板突破" in raw_first:
        hint = "满级起跳板标的放量突破且大盘强共振，可重点关注分时均线附近右侧机会。"
    elif "持仓急跌" in raw_first:
        hint = "持仓股 5 分钟急跌且跌破分时均线，请留意盘口承接与防守位。"
    elif "老仓高开兑现" in raw_first:
        hint = "A股存量博弈下早盘借利好高开冲高是兑现窗口而非追涨号角，老仓优先分批止盈或做 T 高抛锁利。"
    elif "老仓冲高破均线锁利" in raw_first:
        hint = "老仓日内冲高后回落跌破分时均价线（VWAP），谨防单边派发回吐，建议果断锁利兑现。"
    elif "持仓做T高抛" in raw_first:
        hint = "持仓股拉升偏离分时均线 >3%，可关注冲高分批止盈或做 T 高抛机会。"
    elif "分时势能成型" in raw_first:
        hint = "检测到连续多帧压速慢推或大盘跳水强阻尼承接（绕过传统5m脉冲点位），重点看30分钟重心斜率与阵营合力，勿追急拉尖刺。"
    elif "主线成型" in raw_first and "恐慌日逆势平开中军观察" in raw_first:
        hint = "极端低开恐慌日出现逆势主线，已过滤高开>1.5%陷阱并仅标出平开稳健中军供观察与T+1溢价验证（不突破14:40开仓铁律）。"
    elif "主线成型" in raw_first:
        hint = "真主线已形成普涨+涨停潮共振（非5m量化骗炮），按中军战法重点盯板块内平开、贴均线、短上影的稳健中军承接，禁追涨停梯队高点。"
    elif level == "L3":
        hint = "威科夫低中位（RPS<=80）地量/吸筹稳健标的 5 分钟放量点火且站稳均线，可重点关注。"
    else:
        hint = "主线板块或宽基 ETF 出现 5 分钟集中放量异动，请留意资金进攻方向。"
    items = [p if p.startswith("-") else f"- {p}" for p in primary[:3]]
    banner = (
        f"🚨 **【本次 {level} 加急核心焦点 — 为什么给你发加急】**\n"
        + "\n".join(items)
        + f"\n💡 **关注重点**：{hint}\n---"
    )
    return title, banner


def _format_card(
    level: str,
    tot_amt_yi: float,
    index_ok: bool,
    turnover_summary: str,
    index_thermo: str,
    red_count: int,
    green_count: int,
    d_red: int,
    h_lines: list[str],
    buckets: dict[str, list[str]],
    has_trace: bool = True,
    late_decision: bool = False,
) -> tuple[str, str]:
    now_hm = datetime.now(CN_TZ).strftime("%H:%M")
    amt_tag = f"两市{tot_amt_yi:.0f}亿" if index_ok else "两市成交缺口"
    title, focus_banner = _build_urgent_focus_banner(level, now_hm, amt_tag, red_count, green_count, d_red, buckets)
    if late_decision and not title.startswith("🎯【14:40"):
        title = f"🎯【14:40 尾盘明牌决策卡】{title}"
    secs: list[str] = []
    if focus_banner:
        secs.append(focus_banner)
    if not has_trace:
        secs.append(
            "⚠️ **今日无威科夫 trace，L3/L4/板块共振已停用（请检查 ~/.wyckoff/traces 或同步 Wyckoff Funnel 产物）**"
        )
    for w in buckets.get("warnings", []):
        secs.append(w)
    secs.append(
        f"全市场 7,807 标的 5 分钟扫描完成：{turnover_summary} | {index_thermo} | "
        f"上涨 {red_count} 家 / 下跌 {green_count} 家（同池5m变化 {d_red:+d} 家）。"
    )
    if h_lines:
        secs.append("**1. 持仓5分钟贴身监控**\n" + "\n".join(h_lines))
    if buckets["l4"]:
        secs.append("**2. 🔴 L4 电话级警报（持仓破止损 / 满级起跳板突破）**\n" + "\n".join(buckets["l4"][:5]))
    if buckets["l3"]:
        secs.append("**3. 🟠 L3 短信级：持仓5m急跌破位预警**\n" + "\n".join(buckets["l3"][:8]))
    if buckets["l1_obs"]:
        secs.append("**3b. 👀 盘中 L2/主升 脉冲观察（仅观察·不发短信加急）**\n" + "\n".join(buckets["l1_obs"][:6]))
    if buckets["l2_events"]:
        secs.append("**4. 🟡 L2 加急事件（持仓做T / 板块共振 / 情绪骤变）**\n" + "\n".join(buckets["l2_events"][:6]))
    if buckets["etf_up"] or buckets["etf_down"]:
        secs.append("**5. 全市场 ETF 5m 异动榜**\n" + "\n".join(buckets["etf_up"][:6] + buckets["etf_down"][:5]))
    if buckets["stock_up"] or buckets["stock_down"]:
        secs.append("**6. 全市场 A 股 5m 异动榜**\n" + "\n".join(buckets["stock_up"][:6] + buckets["stock_down"][:6]))
    for m_block in buckets.get("mainlines", []):
        secs.append(m_block)
    if buckets.get("telegraph"):
        secs.append("**7. ⚡ 7x24 实时电报催化与威科夫映射**\n" + "\n".join(buckets["telegraph"][:5]))
    secs.append("⚠️ 风险提醒: 严守分时均价线（VWAP）与量比确认，不在均线下方接飞刀。")
    return title, "\n\n".join(secs)


def should_send_card(
    level: str,
    now_ts: float,
    last_l1_ts: float,
    force_send: bool,
    urgent_only: bool,
) -> bool:
    if urgent_only:
        return level in ("L2", "L3", "L4")
    if force_send or level in ("L2", "L3", "L4"):
        return True
    return (now_ts - last_l1_ts) >= L1_INTERVAL_SECONDS


def send_feishu_tiered_alert(
    title: str,
    content: str,
    level: str = "L1",
    user_open_id: str = "",
    dry_run: bool = False,
    chat_id: str | None = None,
) -> str | None:
    card_title = title if "来自日内主线雷达" in title else f"【来自日内主线雷达】{title}"
    target_chat_id = resolve_lark_chat_id(chat_id)
    if dry_run:
        print(f"[DRY-RUN {level}] {card_title}\n{content}")
        return "dry_run_msg_id"
    if not target_chat_id and not user_open_id:
        print(f"[SKIP-FEISHU {level}] No feishu_user_open_id or chat_id configured. {card_title}", file=sys.stderr)
        return None
    card_payload = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": card_title},
            "template": report_card_template(title, content),
        },
        "elements": build_report_card_elements(content),
    }
    target_args = ["--chat-id", target_chat_id] if target_chat_id else ["--user-id", user_open_id]
    send_cmd = [
        "lark-cli",
        "im",
        "+messages-send",
        "--as",
        "bot",
        *target_args,
        "--msg-type",
        "interactive",
        "--content",
        json.dumps(card_payload, ensure_ascii=False),
    ]
    res = subprocess.run(send_cmd, capture_output=True, text=True, check=False)
    msg_id = None
    if res.returncode == 0 and res.stdout.strip():
        try:
            resp_json = json.loads(res.stdout)
            msg_id = (resp_json.get("data") or {}).get("message_id") or resp_json.get("message_id")
        except Exception:
            msg_id = None
    if not msg_id:
        print(
            f"[ERROR-FEISHU {level}] Failed to send card: rc={res.returncode} stderr={res.stderr.strip()}",
            file=sys.stderr,
        )
        return None
    urgent_map = {"L2": "urgent_app", "L3": "urgent_sms", "L4": "urgent_phone"}
    if level in urgent_map and user_open_id:
        urg_res = subprocess.run(
            [
                "lark-cli",
                "im",
                "messages",
                urgent_map[level],
                "--as",
                "bot",
                "--params",
                json.dumps({"message_id": msg_id, "user_id_type": "open_id"}, ensure_ascii=False),
                "--data",
                json.dumps({"user_id_list": [user_open_id]}, ensure_ascii=False),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if urg_res.returncode != 0:
            print(f"[ERROR-FEISHU {level}] Urgent buzz failed: {urg_res.stderr.strip()}", file=sys.stderr)
            # Incomplete L2/L3/L4 delivery: caller must not persist cooldown (esp. 86400s stop phone).
            return None
    return msg_id


def load_fresh_ws_quotes(
    cache_path: Path | None = None,
    max_age_s: float = 15.0,
    now_ts: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Return today's fresh WebSocket quotes if cache was updated within max_age_s."""
    target = cache_path or WS_CACHE_PATH
    if os.environ.get("PYTEST_CURRENT_TEST") and str(target) == "/tmp/wyckoff_tickflow_ws_cache.json":
        return {}
    if not target.exists():
        return {}
    ts = now_ts if now_ts is not None else time.time()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        today_str = datetime.fromtimestamp(ts, tz=CN_TZ).date().isoformat()
        if data.get("date") != today_str:
            return {}
        updated_ts = float(data.get("updated_ts") or 0.0)
        if not (0.0 <= (ts - updated_ts) <= max_age_s):
            return {}
        quotes = data.get("quotes")
        return quotes if isinstance(quotes, dict) and quotes else {}
    except Exception:
        return {}


def _backfill_holding_quotes(
    client: Any,
    curr_quotes: dict[str, dict[str, Any]],
    holdings: dict[str, dict[str, float]],
) -> dict[str, dict[str, Any]]:
    """Universe snapshots can omit symbols; re-fetch holdings so stop-loss is not silently skipped."""
    missing = holdings_missing_quote_symbols(holdings, curr_quotes)
    if not missing:
        return curr_quotes
    try:
        extra = client.get_quotes(symbols=missing)
    except Exception as exc:
        print(f"[WARN] Holding quote backfill failed for {missing}: {exc}", file=sys.stderr)
        return curr_quotes
    if not extra:
        return curr_quotes
    merged = dict(curr_quotes)
    merged.update(extra)
    return merged


def _format_heartbeat_card(
    curr_quotes: dict[str, dict[str, Any]],
    holdings: dict[str, dict[str, float]],
    red_count: int,
    now_hm: str,
) -> tuple[str, str]:
    sh_m = compute_quote_metrics(curr_quotes.get("000001.SH", {}))
    sz_m = compute_quote_metrics(curr_quotes.get("399001.SZ", {}))
    cy_m = compute_quote_metrics(curr_quotes.get("399006.SZ", {}))
    sh_s = f"上证{sh_m['pct']:+.2f}%" if sh_m else "上证--"
    cy_s = f" 创{cy_m['pct']:+.2f}%" if cy_m else ""
    thermo = (
        _build_index_thermometer(curr_quotes, sh_m["pct"], sz_m["pct"])
        if sh_m and sz_m
        else f"{sh_s}{' 深' + format(sz_m['pct'], '+.2f') + '%' if sz_m else ' 深--'}{cy_s}"
    )
    ws_q = load_fresh_ws_quotes(max_age_s=20.0)
    ws_badge = f"⚡WS秒级流在线({len(ws_q)}只)" if ws_q else "⚪WS未激活"
    title = f"【💓 心跳】{now_hm} 雷达在线 | {sh_s}{cy_s} | 红{red_count}家"
    lines = [f"✅ 7,807 标的巡检正常（{ws_badge} · 本帧无 L2/L3/L4 加急异动）：{thermo} | 红盘 {red_count} 家"]
    if holdings:
        h_parts, any_stop = [], False
        now_ts = time.time()
        for sym, cfg in holdings.items():
            hm = compute_quote_metrics(curr_quotes.get(sym, {}))
            breached = bool(hm and float(cfg.get("stop", 0.0)) > 0 and hm["last"] <= float(cfg["stop"]))
            locked = _is_t1_locked(cfg, now_ts)
            if breached and locked:
                tag = "🔒T+1锁仓"
            elif breached:
                tag = "🔴破止损"
                any_stop = True
            else:
                tag = ""
            h_parts.append(f"{sym[:6]} {hm['pct']:+.2f}%{tag}" if hm else f"{sym[:6]} --")
        prefix = "⚠️ 持仓破位待处理：" if any_stop else "🛡️ 持仓正常："
        lines.append(prefix + " | ".join(h_parts))
    return title, "\n".join(lines)


def _to_float(val: Any) -> float:
    try:
        return float(val) if val not in (None, "", "-") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _fetch_eastmoney_page(pn: int) -> dict[str, Any]:
    url = (
        f"https://push2.eastmoney.com/api/qt/clist/get?pn={pn}&pz=100&po=1&np=1&fltt=2&invt=2&fid=f6"
        "&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048&fields=f12,f13,f14,f2,f17,f18,f6"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"})
    raw = urllib.request.urlopen(req, timeout=5.0).read().decode("utf-8", errors="ignore")
    return json.loads(raw)


def _fetch_eastmoney_call_auction(max_pages: int = 65) -> dict[str, dict[str, Any]]:
    """Fetch full-A 09:25 call-auction open snapshot from EastMoney push2."""
    try:
        first = _fetch_eastmoney_page(1)
    except Exception:
        return {}
    data = first.get("data") or {}
    total = int(data.get("total") or 0)
    rows: list[dict[str, Any]] = list(data.get("diff") or [])
    n_pages = min(max_pages, (total + 99) // 100) if total > 0 else 0
    if n_pages >= 2:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for res in pool.map(_fetch_eastmoney_page, range(2, n_pages + 1)):
                rows.extend((res.get("data") or {}).get("diff") or [])
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        code = str(r.get("f12") or "").strip()
        if len(code) != 6 or not code.isdigit():
            continue
        ex = ".SH" if r.get("f13") == 1 else (".BJ" if code.startswith(("4", "8", "9")) else ".SZ")
        sym = f"{code}{ex}"
        if not is_a_share(sym):
            continue
        open_p, pre = _to_float(r.get("f17")), _to_float(r.get("f18"))
        last_p = _to_float(r.get("f2")) or open_p
        amt = max(0.0, _to_float(r.get("f6")))
        if open_p > 0 and pre > 0:
            out[sym] = {
                "symbol": sym,
                "name": str(r.get("f14") or sym),
                "open": open_p,
                "prev_close": pre,
                "last_price": last_p,
                "amount": amt,
                "ext": {"name": str(r.get("f14") or sym)},
            }
    tot_amt_yi = sum(q["amount"] for q in out.values()) / 1e8
    if len(out) < 200 or tot_amt_yi > 800.0:
        return {}
    return out


def _fetch_sina_call_auction(l2_map: dict[str, dict[str, Any]], today_str: str) -> dict[str, dict[str, Any]]:
    """Fallback batch fetch for 09:25 call auction using Sina hq.sinajs.cn."""
    pairs: list[tuple[str, str]] = []
    for code in sorted(l2_map or ()):
        if len(code) == 6 and code.isdigit():
            ex = "sh" if code.startswith(("60", "68")) else ("bj" if code.startswith(("4", "8", "9")) else "sz")
            sym = f"{code}.{ex.upper()}"
            if is_a_share(sym):
                pairs.append((sym, f"{ex}{code}"))
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(pairs), 600):
        chunk = pairs[i : i + 600]
        try:
            req = urllib.request.Request(
                "https://hq.sinajs.cn/list=" + ",".join(sc for _, sc in chunk),
                headers={"Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0"},
            )
            raw = urllib.request.urlopen(req, timeout=5.0).read().decode("gbk", errors="ignore")
        except Exception:
            continue
        for (sym, _), line in zip(chunk, raw.strip().splitlines()):
            if '"' not in line:
                continue
            p = line.split('"', 1)[1].rsplit('"', 1)[0].split(",")
            if len(p) < 31 or p[30].strip() != today_str:
                continue
            open_p, pre = _to_float(p[1]), _to_float(p[2])
            if open_p > 0 and pre > 0:
                out[sym] = {
                    "symbol": sym,
                    "name": p[0],
                    "open": open_p,
                    "prev_close": pre,
                    "last_price": _to_float(p[3]) or open_p,
                    "amount": max(0.0, _to_float(p[9])),
                    "ext": {"name": p[0]},
                }
    return out if len(out) >= 200 else {}


def _fetch_call_auction_quotes(
    l2_map: dict[str, dict[str, Any]], today_str: str
) -> tuple[dict[str, dict[str, Any]], str]:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return {}, ""
    em = _fetch_eastmoney_call_auction()
    if em:
        return em, "东方财富直连"
    sina = _fetch_sina_call_auction(l2_map, today_str)
    if sina:
        return sina, "新浪行情兜底"
    return {}, ""


def build_call_auction_card(
    auction_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    holdings: dict[str, dict[str, Any]],
    now_dt: datetime,
    source_label: str,
    fuyao_ctx: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Format the 09:25 Call-Auction Mainline Radar card when TickFlow index hasn't rolled over."""
    from telegraph_catalysts import summarize_call_auction_mainlines

    mkt_tot, mkt_red, tot_amt_yi = 0, 0, 0.0
    top_amt: list[tuple[float, str, str, str, float]] = []
    for sym, q in auction_quotes.items():
        if not is_a_share(sym):
            continue
        op, pre = float(q.get("open") or 0.0), float(q.get("prev_close") or 0.0)
        if op <= 0 or pre <= 0:
            continue
        op_pct = (op / pre - 1.0) * 100.0
        amt_yi = float(q.get("amount") or 0.0) / 1e8
        mkt_tot += 1
        mkt_red += int(op_pct > 0)
        tot_amt_yi += amt_yi
        meta = (l2_map or {}).get(sym[:6]) or {}
        nm = str(meta.get("name") or q.get("name") or sym)
        if "ST" not in nm:
            top_amt.append((amt_yi, sym[:6], nm, str(meta.get("sector") or ""), op_pct))
    red_pct = (mkt_red / mkt_tot * 100.0) if mkt_tot > 0 else 0.0
    title = f"【L1】{now_dt.strftime('%H:%M')} 09:25集合竞价主线雷达（{source_label} · 红开{mkt_red}/{mkt_tot} {red_pct:.1f}%）"
    secs = [
        f"09:25 集合竞价全市场扫描（{source_label}）：有效 A 股 {mkt_tot} 只，红开 {mkt_red} 家 ({red_pct:.1f}%)，"
        f"竞价总成交 {tot_amt_yi:.1f} 亿（本卡仅作竞价先手观察，09:30 正式开盘将重建完整 7,807 标的差分基线）。"
    ]
    auc_md = summarize_call_auction_mainlines(auction_quotes, l2_map, top_n=5)
    if auc_md:
        secs.append(auc_md)
    top_amt.sort(reverse=True)
    if top_amt:
        secs.append(
            "**💰 竞价成交额 TOP 5（真金白银抢筹观测）**\n"
            + "\n".join(
                f"- `{c}` {nm} [{sc}]：高开/低开 **{op:+.2f}%** | 竞价额 **{a:.2f}亿**"
                for a, c, nm, sc, op in top_amt[:5]
            )
        )
    if holdings:
        h_prev: list[str] = []
        for sym in holdings:
            q = auction_quotes.get(sym)
            if q and float(q.get("prev_close") or 0.0) > 0:
                op = float(q.get("open") or q.get("last_price") or 0.0)
                op_pct = (op / float(q["prev_close"]) - 1.0) * 100.0
                h_prev.append(
                    f"- `{sym}` {q.get('name', sym)}：竞价开 **{op:.2f} ({op_pct:+.2f}%)** | 额 {float(q.get('amount') or 0) / 1e8:.2f}亿"
                )
        if h_prev:
            secs.append("**🛡️ 持仓竞价开盘预览**\n" + "\n".join(h_prev))
    if fuyao_ctx:
        from fuyao_radar_bridge import format_call_auction_fuyao_sections

        secs.extend(format_call_auction_fuyao_sections(fuyao_ctx, holdings, l2_map))
    secs.append("⚠️ 竞价仅供参考，严禁 09:25~09:45 盲追高开票，静待 09:30 开盘定盘与 09:45 30m 势能确认。")
    return title, "\n\n".join(secs)


def _baseline_after_send(
    prev_state: dict[str, Any],
    today_str: str,
    now_ts: float,
    compact_snaps: dict[str, dict[str, float]],
    send_attempted: bool,
    send_ok: bool,
) -> tuple[float, dict[str, dict[str, float]]]:
    """Keep prior quote baseline when a card send was attempted but failed."""
    if send_attempted and not send_ok and prev_state.get("date") == today_str and prev_state.get("quotes"):
        return float(prev_state.get("ts") or now_ts), dict(prev_state["quotes"])
    return now_ts, compact_snaps


def run_once(args: argparse.Namespace) -> None:
    now_bjt = datetime.now(CN_TZ)
    if not args.ignore_hours and not args.dry_run and not is_cn_trading_session(now_bjt):
        print(f"[{now_bjt.strftime('%Y-%m-%d %H:%M:%S')}] Outside A-share trading hours, skipping.")
        return
    load_env_file()
    from integrations.tickflow_client import TickFlowClient

    l2_map = load_wyckoff_l2_map(args.trace)
    holdings = parse_holdings_arg(args.holding)
    prev_state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}
    now_ts = time.time()
    now_bjt = datetime.fromtimestamp(now_ts, tz=CN_TZ)
    ws_quotes = load_fresh_ws_quotes(now_ts=now_ts)
    if getattr(args, "ws_fast", False) and ws_quotes:
        curr_quotes = dict(ws_quotes)
        if holdings_missing_quote_symbols(holdings, curr_quotes):
            curr_quotes = _backfill_holding_quotes(
                TickFlowClient(api_key=os.environ.get("TICKFLOW_API_KEY", "")), curr_quotes, holdings
            )
    else:
        client = TickFlowClient(api_key=os.environ.get("TICKFLOW_API_KEY", ""))
        raw_quotes = client.get_quotes(universes=["CN_Equity_A", "CN_ETF", "CN_Index"])
        if ws_quotes:
            raw_quotes = {**raw_quotes, **ws_quotes}
        curr_quotes = _backfill_holding_quotes(client, raw_quotes, holdings)
    has_base = _is_fresh_baseline(prev_state, cn_today().isoformat(), now_ts)
    if holdings and _detect_stale_quote_feed(curr_quotes, prev_state, has_base, now_bjt, now_ts):
        sina_hq = _fetch_sina_holding_quotes(list(holdings))
        if sina_hq:
            curr_quotes = {**curr_quotes, **sina_hq}
    unrolled_preopen, _ = _is_unrolled_preopen_snapshot(curr_quotes, now_bjt)
    today_str = cn_today().isoformat()
    prev_cooldowns: dict[str, float] = (
        dict(prev_state.get("cooldowns", {})) if prev_state.get("date") == today_str else {}
    )
    if unrolled_preopen and (9, 25) <= (now_bjt.hour, now_bjt.minute) < (9, 30):
        already_auc = "L1:call_auction_sent" in prev_cooldowns and not args.force_send and not args.dry_run
        if already_auc:
            print(
                f"[{now_bjt.strftime('%H:%M:%S')}] Already sent 09:25 call auction card today, waiting for 09:30 open."
            )
            return
        auc_quotes, auc_src = _fetch_call_auction_quotes(l2_map, today_str)
        fuyao_ctx: dict[str, Any] = {}
        try:
            from fuyao_radar_bridge import fetch_call_auction_fuyao_context

            fuyao_ctx = fetch_call_auction_fuyao_context(
                holdings, l2_map, date_iso=today_str, stage="live" if now_bjt.minute < 25 else "final"
            )
        except Exception:
            fuyao_ctx = {}
        if not auc_quotes and fuyao_ctx.get("snapshots"):
            auc_quotes = {
                str(s["thscode"]): {
                    "symbol": str(s["thscode"]),
                    "name": str(s.get("name") or s["thscode"]),
                    "open": float(s.get("auction_price") or s.get("open_price") or 0.0),
                    "prev_close": float(s.get("pre_close_price") or 0.0),
                    "last_price": float(s.get("auction_price") or s.get("open_price") or 0.0),
                    "amount": float(s.get("auction_amount") or 0.0),
                }
                for s in fuyao_ctx["snapshots"]
                if s.get("thscode")
            }
            auc_src = "同花顺扶摇"
        if auc_quotes:
            auc_title, auc_body = build_call_auction_card(
                auc_quotes, l2_map, holdings, now_bjt, auc_src, fuyao_ctx=fuyao_ctx
            )
            open_id = "" if args.dry_run else resolve_lark_open_id(args.user_id)
            auc_msg = send_feishu_tiered_alert(
                auc_title, auc_body, level="L1", user_open_id=open_id, dry_run=args.dry_run
            )
            if args.dry_run:
                return
            if auc_msg:
                STATE_PATH.write_text(
                    json.dumps(
                        {
                            "date": today_str,
                            "ts": 0.0,
                            "last_l1_ts": 0.0,
                            "red": 0,
                            "cooldowns": {**prev_cooldowns, "L1:call_auction_sent": now_ts},
                            "quotes": {},
                            "history": [],
                        }
                    ),
                    encoding="utf-8",
                )
                print(f"[{now_bjt.strftime('%H:%M:%S')}] Sent 09:25 CALL AUCTION card ({auc_src}): msg_id={auc_msg}")
                return
    from telegraph_catalysts import parse_capital_spec

    level, title, content, red_count, cooldowns = analyze_snapshot_diff(
        curr_quotes,
        prev_state,
        l2_map,
        holdings,
        now_ts=now_ts,
        fetch_telegraph=not args.dry_run,
        late_decision=bool(getattr(args, "late_decision", False)),
        capital=parse_capital_spec(getattr(args, "capital", "")),
    )
    compact_snaps = {
        sym: {"pct": round(m["pct"], 3), "amt_yi": round(m["amt_yi"], 3)}
        for sym, q in curr_quotes.items()
        if (m := compute_quote_metrics(q)) is not None
    }
    last_l1_ts = float(prev_state.get("last_l1_ts") or 0.0) if prev_state.get("date") == today_str else 0.0
    saved_cooldowns = prev_cooldowns
    send_attempted, send_ok = False, False
    if should_send_card(level, now_ts, last_l1_ts, args.force_send, args.urgent_only):
        send_attempted = True
        open_id = "" if args.dry_run else resolve_lark_open_id(args.user_id)
        msg_id = send_feishu_tiered_alert(title, content, level=level, user_open_id=open_id, dry_run=args.dry_run)
        if msg_id:
            send_ok, saved_cooldowns = True, cooldowns
            if not args.dry_run:
                append_alert_records(_LAST_ALERT_RECORDS, log_path=ALERT_LOG_PATH, sent=True, msg_id=msg_id)
            if level == "L1" and not unrolled_preopen:
                last_l1_ts = now_ts
            print(f"[{now_bjt.strftime('%H:%M:%S')}] Sent {level} alert: msg_id={msg_id}")
    elif not unrolled_preopen and getattr(args, "heartbeat", False) and not args.urgent_only:
        hb_title, hb_body = _format_heartbeat_card(curr_quotes, holdings, red_count, now_bjt.strftime("%H:%M"))
        open_id = "" if args.dry_run else resolve_lark_open_id(args.user_id)
        msg_id = send_feishu_tiered_alert(hb_title, hb_body, level="L1", user_open_id=open_id, dry_run=args.dry_run)
        if msg_id:
            print(f"[{now_bjt.strftime('%H:%M:%S')}] Sent HEARTBEAT card: msg_id={msg_id}")
    if args.dry_run:
        return
    if unrolled_preopen:
        state_ts = float(prev_state.get("ts") or 0.0) if prev_state.get("date") == today_str else 0.0
        saved_quotes = dict(prev_state.get("quotes", {})) if prev_state.get("date") == today_str else {}
        saved_cooldowns = dict(prev_cooldowns)
        saved_history = _extract_valid_trajectory(prev_state, today_str, now_ts)
    else:
        state_ts, saved_quotes = _baseline_after_send(
            prev_state, today_str, now_ts, compact_snaps, send_attempted, send_ok
        )
        prev_hist = _extract_valid_trajectory(prev_state, today_str, now_ts)
        if send_attempted and not send_ok:
            saved_history = prev_hist
        else:
            saved_history = (prev_hist + [_build_trajectory_frame(curr_quotes, now_ts, holdings)])[
                -MAX_TRAJECTORY_FRAMES:
            ]
    STATE_PATH.write_text(
        json.dumps(
            {
                "date": today_str,
                "ts": state_ts,
                "last_l1_ts": last_l1_ts,
                "red": red_count,
                "cooldowns": saved_cooldowns,
                "quotes": saved_quotes,
                "history": saved_history,
            }
        ),
        encoding="utf-8",
    )


def _run_daemon_loop(args: argparse.Namespace) -> None:
    interval = max(args.interval, 30)
    err_count = 0
    while True:
        try:
            run_once(args)
            err_count = 0
        except Exception as exc:
            err_count += 1
            print(
                f"[{datetime.now(CN_TZ).strftime('%Y-%m-%d %H:%M:%S')}] ERROR in radar loop ({err_count}): {exc}",
                file=sys.stderr,
            )
            if err_count == 3:
                open_id = "" if args.dry_run else resolve_lark_open_id(args.user_id)
                send_feishu_tiered_alert(
                    "【L1 雷达故障告警】盘中雷达连续 3 次扫描异常",
                    f"盘中雷达连续 3 次执行异常，请检查网络或行情源。\n最近错误：`{exc}`",
                    level="L1",
                    user_open_id=open_id,
                    dry_run=args.dry_run,
                )
        sleep_s = max(5.0, interval - (time.time() % interval))
        time.sleep(sleep_s)


def main() -> None:
    parser = argparse.ArgumentParser(description="5-minute full-market intraday radar (09:30-15:00 BJT)")
    parser.add_argument("--once", action="store_true", help="Run a single 5-min scan")
    parser.add_argument("--daemon", action="store_true", help="Run every 5 minutes during trading hours")
    parser.add_argument("--interval", type=int, default=300, help="Poll interval seconds (default 300 = 5m)")
    parser.add_argument("--trace", type=str, default=None, help="Path to review_trace_*.json.gz")
    parser.add_argument("--holding", action="append", default=[], help="Holding spec CODE:COST:STOP (repeatable)")
    parser.add_argument(
        "--capital",
        type=str,
        default="",
        help="Optional equity sizing spec TOTAL[:CASH] for buy-zone share/unit sizing",
    )
    parser.add_argument(
        "--user-id", type=str, default=None, help="Override Feishu open_id (default: from lark-cli auth status)"
    )
    parser.add_argument("--urgent-only", action="store_true", help="Only send Feishu card when L2/L3/L4 triggers")
    parser.add_argument("--force-send", action="store_true", help="Always send full Feishu card on every scan")
    parser.add_argument(
        "--heartbeat",
        action="store_true",
        help="Send 2-line alive heartbeat card on routine 5m scans while keeping full L1 card every ~30m",
    )
    parser.add_argument(
        "--late-decision",
        action="store_true",
        help="Prepend 14:40 late-day ETF entry decision card (4 iron execution rules)",
    )
    parser.add_argument(
        "--ws-fast",
        action="store_true",
        help="Read fresh WebSocket 200-symbol cache directly with zero full-universe REST calls when available",
    )
    parser.add_argument("--ignore-hours", action="store_true", help="Run scan even outside trading hours")
    parser.add_argument("--dry-run", action="store_true", help="Print card without sending to Feishu")
    args = parser.parse_args()
    if args.daemon:
        _run_daemon_loop(args)
    else:
        run_once(args)


if __name__ == "__main__":
    main()
