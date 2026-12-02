#!/usr/bin/env python3
"""18:05 BJT 4-step mainline & institutional flow evening planner (zero short-term streak noise)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta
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
    is_a_share,
    is_etf,
    load_env_file,
    load_wyckoff_l2_map,
    parse_holdings_arg,
    resolve_lark_open_id,
    send_feishu_tiered_alert,
)
from telegraph_catalysts import (  # noqa: E402
    _SUBSECTOR_TO_MAINLINE,
    MAINLINE_SUPER_GROUPS,
    THEME_ETF_UNIVERSE,
    _passes_board_liquidity,
    board_limit_scale,
    board_stop_pct,
    format_order_sizing_plan,
    format_overhead_supply_tag,
    is_intraday_chip_healthy,
    parse_capital_spec,
    rank_deduplicated_theme_etfs,
    wyckoff_chip_base_tier,
)

from utils.trading_clock import cn_today  # noqa: E402

CORE_INDICES = ("000001.SH", "399001.SZ", "399006.SZ", "000688.SH", "000852.SH")
CORE_ETFS = ("588000.SH", "588200.SH", "159915.SZ", "512100.SH", "159852.SZ", "159819.SZ")
ROLLING_5D_CACHE_PATH = Path.home() / ".wyckoff" / "evening_5d_tape_cache.json"

_THEME_TO_MAINLINE_GROUP: dict[str, str] = {
    "半导体/芯片": "泛AI/半导体算力",
    "AI应用/软件": "泛AI/半导体算力",
    "通信/CPO算力": "泛AI/半导体算力",
    "消费电子/端侧": "泛AI/半导体算力",
    "物理AI/机器人": "大制造/机器人军工",
    "工业母机/高端制造": "大制造/机器人军工",
    "智能汽车/汽配": "大制造/机器人军工",
    "国防军工": "大制造/机器人军工",
    "锂电/储能": "新能源/电力电网",
    "光伏/绿电": "新能源/电力电网",
    "有色/战略矿产": "大周期/有色化工",
    "黄金/贵金属": "大周期/有色化工",
    "医药/创新药": "大医药",
    "券商/多元金融": "大金融/地产",
    "高股息红利": "大金融/地产",
}

_HYBK_TO_MAINLINE_THEME: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
    (("软件", "IT服务", "计算机", "互联网", "游戏", "文化传媒"), ("AI应用/软件", "159819.SZ/159852.SZ")),
    (("半导体", "电子元件", "光学光电子"), ("半导体/芯片", "588200.SH/512480.SH")),
    (("消费电子",), ("消费电子/端侧", "159732.SZ")),
    (("通信",), ("通信/CPO算力", "515880.SH")),
    (("通用设备", "专用设备", "自动化", "电机", "汽车零部件"), ("物理AI/机器人", "159530.SZ/159667.SZ")),
    (("电池", "能源金属"), ("锂电/储能", "159755.SZ")),
    (("光伏", "电网", "风电", "电力"), ("光伏/绿电", "515790.SH")),
    (("航天", "航空", "航海", "军工"), ("国防军工", "512660.SH")),
    (("证券", "多元金融", "保险", "银行"), ("券商/多元金融", "512000.SH")),
)

_ETF_THEME_NAME_MAP: dict[str, str] = {sym: th for th, sym, _ in THEME_ETF_UNIVERSE} | {
    "588200.SH": "半导体/芯片",
    "588000.SH": "科创50宽基",
    "159852.SZ": "AI应用/软件",
}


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
    """Extract institutional & hot-money flows (Fuyao primary, Tushare fallback)."""
    empty: dict[str, Any] = {"inst_buy": [], "inst_sell": [], "sell_blacklist": set()}
    fuyao_lhb: dict[str, Any] = {}
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from fuyao_radar_bridge import fetch_fuyao_dragon_tiger

            date_iso = f"{date_ymd[:4]}-{date_ymd[4:6]}-{date_ymd[6:8]}" if len(date_ymd) == 8 else date_ymd
            fuyao_lhb = fetch_fuyao_dragon_tiger(date_iso=date_iso)
        except Exception:
            fuyao_lhb = {}
    if fuyao_lhb and (fuyao_lhb.get("inst_buy") or fuyao_lhb.get("inst_sell")):
        return fuyao_lhb
    token = os.environ.get("TUSHARE_TOKEN", "").strip()
    if not token:
        return fuyao_lhb or empty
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
        return {
            **fuyao_lhb,
            "inst_buy": inst_buy,
            "inst_sell": inst_sell,
            "sell_blacklist": sell_blacklist | set(fuyao_lhb.get("sell_blacklist") or ()),
        }
    except Exception:
        return fuyao_lhb or empty


def fetch_rolling_5d_tape(
    date_ymd: str,
    cache_path: Path | None = ROLLING_5D_CACHE_PATH,
) -> list[dict[str, Any]]:
    """Fetch 5-day rolling turnover, breadth, and top theme ETF evolution via Tushare."""
    token = os.environ.get("TUSHARE_TOKEN", "").strip()
    if not token:
        return []
    try:
        import tushare as ts

        pro = ts.pro_api(token)
        end_dt = datetime.strptime(date_ymd, "%Y%m%d")
        start_ymd = (end_dt - timedelta(days=20)).strftime("%Y%m%d")
        df_sh = pro.index_daily(ts_code="000001.SH", start_date=start_ymd, end_date=date_ymd)
        df_sz = pro.index_daily(ts_code="399106.SZ", start_date=start_ymd, end_date=date_ymd)
        df_zz = pro.index_daily(ts_code="000852.SH", start_date=start_ymd, end_date=date_ymd)
        if df_sh is None or df_sh.empty or df_sz is None or df_sz.empty:
            return []
        m = (
            df_sh[["trade_date", "close", "pct_chg", "amount"]]
            .merge(df_sz[["trade_date", "amount"]], on="trade_date", suffixes=("_sh", "_sz"))
            .sort_values("trade_date")
        )
        zz_map = (
            dict(zip(df_zz["trade_date"], df_zz["pct_chg"].astype(float)))
            if df_zz is not None and not df_zz.empty
            else {}
        )
        m["tot_wyi"] = (m["amount_sh"].astype(float) + m["amount_sz"].astype(float)) / 1e9
        rows_6 = m.tail(6).to_dict("records")
        if not rows_6:
            return []
        cache: dict[str, Any] = {}
        if cache_path and cache_path.exists():
            cache = json.loads(cache_path.read_text(encoding="utf-8") or "{}")
        theme_map = {sym: th for th, sym, _ in THEME_ETF_UNIVERSE}
        out: list[dict[str, Any]] = []
        start_idx = 1 if len(rows_6) > 5 else 0
        for i in range(start_idx, len(rows_6)):
            r = rows_6[i]
            d = str(r["trade_date"])
            prev_wyi = float(rows_6[i - 1]["tot_wyi"]) if i > 0 else float(r["tot_wyi"])
            day_cache = cache.get(d) or {}
            if not day_cache or (d == date_ymd and int(day_cache.get("up") or 0) == 0):
                da = pro.daily(trade_date=d, fields="pct_chg")
                up = int((da["pct_chg"] > 0).sum()) if da is not None and not da.empty else 0
                dn = int((da["pct_chg"] < 0).sum()) if da is not None and not da.empty else 0
                red_pct = round(up / max(len(da), 1) * 100.0, 0) if da is not None and not da.empty else 0.0
                fd = pro.fund_daily(trade_date=d, fields="ts_code,pct_chg,amount")
                themes = ""
                if fd is not None and not fd.empty:
                    sub = fd[fd["ts_code"].isin(theme_map) & (fd["amount"].astype(float) >= 50000.0)].copy()
                    sub["theme"] = sub["ts_code"].map(theme_map)
                    top2 = sub.sort_values("pct_chg", ascending=False).head(2)
                    themes = "·".join(f"{tr['theme']}({float(tr['pct_chg']):+.1f}%)" for _, tr in top2.iterrows())
                day_cache = {"up": up, "down": dn, "red_pct": red_pct, "themes": themes}
                cache[d] = day_cache
            out.append(
                {
                    "date": d,
                    "sh_close": float(r["close"]),
                    "sh_pct": float(r["pct_chg"]),
                    "zz_pct": float(zz_map.get(d, 0.0)),
                    "tot_wyi": float(r["tot_wyi"]),
                    "delta_yi": (float(r["tot_wyi"]) - prev_wyi) * 10000.0 if i > 0 else 0.0,
                    **day_cache,
                }
            )
        if cache_path and cache:
            trimmed = {k: cache[k] for k in sorted(cache.keys())[-15:]}
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(trimmed, ensure_ascii=False), encoding="utf-8")
        return out[-5:]
    except Exception:
        return []


def _match_wind_vane_theme(hybk: str) -> tuple[str, str] | None:
    for keys, val in _HYBK_TO_MAINLINE_THEME:
        if any(k in hybk for k in keys):
            return val
    return None


def fetch_sector_wind_vanes(date_ymd: str) -> list[dict[str, Any]]:
    """Detect early 1-word heavy-order wind-vanes mapped to liquid capacity themes/ETFs."""
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from fuyao_radar_bridge import fetch_fuyao_wind_vanes

            date_iso = f"{date_ymd[:4]}-{date_ymd[4:6]}-{date_ymd[6:8]}" if len(date_ymd) == 8 else date_ymd
            fuyao_vanes = fetch_fuyao_wind_vanes(date_iso=date_iso)
            if fuyao_vanes:
                return fuyao_vanes
        except Exception:
            pass
    url = (
        "https://push2ex.eastmoney.com/getTopicZTPool?"
        f"ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt&Pageindex=0&pagesize=200&sort=fbt%3Aasc&date={date_ymd}"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        pool = (json.loads(urllib.request.urlopen(req, timeout=6).read().decode("utf-8")).get("data") or {}).get(
            "pool"
        ) or []
    except Exception:
        return []
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for item in pool:
        if int(item.get("fbt") or 999999) > 93200 or int(item.get("zbc") or 0) != 0:
            continue
        fund_yi = float(item.get("fund") or 0.0) / 1e8
        if fund_yi < 2.0:
            continue
        mapped = _match_wind_vane_theme(str(item.get("hybk") or ""))
        if not mapped:
            continue
        bucket = grouped.setdefault(
            mapped, {"theme": mapped[0], "etf_anchor": mapped[1], "total_fund_yi": 0.0, "leaders": []}
        )
        bucket["total_fund_yi"] += fund_yi
        bucket["leaders"].append(
            {"code": str(item.get("c") or ""), "name": str(item.get("n") or ""), "fund_yi": round(fund_yi, 2)}
        )
    ranked = sorted(grouped.values(), key=lambda x: x["total_fund_yi"], reverse=True)
    for b in ranked:
        b["leaders"] = sorted(b["leaders"], key=lambda x: x["fund_yi"], reverse=True)[:3]
    return ranked[:3]


def _format_rolling_5d_lines(rolling_5d: list[dict[str, Any]]) -> list[str]:
    if not rolling_5d:
        return []
    lines = ["- 📊 **近5日量能·广度·主线横向演变（识破地量起爆 vs 缩量背离）**："]
    for d in rolling_5d:
        raw_d = str(d.get("date") or "")
        mm_dd = f"{raw_d[4:6]}-{raw_d[6:8]}" if len(raw_d) == 8 else raw_d[-5:]
        th_txt = f" | {d['themes']}" if d.get("themes") else ""
        lines.append(
            f"  · `{mm_dd}` 沪 **{d['sh_close']:.0f}**({d['sh_pct']:+.2f}%)/中证1000({d['zz_pct']:+.2f}%) | "
            f"量 **{d['tot_wyi']:.2f}w亿**({d['delta_yi']:+.0f}亿) | "
            f"涨{d['up']}/跌{d['down']}({d['red_pct']:.0f}%){th_txt}"
        )
    return lines


def analyze_deep_v_rebounds(
    quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    *,
    min_rebound_pct: float = 7.0,
    min_amt_yi: float = 3.0,
) -> dict[str, Any]:
    """Decode full-market >=7% intraday deep-V rebounds into genuine accumulation clusters vs traps."""
    true_rev: list[dict[str, Any]] = []
    traps: list[dict[str, Any]] = []
    by_theme: dict[str, dict[str, Any]] = {}
    for sym, q in quotes.items():
        if not is_a_share(sym):
            continue
        m = compute_quote_metrics(q)
        if not m or m["amt_yi"] < min_amt_yi or m["prev_close"] <= 0:
            continue
        meta = l2_map.get(sym[:6]) or {}
        name = str(meta.get("name") or m["name"] or "")
        low_p = float(q.get("low") or 0.0)
        if "ST" in name or low_p <= 0:
            continue
        pre, last = m["prev_close"], m["last"]
        open_p = float(q.get("open") or pre)
        high_p = max(float(q.get("high") or last), last)
        low_pct = (low_p / pre - 1.0) * 100.0
        rebound_pct = (last - low_p) / pre * 100.0
        if rebound_pct < min_rebound_pct or not (low_pct <= -0.5 or (open_p - low_p) / pre * 100.0 >= 1.5):
            continue
        sec = str(meta.get("sector") or "其他")
        theme = _SUBSECTOR_TO_MAINLINE.get(sec, sec)
        touched_ld = low_pct <= -(10.0 * board_limit_scale(sym) - 0.4)
        clv = (last - low_p) / max(high_p - low_p, 1e-6)
        item = {
            "symbol": sym,
            "code": sym[:6],
            "name": name,
            "sector": sec,
            "theme": theme,
            "low_pct": low_pct,
            "pct": m["pct"],
            "rebound_pct": rebound_pct,
            "amt_yi": m["amt_yi"],
            "touched_ld": touched_ld,
        }
        if not touched_ld and last >= m["vwap"] and clv >= 0.70:
            true_rev.append(item)
            b = by_theme.setdefault(theme, {"theme": theme, "count": 0, "amt_yi": 0.0})
            b["count"] += 1
            b["amt_yi"] += m["amt_yi"]
        else:
            traps.append(item)
    true_rev.sort(key=lambda r: (r["rebound_pct"], r["amt_yi"]), reverse=True)
    traps.sort(key=lambda r: (r["amt_yi"], r["rebound_pct"]), reverse=True)
    clusters = sorted(by_theme.values(), key=lambda c: (c["count"], c["amt_yi"]), reverse=True)
    return {"true_reversals": true_rev, "trap_rebounds": traps, "clusters": clusters}


def _format_deep_v_lines(deep_v: dict[str, Any] | None) -> list[str]:
    if not deep_v or (not deep_v.get("true_reversals") and not deep_v.get("trap_rebounds")):
        return []
    lines = ["- 🔎 **日内深V反包资金脚印（低点拉起>=7%·额>=3亿，解码暗流与次日避险）**："]
    if deep_v.get("true_reversals"):
        cl_txt = "、".join(f"[{c['theme']} {c['count']}只/{c['amt_yi']:.0f}亿]" for c in deep_v["clusters"][:3])
        st_txt = "、".join(
            f"`{r['code']}`{r['name']}[{r['sector']}](低{r['low_pct']:+.1f}%→收{r['pct']:+.1f}%/拉+{r['rebound_pct']:.1f}%·{r['amt_yi']:.1f}亿)"
            for r in deep_v["true_reversals"][:4]
        )
        lines.append(f"  · 🟢 **真承接反包（守均线+高收盘保持率）**：抱团方向 {cl_txt} → {st_txt}")
    if deep_v.get("trap_rebounds"):
        tr_txt = "、".join(
            f"`{r['code']}`{r['name']}({'触跌停翘板' if r['touched_ld'] else '冲高回落破均线'}·低{r['low_pct']:+.1f}%→收{r['pct']:+.1f}%)"
            for r in deep_v["trap_rebounds"][:3]
        )
        lines.append(f"  · 🔴 **伪反抽避雷（862日实证次日负超额，禁追防补跌）**：{tr_txt}")
    return lines


def _build_step1_mainline_and_inst(
    quotes: dict[str, dict[str, Any]],
    lhb: dict[str, Any],
    state: dict[str, Any],
    date_iso: str,
    rolling_5d: list[dict[str, Any]] | None = None,
    wind_vanes: list[dict[str, Any]] | None = None,
    deep_v: dict[str, Any] | None = None,
) -> list[str]:
    lines = ["**1️⃣ 主线景气度 · 近5日量价脉络 · 风向标与机构验钞**"]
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
    lines.extend(_format_rolling_5d_lines(rolling_5d or []))
    etf_leaders = rank_deduplicated_theme_etfs(quotes, min_amt_yi=1.0, top_n=3)
    if etf_leaders:
        etf_txt = "、".join(f"[{r['theme']}]`{r['symbol']}`({r['pct']:+.2f}%/{r['amt_yi']:.0f}亿)" for r in etf_leaders)
        lines.append(f"- **去重主题 ETF 主航道**：{etf_txt}")
    if wind_vanes:
        vane_parts = []
        for v in wind_vanes:
            leaders_txt = "+".join(f"{x['name']}(封{x['fund_yi']:.1f}亿)" for x in v["leaders"][:2])
            vane_parts.append(f"[{v['theme']}] {leaders_txt} 👉 锚定 `{v['etf_anchor']}` 及同主线 >=8亿中军")
        lines.append(f"- 🌡️ **前排一字风向标温度计（看高做低·不排一字板）**：{'；'.join(vane_parts)}")
    if lhb["inst_buy"]:
        txt = "、".join(f"`{r['code'][:6]}`{r['name']}({r['inst_yi']:+.2f}亿)" for r in lhb["inst_buy"][:4])
        lines.append(f"- 🟢 **机构专用大额净买（验证主线长钱成色，非一日游）**：{txt}")
    if lhb["inst_sell"]:
        txt = "、".join(
            f"`{r['code'][:6]}`{r['name']}({r['inst_yi']:+.2f}亿{'⚠️拉高暗出' if r['pct'] >= 9.5 else ''})"
            for r in lhb["inst_sell"][:4]
        )
        lines.append(f"- 🔴 **机构逢高暗出排雷黑名单（已从观察池剔除）**：{txt}")
    lines.extend(_format_deep_v_lines(deep_v))
    from fuyao_radar_bridge import format_evening_fuyao_lines

    lines.extend(format_evening_fuyao_lines(lhb))
    return lines


def _build_step2_wave_audit(date_iso: str, alert_log_path: Path) -> list[str]:
    lines = ["**2️⃣ 今日执行复核（波段筹码健康度 · 戒除盘中频繁乱动）**"]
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


def _resolve_active_mainline_sectors(
    quotes: dict[str, dict[str, Any]],
    wind_vanes: list[dict[str, Any]] | None,
) -> set[str]:
    """Derive active sub-sectors strictly from today's top theme ETFs and wind-vane thermometers."""
    themes = {r["theme"] for r in rank_deduplicated_theme_etfs(quotes, min_amt_yi=1.0, top_n=3) if r["pct"] >= 1.5}
    themes.update(str(v.get("theme") or "") for v in (wind_vanes or []) if v.get("theme"))
    kc = compute_quote_metrics(quotes.get("588200.SH") or {})
    if kc and kc["pct"] >= 2.0 and kc["amt_yi"] >= 4.0:
        themes.add("半导体/芯片")
    secs: set[str] = set()
    for th in themes:
        grp = _THEME_TO_MAINLINE_GROUP.get(th)
        if grp:
            secs.update(MAINLINE_SUPER_GROUPS.get(grp, set()))
    return secs


def _build_step3_holdings_wave_plan(
    holdings: dict[str, dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
) -> list[str]:
    slot_n = len(holdings)
    lines = [
        "**3️⃣ 在手持仓明日波段防守与移动保本剧本**",
        f"- 🧭 **仓位与做T铁律**：总持仓严控 `<= 3 只`（当前 **{slot_n}/3** 仓），"
        "贴分时均线放量拉升途中绝不手痒瞎做T卖飞，仅极端远离均线滞涨回落时高抛。",
    ]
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
        if stop > 0 and last < stop:
            lines.append(
                f"- **`{sym}` {m['name']}**：收 **{last:{fmt}} ({m['pct']:+.2f}%)** | 浮盈 **{pnl_pct:+.2f}%** | "
                f"处理：⚠️现价低于原止损 **{stop:{fmt}}**（被套老仓严禁补仓摊平，借反弹滞涨破均线优先减亏腾笼换入 L2+L3 底座票）。"
            )
            continue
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


def _pick_step4_etf_lines(
    quotes: dict[str, dict[str, Any]],
    holdings: dict[str, dict[str, Any]],
    capital: tuple[float, float | None] | None,
    vane_themes: set[str],
    vane_etf_codes: set[str],
) -> list[str]:
    etf_rows: list[tuple[tuple[int, float], str, str]] = []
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
        th_key = _ETF_THEME_NAME_MAP.get(sym, sym)
        vane_hit = sym in vane_etf_codes or th_key in vane_themes
        vane_tag = " 🌡️风向标共振" if vane_hit else ""
        etf_rows.append(
            (
                (int(vane_hit), m["pct"] * 10 + min(m["amt_yi"], 100.0) * 0.1),
                th_key,
                f"- 🅰️ **`{sym}` {m['name']}**{vane_tag}（收 `{last:.3f}/{m['pct']:+.2f}%` 额{m['amt_yi']:.0f}亿）："
                f"回踩建议买入区间 **`{buy_lo:.3f}~{buy_hi:.3f}`** | 🛑-3%止损 **{stop_px:.3f}**"
                + (f" | {sz}" if sz else ""),
            )
        )
    etf_rows.sort(key=lambda x: x[0], reverse=True)
    picked: list[str] = []
    seen_themes: set[str] = set()
    for _, th_key, line in etf_rows:
        if th_key in seen_themes:
            continue
        seen_themes.add(th_key)
        picked.append(line)
        if len(picked) >= 2:
            break
    return picked or ["- 🅰️ 暂聚焦现有主线宽基回踩承接，明日再看 `09:50` 主航道扩散度。"]


def _pick_step4_chip_base_stocks(
    quotes: dict[str, dict[str, Any]],
    holdings: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    watch_symbols: list[str],
    sell_blacklist: set[str],
    capital: tuple[float, float | None] | None,
    vane_themes: set[str],
    active_sectors: set[str],
) -> list[str]:
    if not active_sectors:
        return ["- 🅱️ 今日无明确领涨主线赛道共振，个股不硬凑冷门票，仅盯宽基或握现金。"]
    watch_set = {w[:6] for w in watch_symbols}
    stock_rows: list[tuple[tuple[int, int, int, float], str]] = []
    for sym, q in quotes.items():
        code6 = sym[:6]
        if is_etf(sym) or sym in holdings or code6 in sell_blacklist:
            continue
        if code6.startswith(("000001", "399", "000688", "000852")) and sym in CORE_INDICES:
            continue
        meta = l2_map.get(code6) or {}
        sec = str(meta.get("sector") or "")
        if sec not in active_sectors:
            continue
        tier = wyckoff_chip_base_tier(meta)
        if tier == 0:
            continue
        m = compute_quote_metrics(q)
        scale = board_limit_scale(sym)
        if not m or not _passes_board_liquidity(sym, m["amt_yi"], 2.0):
            continue
        if not (2.0 <= m["pct"] <= (8.5 if scale == 1.0 else (13.0 if scale == 2.0 else 18.0))):
            continue
        if not is_intraday_chip_healthy(q, m["last"], m["prev_close"], m["vwap"]):
            continue
        last = m["last"]
        buy_lo, buy_hi = last * 0.986, last * 0.998
        stop_pct = board_stop_pct(sym)
        stop_px = last * (1.0 - stop_pct / 100.0)
        sz = format_order_sizing_plan(sym, buy_lo, buy_hi, stop_px, capital, tier="CORE_STOCK")
        theme_hit = (
            sec in vane_themes
            or _SUBSECTOR_TO_MAINLINE.get(sec, "") in vane_themes
            or ("算力" in vane_themes and sec in ("软件服务", "IT设备", "通信设备"))
            or ("AI应用/软件" in vane_themes and sec in ("软件服务", "IT设备", "互联网", "文化传媒"))
            or ("半导体/芯片" in vane_themes and sec in ("半导体", "元器件"))
        )
        chans = "+".join(str(c).replace("通道", "").replace("蓄势", "") for c in (meta.get("channels") or [])[:2])
        chans = chans or str(meta.get("shadow_lane") or "L2")
        rps_v = float(meta.get("rps") or 0.0)
        base_lbl = meta.get("funnel_tag") or ("🔥L2+L3底座" if tier == 2 else "🧱L2底座")
        tag = f"{'⭐自选·' if code6 in watch_set else ''}{base_lbl}·{chans}·RPS{rps_v:.0f}"
        vane_badge = " 🌡️风向标共振" if theme_hit else ""
        oh_tag = format_overhead_supply_tag(meta, last)
        oh_badge = f" {oh_tag}" if oh_tag else ""
        stock_rows.append(
            (
                (tier, int(code6 in watch_set), int(theme_hit), m["amt_yi"]),
                f"- 🅱️ **[{tag}] `{sym}` {meta.get('name') or m['name']}**{vane_badge}{oh_badge}（收 `{last:.2f}/{m['pct']:+.2f}%` 额{m['amt_yi']:.1f}亿）："
                f"禁追高开>2.5%，建议买入区间 **`{buy_lo:.2f}~{buy_hi:.2f}`** | 🛑-{stop_pct:g}%止损 **{stop_px:.2f}**"
                + (f" | {sz}" if sz else ""),
            )
        )
    stock_rows.sort(reverse=True)
    return [r[1] for r in stock_rows[:3]] or ["- 🅱️ 当前主线内暂无未高企的 L2+L3 回踩个股，优先聚焦上方主线 ETF 承接。"]


def _build_step4_mainline_pullbacks(
    quotes: dict[str, dict[str, Any]],
    holdings: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    watch_symbols: list[str],
    sell_blacklist: set[str],
    capital: tuple[float, float | None] | None,
    wind_vanes: list[dict[str, Any]] | None = None,
) -> list[str]:
    lines = ["**4️⃣ 明日主线 ETF & 主线内 L2+L3 筹码底座备选（三轴正交 · 防A杀不凑冷门）**"]
    vane_themes = {str(v.get("theme") or "") for v in (wind_vanes or [])}
    vane_etf_codes = {
        code.strip() for v in (wind_vanes or []) for code in str(v.get("etf_anchor") or "").split("/") if code.strip()
    }
    active_sectors = _resolve_active_mainline_sectors(quotes, wind_vanes)
    lines.extend(_pick_step4_etf_lines(quotes, holdings, capital, vane_themes, vane_etf_codes))
    lines.extend(
        _pick_step4_chip_base_stocks(
            quotes, holdings, l2_map, watch_symbols, sell_blacklist, capital, vane_themes, active_sectors
        )
    )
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
    rolling_5d: list[dict[str, Any]] | None = None,
    wind_vanes: list[dict[str, Any]] | None = None,
    deep_v: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Assemble the pure 4-step mainline & institutional-flow evening battle card."""
    title = f"🧭【18:05 主线验钞与明日波段计划】{date_iso} 机构主线+容量低吸"
    resolved_dv = analyze_deep_v_rebounds(quotes, l2_map) if deep_v is None else deep_v
    sections = [
        *_build_step1_mainline_and_inst(
            quotes, lhb, state, date_iso, rolling_5d=rolling_5d, wind_vanes=wind_vanes, deep_v=resolved_dv
        ),
        "",
        *_build_step2_wave_audit(date_iso, alert_log_path),
        "",
        *_build_step3_holdings_wave_plan(holdings, quotes),
        "",
        *_build_step4_mainline_pullbacks(
            quotes,
            holdings,
            l2_map,
            watch_symbols,
            lhb["sell_blacklist"],
            capital,
            wind_vanes=wind_vanes,
        ),
    ]
    return title, "\n".join(sections)


def _collect_target_symbols(
    holdings: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    watch_symbols: list[str],
) -> list[str]:
    syms = [*CORE_INDICES, *holdings.keys(), *watch_symbols, *CORE_ETFS, *(s for _, s, _ in THEME_ETF_UNIVERSE)]
    tiered: list[tuple[int, int, str]] = []
    for code6, meta in l2_map.items():
        tier = wyckoff_chip_base_tier(meta)
        if tier > 0:
            tiered.append((-tier, -int(meta.get("streak_days") or 0), code6))
    tiered.sort()
    for _, _, code6 in tiered:
        prefix = (
            "SH"
            if code6.startswith(("60", "68"))
            else ("BJ" if code6.startswith(("92", "83", "87", "88", "43")) else "SZ")
        )
        syms.append(f"{code6}.{prefix}")
        if len(syms) >= 240:
            break
    return list(dict.fromkeys(syms))


def fetch_evening_market_quotes(
    date_ymd: str,
    holdings: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    watch_symbols: list[str],
) -> dict[str, dict[str, Any]]:
    """Fetch full-universe closing OHLC quotes (TickFlow primary, Sina fallback for target subset)."""
    quotes: dict[str, dict[str, Any]] = {}
    tf_key = os.environ.get("TICKFLOW_API_KEY", "").strip()
    if tf_key and date_ymd == cn_today().strftime("%Y%m%d"):
        try:
            from integrations.tickflow_client import TickFlowClient

            quotes.update(TickFlowClient(api_key=tf_key).get_quotes(universes=["CN_Equity_A", "CN_ETF", "CN_Index"]))
        except Exception:
            pass
    missing = [s for s in _collect_target_symbols(holdings, l2_map, watch_symbols) if s not in quotes]
    if missing:
        quotes.update(fetch_sina_ohlc_batch(missing))
    return quotes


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
    quotes = fetch_evening_market_quotes(date_ymd, holdings, l2_map, args.watch)
    lhb = fetch_dragon_tiger_summary(date_ymd)
    rolling_5d = fetch_rolling_5d_tape(date_ymd)
    wind_vanes = fetch_sector_wind_vanes(date_ymd)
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
        rolling_5d=rolling_5d,
        wind_vanes=wind_vanes,
    )
    open_id = "" if args.dry_run else resolve_lark_open_id(args.user_id)
    msg_id = send_feishu_tiered_alert(title, body, level="L1", user_open_id=open_id, dry_run=args.dry_run)
    print(f"Mainline evening planner dispatched: date={date_iso} msg_id={msg_id}")


if __name__ == "__main__":
    main()
