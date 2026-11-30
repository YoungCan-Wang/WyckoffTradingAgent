#!/usr/bin/env python3
"""18:05 BJT 4-step mainline & institutional flow evening planner (zero short-term streak noise)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[3]
for _p in (str(REPO_ROOT), str(SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from intraday_radar import (  # noqa: E402
    ALERT_LOG_PATH,
    STATE_PATH,
    compute_quote_metrics,
    is_etf,
    is_risk_blocked,
    load_env_file,
    load_wyckoff_l2_map,
    parse_holdings_arg,
    resolve_lark_open_id,
    send_feishu_tiered_alert,
)
from telegraph_catalysts import (  # noqa: E402
    THEME_ETF_UNIVERSE,
    _passes_board_liquidity,
    board_limit_scale,
    board_stop_pct,
    format_order_sizing_plan,
    is_intraday_chip_healthy,
    parse_capital_spec,
    rank_deduplicated_theme_etfs,
)

from utils.trading_clock import cn_today  # noqa: E402

CORE_INDICES = ("000001.SH", "399001.SZ", "399006.SZ", "000688.SH", "000852.SH")
CORE_ETFS = ("588000.SH", "588200.SH", "159915.SZ", "512100.SH", "159852.SZ", "159819.SZ")


def _to_sina_code(sym: str) -> str:
    code, _, ex = sym.partition(".")
    return f"{ex.lower()}{code}" if ex in ("SH", "SZ", "BJ") and len(code) == 6 else ""


def fetch_sina_ohlc_batch(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Batch-fetch closing OHLC quotes from Sina hq.sinajs.cn."""
    pairs = [(s, _to_sina_code(s)) for s in dict.fromkeys(symbols) if _to_sina_code(s)]
    out: dict[str, dict[str, Any]] = {}
    for idx in range(0, len(pairs), 80):
        chunk = pairs[idx : idx + 80]
        sc_to_sym = {sc: sym for sym, sc in chunk}
        url = "https://hq.sinajs.cn/list=" + ",".join(sc for _, sc in chunk)
        try:
            req = urllib.request.Request(url, headers={"Referer": "https://finance.sina.com.cn"})
            text = urllib.request.urlopen(req, timeout=8).read().decode("gbk", errors="ignore")
        except Exception:
            continue
        for line in text.splitlines():
            if '="' not in line:
                continue
            head, body = line.split('="', 1)
            sc = head.rsplit("_", 1)[-1]
            sym = sc_to_sym.get(sc)
            ps = body.rstrip('";').split(",")
            if not sym or len(ps) < 10:
                continue
            pre, last = float(ps[2] or 0.0), float(ps[3] or 0.0)
            if pre <= 0 or last <= 0:
                continue
            out[sym] = {
                "symbol": sym,
                "open": float(ps[1] or pre),
                "prev_close": pre,
                "last_price": last,
                "high": float(ps[4] or last),
                "low": float(ps[5] or last),
                "volume": float(ps[8] or 0.0),
                "amount": float(ps[9] or 0.0),
                "ext": {"name": ps[0]},
            }
    return out


def fetch_dragon_tiger_summary(date_ymd: str) -> dict[str, Any]:
    """Extract institutional long-money verification & trap-sell blacklist via Tushare."""
    empty = {"inst_buy": [], "inst_sell": [], "sell_blacklist": set()}
    token = os.environ.get("TUSHARE_TOKEN", "").strip()
    if not token:
        return empty
    try:
        import tushare as ts

        pro = ts.pro_api(token)
        tl = pro.top_list(trade_date=date_ymd)
        ti = pro.top_inst(trade_date=date_ymd)
        if tl is None or tl.empty or ti is None or ti.empty:
            return empty
        dedup = tl.drop_duplicates(subset=["ts_code"])
        name_map = dict(zip(dedup["ts_code"], dedup["name"]))
        pct_map = dict(zip(dedup["ts_code"], dedup["pct_change"].astype(float)))
        inst = ti[ti["exalter"].astype(str).str.contains("机构专用")]
        if inst.empty:
            return empty
        grp = (inst.groupby("ts_code")["net_buy"].sum() / 1e8).sort_values(ascending=False)
        inst_buy, inst_sell, sell_blacklist = [], [], set()
        for c, v in grp.items():
            row = {
                "code": str(c),
                "name": str(name_map.get(c, "")),
                "pct": float(pct_map.get(c, 0.0)),
                "inst_yi": float(v),
            }
            if float(v) >= 0.30 and len(inst_buy) < 5:
                inst_buy.append(row)
            if float(v) <= -0.50:
                sell_blacklist.add(str(c)[:6])
        for c, v in grp.sort_values(ascending=True).items():
            if float(v) <= -0.40 and len(inst_sell) < 5:
                inst_sell.append(
                    {
                        "code": str(c),
                        "name": str(name_map.get(c, "")),
                        "pct": float(pct_map.get(c, 0.0)),
                        "inst_yi": float(v),
                    }
                )
        return {"inst_buy": inst_buy, "inst_sell": inst_sell, "sell_blacklist": sell_blacklist}
    except Exception:
        return empty


def _build_step1_mainline_and_inst(
    quotes: dict[str, dict[str, Any]],
    lhb: dict[str, Any],
    state: dict[str, Any],
    date_iso: str,
) -> list[str]:
    lines = ["### 1️⃣ 主线景气度 · 机构真金白银验钞 · 暗出排雷针"]
    idx_parts: list[str] = []
    for sym, label in (
        ("000001.SH", "上证"),
        ("399006.SZ", "创业板"),
        ("000688.SH", "科创50"),
        ("000852.SH", "中证1000"),
    ):
        m = compute_quote_metrics(quotes.get(sym) or {})
        if m:
            idx_parts.append(f"{label} **{m['last']:.2f} ({m['pct']:+.2f}%)**")
    sh_amt = float((quotes.get("000001.SH") or {}).get("amount") or 0.0) / 1e8
    sz_amt = float((quotes.get("399001.SZ") or {}).get("amount") or 0.0) / 1e8
    tot_amt = sh_amt + sz_amt
    if idx_parts:
        amt_txt = f" | 两市 **{tot_amt:.0f}亿**" if tot_amt > 100 else ""
        breadth_txt = f" | 红盘 **{state.get('red')} 家**" if state.get("date") == date_iso and state.get("red") else ""
        lines.append(f"- **指数气象**：{' / '.join(idx_parts)}{amt_txt}{breadth_txt}")
    etf_leaders = rank_deduplicated_theme_etfs(quotes, min_amt_yi=1.0, top_n=3)
    if etf_leaders:
        etf_txt = "、".join(f"[{r['theme']}]`{r['symbol']}`({r['pct']:+.2f}%/{r['amt_yi']:.0f}亿)" for r in etf_leaders)
        lines.append(f"- **去重主题 ETF 主航道**：{etf_txt}")
    if lhb["inst_buy"]:
        txt = "、".join(f"`{r['code'][:6]}`{r['name']}({r['inst_yi']:+.2f}亿)" for r in lhb["inst_buy"][:4])
        lines.append(f"- 🟢 **机构专用大额净买（验证主线长钱成色，非一日游）**：{txt}")
    if lhb["inst_sell"]:
        txt = "、".join(
            f"`{r['code'][:6]}`{r['name']}({r['inst_yi']:+.2f}亿{'⚠️拉高暗出' if r['pct'] >= 9.5 else ''})"
            for r in lhb["inst_sell"][:4]
        )
        lines.append(f"- 🔴 **机构逢高暗出排雷黑名单（已从观察池剔除）**：{txt}")
    return lines


def _build_step2_wave_audit(date_iso: str, alert_log_path: Path) -> list[str]:
    lines = ["### 2️⃣ 今日执行复核（波段筹码健康度 · 戒除盘中频繁乱动）"]
    counts = {"L4": 0, "L3": 0, "L2": 0}
    if alert_log_path.exists():
        for raw in alert_log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                rec = json.loads(raw)
            except Exception:
                continue
            if rec.get("date") == date_iso and rec.get("sent") and rec.get("level") in counts:
                counts[rec["level"]] += 1
    lines.append(
        f"- **今日触发归档**：L4 `{counts['L4']}` 条 | L3 `{counts['L3']}` 条 | L2 `{counts['L2']}` 条。"
        "坚持只接均线回踩与主线容量承接，筹码健康就安静锁仓吃波段，不追日内脉冲。"
    )
    return lines


def _build_step3_holdings_wave_plan(
    holdings: dict[str, dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
) -> list[str]:
    lines = ["### 3️⃣ 在手持仓明日波段防守与移动保本剧本"]
    if not holdings:
        return [*lines, "- 当前无隔夜持仓，全仓现金等待明日 `09:50` 主线均线回踩信号。"]
    for sym, info in holdings.items():
        m = compute_quote_metrics(quotes.get(sym) or {})
        if not m:
            lines.append(f"- `{sym}`：成本 {info['cost']:.3f} | 🛑硬止损 **{info['stop']:.3f}**（未取到收盘行情）")
            continue
        last, cost, stop = m["last"], float(info["cost"]), float(info["stop"])
        fmt = ".3f" if is_etf(sym) else ".2f"
        pnl_pct = (last / cost - 1.0) * 100.0 if cost > 0 else 0.0
        be_px = cost * 1.04
        high_t = last * 1.035
        half_px = (float((quotes.get(sym) or {}).get("open") or last) + last) / 2.0
        sup_txt = f"结构支撑/阳柱中轴 **{half_px:{fmt}}** 上方" if m["pct"] >= 4.0 else f"止损 **{stop:{fmt}}** 上方"
        lines.append(
            f"- **`{sym}` {m['name']}**：收 **{last:{fmt}} ({m['pct']:+.2f}%)** | 浮盈 **{pnl_pct:+.2f}%** | "
            f"守仓：{sup_txt}筹码健康少动锁仓；移动保本：摸 **{be_px:{fmt}}** (+4%) 上移止损至成本；"
            f"做T：仅极端冲高超 **{high_t:{fmt}}** 滞涨破均线才高抛半仓 | 硬止损 **🛑{stop:{fmt}}**。"
        )
    return lines


def _build_step4_mainline_pullbacks(
    quotes: dict[str, dict[str, Any]],
    holdings: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    watch_symbols: list[str],
    sell_blacklist: set[str],
    capital: tuple[float, float | None] | None,
) -> list[str]:
    lines = ["### 4️⃣ 明日主线 ETF & 容量中军低吸备选（回踩区间 + 等风险股数）"]
    etf_rows: list[tuple[float, str]] = []
    etf_pool = dict.fromkeys([*CORE_ETFS, *(sym for _, sym, _ in THEME_ETF_UNIVERSE)])
    for sym in etf_pool:
        if sym in holdings:
            continue
        m = compute_quote_metrics(quotes.get(sym) or {})
        if not m or m["amt_yi"] < 4.0 or m["pct"] < 1.5:
            continue
        last = m["last"]
        buy_lo, buy_hi, stop_px = last * 0.988, last * 0.998, last * 0.968
        sz = format_order_sizing_plan(sym, buy_lo, buy_hi, stop_px, capital, tier="CORE_ETF")
        etf_rows.append(
            (
                m["pct"] * 10 + min(m["amt_yi"], 100.0) * 0.1,
                f"- 🅰️ **`{sym}` {m['name']}**（收 `{last:.3f}/{m['pct']:+.2f}%` 额{m['amt_yi']:.0f}亿）："
                f"回踩建议买入区间 **`{buy_lo:.3f}~{buy_hi:.3f}`** | 🛑-3%止损 **{stop_px:.3f}**"
                + (f" | {sz}" if sz else ""),
            )
        )
    etf_rows.sort(reverse=True)
    lines.extend([r[1] for r in etf_rows[:2]] or ["- 🅰️ 暂聚焦现有主线宽基回踩承接，明日再看 `09:50` 主航道扩散度。"])

    watch_set = {w[:6] for w in watch_symbols}
    stock_rows: list[tuple[tuple[int, float], str]] = []
    for sym, q in quotes.items():
        code6 = sym[:6]
        if is_etf(sym) or sym in holdings or code6 in sell_blacklist:
            continue
        if code6.startswith(("000001", "399", "000688", "000852")) and sym in CORE_INDICES:
            continue
        meta = l2_map.get(code6) or {}
        if is_risk_blocked(meta) and code6 not in watch_set:
            continue
        m = compute_quote_metrics(q)
        scale = board_limit_scale(sym)
        if not m or not _passes_board_liquidity(sym, m["amt_yi"], 8.0):
            continue
        if not (1.5 <= m["pct"] <= (9.2 if scale == 1.0 else (14.0 if scale == 2.0 else 20.0))):
            continue
        if not is_intraday_chip_healthy(q, m["last"], m["prev_close"], m["vwap"]):
            continue
        rps = float(meta.get("rps") or 0.0)
        if code6 not in watch_set and not (
            rps <= 88.0 or meta.get("funnel_tag") == "🏆3日候选连入" or meta.get("stage") == "候选池已捕获"
        ):
            continue
        last = m["last"]
        buy_lo, buy_hi = last * 0.986, last * 0.998
        stop_pct = board_stop_pct(sym)
        stop_px = last * (1.0 - stop_pct / 100.0)
        sz = format_order_sizing_plan(sym, buy_lo, buy_hi, stop_px, capital, tier="CORE_STOCK")
        tag = (
            "⭐自选"
            if code6 in watch_set
            else ("🏆3日候选" if meta.get("funnel_tag") == "🏆3日候选连入" else "🏛️容量中军")
        )
        stock_rows.append(
            (
                (int(code6 in watch_set), m["amt_yi"]),
                f"- 🅱️ **[{tag}] `{sym}` {meta.get('name') or m['name']}**（收 `{last:.2f}/{m['pct']:+.2f}%` 额{m['amt_yi']:.1f}亿）："
                f"禁追高开>2.5%，建议买入区间 **`{buy_lo:.2f}~{buy_hi:.2f}`** | 🛑-{stop_pct:g}%止损 **{stop_px:.2f}**"
                + (f" | {sz}" if sz else ""),
            )
        )
    stock_rows.sort(reverse=True)
    lines.extend([r[1] for r in stock_rows[:3]])
    return lines


def build_evening_review_card(
    date_iso: str,
    quotes: dict[str, dict[str, Any]],
    holdings: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    watch_symbols: list[str],
    lhb: dict[str, Any],
    state: dict[str, Any],
    alert_log_path: Path = ALERT_LOG_PATH,
    capital: tuple[float, float | None] | None = None,
) -> tuple[str, str]:
    """Assemble the pure 4-step mainline & institutional-flow evening battle card."""
    title = f"🧭【18:05 主线验钞与明日波段计划】{date_iso} 机构主线+容量低吸"
    sections = [
        *_build_step1_mainline_and_inst(quotes, lhb, state, date_iso),
        "",
        *_build_step2_wave_audit(date_iso, alert_log_path),
        "",
        *_build_step3_holdings_wave_plan(holdings, quotes),
        "",
        *_build_step4_mainline_pullbacks(quotes, holdings, l2_map, watch_symbols, lhb["sell_blacklist"], capital),
    ]
    return title, "\n".join(sections)


def _collect_target_symbols(
    holdings: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    watch_symbols: list[str],
) -> list[str]:
    syms = [*CORE_INDICES, *holdings.keys(), *watch_symbols, *CORE_ETFS, *(s for _, s, _ in THEME_ETF_UNIVERSE)]
    for code6, meta in l2_map.items():
        if not is_risk_blocked(meta) and (
            meta.get("funnel_tag") == "🏆3日候选连入"
            or meta.get("stage") == "候选池已捕获"
            or meta.get("shadow_lane") == "pre_breakout"
        ):
            prefix = (
                "SH"
                if code6.startswith(("60", "68"))
                else ("BJ" if code6.startswith(("92", "83", "87", "88", "43")) else "SZ")
            )
            syms.append(f"{code6}.{prefix}")
        if len(syms) >= 240:
            break
    return list(dict.fromkeys(syms))


def main() -> None:
    parser = argparse.ArgumentParser(description="18:05 4-step mainline & institutional flow evening planner")
    parser.add_argument("--date", type=str, default="", help="Trade date YYYYMMDD")
    parser.add_argument("--holding", action="append", default=[], help="CODE:COST:STOP[:ATK|DEF][:YYYYMMDD]")
    parser.add_argument("--watch", action="append", default=[], help="Extra watch symbol CODE")
    parser.add_argument("--capital", type=str, default="", help="Optional equity sizing spec TOTAL[:CASH]")
    parser.add_argument("--trace", type=str, default=None, help="Path to review_trace_*.json.gz")
    parser.add_argument("--user-id", type=str, default=None, help="Override Feishu open_id")
    parser.add_argument("--dry-run", action="store_true", help="Print card without sending to Feishu")
    args = parser.parse_args()

    load_env_file()
    date_ymd = args.date.strip() or cn_today().strftime("%Y%m%d")
    date_iso = f"{date_ymd[:4]}-{date_ymd[4:6]}-{date_ymd[6:8]}"
    holdings = parse_holdings_arg(args.holding)
    l2_map = load_wyckoff_l2_map(args.trace)
    quotes = fetch_sina_ohlc_batch(_collect_target_symbols(holdings, l2_map, args.watch))
    lhb = fetch_dragon_tiger_summary(date_ymd)
    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}
    title, body = build_evening_review_card(
        date_iso,
        quotes,
        holdings,
        l2_map,
        args.watch,
        lhb,
        state,
        capital=parse_capital_spec(args.capital),
    )
    open_id = "" if args.dry_run else resolve_lark_open_id(args.user_id)
    msg_id = send_feishu_tiered_alert(title, body, level="L1", user_open_id=open_id, dry_run=args.dry_run)
    print(f"Mainline evening planner dispatched: date={date_iso} msg_id={msg_id}")


if __name__ == "__main__":
    main()
