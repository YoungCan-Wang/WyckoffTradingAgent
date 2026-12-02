"""Bridge connecting THS Fuyao REST data to intraday radar, premarket, and evening review."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from integrations.fuyao_client import FuyaoClient, to_thscode  # noqa: E402

CN_TZ = ZoneInfo("Asia/Shanghai")
CONCEPTS_CACHE_PATH = Path("/tmp/wyckoff_fuyao_concepts_cache.json")
CONCEPTS_SNAP_CACHE_PATH = Path("/tmp/wyckoff_fuyao_concepts_snap_cache.json")
HOT_CACHE_PATH = Path("/tmp/wyckoff_fuyao_hot_cache.json")
INTRADAY_CACHE_PATH = Path("/tmp/wyckoff_fuyao_intraday_cache.json")
ABNORMAL_CACHE_PATH = Path("/tmp/wyckoff_fuyao_abnormal_cache.json")

_GENERIC_CONCEPTS = frozenset(
    {
        "融资融券",
        "沪股通",
        "深股通",
        "转融券标的",
        "MSCI概念",
        "富时罗素概念",
        "富时罗素概念股",
        "标普道琼斯A股",
        "昨日涨停",
        "昨日连板",
        "同花顺漂亮100",
        "同花顺果指数",
        "证金持股",
        "百元股",
        "高股息精选",
        "破净股",
        "核准制次新股",
        "注册制次新股",
        "送转填权",
        "股权转让(并购重组)",
        "参股新三板",
    }
)
_POS_AUCTION_WARNS = frozenset({"68713", "68721", "68717", "68715"})
_NEG_AUCTION_WARNS = frozenset({"68714", "68722", "68718", "68716"})
_VANE_REASON_THEMES: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
    (("算力", "昇腾", "华为", "软件", "AI", "人工智能", "云计算", "大模型"), ("AI应用/软件", "159819.SZ/159852.SZ")),
    (("光模块", "CPO", "铜缆", "光通信", "通信"), ("通信/CPO算力", "515880.SH")),
    (("半导体", "芯片", "光刻", "存储", "封测", "电子"), ("半导体/芯片", "588170.SH/512480.SH")),
    (("机器人", "减速器", "工业母机", "自动化"), ("机器人/具身智能", "159530.SZ")),
    (("化工", "民爆", "特种化工", "稀土", "有色", "黄金"), ("有色/战略化工", "512400.SH/516020.SH")),
    (("核聚变", "可控核", "低空", "航天", "军工"), ("军工/高端制造", "512660.SH")),
    (("药", "医疗", "脑机", "创新药"), ("医药/创新药", "512010.SH/159992.SZ")),
    (("锂电", "固态电池", "光伏", "风电", "储能"), ("新能源/电池", "159755.SZ")),
)


def _sanitize_card_text(text: Any) -> str:
    """Replace Feishu compliance trigger words and collapse multiline whitespace."""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    return cleaned.replace("连板", "连涨").replace("禁止", "严禁").replace("股吧", "社区")


def _default_client(
    client: FuyaoClient | None = None,
    *,
    fast_fail: bool = False,
    timeout: float = 5.0,
    max_wall_seconds: float | None = 12.0,
) -> FuyaoClient | None:
    if client is not None:
        return client if client.is_configured else None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    cli = FuyaoClient(timeout=timeout, fast_fail=fast_fail, max_wall_seconds=max_wall_seconds)
    return cli if cli.is_configured else None


def _read_json_cache(path: Path, ttl_seconds: float, now_ts: float | None = None) -> Any:
    if not path.exists():
        return None
    ts = now_ts if now_ts is not None else time.time()
    if ts - path.stat().st_mtime > ttl_seconds:
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_json_cache(path: Path, payload: Any) -> None:
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _collect_target_codes(holdings: dict[str, dict[str, Any]], l2_map: dict[str, dict[str, Any]]) -> list[str]:
    codes: list[str] = [to_thscode(s) for s in holdings or ()]
    for code6, meta in (l2_map or {}).items():
        if meta.get("is_l2_pass") or meta.get("l2_eligible"):
            codes.append(to_thscode(code6))
        if len(codes) >= 90:
            break
    return [c for c in dict.fromkeys(codes) if c][:100]


def fetch_abnormal_monitor_map(client: FuyaoClient | None = None, use_cache: bool = True) -> dict[str, str]:
    """Return active `{code6: label}` map of severely abnormal / focus-monitored stocks."""
    if use_cache and not os.environ.get("PYTEST_CURRENT_TEST"):
        cached = _read_json_cache(ABNORMAL_CACHE_PATH, 14400.0)
        if isinstance(cached, dict):
            return {str(k): str(v) for k, v in cached.items()}
    cli = _default_client(client)
    if cli is None:
        return {}
    items = cli.get_abnormal_monitor_list(state="current", size=30)
    mapping: dict[str, str] = {}
    for item in items:
        code6 = str(item.get("thscode") or "")[:6]
        label = _sanitize_card_text(item.get("monitor_label") or "重点监控")
        if code6.isdigit() and len(code6) == 6:
            mapping.setdefault(code6, label)
    if use_cache and mapping and not os.environ.get("PYTEST_CURRENT_TEST"):
        _write_json_cache(ABNORMAL_CACHE_PATH, mapping)
    return mapping


def fetch_top_ths_concepts(
    client: FuyaoClient | None = None,
    top_n: int = 5,
    min_amt_yi: float = 50.0,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Rank active THS concept indices excluding generic style/cross-listing tags."""
    if use_cache and not os.environ.get("PYTEST_CURRENT_TEST"):
        cached_rows = _read_json_cache(CONCEPTS_SNAP_CACHE_PATH, 600.0)
        if isinstance(cached_rows, list) and cached_rows:
            return cached_rows[:top_n]
    cli = _default_client(client, fast_fail=True, timeout=2.0, max_wall_seconds=4.0)
    if cli is None:
        return []
    catalog = None if os.environ.get("PYTEST_CURRENT_TEST") else _read_json_cache(CONCEPTS_CACHE_PATH, 86400.0)
    if not isinstance(catalog, list) or not catalog:
        catalog = cli.get_ths_concept_catalog(tag="cn_concept")
        if catalog and not os.environ.get("PYTEST_CURRENT_TEST"):
            _write_json_cache(CONCEPTS_CACHE_PATH, catalog)
    name_map = {
        str(x["thscode"]): _sanitize_card_text(x.get("name"))
        for x in catalog
        if x.get("thscode") and _sanitize_card_text(x.get("name")) not in _GENERIC_CONCEPTS
    }
    snaps = cli.get_index_snapshots(list(name_map.keys()))
    rows: list[dict[str, Any]] = []
    for snap in snaps:
        code = str(snap.get("thscode") or "")
        amt_yi = float(snap.get("turnover") or 0.0) / 1e8
        if code not in name_map or amt_yi < min_amt_yi:
            continue
        hi = float(snap.get("high_price") or snap.get("last_price") or 0.0)
        lo = float(snap.get("low_price") or snap.get("last_price") or 0.0)
        lp = float(snap.get("last_price") or 0.0)
        clv = ((lp - lo) / (hi - lo) * 100.0) if hi > lo and lp > 0 else 50.0
        rows.append(
            {
                "thscode": code,
                "name": name_map[code],
                "pct": float(snap.get("price_change_ratio_pct") or 0.0),
                "amt_yi": amt_yi,
                "clv": clv,
            }
        )
    rows.sort(key=lambda r: (r["pct"], r["amt_yi"]), reverse=True)
    if rows and use_cache and not os.environ.get("PYTEST_CURRENT_TEST"):
        _write_json_cache(CONCEPTS_SNAP_CACHE_PATH, rows[:15])
    return rows[:top_n]


def fetch_call_auction_fuyao_context(
    holdings: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    date_iso: str = "",
    stage: str = "final",
    client: FuyaoClient | None = None,
) -> dict[str, Any]:
    """Collect Fuyao call-auction bellwethers, holding unmatched volume, and warnings."""
    cli = _default_client(client, fast_fail=True, timeout=2.0, max_wall_seconds=3.5)
    if cli is None:
        return {}
    targets = _collect_target_codes(holdings, l2_map)
    equity_holdings = [to_thscode(s) for s in holdings or () if not str(s).startswith(("51", "15", "56", "58"))]
    return {
        "benchmark": cli.get_auction_short_term_benchmark(date_iso),
        "snapshots": cli.get_auction_snapshot(targets, stage=stage) if targets else [],
        "opportunities": cli.get_auction_opportunities(date_iso=date_iso, exclude_st=True, size=20),
        "holding_opportunities": cli.get_auction_opportunities(
            date_iso=date_iso,
            thscodes=equity_holdings,
            size=20,
        )
        if equity_holdings
        else [],
        "abnormal": fetch_abnormal_monitor_map(cli),
    }


def _format_unmatched_tag(unmatched: float) -> str:
    if abs(unmatched) < 1.0:
        return "买抛均衡"
    side = "抢筹未匹+" if unmatched > 0 else "抛压未匹-"
    return f"{side}{abs(unmatched):.0f}手"


def format_call_auction_fuyao_sections(
    ctx: dict[str, Any],
    holdings: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
) -> list[str]:
    """Render Fuyao call-auction intelligence into Feishu-safe markdown sections."""
    if not ctx:
        return []
    secs: list[str] = []
    bench = ctx.get("benchmark") or []
    if bench:
        parts = [
            f"{_sanitize_card_text(b.get('name'))}({float(b.get('auction_pct') or 0):+.2f}%·"
            f"{'/'.join(_sanitize_card_text(t) for t in (b.get('tags') or [])[:2])})"
            for b in bench[:5]
        ]
        secs.append("**🌡️ 扶摇竞价风向标基准**\n- " + " | ".join(parts))
    opps = (ctx.get("holding_opportunities") or []) + (ctx.get("opportunities") or [])
    pos, neg = [], []
    seen_pos, seen_neg = set(), set()
    for o in opps:
        code6 = str(o.get("thscode") or "")[:6]
        wt = str(o.get("warn_type") or "")
        pct = float(o.get("bid_change_ratio") or 0.0) * 100.0
        amt_w = float(o.get("bid_amount") or 0.0) / 1e4
        tag = "⭐L2 " if (l2_map or {}).get(code6, {}).get("is_l2_pass") else ""
        entry = f"{tag}{_sanitize_card_text(o.get('name'))}({pct:+.1f}%/{amt_w:.0f}万·{_sanitize_card_text(o.get('warn_name'))})"
        if wt in _POS_AUCTION_WARNS and code6 not in seen_pos and len(pos) < 4:
            seen_pos.add(code6)
            pos.append(entry)
        elif wt in _NEG_AUCTION_WARNS and code6 not in seen_neg and len(neg) < 3:
            seen_neg.add(code6)
            neg.append(entry)
    if pos or neg:
        lines = ["**⚡ 扶摇竞价异动扫描（抢筹 vs 砸盘）**"]
        if pos:
            lines.append("- 🟢 抢筹/承接：" + "、".join(pos))
        if neg:
            lines.append("- 🔴 砸盘/低开：" + "、".join(neg))
        secs.append("\n".join(lines))
    abn = ctx.get("abnormal") or {}
    h_codes = {s[:6] for s in holdings or ()}
    snap_rows = [x for x in (ctx.get("snapshots") or []) if str(x.get("thscode") or "")[:6] in h_codes]
    if snap_rows:
        h_lines = ["**🔍 扶摇持仓竞价盘口透视（未匹配量 & 昨比）**"]
        for s in snap_rows:
            code6 = str(s.get("thscode") or "")[:6]
            amt_w = float(s.get("auction_amount") or 0.0) / 1e4
            unm = float(s.get("auction_unmatched") or 0.0)
            y_rat = float(s.get("auction_yesterday_ratio_pct") or 0.0)
            abn_tag = f" | ⚠️监管:{abn[code6]}" if code6 in abn else ""
            h_lines.append(
                f"- `{s.get('thscode')}` {_sanitize_card_text(s.get('name'))}：开 **{float(s.get('auction_pct') or 0):+.2f}%** | "
                f"额 {amt_w:.0f}万(占昨{y_rat:.2f}%) | {_format_unmatched_tag(unm)}{abn_tag}"
            )
        secs.append("\n".join(h_lines))
    return secs


def _fetch_hot_pair(cli: FuyaoClient, *, allow_cache: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if allow_cache and not os.environ.get("PYTEST_CURRENT_TEST"):
        cached = _read_json_cache(HOT_CACHE_PATH, 600.0)
        if isinstance(cached, dict) and (cached.get("hot") or cached.get("skyrocket")):
            return list(cached.get("hot") or []), list(cached.get("skyrocket") or [])
    hot = cli.get_hot_stocks(period="day", limit=6)
    sky = cli.get_skyrocket_stocks(period="hour", limit=5)
    if (hot or sky) and allow_cache and not os.environ.get("PYTEST_CURRENT_TEST"):
        _write_json_cache(HOT_CACHE_PATH, {"hot": hot, "skyrocket": sky})
    return hot, sky


def fetch_intraday_fuyao_pulse(
    holdings: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    date_iso: str = "",
    client: FuyaoClient | None = None,
    use_cache: bool = True,
    cache_path: Path = INTRADAY_CACHE_PATH,
) -> dict[str, Any]:
    """Fetch throttled intraday Fuyao ecosystem snapshot with stale-while-revalidate fallback."""
    stale_payload: dict[str, Any] | None = None
    stale_hm = ""
    if use_cache and cache_path.exists():
        age = time.time() - cache_path.stat().st_mtime
        cached = _read_json_cache(cache_path, 1200.0)
        if isinstance(cached, dict) and (not date_iso or cached.get("date") in ("", date_iso)):
            if age <= 300.0:
                return cached
            stale_payload = cached
            stale_hm = datetime.fromtimestamp(cache_path.stat().st_mtime, tz=CN_TZ).strftime("%H:%M")
    cli = _default_client(client, fast_fail=True, timeout=2.0, max_wall_seconds=4.0)
    if cli is None:
        return {**stale_payload, "stale_hm": stale_hm} if stale_payload else {}
    equity_holdings = [to_thscode(s) for s in holdings or () if not str(s).startswith(("51", "15", "56", "58"))]
    hot, sky = _fetch_hot_pair(cli, allow_cache=use_cache)
    payload = {
        "date": date_iso,
        "limit_stats": cli.get_limit_up_statistics(date_iso),
        "limit_down_cnt": len(cli.get_limit_down_pool(size=50)),
        "concepts": fetch_top_ths_concepts(cli, top_n=5, min_amt_yi=30.0, use_cache=use_cache),
        "hot": hot,
        "skyrocket": sky,
        "anomalies": cli.get_anomaly_analysis_stock(equity_holdings) if equity_holdings else [],
        "abnormal": fetch_abnormal_monitor_map(cli),
    }
    has_live = bool(payload["limit_stats"] or payload["concepts"] or hot or sky)
    if not has_live:
        return {**stale_payload, "stale_hm": stale_hm} if stale_payload else {}
    if use_cache:
        _write_json_cache(cache_path, payload)
    return payload


def _extract_short_anomaly(content: str) -> str:
    txt = _sanitize_card_text(content)
    m = re.search(r"公司原因[:：]\s*(?:1、)?([^。；]+)", txt)
    if not m:
        m = re.search(r"行业原因[:：]\s*(?:1、)?([^。；]+)", txt)
    snippet = (m.group(1) if m else txt).strip()
    return snippet[:62] + ("…" if len(snippet) > 62 else "")


def format_intraday_fuyao_block(pulse: dict[str, Any], holdings: dict[str, dict[str, Any]]) -> str:
    """Render concise Feishu-safe Fuyao intraday ecological pulse block."""
    if not pulse:
        return ""
    stale_tag = f" · 熔断缓存 {pulse['stale_hm']}" if pulse.get("stale_hm") else ""
    lines = [f"**🛰️ 扶摇实时生态透视（封板·同花顺概念·异动催化{stale_tag}）**"]
    st = pulse.get("limit_stats") or {}
    if st:
        seal_pct = float(st.get("seal_rate") or 0.0) * 100.0
        lu = int(st.get("limit_up_stock_count") or 0)
        op = int(st.get("open_stock_count") or 0)
        exact = st.get("exact_boards") or []
        top_b = max((int(x.get("board_num") or 1) for x in exact), default=(1 if lu else 0))
        promo_parts = []
        for pb in st.get("page_boards") or ():
            if pb.get("promotion_rate") is not None and pb.get("board_level") in {"two", "three"}:
                lbl = "2进3" if pb["board_level"] == "two" else "3进4"
                promo_parts.append(f"{lbl}:{float(pb['promotion_rate']) * 100:.0f}%")
        promo_txt = f" ({' '.join(promo_parts)})" if promo_parts else ""
        lines.append(
            f"- 🔥 封板生态：封板率 **{seal_pct:.1f}%**（封 **{lu}** / 炸 {op} / 跌停 {int(pulse.get('limit_down_cnt') or 0)}）"
            f" · 最高高度 **{top_b}B**{promo_txt}"
        )
    concepts = pulse.get("concepts") or []
    if concepts:
        c_txt = "、".join(f"{c['name']}({c['pct']:+.2f}%/{c['amt_yi']:.0f}亿)" for c in concepts[:5])
        lines.append(f"- 🧭 同花顺概念 TOP 5：{c_txt}")
    anomalies = pulse.get("anomalies") or []
    if anomalies:
        a_txt = "；".join(
            f"`{a.get('thscode')}`{_sanitize_card_text(a.get('stock_name'))}: {_extract_short_anomaly(str(a.get('analysis_content') or ''))}"
            for a in anomalies[:4]
        )
        lines.append(f"- 📣 持仓官方异动催化：{a_txt}")
    hot = [_sanitize_card_text(x.get("name")) for x in (pulse.get("hot") or [])[:3]]
    sky = [_sanitize_card_text(x.get("name")) for x in (pulse.get("skyrocket") or [])[:3]]
    abn = pulse.get("abnormal") or {}
    abn_hits = [s[:6] for s in holdings or () if s[:6] in abn]
    abn_txt = f" | 监管重控 {len(abn)} 家" + (f"（⚠️命中持仓 {','.join(abn_hits)}）" if abn_hits else "（持仓安全）")
    if hot or sky:
        lines.append(f"- 🌡️ 情绪热榜：{'/'.join(hot)} | 小时飙升：{'/'.join(sky)}{abn_txt}")
    return "\n".join(lines)


def fetch_premarket_fuyao_brief(
    holdings: dict[str, dict[str, Any]],
    extra_codes: list[str] | None = None,
    date_iso: str = "",
    client: FuyaoClient | None = None,
) -> str:
    """Build 08:35 premarket Fuyao supplement (index futures basis, abnormal monitor, timelines)."""
    cli = _default_client(client)
    if cli is None:
        return ""
    lines = ["**🏛️ 扶摇盘前结构透视（期指基差·监管监控·持仓/焦点两融公告）**"]
    basis = cli.get_index_futures_basis()
    if basis:
        b_parts = [
            f"{_sanitize_card_text(x.get('variety_name'))}(现货{x.get('spot_price')} 贴水{x.get('close_basis_rate')}%/均{x.get('average_close_basis'):.0f}pt)"
            for x in basis
        ]
        lines.append("- 📉 期指主连基差：" + " | ".join(b_parts))
    st = cli.get_limit_up_statistics(date_iso)
    if st:
        lines.append(
            f"- 🔥 上一交易日封板基线：封板率 **{float(st.get('seal_rate') or 0) * 100:.1f}%** "
            f"（封 {int(st.get('limit_up_stock_count') or 0)} / 炸 {int(st.get('open_stock_count') or 0)}）"
        )
    abn = fetch_abnormal_monitor_map(cli, use_cache=False)
    watch_set = [
        s
        for s in dict.fromkeys([*(holdings or ()), *(extra_codes or ())])
        if not str(s).startswith(("51", "15", "56", "58"))
    ]
    hits = [f"{s[:6]}({abn[s[:6]]})" for s in watch_set if s[:6] in abn]
    lines.append(
        f"- 🚨 监管严重异动/重点监控：当前在控 **{len(abn)}** 家"
        + (f"（⚠️命中关注: {','.join(hits)}）" if hits else "（关注标的均未入控）")
    )
    for sym in watch_set[:8]:
        tl = cli.get_stock_timeline(to_thscode(sym), size=3)
        if tl:
            t0 = tl[0]
            ts_ms = int(t0.get("publish_time_ms") or 0)
            hm = datetime.fromtimestamp(ts_ms / 1000.0, tz=CN_TZ).strftime("%m-%d %H:%M") if ts_ms else ""
            title = _sanitize_card_text(t0.get("title") or "")[:58]
            lines.append(f"  · `{to_thscode(sym)}` [{hm}] {title}")
    return "\n".join(lines)


def _match_vane_reason(reason: str) -> tuple[str, str] | None:
    for keys, val in _VANE_REASON_THEMES:
        if any(k in reason for k in keys):
            return val
    return None


def fetch_fuyao_wind_vanes(date_iso: str = "", client: FuyaoClient | None = None) -> list[dict[str, Any]]:
    """Detect early 09:32 heavy-seal wind vanes via Fuyao `limit-up-pool`."""
    cli = _default_client(client)
    if cli is None:
        return []
    date_ms = None
    if date_iso:
        try:
            date_ms = int(datetime.strptime(date_iso, "%Y-%m-%d").replace(tzinfo=CN_TZ).timestamp() * 1000)
        except Exception:
            date_ms = None
    pool = cli.get_limit_up_pool(date_ms=date_ms, size=100, sort_field="seal_money", sort_dir="desc")
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for item in pool:
        if item.get("is_st") or str(item.get("limit_up_time") or "23:59") > "09:32":
            continue
        fund_yi = float(item.get("seal_money") or 0.0) / 1e8
        mapped = _match_vane_reason(_sanitize_card_text(item.get("limit_up_reason") or ""))
        if fund_yi < 2.0 or not mapped:
            continue
        bucket = grouped.setdefault(
            mapped,
            {"theme": mapped[0], "etf_anchor": mapped[1], "total_fund_yi": 0.0, "leaders": []},
        )
        bucket["total_fund_yi"] += fund_yi
        bucket["leaders"].append(
            {
                "code": str(item.get("ticker") or ""),
                "name": _sanitize_card_text(item.get("name")),
                "fund_yi": round(fund_yi, 2),
            }
        )
    ranked = sorted(grouped.values(), key=lambda x: x["total_fund_yi"], reverse=True)
    for b in ranked:
        b["leaders"] = sorted(b["leaders"], key=lambda x: x["fund_yi"], reverse=True)[:3]
    return ranked[:3]


def fetch_fuyao_dragon_tiger(date_iso: str = "", client: FuyaoClient | None = None) -> dict[str, Any]:
    """Fetch institutional, hot-money, limit-up stats, and futures basis for 18:05 review."""
    cli = _default_client(client)
    if cli is None:
        return {}
    org_data = cli.get_dragon_tiger_list(board_type="org", date_iso=date_iso)
    hm_data = cli.get_dragon_tiger_list(board_type="hot_money", date_iso=date_iso)
    inst_buy, inst_sell, sell_blacklist = [], [], set()
    rows = [x for x in (org_data.get("stock_items") or []) if isinstance(x, dict)]
    rows.sort(key=lambda x: float(x.get("org_net_value") or 0.0), reverse=True)
    for x in rows:
        net_yi = float(x.get("org_net_value") or 0.0) / 1e8
        rec = {
            "code": str(x.get("thscode") or ""),
            "name": _sanitize_card_text(x.get("name")),
            "pct": float(x.get("change") or 0.0) * 100.0,
            "inst_yi": net_yi,
        }
        if net_yi >= 0.30 and len(inst_buy) < 5:
            inst_buy.append(rec)
        if net_yi <= -0.50:
            sell_blacklist.add(rec["code"][:6])
    for x in reversed(rows):
        net_yi = float(x.get("org_net_value") or 0.0) / 1e8
        if net_yi <= -0.40 and len(inst_sell) < 5:
            inst_sell.append(
                {
                    "code": str(x.get("thscode") or ""),
                    "name": _sanitize_card_text(x.get("name")),
                    "pct": float(x.get("change") or 0.0) * 100.0,
                    "inst_yi": net_yi,
                }
            )
    abn_map = fetch_abnormal_monitor_map(cli, use_cache=False)
    hot_money = [
        {
            "desk": _sanitize_card_text(h.get("name")),
            "buying_yi": float(h.get("buying") or 0.0) / 1e8,
            "stocks": [_sanitize_card_text(r.get("name")) for r in (h.get("rows") or [])[:2]],
        }
        for h in (hm_data.get("hot_money_items") or [])[:4]
        if float(h.get("buying") or 0.0) > 0
    ]
    return {
        "inst_buy": inst_buy,
        "inst_sell": inst_sell,
        "sell_blacklist": sell_blacklist | set(abn_map.keys()),
        "abnormal_codes": abn_map,
        "hot_money": hot_money,
        "limit_stats": cli.get_limit_up_statistics(date_iso),
        "index_basis": cli.get_index_futures_basis(),
    }


def format_evening_fuyao_lines(lhb: dict[str, Any]) -> list[str]:
    """Format compact Feishu-safe Fuyao ecology, basis, and hot-money lines for 18:05 review."""
    lines: list[str] = []
    st = lhb.get("limit_stats") or {}
    basis = lhb.get("index_basis") or []
    parts: list[str] = []
    if st:
        seal_pct = float(st.get("seal_rate") or 0.0) * 100.0
        parts.append(
            f"封板率 **{seal_pct:.1f}%**（封{int(st.get('limit_up_stock_count') or 0)}/炸{int(st.get('open_stock_count') or 0)}）"
        )
    if basis:
        parts.append("期指基差 " + "/".join(f"{x.get('variety_name')}:{x.get('close_basis_rate')}%" for x in basis))
    if parts:
        lines.append("- 🛰️ **扶摇封板与期指结构**：" + " | ".join(parts))
    hm = lhb.get("hot_money") or []
    if hm:
        hm_txt = "、".join(f"{h['desk']}({h['buying_yi']:.2f}亿→{'/'.join(h['stocks'])})" for h in hm[:3])
        lines.append(f"- ⚡ **知名游资动向（高标情绪锚）**：{hm_txt}")
    return lines


def _simulate_morning_dry_run(holdings: dict[str, dict[str, Any]], watches: list[str], date_iso: str) -> None:
    import intraday_radar as ir

    from utils.feishu_report_card import report_card_template

    l2_map = ir.load_wyckoff_l2_map()
    cli = _default_client()
    if cli is None:
        print("[ERR] FUYAO_API_KEY not configured.")
        return
    print("=== [SIM 1/3] 08:35 盘前扶摇增补 ===")
    pre_brief = fetch_premarket_fuyao_brief(holdings, watches, date_iso=date_iso, client=cli)
    print(pre_brief)

    print("\n=== [SIM 2/3] 09:25 集合竞价主线雷达（扶摇竞价快照+风向标+异动+未匹配量）===")
    ctx = fetch_call_auction_fuyao_context(holdings, l2_map, date_iso=date_iso, stage="final", client=cli)
    sim_quotes = {}
    for item in ctx.get("snapshots") or []:
        sym = str(item.get("thscode") or "")
        sim_quotes[sym] = {
            "symbol": sym,
            "name": _sanitize_card_text(item.get("name")),
            "open": float(item.get("auction_price") or item.get("open_price") or 0.0),
            "prev_close": float(item.get("pre_close_price") or 0.0),
            "last_price": float(item.get("auction_price") or item.get("open_price") or 0.0),
            "amount": float(item.get("auction_amount") or 0.0),
        }
    title, body = ir.build_call_auction_card(
        sim_quotes,
        l2_map,
        holdings,
        datetime.now(CN_TZ).replace(hour=9, minute=25, second=0, microsecond=0),
        "同花顺扶摇模拟",
        fuyao_ctx=ctx,
    )
    print(title)
    print(body)

    print("\n=== [SIM 3/3] 09:30 开盘扶摇盘口生态脉冲 ===")
    pulse = fetch_intraday_fuyao_pulse(holdings, l2_map, date_iso=date_iso, client=cli, use_cache=False)
    pulse_md = format_intraday_fuyao_block(pulse, holdings)
    print(pulse_md)
    combined = f"{pre_brief}\n{title}\n{body}\n{pulse_md}"
    bad = [w for w in ("禁止", "连板", "股吧") if w in combined]
    tmpl = report_card_template(title, body + "\n" + pulse_md)
    print(f"\n[COMPLIANCE CHECK] forbidden_hits={bad} feishu_template={tmpl}")


def main() -> None:
    import intraday_radar as ir

    ir.load_env_file()
    parser = argparse.ArgumentParser(description="THS Fuyao intraday radar bridge")
    parser.add_argument(
        "--mode", choices=["premarket", "auction", "intraday", "evening", "simulate-morning"], required=True
    )
    parser.add_argument("--holding", action="append", default=[])
    parser.add_argument("--watch", action="append", default=[])
    parser.add_argument("--date", type=str, default="")
    args = parser.parse_args()
    holdings = ir.parse_holdings_arg(args.holding)
    date_iso = args.date.strip() or ir.cn_today().isoformat()
    if args.mode == "simulate-morning":
        _simulate_morning_dry_run(holdings, args.watch, date_iso)
    elif args.mode == "premarket":
        print(fetch_premarket_fuyao_brief(holdings, args.watch, date_iso=date_iso))
    elif args.mode == "auction":
        l2_map = ir.load_wyckoff_l2_map()
        ctx = fetch_call_auction_fuyao_context(holdings, l2_map, date_iso=date_iso)
        print("\n\n".join(format_call_auction_fuyao_sections(ctx, holdings, l2_map)))
    elif args.mode == "intraday":
        l2_map = ir.load_wyckoff_l2_map()
        print(
            format_intraday_fuyao_block(
                fetch_intraday_fuyao_pulse(holdings, l2_map, date_iso=date_iso, use_cache=False), holdings
            )
        )
    elif args.mode == "evening":
        print(json.dumps(fetch_fuyao_dragon_tiger(date_iso=date_iso), ensure_ascii=False, indent=2, default=list))


if __name__ == "__main__":
    main()
