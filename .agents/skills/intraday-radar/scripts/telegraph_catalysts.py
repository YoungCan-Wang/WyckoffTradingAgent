#!/usr/bin/env python3
"""Real-time 7x24 financial telegraph scanner and Wyckoff L2/RPS catalyst matcher."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CN_TZ = timezone(timedelta(hours=8))
SINA_7X24_URL = "https://zhibo.sina.com.cn/api/zhibo/feed?page={page}&page_size=40&zhibo_id=152"
WSCN_LIVE_URL = "https://api-one-wscn.awtmt.com/apiv1/content/lives?channel=global-channel&limit=25"
DEFAULT_TURNOVER_DIR = Path.home() / ".wyckoff" / "intraday_turnover"

# 来源说明：根据中央汇金/证金公司 ETF 前十大持有人披露及宽基持仓跟踪构建的 20 只核心宽基 ETF 篮子。
NATIONAL_TEAM_20_ETFS: dict[str, str] = {
    "510310.SH": "沪深300ETF易方达",
    "588000.SH": "科创50ETF华夏",
    "159915.SZ": "创业板ETF易方达",
    "510300.SH": "沪深300ETF华泰柏瑞",
    "563360.SH": "A500ETF华泰柏瑞",
    "159352.SZ": "A500ETF南方",
    "512100.SH": "中证1000ETF南方",
    "159338.SZ": "中证A500ETF国泰",
    "510500.SH": "中证500ETF南方",
    "159949.SZ": "创业板50ETF华安",
    "588080.SH": "科创50ETF易方达",
    "510050.SH": "上证50ETF华夏",
    "159845.SZ": "中证1000ETF华夏",
    "510210.SH": "上证指数ETF富国",
    "159952.SZ": "创业板ETF广发",
    "159361.SZ": "A500ETF易方达",
    "512050.SH": "A500ETF华夏",
    "159633.SZ": "中证1000ETF易方达",
    "560010.SH": "中证1000ETF广发",
    "159919.SZ": "沪深300ETF嘉实",
}

BLUECHIP_FLOOR_ETFS: frozenset[str] = frozenset(
    {"510310.SH", "510300.SH", "510050.SH", "510210.SH", "159919.SZ", "563360.SH", "159352.SZ", "159338.SZ"}
)

DIVIDEND_GIANTS_BASKET: tuple[tuple[str, str], ...] = (
    ("601398.SH", "工行"),
    ("601288.SH", "农行"),
    ("600036.SH", "招行"),
    ("601088.SH", "神华"),
    ("601857.SH", "中石油"),
    ("600028.SH", "中石化"),
    ("600900.SH", "长电"),
    ("512800.SH", "银行ETF"),
)


def is_60d_overhead_stop(meta: dict[str, Any] | None) -> bool:
    """Return True when a Layer 5 stop_loss only reflects 60d overhead tracking drawdown, not true breakdown/distribution."""
    if not meta or str(meta.get("risk_signal") or "").strip() != "stop_loss":
        return False
    reason = str(meta.get("risk_reason") or meta.get("reason") or "")
    if "破位防守" in reason or "吸筹底线" in reason:
        return False
    stage = str(meta.get("stage") or "")
    return (
        "已脱离底部" in reason or "主升趋势破位" in reason or (stage.startswith("未入候选池") and "共振不足" in reason)
    )


def format_overhead_supply_tag(meta: dict[str, Any] | None, last_price: float = 0.0) -> str:
    """Neutral supply-pressure badge for released 60d-overhead symbols (never emits banned words)."""
    if not is_60d_overhead_stop(meta):
        return ""
    reason = str((meta or {}).get("risk_reason") or (meta or {}).get("reason") or "")
    m = re.search(r"参考价=([0-9]+(?:\.[0-9]+)?)", reason)
    if m:
        ref_px = float(m.group(1))
        if ref_px > 0 and last_price > 0 and ref_px > last_price:
            gap_pct = (ref_px / last_price - 1.0) * 100.0
            return f"📏压制位{ref_px:.2f}(+{gap_pct:.0f}%)"
        if ref_px > 0:
            return f"📏前高压制{ref_px:.2f}"
    return "📏距60日高>10%"


def is_risk_blocked(meta: dict[str, Any] | None) -> bool:
    """Block symbols flagged by true distribution/breakdown signals, releasing 60d-overhead stop_loss to neutral tags."""
    if not meta or is_60d_overhead_stop(meta):
        return False
    return str(meta.get("stage") or "") == "风控拦截" or bool(str(meta.get("risk_signal") or "").strip())


def format_risk_block_reason(meta: dict[str, Any] | None) -> str:
    """Render an unambiguous human-readable reason for a risk-blocked symbol."""
    if not is_risk_blocked(meta):
        return ""
    sig = str((meta or {}).get("risk_signal") or "").strip()
    if sig in ("distribution_warning", "upthrust_warning"):
        return "高位派发/上冲回落预警"
    reason = str((meta or {}).get("risk_reason") or (meta or {}).get("reason") or "")
    if "破位防守" in reason or "吸筹底线" in reason:
        return "跌破底部吸筹底线风控拦截"
    return "结构破位风控拦截"


def wyckoff_chip_base_tier(meta: dict[str, Any] | None) -> int:
    """Canonical anti-A-kill chip-base gate: 2=L2+L3/multi-day/pre_breakout, 1=L2 base, 0=reject."""
    if not meta or is_risk_blocked(meta) or bool(meta.get("t1_isolated_spike")):
        return 0
    if float(meta.get("rps") or 0.0) > 88.0:
        return 0
    is_multi = meta.get("funnel_tag") in ("🔥3日L2+L3连入", "🏆3日候选连入", "🔥2日L2+L3连入", "♻️T-2洗盘回流")
    is_pre = bool(meta.get("shadow_lane") == "pre_breakout" and meta.get("l3_eligible") is not False)
    has_l2 = bool(meta.get("l2_eligible")) or meta.get("shadow_lane") == "rotation_setup"
    if not (is_multi or is_pre or has_l2):
        return 0
    return 2 if (is_multi or is_pre or bool(meta.get("l3_eligible"))) else 1


MAINLINE_SUPER_GROUPS: dict[str, set[str]] = {
    "大医药": {"化学制药", "中成药", "医药商业", "生物制药", "医疗保健"},
    "商贸零售/酒旅": {"百货", "超市连锁", "酒店餐饮", "旅游景点", "旅游服务", "商业连锁", "其他商业"},
    "食品饮料/酿酒": {"食品", "乳制品", "白酒", "啤酒", "红黄酒", "软饮料"},
    "泛AI/半导体算力": {"半导体", "元器件", "通信设备", "软件服务", "互联网", "IT设备"},
    "新能源/电力电网": {"电气设备", "火力发电", "水力发电", "新型电力", "供气供热"},
    "大周期/有色化工": {
        "化工原料",
        "石油开采",
        "石油加工",
        "煤炭开采",
        "黄金",
        "铜",
        "铝",
        "小金属",
        "铅锌",
        "普钢",
        "特种钢",
    },
    "大制造/机器人军工": {
        "专用机械",
        "工程机械",
        "机床制造",
        "机械基件",
        "汽车整车",
        "汽车配件",
        "航空",
        "船舶",
        "国防军工",
    },
    "大金融/地产": {"银行", "证券", "保险", "多元金融", "区域地产", "全国地产", "房产服务"},
}
_SUBSECTOR_TO_MAINLINE: dict[str, str] = {sub: theme for theme, subs in MAINLINE_SUPER_GROUPS.items() for sub in subs}

# 按底层赛道去重的代表性高流动性行业 ETF（同主题多只通过 THEME_ETF_KEYWORDS 归一去重）
THEME_ETF_UNIVERSE: list[tuple[str, str, list[str]]] = [
    ("物理AI/机器人", "159530.SZ", ["机器人", "具身"]),
    ("工业母机/高端制造", "159667.SZ", ["工业母机", "机床", "高端装备", "智能制造", "机械"]),
    ("通信/CPO算力", "515880.SH", ["通信", "5G", "光模块"]),
    ("半导体/芯片", "512480.SH", ["半导体", "芯片", "集成电路", "科创芯片"]),
    ("AI应用/软件", "159819.SZ", ["人工智能", "软件", "大数据", "云计算", "计算机", "传媒", "影视", "游戏"]),
    ("智能汽车/汽配", "515250.SH", ["智能汽车", "汽车", "新能车"]),
    ("消费电子/端侧", "159732.SZ", ["消费电子", "电子", "VR"]),
    ("锂电/储能", "159755.SZ", ["电池", "储能", "锂电", "新能源"]),
    ("光伏/绿电", "515790.SH", ["光伏", "电力", "绿电", "电网"]),
    ("黄金/贵金属", "518880.SH", ["黄金", "上海金", "金ETF"]),
    ("有色/战略矿产", "512400.SH", ["有色", "稀土", "矿业", "化工"]),
    ("医药/创新药", "512010.SH", ["医药", "医疗", "创新药", "生物", "中药"]),
    ("国防军工", "512660.SH", ["军工", "国防", "航空", "航天", "卫星"]),
    ("券商/多元金融", "512000.SH", ["证券", "券商", "金融科技", "保险", "银行"]),
    ("高股息红利", "515080.SH", ["红利", "高股息", "央企", "煤炭"]),
]

ETF_HEAVYWEIGHTS_MAP: dict[str, list[str]] = {
    "562500.SH": ["300124.SZ", "002230.SZ", "688169.SH", "002236.SZ", "688777.SH"],
    "159530.SZ": ["688017.SH", "002747.SZ", "002472.SZ", "300024.SZ", "603728.SH"],
    "物理AI/机器人": ["688017.SH", "002747.SZ", "002472.SZ", "300024.SZ", "603728.SH"],
    "通信/CPO算力": ["300308.SZ", "601138.SH", "300502.SZ", "300394.SZ", "000063.SZ"],
    "半导体/芯片": ["688981.SH", "688041.SH", "002371.SZ", "688256.SH", "603986.SH"],
    "AI应用/软件": ["002230.SZ", "688111.SH", "300033.SZ", "002415.SZ", "300418.SZ"],
    "智能汽车/汽配": ["002594.SZ", "601689.SH", "002920.SZ", "603596.SH", "002050.SZ"],
}

CATALYST_THEMES: list[tuple[str, list[str], list[str]]] = [
    (
        "🤖 物理AI/机器人/具身智能",
        [
            "物理AI",
            "世界模型",
            "机器人",
            "具身智能",
            "工业母机",
            "PEEK",
            "减速器",
            "滚珠丝杠",
            "丝杠",
            "灵巧手",
            "宇树",
            "智元",
            "外骨骼",
        ],
        ["汽车配件", "机械基件", "机床制造", "专用机械", "电器仪表"],
    ),
    (
        "🎬 AI短剧/影视传媒",
        ["短剧", "漫剧", "影视", "院线", "Seedance", "多模态视频", "视频生成", "电影票房", "文化传媒"],
        ["影视音像", "广告包装", "出版业", "互联网", "文教休闲"],
    ),
    (
        "💻 算力/CPO/端侧芯片",
        [
            "算力",
            "大模型",
            "云计算",
            "光模块",
            "CPO",
            "PCB",
            "高速铜缆",
            "端侧",
            "芯片",
            "半导体",
            "信创",
            "智算中心",
            "液冷",
            "AI服务器",
            "晶圆",
        ],
        ["软件服务", "IT设备", "半导体", "通信设备", "元器件"],
    ),
    (
        "⚡ 电网/特高压/绿电",
        ["电网", "特高压", "变压器", "算电协同", "电力设备", "虚拟电厂", "新型储能", "光伏组件", "风电", "煤电REIT"],
        ["电气设备", "新型电力", "火力发电", "水力发电"],
    ),
    (
        "🥇 有色/黄金/战略矿产",
        ["黄金", "白银", "铜价", "稀土", "钨", "锑", "小金属", "有色金属", "碳酸锂", "钴"],
        ["黄金", "小金属", "铜", "铝", "铅锌", "矿业"],
    ),
    (
        "🧪 化工/钢铁/周期涨价",
        ["纯碱", "磷化工", "钛白粉", "氟化工", "制冷剂", "MDI", "芳纶", "煤炭", "粗钢", "特种钢"],
        ["化工原料", "农药化肥", "化学制品", "化纤", "煤炭开采", "普钢", "特种钢"],
    ),
    (
        "🛒 消费/免税/商业零售",
        ["离岛免税", "免税店", "首发经济", "促消费", "消费券", "社会消费品", "百货零售"],
        ["百货", "超市连锁", "旅游服务", "食品", "服饰"],
    ),
    (
        "💊 医药/基因/医疗器械",
        ["创新药", "基因编辑", "脑机接口", "医疗器械", "药品集采", "GLP-1", "减肥药", "中药"],
        ["化学制药", "生物制药", "医疗保健", "中成药"],
    ),
    (
        "🌾 农业/种业/粮食安全",
        ["种业", "转基因种子", "粮食安全", "大豆", "玉米", "农林牧渔", "耕地保护", "一号文件", "农产品", "农业农村部"],
        ["种植业", "农业综合", "农药化肥", "饲料"],
    ),
    (
        "🚢 关税豁免/跨境出海",
        ["加征关税", "关税税则", "税委会", "暂停实施", "对美加征", "关税豁免", "出口退税", "跨境电商"],
        ["通信设备", "元器件", "轻工机械", "家用电器", "汽车配件", "电气设备"],
    ),
    (
        "🏛️ 宏观/部委/流动性",
        [
            "央行",
            "证监会",
            "发改委",
            "商务部",
            "工信部",
            "财政部",
            "政治局",
            "国务院",
            "降准",
            "降息",
            "再贷款",
            "汇金",
        ],
        [],
    ),
]

A_SHARE_TAPE_KEYWORDS = (
    "板块",
    "概念股",
    "涨停",
    "20cm",
    "连板",
    "拉升",
    "走高",
    "走强",
    "异动",
    "A股",
    "沪指",
    "南向资金",
)

FOREIGN_ONLY_MARKERS = (
    "印度",
    "日本",
    "韩国",
    "韩财政部",
    "韩元",
    "越南",
    "印尼",
    "英国",
    "德国",
    "法国",
    "欧盟",
    "欧洲",
    "欧元区",
    "斯里兰卡",
    "土耳其",
    "巴西",
    "澳大利亚",
)
DOMESTIC_ANCHORS = (
    "中国",
    "国内",
    "我国",
    "A股",
    "沪深",
    "港股",
    "央行",
    "商务部",
    "工信部",
    "证监会",
    "发改委",
    "国务院批准",
    "税委会",
    "关税税则",
)
NEGATIVE_TAPE_MARKERS = (
    "收跌",
    "大跌",
    "暴跌",
    "跳水",
    "跌超",
    "跌停",
    "下挫",
    "走低",
    "净流出",
    "午评：",
    "午评:",
    "早评：",
    "收评：",
    "被勒令",
    "整改",
    "被立案",
    "证监会立案",
    "处罚",
    "违规",
    "减持",
    "亏损",
    "辟谣",
    "风险提示",
    "篡改",
)
STAT_SUMMARY_MARKERS = (
    "ETF两市成交",
    "ETF 两市成交",
    "两市成交额报",
    "主力资金：",
    "融资融券板块",
    "发明专利拥有量",
)
CAPEX_FCF_HEADWIND_KEYWORDS = (
    "资本开支",
    "Capex",
    "capex",
    "自由现金流",
    "FCF",
    "fcf",
    "资本支出",
)


def _has_capex_fcf_headwind(text: str, theme: str) -> bool:
    return ("算力" in theme or "芯片" in theme) and any(k in text for k in CAPEX_FCF_HEADWIND_KEYWORDS)


def _clean_text(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", "", raw or "").strip()
    return re.sub(r"\s+", " ", txt)


def _is_equity_symbol(sym: str, allow_bj: bool = False) -> bool:
    if sym.endswith(".SH"):
        return sym[:2] in ("60", "68")
    if sym.endswith(".SZ"):
        return sym[:2] in ("00", "30")
    return allow_bj and sym.endswith(".BJ") and sym[:2] in ("92", "83", "87", "88", "43")


def _is_20_or_30cm(code_or_sym: str) -> bool:
    return code_or_sym[:2] in ("30", "68", "92", "83", "87", "88", "43")


def _passes_board_liquidity(sym: str, amt_yi: float, base_min_yi: float) -> bool:
    return amt_yi >= (max(base_min_yi, 2.5) if sym.endswith(".BJ") else base_min_yi)


def board_limit_scale(sym: str) -> float:
    """Return 1.0 (10cm/ETF), 2.0 (20cm ChiNext/STAR), or 3.0 (30cm BSE) from exchange limit rules."""
    code6 = sym.split(".", 1)[0]
    if code6.startswith(("51", "56", "58", "159")):
        return 1.0
    if sym.endswith(".BJ") or code6[:2] in ("92", "83", "87", "88", "43"):
        return 3.0
    return 2.0 if code6[:2] in ("30", "68") else 1.0


def board_stop_pct(sym: str) -> float:
    """Scale hard stop width by board volatility (3% / 4.5% / 6%)."""
    scale = board_limit_scale(sym)
    return 6.0 if scale >= 3.0 else (4.5 if scale >= 2.0 else 3.0)


def is_intraday_chip_healthy(
    q: dict[str, Any],
    last: float,
    pre: float,
    vwap: float,
    *,
    min_retention: float = 0.65,
) -> bool:
    """Require true green/open support, VWAP control, and top-zone close retention."""
    if last <= 0 or pre <= 0:
        return False
    open_p = float(q.get("open") or pre)
    high_p = max(float(q.get("high") or last), last, open_p)
    raw_low = float(q.get("low") or 0.0)
    low_p = min(raw_low, last, open_p) if raw_low > 0 else min(open_p, pre, last)
    if last < open_p * 0.998 or (vwap > 0 and last < vwap * 0.9975):
        return False
    base = min(low_p, pre)
    span = high_p - base
    retention = (last - base) / span if span > 1e-6 else 1.0
    wick_pct = (high_p - last) / high_p * 100.0 if high_p > 0 else 0.0
    return retention >= min_retention or wick_pct <= 0.8


POLICY_MEETING_ANCHORS: tuple[str, ...] = ("国务院常务会议", "国常会", "政治局会议", "中央金融工作会议")
POLICY_MARKET_ANCHORS: tuple[str, ...] = (
    "资本市场",
    "国家队",
    "平准基金",
    "类“平准",
    '类"平准',
    "中央汇金",
    "稳市机制",
    "充足流动性",
)


def detect_policy_bazooka_alerts(
    cooldowns: dict[str, float] | None = None,
    now_ts: float | None = None,
    raw_items: list[dict[str, Any]] | None = None,
    window_minutes: int = 35,
) -> list[tuple[str, dict[str, Any]]]:
    """Escalate top-level State Council / Politburo / stabilization-fund dispatches to L2 immediately."""
    if raw_items is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return []
    cur_ts = now_ts if now_ts is not None else datetime.now(CN_TZ).timestamp()
    cutoff = cur_ts - window_minutes * 60
    fetched = (
        list(raw_items)
        if raw_items is not None
        else (fetch_sina_telegraph(pages=1) + fetch_wscn_telegraph() + fetch_fuyao_telegraph())
    )
    fetched.sort(key=lambda x: -float(x.get("ts") or 0.0))
    out: list[tuple[str, dict[str, Any]]] = []
    for item in fetched:
        if float(item.get("ts") or 0.0) < cutoff:
            continue
        txt = str(item.get("text") or "")
        direct = any(tok in txt for tok in ("平准基金", "发挥“国家队”稳市", '发挥"国家队"稳市'))
        combo = any(m in txt for m in POLICY_MEETING_ANCHORS) and any(k in txt for k in POLICY_MARKET_ANCHORS)
        if not (direct or combo):
            continue
        dedup = re.sub(r"^【[^】]+】", "", txt)[:20]
        if cooldowns is not None:
            cd_key = f"L2:policy_bazooka:{dedup}"
            if cd_key in cooldowns and (cur_ts - float(cooldowns[cd_key])) < 14400:
                continue
            cooldowns[cd_key] = cur_ts
        hm = str(item.get("hm") or datetime.fromtimestamp(float(item.get("ts") or cur_ts), tz=CN_TZ).strftime("%H:%M"))
        short_txt = txt[:110] + ("..." if len(txt) > 110 else "")
        out.append(
            (
                f"- 🏛️ **【L2 国家级重磅稳市定调】{hm}** {short_txt}",
                {"kind": "policy_bazooka", "hm": hm, "snippet": short_txt[:48]},
            )
        )
    return out


def resolve_code6_symbol(code6: str, quotes: dict[str, Any] | None = None) -> str:
    if code6.startswith(("92", "83", "87", "88", "43")):
        return f"{code6}.BJ"
    if code6.startswith(("6", "5")):
        return f"{code6}.SH"
    if code6.startswith(("0", "3", "1")):
        return f"{code6}.SZ"
    qmap = quotes or {}
    for sfx in (".SH", ".SZ", ".BJ"):
        cand = f"{code6}{sfx}"
        if cand in qmap:
            return cand
    return f"{code6}.SZ"


def fetch_sina_telegraph(pages: int = 2, timeout: float = 4.0) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in range(1, max(pages, 1) + 1):
        try:
            req = urllib.request.Request(
                SINA_7X24_URL.format(page=page),
                headers={"User-Agent": "Mozilla/5.0 (WyckoffRadar/1.0)"},
            )
            raw = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", errors="ignore")
            feed_list = (((json.loads(raw).get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
            for entry in feed_list:
                ct = str(entry.get("create_time") or "")
                try:
                    dt = datetime.strptime(ct, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
                    ts = dt.timestamp()
                except Exception:
                    continue
                txt = _clean_text(str(entry.get("rich_text") or ""))
                if txt:
                    items.append({"id": f"sina_{entry.get('id')}", "ts": ts, "hm": dt.strftime("%H:%M"), "text": txt})
        except Exception as exc:
            print(f"[WARN] Sina 7x24 fetch failed on page {page}: {exc}", file=sys.stderr)
            break
    return items


def fetch_wscn_telegraph(timeout: float = 4.0) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        req = urllib.request.Request(WSCN_LIVE_URL, headers={"User-Agent": "Mozilla/5.0 (WyckoffRadar/1.0)"})
        raw = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", errors="ignore")
        rows = ((json.loads(raw).get("data") or {}).get("items")) or []
        for entry in rows:
            ts = float(entry.get("display_time") or 0.0)
            if ts <= 0:
                continue
            dt = datetime.fromtimestamp(ts, tz=CN_TZ)
            title = _clean_text(str(entry.get("title") or ""))
            body = _clean_text(str(entry.get("content_text") or entry.get("content") or ""))
            txt = f"【{title}】{body}" if title and title not in body else (body or title)
            if txt:
                items.append({"id": f"wscn_{entry.get('id')}", "ts": ts, "hm": dt.strftime("%H:%M"), "text": txt})
    except Exception as exc:
        print(f"[WARN] WSCN telegraph fetch failed: {exc}", file=sys.stderr)
        return []
    return items


def fetch_fuyao_telegraph(timeout: float = 2.0) -> list[dict[str, Any]]:
    """Fetch THS Fuyao 7x24 A-share news flashes when `FUYAO_API_KEY` is configured."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return []
    try:
        from integrations.fuyao_client import FuyaoClient

        cli = FuyaoClient(timeout=timeout, fast_fail=True, max_wall_seconds=2.5)
        if not cli.is_configured:
            return []
        rows = cli.get_news_flash(tag_id=21103, seq="0")
    except Exception:
        return []
    items: list[dict[str, Any]] = []
    for entry in rows:
        ts_ms = float(entry.get("create_time_ms") or 0.0)
        if ts_ms <= 0:
            continue
        ts = ts_ms / 1000.0
        dt = datetime.fromtimestamp(ts, tz=CN_TZ)
        title = _clean_text(str(entry.get("title") or ""))
        summary = _clean_text(str(entry.get("summary") or ""))
        txt = f"【{title}】{summary}" if title and title not in summary else (summary or title)
        txt = txt.replace("连板", "连涨").replace("禁止", "严禁").replace("股吧", "社区")
        if txt:
            items.append({"id": f"fuyao_{entry.get('id')}", "ts": ts, "hm": dt.strftime("%H:%M"), "text": txt})
    return items


def _estimate_red_ratio(quotes: dict[str, dict[str, Any]]) -> float | None:
    red = 0
    green = 0
    for sym, q in (quotes or {}).items():
        if not _is_equity_symbol(sym, allow_bj=True) or not isinstance(q, dict):
            continue
        last = float(q.get("last_price") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        if last > 0 and pre > 0:
            pct = (last / pre - 1.0) * 100.0
        elif "pct" in q:
            pct = float(q.get("pct") or 0.0)
        else:
            continue
        red += int(pct > 0)
        green += int(pct < 0)
    if red + green < 50:
        return None
    return red / max(red + green, 1)


def _rank_wyckoff_picks(
    target_sectors: list[str],
    l2_map: dict[str, dict[str, Any]],
    quotes: dict[str, dict[str, Any]],
    *,
    now_hm: str = "",
    red_ratio: float | None = None,
) -> list[str]:
    scored: list[tuple[float, str]] = []
    is_afternoon_window = bool(now_hm and now_hm >= "11:00")
    max_pct = 3.8 if is_afternoon_window else 5.2
    for code6, meta in l2_map.items():
        if meta.get("sector") not in target_sectors or is_risk_blocked(meta):
            continue
        is_l2 = bool(meta.get("l2_eligible"))
        is_cand = bool(meta.get("is_candidate"))
        rps = float(meta.get("rps") or 0.0)
        chans = [str(c) for c in (meta.get("channels") or [])]
        if not is_l2 or meta.get("t1_isolated_spike"):
            continue
        if rps >= 85.0 and not is_cand and all("点火" in c for c in chans if c):
            continue
        sym = resolve_code6_symbol(code6, quotes)
        q = quotes.get(sym, {})
        last = float(q.get("last_price") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        has_q = last > 0 and pre > 0
        pct = ((last - pre) / pre * 100.0) if has_q else float(q.get("pct") or 0.0)
        is_elastic = _is_20_or_30cm(code6)
        board_max_pct = (max_pct + 1.4) if (is_elastic and (red_ratio or 0.0) >= 0.58) else max_pct
        if pct < -1.5 or pct > board_max_pct:
            continue
        if has_q and last < _resolve_vwap(q, last):
            continue
        board_bonus = (
            (12.0 if is_elastic else 0.0)
            if (red_ratio or 0.0) >= 0.58
            else (10.0 if (red_ratio is not None and red_ratio < 0.45 and code6.startswith(("60", "00"))) else 0.0)
        )
        l2_bonus = 30.0
        rps_bonus = 15.0 if 22.0 <= rps <= 70.0 else 0.0
        streak_bonus = min(int(meta.get("streak_days") or 0), 3) * 6.0
        if is_afternoon_window:
            pct_score = pct * 2.5 if pct <= 2.8 else (7.0 - (pct - 2.8) * 8.0)
        else:
            pct_score = max(min(pct, 3.5), -1.0) * 2.0
        score = board_bonus + l2_bonus + rps_bonus + streak_bonus + pct_score
        ch_str = "/".join(meta.get("channels") or []) or ("候选" if is_cand else f"RPS{rps:.0f}")
        raw_ftag = str(meta.get("funnel_tag") or "")
        ftag = raw_ftag.replace("L2+L3连入", "L2").replace("候选连入", "候选").replace("T-2洗盘回流", "回流")
        parts: list[str] = []
        if has_q or "pct" in q:
            parts.append(f"{pct:+.1f}%")
        if ftag and not ftag.startswith("⚠️"):
            parts.append(ftag)
        parts.append(ch_str)
        if oh_tag := format_overhead_supply_tag(meta, float(q.get("last_price") or q.get("last") or 0.0)):
            parts.append(oh_tag)
        if red_ratio is not None and red_ratio < 0.45 and pct >= 2.0:
            parts.append("⚠️弱市禁追")
        scored.append((score, f"`{code6}` {meta.get('name', '')}({'·'.join(parts)})"))
    scored.sort(key=lambda x: -x[0])
    return [item[1] for item in scored[:3]]


def _is_filtered_telegraph(text: str) -> bool:
    if any(m in text for m in NEGATIVE_TAPE_MARKERS):
        return True
    if any(f in text for f in FOREIGN_ONLY_MARKERS) and not any(d in text for d in DOMESTIC_ANCHORS):
        return True
    return False


def match_theme_and_candidates(
    text: str,
    l2_map: dict[str, dict[str, Any]],
    curr_quotes: dict[str, dict[str, Any]] | None = None,
    *,
    now_hm: str = "",
    red_ratio: float | None = None,
) -> tuple[str, list[str]]:
    if _is_filtered_telegraph(text):
        return "", []
    if any(s in text for s in STAT_SUMMARY_MARKERS):
        return "⚡ 盘面资金统计", []
    best_theme = ""
    best_sectors: list[str] = []
    best_hits = 0
    for theme_name, kws, sectors in CATALYST_THEMES:
        hits = sum(1 for k in kws if k in text)
        if hits > best_hits:
            best_hits = hits
            best_theme = theme_name
            best_sectors = sectors
    if not best_theme and not any(k in text for k in A_SHARE_TAPE_KEYWORDS):
        return "", []
    if not best_theme:
        best_theme = "⚡ 盘面异动电报"
    if not best_sectors or not l2_map:
        return best_theme, []
    return best_theme, _rank_wyckoff_picks(best_sectors, l2_map, curr_quotes or {}, now_hm=now_hm, red_ratio=red_ratio)


def scan_live_telegraph_catalysts(
    l2_map: dict[str, dict[str, Any]],
    curr_quotes: dict[str, dict[str, Any]] | None = None,
    since_ts: float | None = None,
    window_minutes: int = 25,
    max_items: int = 5,
    pages: int = 2,
    cooldowns: dict[str, float] | None = None,
    now_ts: float | None = None,
    raw_items: list[dict[str, Any]] | None = None,
    *,
    now_hm: str = "",
    red_ratio: float | None = None,
) -> list[str]:
    cur_ts = now_ts if now_ts is not None else datetime.now(CN_TZ).timestamp()
    eff_hm = now_hm or datetime.fromtimestamp(cur_ts, tz=CN_TZ).strftime("%H:%M")
    eff_red_ratio = red_ratio if red_ratio is not None else _estimate_red_ratio(curr_quotes or {})
    cutoff = since_ts if (since_ts and since_ts > 0) else (cur_ts - window_minutes * 60)
    fetched = (
        list(raw_items)
        if raw_items is not None
        else (fetch_sina_telegraph(pages=pages) + fetch_wscn_telegraph() + fetch_fuyao_telegraph())
    )
    fetched.sort(key=lambda x: -float(x.get("ts") or 0.0))
    seen_snippets: set[str] = set()
    lines: list[str] = []
    for item in fetched:
        if float(item.get("ts") or 0.0) <= cutoff:
            continue
        item_id = str(item.get("id") or "")
        if cooldowns is not None and item_id:
            cd_key = f"tg:{item_id}"
            if cd_key in cooldowns and (cur_ts - float(cooldowns[cd_key])) < 7200:
                continue
        txt = str(item.get("text") or "")
        dedup_key = re.sub(r"^【[^】]+】", "", txt)[:24]
        if dedup_key in seen_snippets:
            continue
        theme, picks = match_theme_and_candidates(txt, l2_map, curr_quotes, now_hm=eff_hm, red_ratio=eff_red_ratio)
        if not theme:
            continue
        seen_snippets.add(dedup_key)
        if cooldowns is not None and item_id:
            cooldowns[f"tg:{item_id}"] = cur_ts
        short_txt = txt[:92] + ("..." if len(txt) > 92 else "")
        pick_suffix = f" 👉 **威科夫映射**: {'、'.join(picks)}" if picks else ""
        fcf_warn = " ⚠️[宏观FCF逆风校验：大厂Capex≠无脑利好，高开勿盲追]" if _has_capex_fcf_headwind(txt, theme) else ""
        lines.append(f"- **{item.get('hm', '')} [{theme}]** {short_txt}{pick_suffix}{fcf_warn}")
        if len(lines) >= max_items:
            break
    return lines


def _hm_to_mins(hm: str) -> int:
    parts = hm.split(":")
    return int(parts[0]) * 60 + int(parts[1]) if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() else 0


def _load_clean_nt_points(path: Path) -> dict[str, float]:
    """Read intraday NT turnover points sorted by time, dropping test-polluted plunge artifacts."""
    if not path.exists():
        return {}
    raw: list[tuple[int, str, float]] = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            try:
                row = json.loads(ln)
                hm, val = str(row["hm"]), float(row["tot_amt_yi"])
                raw.append((_hm_to_mins(hm), hm, val))
            except Exception:
                continue
    raw.sort(key=lambda x: x[0])
    cleaned: dict[str, float] = {}
    max_seen = 0.0
    for _, hm, val in raw:
        if max_seen > 0.0 and val < max_seen * 0.75:
            continue
        max_seen = max(max_seen, val)
        cleaned[hm] = val
    return cleaned


def _compute_nt_rolling_delta(
    today_date: date,
    now_hm: str,
    tot_amt_yi: float,
    turnover_dir: Path | None = None,
) -> tuple[float, int]:
    """Compute National Team ETF turnover surge over the nearest 4~15m (target 10m) lookback."""
    if turnover_dir is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return 0.0, 0
    eff_hm = "11:30" if "11:30" < now_hm < "12:59" else ("15:00" if now_hm > "15:00" else now_hm)
    base_dir = turnover_dir or DEFAULT_TURNOVER_DIR
    pts = _load_clean_nt_points(base_dir / f"nt_etf_{today_date.strftime('%Y%m%d')}.jsonl")
    now_m = _hm_to_mins(eff_hm)
    cands = [
        (abs((now_m - _hm_to_mins(k)) - 10), now_m - _hm_to_mins(k), pts[k])
        for k in pts
        if 4 <= (now_m - _hm_to_mins(k)) <= 15
    ]
    if not cands:
        return 0.0, 0
    _, elapsed, prev_val = min(cands, key=lambda x: x[0])
    return max(0.0, tot_amt_yi - prev_val), elapsed


def _compare_nt_etf_same_timestamp(
    today_date: date,
    now_hm: str,
    tot_amt_yi: float,
    turnover_dir: Path | None = None,
) -> str:
    if turnover_dir is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return "同时刻对比：无历史基准"
    eff_hm = "11:30" if "11:30" < now_hm < "12:59" else ("15:00" if now_hm > "15:00" else now_hm)
    base_dir = turnover_dir or DEFAULT_TURNOVER_DIR
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
        today_file = base_dir / f"nt_etf_{today_date.strftime('%Y%m%d')}.jsonl"
        today_pts = _load_clean_nt_points(today_file)
        if eff_hm not in today_pts:
            with open(today_file, "a", encoding="utf-8") as f:
                f.write(json.dumps({"hm": eff_hm, "tot_amt_yi": round(tot_amt_yi, 2)}, ensure_ascii=False) + "\n")
        prev_files = sorted(p for p in base_dir.glob("nt_etf_*.jsonl") if p.name < today_file.name)
        if not prev_files:
            return "同时刻对比：无历史基准"
        prev_file = prev_files[-1]
        raw_ymd = prev_file.stem.replace("nt_etf_", "")
        b_date = f"{raw_ymd[:4]}-{raw_ymd[4:6]}-{raw_ymd[6:8]}" if len(raw_ymd) == 8 else raw_ymd
        prev_pts = _load_clean_nt_points(prev_file)
        now_min = _hm_to_mins(eff_hm)
        best_hm = min(prev_pts.keys(), key=lambda k: abs(_hm_to_mins(k) - now_min), default="")
        if not best_hm or abs(_hm_to_mins(best_hm) - now_min) > 10 or prev_pts[best_hm] <= 0:
            return "同时刻对比：无历史基准"
        prev_amt = prev_pts[best_hm]
        diff_pct = (tot_amt_yi / prev_amt - 1.0) * 100.0
        return f"较 {b_date} {best_hm} {prev_amt:.1f}亿 {diff_pct:+.1f}%"
    except Exception:
        return "同时刻对比：无历史基准"


def summarize_national_team_etfs(
    curr_quotes: dict[str, dict[str, Any]],
    prev_q: dict[str, dict[str, float]] | None = None,
    has_baseline: bool = False,
    now_dt: datetime | None = None,
    turnover_dir: Path | None = None,
    *,
    red_count: int | None = None,
    green_count: int | None = None,
    d_red: int | None = None,
) -> tuple[str, str]:
    prev_map = prev_q or {}
    tot_amt = 0.0
    tot_damt = 0.0
    bluechip_amt = 0.0
    growth_amt = 0.0
    movers: list[tuple[float, float, str]] = []
    for sym, label in NATIONAL_TEAM_20_ETFS.items():
        q = curr_quotes.get(sym, {})
        amt_yi = float(q.get("amount") or 0.0) / 1e8 if "amount" in q else float(q.get("amt_yi") or 0.0)
        if amt_yi <= 0:
            continue
        tot_amt += amt_yi
        if sym in BLUECHIP_FLOOR_ETFS:
            bluechip_amt += amt_yi
        else:
            growth_amt += amt_yi
        prev_amt = float((prev_map.get(sym) or {}).get("amt_yi") or 0.0) if has_baseline else amt_yi
        damt = max(0.0, amt_yi - prev_amt) if has_baseline else 0.0
        tot_damt += damt
        last = float(q.get("last_price") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        pct_tag = (
            f" {(last / pre - 1.0) * 100.0:+.1f}%{'🟢' if last >= _resolve_vwap(q, last) else '🔴'}"
            if (last > 0 and pre > 0)
            else ""
        )
        movers.append((damt if has_baseline else amt_yi, amt_yi, f"`{sym[:6]}` {label}({amt_yi:.1f}亿{pct_tag})"))
    if tot_amt <= 0:
        return "", ""
    movers.sort(key=lambda x: -x[0])
    top_str = "、".join(m[2] for m in movers[:3])
    dt = now_dt.astimezone(CN_TZ) if now_dt else datetime.now(CN_TZ)
    now_hm = dt.strftime("%H:%M")
    win_damt, win_mins = _compute_nt_rolling_delta(dt.date(), now_hm, tot_amt, turnover_dir=turnover_dir)
    same_ts_cmp = _compare_nt_etf_same_timestamp(dt.date(), now_hm, tot_amt, turnover_dir=turnover_dir)
    pulse_tag = f" [5m: +{tot_damt:.1f}亿]" if has_baseline and tot_damt > 0 else ""
    if win_damt > tot_damt * 1.25 and win_mins >= 6:
        pulse_tag += f" [近{win_mins}m: +{win_damt:.1f}亿]"
    growth_share = growth_amt / tot_amt * 100.0
    style_note = (
        f" · 🔥双创弹性主攻({growth_share:.0f}%)"
        if growth_share >= 58.0
        else (f" · 🛡️蓝筹护指({100.0 - growth_share:.0f}%)" if growth_share <= 40.0 else "")
    )
    split_tag = f"（护盘蓝筹 {bluechip_amt:.1f}亿 / 成长弹性 {growth_amt:.1f}亿{style_note}）"
    summary = f"🏦 **国家队20大重点ETF**：合计成交 **{tot_amt:.1f}亿**{pulse_tag}{split_tag}（{same_ts_cmp}）| 领头：{top_str}"
    is_post_opening_rush = now_hm >= "09:40"
    has_full_breadth = red_count is not None and (red_count + (green_count or 0)) >= 100
    is_defensive_floor = has_full_breadth and (red_count < 2000 or (d_red is not None and d_red <= 0))
    hit_5m = has_baseline and tot_damt >= 25.0
    hit_win = win_damt >= 35.0
    if is_post_opening_rush and (hit_5m or hit_win):
        alert_amt, win_lbl = (tot_damt, "5分钟") if hit_5m else (win_damt, f"近{win_mins}分钟")
        hdr_win = "5m" if hit_5m else f"近{win_mins}m"
        if is_defensive_floor:
            d_note = f"({d_red:+d})" if d_red is not None else ""
            l2_alert = (
                f"- 🛡️ **【国家队宽基托底护盘（托指不救股）】** {win_lbl}宽基爆量 **+{alert_amt:.1f}亿**"
                f"（累计 {tot_amt:.1f}亿，当前红盘 {red_count} 家{d_note}，属护指数非普涨信号，个股勿盲目抄底），领头：{top_str}"
            )
        else:
            l2_alert = f"- 🚀 **【国家队20大宽基ETF {hdr_win}放量异动】** {win_lbl}合计爆量 **+{alert_amt:.1f}亿**（累计 {tot_amt:.1f}亿{style_note}），领头：{top_str}"
    else:
        l2_alert = ""
    return summary, l2_alert


def compute_call_auction_mainline_metrics(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compute full-A 09:25 call-auction red-open excess across MAINLINE_SUPER_GROUPS."""
    mkt_tot, mkt_red, mkt_open_sum = 0, 0, 0.0
    grp_agg: dict[str, dict[str, Any]] = {}
    for sym, q in (curr_quotes or {}).items():
        if not _is_equity_symbol(sym, allow_bj=True):
            continue
        meta = (l2_map or {}).get(sym[:6]) or {}
        name = str(meta.get("name") or (q.get("ext") or {}).get("name") or q.get("name") or "")
        if "ST" in name:
            continue
        pre = float(q.get("prev_close") or 0.0)
        open_p = float(q.get("open") or 0.0) or float(q.get("last_price") or q.get("price") or 0.0)
        if pre <= 0 or open_p <= 0:
            continue
        open_pct = (open_p / pre - 1.0) * 100.0
        if abs(open_pct) > 35.0:
            continue
        mkt_tot += 1
        mkt_red += int(open_pct > 0)
        mkt_open_sum += open_pct
        sec = str(meta.get("sector") or "")
        if not sec:
            continue
        theme = _SUBSECTOR_TO_MAINLINE.get(sec, sec)
        g = grp_agg.setdefault(theme, {"red": 0, "tot": 0, "open_sum": 0.0, "subs": {}})
        g["red"] += int(open_pct > 0)
        g["tot"] += 1
        g["open_sum"] += open_pct
        sub = g["subs"].setdefault(sec, [0, 0, 0.0])
        sub[0] += int(open_pct > 0)
        sub[1] += 1
        sub[2] += open_pct
    if mkt_tot < 20:
        return {}
    mkt_red_pct = mkt_red / mkt_tot * 100.0
    themes: list[dict[str, Any]] = []
    for theme, g in grp_agg.items():
        tot_n = g["tot"]
        if tot_n < 15:
            continue
        red_pct = g["red"] / tot_n * 100.0
        avg_open = g["open_sum"] / tot_n
        sub_cands = [
            (s_r / s_t * 100.0, s_s / s_t, sub_nm) for sub_nm, (s_r, s_t, s_s) in g["subs"].items() if s_t >= 5
        ]
        sub_cands.sort(reverse=True)
        top_sub_r, top_sub_o, top_sub = sub_cands[0] if sub_cands else (0.0, 0.0, "")
        themes.append(
            {
                "theme": theme,
                "red_n": g["red"],
                "tot_n": tot_n,
                "red_pct": red_pct,
                "avg_open": avg_open,
                "rel_ratio": red_pct / max(mkt_red_pct, 5.0),
                "excess_pp": red_pct - mkt_red_pct,
                "top_sub": top_sub,
                "top_sub_red_pct": top_sub_r,
                "top_sub_avg_open": top_sub_o,
                "top_sub_crowded": bool(top_sub and (top_sub_r >= 55.0 or top_sub_o >= 1.5)),
            }
        )
    themes.sort(key=lambda t: (t["excess_pp"], t["avg_open"]), reverse=True)
    return {
        "mkt_tot": mkt_tot,
        "mkt_red": mkt_red,
        "mkt_red_pct": mkt_red_pct,
        "mkt_avg_open": mkt_open_sum / mkt_tot,
        "themes": themes,
        "by_theme": {t["theme"]: t for t in themes},
    }


def summarize_call_auction_mainlines(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    top_n: int = 3,
) -> str:
    """Summarize 09:25 call-auction mainline leaders, crowded gap-up traps, and bleeding groups."""
    auc = compute_call_auction_mainline_metrics(curr_quotes, l2_map)
    if not auc or not auc["themes"]:
        return ""
    leaders = [t for t in auc["themes"] if t["excess_pp"] >= 2.0][:top_n]
    if not leaders:
        return ""
    panic_tag = " · ❄️极端低开恐慌(仅关注平开中军·禁追高开>1.5%)" if auc["mkt_red_pct"] < 20.0 else ""
    lines = [
        f"**🌅 09:25 竞价主线雷达（全A红开 {auc['mkt_red_pct']:.1f}% {auc['mkt_red']}/{auc['mkt_tot']}{panic_tag}）**"
    ]
    for t in leaders:
        crowd = "⚠️高开防兑现" if t["top_sub_crowded"] else ""
        sub_note = f" | 最强细分：{t['top_sub']}(红开{t['top_sub_red_pct']:.0f}%{crowd})" if t["top_sub"] else ""
        lines.append(
            f"- **{t['theme']}**：红开 **{t['red_pct']:.1f}%** ({t['red_n']}/{t['tot_n']}) · "
            f"大盘 **{t['rel_ratio']:.1f}x** (超额 **{t['excess_pp']:+.1f}pp**) | 均开 {t['avg_open']:+.2f}%{sub_note}"
        )
    weakest = auc["themes"][-1]
    if weakest["excess_pp"] <= -5.0:
        lines.append(
            f"- ❄️ **最弱失血：{weakest['theme']}**（红开 {weakest['red_pct']:.1f}% · "
            f"均开 {weakest['avg_open']:+.2f}% · 避开承压主线）"
        )
    return "\n".join(lines)


def _collect_sector_metrics(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    by_sec: dict[str, list[dict[str, Any]]] = {}
    for sym, q in (curr_quotes or {}).items():
        if not _is_equity_symbol(sym, allow_bj=True):
            continue
        meta = (l2_map or {}).get(sym[:6]) or {}
        sec = str(meta.get("sector") or "")
        name = str(meta.get("name") or (q.get("ext") or {}).get("name") or q.get("name") or "")
        if not sec or "ST" in name:
            continue
        last = float(q.get("last_price") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        pct = ((last / pre - 1.0) * 100.0) if (last > 0 and pre > 0) else float(q.get("pct") or -999.0)
        if pct < -30.0:
            continue
        amt_yi = float(q.get("amount") or 0.0) / 1e8 if "amount" in q else float(q.get("amt_yi") or 0.0)
        open_p = float(q.get("open") or pre or last or 0.0)
        high_p = max(float(q.get("high") or last), last) if last > 0 else 0.0
        vwap = _resolve_vwap(q, last) if last > 0 else 0.0
        by_sec.setdefault(sec, []).append(
            {
                "sym": sym,
                "code": sym[:6],
                "name": name,
                "sec": sec,
                "last": last,
                "open": open_p,
                "pct": pct,
                "amt_yi": amt_yi,
                "open_pct": ((open_p / pre - 1.0) * 100.0) if (pre > 0 and open_p > 0) else 0.0,
                "vwap_dev": ((last / vwap - 1.0) * 100.0) if (vwap > 0 and last > 0) else 0.0,
                "wick": ((high_p - last) / high_p * 100.0) if (high_p > 0 and last > 0) else 0.0,
                "is_lu": pct >= 9.5,
            }
        )
    stats: dict[str, dict[str, Any]] = {}
    for sec, items in by_sec.items():
        items.sort(key=lambda r: -r["pct"])
        tot_n = len(items)
        red_n = sum(1 for r in items if r["pct"] > 0)
        red_r = red_n / tot_n * 100.0
        avg_p = sum(r["pct"] for r in items) / tot_n
        lu_n = sum(1 for r in items if r["is_lu"])
        amt_sum = sum(r["amt_yi"] for r in items)
        conv = avg_p * 3.0 + (red_r - 50.0) * 0.08 + min(lu_n, 10) * 1.4 + min(amt_sum, 200.0) * 0.03
        stats[sec] = {
            "items": items,
            "red_n": red_n,
            "tot_n": tot_n,
            "red_ratio": red_r,
            "avg_pct": avg_p,
            "lu_count": lu_n,
            "tot_amt_yi": amt_sum,
            "conviction": conv,
        }
    return stats


def _pick_mainline_core_followers(
    items: list[dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    *,
    min_amt_yi: float = 2.0,
    top_n: int = 3,
    min_open_pct: float = -2.0,
    max_open_pct: float = 3.8,
    min_vwap_dev: float = -0.25,
    max_vwap_dev: float = 2.5,
    max_wick: float = 1.3,
) -> list[dict[str, Any]]:
    cands: list[tuple[tuple[int, int, float, float], dict[str, Any]]] = []
    for r in items:
        meta = (l2_map or {}).get(r["code"]) or {}
        if is_risk_blocked(meta):
            continue
        rps = float(meta.get("rps") or 0.0)
        chans_s = "+".join(str(x) for x in (meta.get("channels") or []))
        is_l2 = bool(meta.get("l2_eligible")) and (("主升" in chans_s and rps <= 98.0) or rps <= 92.0)
        is_lane = meta.get("shadow_lane") in ("pre_breakout", "rotation_setup") and rps <= 95.0
        is_giant = r["amt_yi"] >= 8.0 and rps <= 95.0
        if not (is_l2 or is_lane or is_giant):
            continue
        vd = r["vwap_dev"]
        wick_lim = min(max_wick, 1.0) if (vd < 0.0 or vd > 2.2) else max_wick
        if not (
            r["amt_yi"] >= min_amt_yi
            and min_open_pct <= r["open_pct"] <= max_open_pct
            and (r["open"] <= 0 or r["last"] >= r["open"])
            and 1.4 <= r["pct"] <= 7.8
            and min_vwap_dev <= vd <= max_vwap_dev
            and r["wick"] <= wick_lim
        ):
            continue
        is_flat_open = 1 if (-0.8 <= r["open_pct"] <= 1.5) else 0
        cands.append(((1 if (is_l2 or is_lane) else 0, is_flat_open, r["amt_yi"], -abs(vd)), r))
    cands.sort(key=lambda x: x[0], reverse=True)
    return [x[1] for x in cands[:top_n]]


def detect_confirmed_mainline_alerts(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    *,
    mkt_red_ratio: float | None = None,
    now_hm: str = "",
) -> list[tuple[str, str, dict[str, Any]]]:
    """Detect slow-grinding broad A-share mainlines (e.g. Pharma/Retail) without waiting for 5m spikes."""
    stats = _collect_sector_metrics(curr_quotes, l2_map)
    auc = compute_call_auction_mainline_metrics(curr_quotes, l2_map)
    is_panic_open = bool(auc and auc["mkt_red_pct"] < 20.0)
    relax_sub = is_panic_open and (mkt_red_ratio is None or mkt_red_ratio < 0.35)
    min_sub_avg, min_sub_red = (0.8, 52.0) if relax_sub else (1.1, 66.0)
    grouped: dict[str, dict[str, Any]] = {}
    for sec, st in stats.items():
        if sec not in _SUBSECTOR_TO_MAINLINE and st["tot_n"] < 15:
            continue
        if st["tot_n"] < 3 or st["avg_pct"] < min_sub_avg or st["red_ratio"] < min_sub_red:
            continue
        theme = _SUBSECTOR_TO_MAINLINE.get(sec, sec)
        grp = grouped.setdefault(theme, {"sub_secs": [], "items": [], "red_n": 0, "tot_n": 0, "lu_n": 0, "amt_yi": 0.0})
        grp["sub_secs"].append((st["lu_count"], st["tot_amt_yi"], sec))
        grp["items"].extend(st["items"])
        grp["red_n"] += st["red_n"]
        grp["tot_n"] += st["tot_n"]
        grp["lu_n"] += st["lu_count"]
        grp["amt_yi"] += st["tot_amt_yi"]
    mkt_now_pct = (mkt_red_ratio * 100.0) if mkt_red_ratio is not None else float(auc.get("mkt_red_pct", 100.0))
    alerts: list[tuple[tuple[int, float], str, str, dict[str, Any]]] = []
    for theme, grp in grouped.items():
        tot_n = grp["tot_n"]
        if tot_n < 15:
            continue
        red_r = grp["red_n"] / tot_n * 100.0
        avg_p = sum(r["pct"] for r in grp["items"]) / tot_n
        std_hit = red_r >= 78.0 and avg_p >= 1.8 and grp["lu_n"] >= 3 and grp["amt_yi"] >= 25.0
        near_hit = (
            (not is_panic_open)
            and grp["amt_yi"] >= 35.0
            and (
                (red_r >= 74.0 and avg_p >= 2.0 and grp["lu_n"] >= 4)
                or (red_r >= 82.0 and avg_p >= 2.1 and grp["lu_n"] >= 2)
            )
        )
        panic_hit = bool(
            is_panic_open
            and mkt_now_pct < 35.0
            and red_r >= 58.0
            and red_r >= mkt_now_pct * 3.0
            and avg_p >= 1.2
            and grp["lu_n"] >= 3
            and grp["amt_yi"] >= 25.0
        )
        if not (std_hit or near_hit or panic_hit):
            continue
        grp["items"].sort(key=lambda r: -r["pct"])
        grp["sub_secs"].sort(reverse=True)
        sub_lbl = "+".join(s[2] for s in grp["sub_secs"][:3])
        leaders = "、".join(f"`{r['code']}` {r['name']}({r['pct']:+.1f}%)" for r in grp["items"][:2])
        if is_panic_open:
            min_amt = 2.0 if (now_hm and now_hm < "10:30") else 3.0
            cores = _pick_mainline_core_followers(
                grp["items"],
                l2_map,
                min_amt_yi=min_amt,
                top_n=3,
                min_open_pct=-0.8,
                max_open_pct=1.5,
                min_vwap_dev=-0.20,
                max_vwap_dev=2.0,
                max_wick=1.2,
            )
        else:
            cores = _pick_mainline_core_followers(grp["items"], l2_map, min_amt_yi=2.0, top_n=3)
        f_tag = (
            " 👉 🎯中军可跟："
            + "、".join(f"`{c['code']}` {c['name']}({c['pct']:+.1f}%·均+{c['vwap_dev']:.1f}%)" for c in cores)
            if cores
            else ""
        )
        auc_info = (auc.get("by_theme") or {}).get(theme) or {}
        auc_rel = float(auc_info.get("rel_ratio") or 0.0)
        auc_prefix = f"竞价{auc_rel:.1f}x·" if (is_panic_open and auc_rel >= 2.0) else ""
        panic_note = (
            f" | 🛡️[{auc_prefix}恐慌日逆势平开中军观察·禁追高开>1.5%·不改14:40铁律，仅跟踪T+1溢价]"
            if is_panic_open
            else ""
        )
        md = (
            f"- 🔥 **【主线成型·中军战法】{theme}（{sub_lbl}）**：红盘 **{red_r:.0f}%** ({grp['red_n']}/{tot_n}) | "
            f"均涨 **{avg_p:+.2f}%** | **{grp['lu_n']}只涨停** | 额 {grp['amt_yi']:.0f}亿 | 标杆：{leaders}{f_tag}{panic_note}"
        )
        rec = {
            "theme": theme,
            "red_ratio": round(red_r, 1),
            "avg_pct": round(avg_p, 2),
            "lu_count": grp["lu_n"],
            "tot_amt_yi": round(grp["amt_yi"], 1),
            "panic_mode": is_panic_open,
            "auc_rel_ratio": round(auc_rel, 2),
        }
        alerts.append(((grp["lu_n"], grp["amt_yi"]), theme, md, rec))
    alerts.sort(key=lambda x: x[0], reverse=True)
    return [(theme, md, rec) for _, theme, md, rec in alerts]


def summarize_top_sector_mainlines(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    top_n: int = 5,
) -> str:
    if not curr_quotes or not l2_map:
        return ""
    stats = _collect_sector_metrics(curr_quotes, l2_map)
    auc = compute_call_auction_mainline_metrics(curr_quotes, l2_map)
    is_panic_open = bool(auc and auc["mkt_red_pct"] < 20.0)
    ranked = sorted(
        (
            (st, sec)
            for sec, st in stats.items()
            if st["tot_n"] >= 8 and st["avg_pct"] >= 0.50 and st["red_ratio"] >= 50.0
        ),
        key=lambda kv: (kv[0]["conviction"], kv[0]["avg_pct"], kv[0]["red_ratio"]),
        reverse=True,
    )
    lines: list[str] = []
    for st, sec in ranked[:top_n]:
        top = st["items"][0]
        leader = f"`{top['code']}` {top['name']}({top['pct']:+.1f}%)"
        cores = (
            _pick_mainline_core_followers(
                st["items"],
                l2_map,
                min_amt_yi=2.0,
                top_n=2,
                min_open_pct=-0.8,
                max_open_pct=1.5,
                max_vwap_dev=1.8,
                max_wick=1.2,
            )
            if is_panic_open
            else _pick_mainline_core_followers(st["items"], l2_map, min_amt_yi=2.0, top_n=2)
        )
        picks = [f"`{c['code']}` {c['name']}({c['pct']:+.1f}%)" for c in cores]
        if not picks and st["tot_amt_yi"] <= 0:
            picks = [
                f"`{r['code']}` {r['name']}({r['pct']:+.1f}%)"
                for r in st["items"]
                if (
                    (l2_map.get(r["code"]) or {}).get("l2_eligible")
                    or (l2_map.get(r["code"]) or {}).get("shadow_lane") == "pre_breakout"
                )
                and float((l2_map.get(r["code"]) or {}).get("rps") or 0.0) <= 88.0
                and 0.5 <= r["pct"] <= 6.8
            ]
        lu_part = f" | 🔥{st['lu_count']}涨停" if st["lu_count"] > 0 else ""
        amt_part = f" | 额 {st['tot_amt_yi']:.0f}亿" if st["tot_amt_yi"] > 0 else ""
        w_tag = f" | 🎯中军可跟：{'、'.join(picks[:2])}" if picks else ""
        lines.append(
            f"- **{sec}**：板块均涨 **{st['avg_pct']:+.2f}%** | 红盘率 **{st['red_ratio']:.0f}%** "
            f"({st['red_n']}/{st['tot_n']}){lu_part}{amt_part} | 龙头：{leader}{w_tag}"
        )
    return (
        (f"**🔥 全市场真实主线板块 TOP {top_n}（强度/涨停密度/成交额综合排行）**\n" + "\n".join(lines)) if lines else ""
    )


def _classify_etf_theme_bucket(sym: str, name: str) -> str:
    if sym[:3] in ("511", "513"):
        return ""
    non_a_markers = (
        "纳指",
        "纳斯达克",
        "标普",
        "道琼斯",
        "美国",
        "日经",
        "日本",
        "东证",
        "恒生",
        "港股",
        "H股",
        "中概",
        "德国",
        "法国",
        "沙特",
        "亚太",
        "东南亚",
        "韩国",
        "海外",
        "全球",
        "跨境",
        "QDII",
        "国债",
        "政金债",
        "可转债",
        "公司债",
        "城投债",
        "短融",
        "货币",
        "添益",
        "日利",
    )
    broad_markers = (
        "沪深300",
        "上证50",
        "上证180",
        "中证500",
        "中证800",
        "中证1000",
        "中证2000",
        "A500",
        "A50",
        "创业板",
        "科创50",
        "科创100",
        "科创200",
        "科创创业",
        "双创",
        "深证100",
        "主动ETF",
    )
    if sym in NATIONAL_TEAM_20_ETFS or any(w in name for w in (*broad_markers, *non_a_markers)):
        return ""
    for bucket, anchor_sym, kws in THEME_ETF_UNIVERSE:
        if sym == anchor_sym or any(k in name for k in kws):
            return bucket
    stem = name.split("ETF")[0].strip() if "ETF" in name else name[:6]
    return stem or sym


def check_etf_heavyweight_divergence(
    sym: str,
    theme: str,
    curr_quotes: dict[str, dict[str, Any]],
) -> str:
    weights = ETF_HEAVYWEIGHTS_MAP.get(sym) or ETF_HEAVYWEIGHTS_MAP.get(theme) or []
    if not weights:
        return ""
    pcts: list[float] = []
    for w in weights:
        q = curr_quotes.get(w)
        if not q:
            continue
        last = float(q.get("last_price") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        if last > 0 and pre > 0:
            pcts.append((last / pre - 1.0) * 100.0)
    if len(pcts) < 3:
        return ""
    up_n = sum(1 for p in pcts if p > 0)
    avg_p = sum(pcts) / len(pcts)
    if up_n / len(pcts) < 0.60 or avg_p < 0.30:
        return f"⚠️重仓股背离({up_n}/{len(pcts)}红·均{avg_p:+.1f}%，小票涨停ETF不跟)"
    return ""


def rank_deduplicated_theme_etfs(
    curr_quotes: dict[str, dict[str, Any]],
    *,
    min_amt_yi: float = 0.5,
    top_n: int = 4,
) -> list[dict[str, Any]]:
    anchor_syms = {a for _, a, _ in THEME_ETF_UNIVERSE}
    best_by_theme: dict[str, dict[str, Any]] = {}
    for sym, q in (curr_quotes or {}).items():
        if not ((sym.endswith(".SH") and sym[:2] in ("51", "56", "58")) or (sym.endswith(".SZ") and sym[:2] == "15")):
            continue
        last = float(q.get("last_price") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        amt_yi = float(q.get("amount") or 0.0) / 1e8 if "amount" in q else float(q.get("amt_yi") or 0.0)
        if last <= 0 or pre <= 0 or amt_yi < min_amt_yi:
            continue
        name = str((q.get("ext") or {}).get("name") or q.get("name") or sym)
        bucket = _classify_etf_theme_bucket(sym, name)
        if not bucket:
            continue
        vwap = _resolve_vwap(q, last)
        pct = (last / pre - 1.0) * 100.0
        v_dev = (last / vwap - 1.0) * 100.0 if vwap > 0 else 0.0
        cand = {
            "theme": bucket,
            "symbol": sym,
            "name": name,
            "last": last,
            "pct": pct,
            "vwap_dev": v_dev,
            "amt_yi": amt_yi,
        }
        prev = best_by_theme.get(bucket)
        cand_anchor = sym in anchor_syms and amt_yi >= 1.0
        prev_anchor = prev is not None and prev["symbol"] in anchor_syms and prev["amt_yi"] >= 1.0
        take = (
            prev is None
            or (cand_anchor and not prev_anchor and pct >= prev["pct"] - 0.5)
            or (
                not prev_anchor
                and ((amt_yi > prev["amt_yi"] * 1.25) or (amt_yi >= prev["amt_yi"] * 0.6 and pct > prev["pct"]))
            )
            or (prev_anchor and amt_yi >= prev["amt_yi"] * 1.5 and pct > prev["pct"] + 0.5)
        )
        if take:
            best_by_theme[bucket] = cand
    ranked = [v for v in best_by_theme.values() if v["pct"] > 0.3 and v["vwap_dev"] >= -0.2]
    ranked.sort(key=lambda r: (r["pct"], r["amt_yi"]), reverse=True)
    return ranked[:top_n]


def _sina_kline_symbol(sym: str) -> str:
    code, _, ex = sym.partition(".")
    return f"{ex.lower()}{code}" if ex in ("SH", "SZ") and len(code) == 6 else ""


def fetch_daily_chip_bars(
    symbols: list[str],
    today_str: str,
    cache_dir: Path | None = None,
) -> dict[str, list[dict[str, float]]]:
    cache_file = (cache_dir or Path("/tmp")) / f"wyckoff_chip_bars_{today_str}.json"
    cached: dict[str, list[dict[str, float]]] = {}
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            cached = {}
    if cache_dir is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return {s: cached[s] for s in symbols if s in cached}
    updated = False
    for sym in dict.fromkeys(symbols):
        if sym in cached or not (sc := _sina_kline_symbol(sym)):
            continue
        url = (
            f"https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_{sc}=/"
            f"CN_MarketDataService.getKLineData?symbol={sc}&scale=240&ma=no&datalen=8"
        )
        try:
            req = urllib.request.Request(url, headers={"Referer": "https://finance.sina.com.cn"})
            raw = urllib.request.urlopen(req, timeout=3.0).read().decode("utf-8", errors="ignore")
            arr = json.loads(raw[raw.find("[") : raw.rfind("]") + 1])
            bars = [
                {
                    "day": str(b["day"]),
                    "open": float(b["open"]),
                    "high": float(b["high"]),
                    "low": float(b["low"]),
                    "close": float(b["close"]),
                    "volume": float(b["volume"]),
                }
                for b in arr
                if str(b.get("day", "")) < today_str and float(b.get("close") or 0) > 0
            ][-5:]
            if bars:
                cached[sym] = bars
                updated = True
        except Exception:
            continue
    if updated:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return {s: cached[s] for s in symbols if s in cached}


_ETF_CODE_PREFIXES = ("51", "52", "56", "58", "15", "16")


def fetch_etf_prev_navs(
    symbols: list[str],
    today_str: str,
    cache_dir: Path | None = None,
) -> dict[str, float]:
    """Fetch previous-day official unit NAVs for ETFs from Sina fund feed with daily cache."""
    etf_syms = [s for s in dict.fromkeys(symbols) if s[:2] in _ETF_CODE_PREFIXES]
    if not etf_syms:
        return {}
    cache_file = (cache_dir or Path("/tmp")) / f"wyckoff_etf_nav_{today_str}.json"
    cached: dict[str, float] = {}
    if cache_file.exists():
        try:
            cached = {
                k: float(v) for k, v in json.loads(cache_file.read_text(encoding="utf-8")).items() if float(v) > 0
            }
        except Exception:
            cached = {}
    if cache_dir is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return {s: cached[s] for s in etf_syms if s in cached}
    missing = [s for s in etf_syms if s not in cached and len(s.partition(".")[0]) == 6]
    if missing:
        code_map = {f"f_{s[:6]}": s for s in missing}
        try:
            req = urllib.request.Request(
                "https://hq.sinajs.cn/list=" + ",".join(code_map),
                headers={"Referer": "https://finance.sina.com.cn"},
            )
            raw = urllib.request.urlopen(req, timeout=3.0).read().decode("gbk", errors="ignore")
            updated = False
            for line in raw.splitlines():
                if '="' not in line:
                    continue
                lhs, _, rhs = line.partition('="')
                key = lhs.rsplit("hq_str_", 1)[-1].strip()
                sym = code_map.get(key)
                parts = rhs.rsplit('"', 1)[0].split(",")
                if not sym or len(parts) < 5:
                    continue
                nav = float(parts[1] or 0.0)
                nav_date = parts[4].strip()
                if nav > 0 and (not nav_date or nav_date < today_str):
                    cached[sym] = nav
                    updated = True
            if updated:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return {s: cached[s] for s in etf_syms if s in cached}


def compute_etf_nav_metrics(
    last: float,
    pre: float,
    bars: list[dict[str, Any]] | None = None,
    prev_nav: float | None = None,
) -> tuple[float, float, str]:
    """Return (nav_adjusted_pct, prev_close_premium_pct, badge) for ETFs using prior-day NAV."""
    nav = prev_nav if (prev_nav and prev_nav > 0) else float((bars[-1].get("prev_nav") if bars else 0.0) or 0.0)
    raw_pct = (last / pre - 1.0) * 100.0 if last > 0 and pre > 0 else 0.0
    if nav <= 0 or last <= 0 or pre <= 0:
        return raw_pct, 0.0, ""
    prev_prem_pct = (pre / nav - 1.0) * 100.0
    nav_pct = (last / nav - 1.0) * 100.0
    if abs(prev_prem_pct) < 0.45:
        return nav_pct, prev_prem_pct, ""
    lbl = "昨溢价" if prev_prem_pct > 0 else "昨折价"
    return nav_pct, prev_prem_pct, f" | {lbl}{prev_prem_pct:+.2f}%·净值真涨{nav_pct:+.2f}%"


def _index_open_and_pct(curr_quotes: dict[str, dict[str, Any]], sym: str) -> tuple[float, float]:
    q = curr_quotes.get(sym) or {}
    last = float(q.get("last_price") or q.get("price") or 0.0)
    pre = float(q.get("prev_close") or 0.0)
    opn = float(q.get("open") or 0.0)
    open_pct = (opn / pre - 1.0) * 100.0 if opn > 0 and pre > 0 else 0.0
    pct = (last / pre - 1.0) * 100.0 if last > 0 and pre > 0 else 0.0
    return open_pct, pct


def evaluate_t1_chip_regime(
    curr_quotes: dict[str, dict[str, Any]],
    daily_bars: dict[str, list[dict[str, Any]]] | None = None,
    red_ratio: float | None = None,
) -> tuple[str, str]:
    cy_open, cy_pct = _index_open_and_pct(curr_quotes, "399006.SZ")
    sh_open, sh_pct = _index_open_and_pct(curr_quotes, "000001.SH")
    bars = (daily_bars or {}).get("399006.SZ") or (daily_bars or {}).get("000001.SH") or []
    is_cy = bool((daily_bars or {}).get("399006.SZ"))
    if bars:
        t1 = bars[-1]
        t1_bounce = (t1["close"] / max(t1["low"], 1e-6) - 1.0) * 100.0
        nt_bars = (daily_bars or {}).get("510300.SH") or []
        nt_prior_avg = (sum(b["volume"] for b in nt_bars[:-1]) / len(nt_bars[:-1])) if len(nt_bars) >= 2 else 0.0
        nt_vol_ratio = (nt_bars[-1]["volume"] / nt_prior_avg) if nt_prior_avg > 0 else 1.0
        if t1_bounce >= (3.0 if is_cy else 1.5) and (nt_vol_ratio < 0.85 or cy_open >= 1.0 or sh_open >= 0.5):
            nt_note = f"、510300量比 {nt_vol_ratio:.2f}x 无国家队锁仓" if nt_vol_ratio < 0.85 else ""
            return (
                "CHIP_DUMP_LOCK",
                f"💣 **【T+1 筹码兑现禁买令】昨日指数低点反弹 +{t1_bounce:.1f}%{nt_note}，今早开盘 {cy_open if is_cy else sh_open:+.2f}%：14:35 前严禁开新仓接获利盘飞刀（只卖不买），唯一新仓评估锁死 14:40 换手洗透后！**",
            )
        if t1_bounce >= (3.0 if is_cy else 1.5):
            return (
                "POST_SURGE_PULLBACK",
                f"⚖️ **【大阳次日·只吸均线不追脉冲】昨日指数低点反弹 +{t1_bounce:.1f}%（放量锁仓且今早平/低开 {cy_open if is_cy else sh_open:+.2f}%）：允许盘中出手但严禁追偏离均线 >+0.6% 的脉冲尖顶，一律等回踩分时均线低吸！**",
            )
        if len(bars) >= 3:
            prev_c, peak_h = bars[-2]["close"], max(b["high"] for b in bars[:-1])
            drawdown = (t1["close"] / max(peak_h, 1e-6) - 1.0) * 100.0
            open_ref, pct_ref = (cy_open, cy_pct) if is_cy and cy_pct != 0.0 else (sh_open, sh_pct)
            if (
                t1["close"] <= prev_c * 1.002
                and t1_bounce <= 1.2
                and drawdown <= -2.5
                and open_ref <= 1.0
                and ((red_ratio or 0.0) >= 0.50 or (pct_ref - open_ref) >= 0.8)
            ):
                return (
                    "WASHOUT_FIRST_DAY",
                    f"🌱 **【恐慌出清首日·开放早盘先手窗】前波回撤 {drawdown:.1f}% 且昨日收于低位（T+1 短线获利盘≈0），09:45~10:35 放行低偏离且远离套牢峰的主线 ETF 右侧先手（不必死等尾盘抬轿）！**",
                )
    if (cy_open >= 1.8 and cy_pct - cy_open <= -0.6) or (sh_open >= 0.8 and sh_pct - sh_open <= -0.5):
        return (
            "CHIP_DUMP_LOCK",
            f"💣 **【高开派发筹码兑现禁买令】指数高开回落（上证开 {sh_open:+.2f}%→现 {sh_pct:+.2f}%）：14:35 前严禁追高开新仓，等 14:40 换手出清！**",
        )
    return "NEUTRAL", ""


def check_symbol_chip_overhang(last: float, bars: list[dict[str, Any]] | None, sym: str = "") -> str:
    if not bars or last <= 0:
        return ""
    scale = board_limit_scale(sym) if sym else 1.0
    t1, prior = bars[-1], bars[:-1]
    gain_24h = (last / max(t1["low"], 1e-6) - 1.0) * 100.0
    avg_vol = (sum(b["volume"] for b in prior) / len(prior)) if prior else 0.0
    vol_ratio = (t1["volume"] / avg_vol) if avg_vol > 0 else 1.0
    t1_span = float(t1["high"]) - float(t1["low"])
    if avg_vol > 0 and vol_ratio >= 1.6 and t1_span > float(t1["close"]) * 0.02 * scale:
        t1_pos = (float(t1["close"]) - float(t1["low"])) / t1_span
        if t1_pos < 0.45 and last <= float(t1["high"]) * 1.01:
            return f"💣昨放量长上影套牢针({float(t1['high']):.2f})"
    overhead = max((b["high"] for b in prior), default=0.0)
    hit_overhead = overhead > 0 and t1["close"] < overhead * 0.992 and overhead * 0.988 <= last <= overhead * 1.03
    gain_cap = 6.5 if scale == 1.0 else (11.5 if scale == 2.0 else 16.0)
    if gain_24h >= gain_cap and vol_ratio >= 1.25:
        return f"💣T+1获利盘+{gain_24h:.1f}%{'+撞前高' + format(overhead, '.3f') if hit_overhead else ''}"
    return f"💣撞前高套牢峰{overhead:.3f}" if hit_overhead else ""


_TIER_CAPITAL_RATIO: dict[str, float] = {"CORE_ETF": 0.30, "CORE_STOCK": 0.25, "SATELLITE": 0.20}


def parse_capital_spec(spec: str | None) -> tuple[float, float | None] | None:
    """Parse TOTAL[:CASH] capital spec for risk-capped lot sizing."""
    raw = str(spec or "").strip()
    if not raw:
        return None
    parts = raw.split(":", 1)
    try:
        total = float(parts[0])
        cash = float(parts[1]) if len(parts) == 2 and parts[1].strip() else None
    except ValueError:
        return None
    if total <= 0 or (cash is not None and cash < 0):
        return None
    return total, cash


def format_order_sizing_plan(
    sym: str,
    entry_low: float,
    entry_high: float,
    stop_price: float,
    capital: tuple[float, float | None] | None,
    tier: str = "CORE_STOCK",
) -> str:
    """Return equal-risk, lot-rounded share/unit sizing scaled by board volatility."""
    if not capital or capital[0] <= 0 or entry_high <= 0:
        return ""
    total_eq, free_cash = capital
    code6 = sym.split(".", 1)[0]
    is_fund = code6.startswith(("51", "56", "58", "159"))
    is_star = (not is_fund) and code6.startswith("688")
    scale = 1.0 if is_fund else board_limit_scale(sym)
    base_ratio = _TIER_CAPITAL_RATIO.get(tier, 0.25)
    ratio = base_ratio if is_fund else (base_ratio if scale == 1.0 else base_ratio * (0.76 if scale == 2.0 else 0.56))
    budget = total_eq * ratio
    if free_cash is not None:
        budget = min(budget, max(0.0, free_cash * 0.98))
    min_qty = 200 if is_star else 100
    unit = "份" if is_fund else "股"
    rt_fee = 0.0005 if is_fund else 0.00202
    max_units = int(budget // entry_high)
    if is_star and max_units < 200:
        stretch_cap = total_eq * 0.30
        if free_cash is not None:
            stretch_cap = min(stretch_cap, max(0.0, free_cash * 0.98))
        if entry_high * 200 <= stretch_cap:
            max_units = 200
        else:
            return f"⚠️预算{stretch_cap:.0f}元不足科创200股门槛({entry_high * 200:.0f}元)，改买科创/行业ETF"
    if max_units < min_qty:
        return f"⚠️单手{entry_high * 100:.0f}元超单笔风控上限{budget:.0f}元，改买同主线ETF"
    qty = (max_units // 100) * 100
    est_cost = qty * entry_high
    pos_pct = est_cost / total_eq * 100.0
    max_loss = max(0.0, (entry_high - stop_price) * qty) + est_cost * rt_fee
    return f"📦建议 **{qty}{unit}**({qty // 100}手, 约{est_cost:.0f}元/{pos_pct:.0f}%仓, 止损亏≈{max_loss:.0f}元)"


def build_morning_washout_card(
    curr_quotes: dict[str, dict[str, Any]],
    daily_bars: dict[str, list[dict[str, Any]]] | None,
    red_ratio: float | None,
    capital: tuple[float, float | None] | None = None,
) -> str:
    if (red_ratio or 0.0) < 0.48:
        return ""
    leaders = rank_deduplicated_theme_etfs(curr_quotes, min_amt_yi=0.8, top_n=4)
    top1_pct = leaders[0]["pct"] if leaders else 0.0
    picked: list[str] = []
    for item in leaders:
        last, bars = item["last"], (daily_bars or {}).get(item["symbol"])
        if not (0.8 <= item["pct"] <= 4.0 and 0.0 <= item["vwap_dev"] <= 1.6):
            continue
        if top1_pct >= 4.5 and (red_ratio or 0.0) < 0.68 and item["pct"] < top1_pct * 0.50:
            continue
        if check_symbol_chip_overhang(last, bars) or check_etf_heavyweight_divergence(
            item["symbol"], item["theme"], curr_quotes
        ):
            continue
        if bars and len(bars) >= 2 and last > max(b["high"] for b in bars[:-1]) * 0.98:
            continue
        vwap = _resolve_vwap(curr_quotes.get(item["symbol"]) or {}, last)
        buy_lo, buy_hi = vwap, max(vwap * 1.008, last)
        stop_px = last * 0.97
        size_txt = format_order_sizing_plan(item["symbol"], buy_lo, buy_hi, stop_px, capital, tier="CORE_ETF")
        size_part = f" | {size_txt}" if size_txt else ""
        picked.append(
            f"- **[{item['theme']}] `{item['symbol']}` {item['name']}**："
            f"现价 **{last:.3f} ({item['pct']:+.2f}%)** | 🎯建议买入区间 {buy_lo:.3f}~{buy_hi:.3f} | VWAP乖离 **{item['vwap_dev']:+.2f}%** | "
            f"额 {item['amt_yi']:.1f}亿 | 🛑-3%硬止损 **{stop_px:.3f}** | 🛡️+4%保本 **{last * 1.04:.3f}**{size_part}"
        )
    return (
        ("**🌱 【早盘冰点出清先手卡：T+1零获利盘真空区·右侧低偏离上车】**\n" + "\n".join(picked[:2])) if picked else ""
    )


def _pick_strike_equities(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    top_n: int = 2,
    red_ratio: float | None = None,
    chip_regime: str = "",
    capital: tuple[float, float | None] | None = None,
) -> list[str]:
    """Select clean multi-day L2+L3 / candidate / pre_breakout leaders with board-scaled chip health."""
    strong_secs = _collect_strong_sectors(curr_quotes, l2_map)
    picks: list[tuple[tuple[int, int, int, int, int, float, float], str]] = []
    for sym, q in curr_quotes.items():
        if not _is_equity_symbol(sym, allow_bj=True):
            continue
        meta = (l2_map or {}).get(sym[:6]) or {}
        if not meta or is_risk_blocked(meta):
            continue
        is_3d = meta.get("funnel_tag") == "🏆3日候选连入"
        is_cand = bool(meta.get("stage") == "候选池已捕获" and wyckoff_chip_base_tier(meta) >= 1)
        is_pre = bool(meta.get("shadow_lane") == "pre_breakout" and meta.get("l3_eligible") is not False)
        if not (is_3d or is_cand or is_pre):
            continue
        last, pre = float(q.get("last_price") or q.get("last") or 0.0), float(q.get("prev_close") or 0.0)
        if last <= 0 or pre <= 0:
            continue
        pct = (last / pre - 1.0) * 100.0
        vwap = _resolve_vwap(q, last)
        vd = (last / vwap - 1.0) * 100.0 if vwap > 0 else 0.0
        amt_yi = float(q.get("amount") or 0.0) / 1e8
        scale = board_limit_scale(sym)
        min_pct, max_pct = (1.2, 5.0) if scale == 1.0 else ((1.5, 9.0) if scale == 2.0 else (2.0, 12.5))
        vd_min = -0.25 if chip_regime == "POST_SURGE_PULLBACK" else 0.0
        vd_max = (
            (0.8 if scale == 1.0 else (1.1 if scale == 2.0 else 1.4))
            if chip_regime == "POST_SURGE_PULLBACK"
            else (2.0 if scale == 1.0 else (2.5 if scale == 2.0 else 3.0))
        )
        if not (
            min_pct <= pct <= max_pct
            and vd_min <= vd <= vd_max
            and is_intraday_chip_healthy(q, last, pre, vwap)
            and _passes_board_liquidity(sym, amt_yi, 1.2)
        ):
            continue
        nm = meta.get("name") or (q.get("ext") or {}).get("name") or sym
        sec = str(meta.get("sector") or "")
        tag = "🏆3日候选" if is_3d else ("🚀突破前夜" if is_pre else "🎯候选池")
        buy_lo = vwap if vd <= 0.8 else vwap * 1.002
        buy_hi = vwap * (1.008 if scale == 1.0 else 1.012)
        stop_pct = board_stop_pct(sym)
        stop_px = last * (1.0 - stop_pct / 100.0)
        zone_txt = (
            f"🎯均线低吸分批区 {buy_lo:.2f}~{buy_hi:.2f}"
            if vd <= 0.8
            else f"🎯回踩挂单分批区 {buy_lo:.2f}~{buy_hi:.2f}(禁现价追高)"
        )
        size_txt = format_order_sizing_plan(sym, buy_lo, buy_hi, stop_px, capital, tier="CORE_STOCK")
        size_part = f" | {size_txt}" if size_txt else ""
        oh_tag = format_overhead_supply_tag(meta, last)
        oh_part = f" | {oh_tag}" if oh_tag else ""
        line = (
            f"- **[{tag}] `{sym}` {nm}** [{sec}]：现价 **{last:.2f} ({pct:+.2f}%)** | VWAP **{vwap:.2f}({vd:+.2f}%)** | "
            f"{zone_txt} | 额 {amt_yi:.1f}亿 | 🛑-{stop_pct:g}%止损 **{stop_px:.2f}** | 🛡️+4%保本 **{last * 1.04:.2f}**{oh_part}{size_part}"
        )
        rank_key = (
            int(is_3d),
            int(int(meta.get("streak_days") or 0) >= 2 and bool(meta.get("l3_eligible"))),
            int(is_cand),
            int(scale >= 2.0 and (red_ratio or 0.0) >= 0.65),
            int(sec in strong_secs),
            round(float(meta.get("l3_score") or 0.0), 2),
            -abs(vd - 0.8),
        )
        picks.append((rank_key, line))
    picks.sort(key=lambda x: x[0], reverse=True)
    return [row[1] for row in picks[:top_n]]


def build_intraday_main_force_strike_card(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    daily_bars: dict[str, list[dict[str, Any]]] | None = None,
    red_ratio: float | None = None,
    chip_regime: str = "",
    capital: tuple[float, float | None] | None = None,
) -> str:
    """Issue immediate right-side strike picks once intraday breadth confirms >=58% attack."""
    if (red_ratio or 0.0) < 0.58:
        return ""
    leaders = rank_deduplicated_theme_etfs(curr_quotes, min_amt_yi=1.2, top_n=6)
    cands = [{"sym": r["symbol"], "theme": r["theme"], "name": r["name"]} for r in leaders]
    seen = {c["sym"] for c in cands}
    for sym, nm in (
        ("588000.SH", "科创50ETF华夏"),
        ("159915.SZ", "创业板ETF易方达"),
        ("512100.SH", "中证1000ETF南方"),
    ):
        if sym not in seen and sym in curr_quotes:
            cands.append({"sym": sym, "theme": "宽基弹性", "name": nm})
    etf_lines: list[tuple[float, str]] = []
    for item in cands:
        q = curr_quotes.get(item["sym"]) or {}
        last = float(q.get("last_price") or q.get("last") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        if last <= 0 or pre <= 0:
            continue
        pct = (last / pre - 1.0) * 100.0
        vwap = _resolve_vwap(q, last)
        vd = (last / vwap - 1.0) * 100.0 if vwap > 0 else 0.0
        amt_yi = float(q.get("amount") or 0.0) / 1e8
        bars = (daily_bars or {}).get(item["sym"])
        nav_pct, prev_prem_pct, nav_badge = compute_etf_nav_metrics(last, pre, bars)
        eff_pct = max(pct, nav_pct) if prev_prem_pct >= 0.45 else pct
        vd_min, vd_max = (-0.25, 0.6) if (chip_regime == "POST_SURGE_PULLBACK" or prev_prem_pct >= 0.8) else (0.0, 1.5)
        if not (1.0 <= eff_pct <= 5.5 and vd_min <= vd <= vd_max and amt_yi >= 1.2):
            continue
        if check_symbol_chip_overhang(last, bars) or check_etf_heavyweight_divergence(
            item["sym"], item["theme"], curr_quotes
        ):
            continue
        buy_lo, buy_hi = vwap, vwap * 1.008
        stop_px = last * 0.97
        buy_zone = (
            f"🎯均线低吸分批区 {buy_lo:.3f}~{buy_hi:.3f}"
            if vd <= 0.8
            else f"🎯回踩均线分批区 {buy_lo:.3f}~{buy_hi:.3f}(禁现价追高)"
        )
        size_txt = format_order_sizing_plan(item["sym"], buy_lo, buy_hi, stop_px, capital, tier="CORE_ETF")
        size_part = f" | {size_txt}" if size_txt else ""
        etf_lines.append(
            (
                eff_pct,
                f"- **[{item['theme']}] `{item['sym']}` {item['name']}**：现价 **{last:.3f} ({pct:+.2f}%)**{nav_badge} | "
                f"VWAP **{vd:+.2f}%** | {buy_zone} | 额 {amt_yi:.1f}亿 | 🛑-3%止损 **{stop_px:.3f}** | 🛡️+4%保本 **{last * 1.04:.3f}**{size_part}",
            )
        )
    etf_lines.sort(reverse=True)
    picked = [row[1] for row in etf_lines[:2]] + _pick_strike_equities(
        curr_quotes, l2_map, top_n=2, red_ratio=red_ratio, chip_regime=chip_regime, capital=capital
    )
    if not picked:
        return ""
    return "**🚀 【盘中跟随主力即时出击卡：广度共振已确认·贴均线分批不追脉冲】**\n" + "\n".join(picked)


def summarize_dividend_seesaw(curr_quotes: dict[str, dict[str, Any]], red_ratio: float | None = None) -> str:
    """Detect Giant-Fall/Growth-Rise vs Elephant-Siphon rotation between dividend giants and growth."""
    div_rows: list[tuple[float, str]] = []
    for sym, label in DIVIDEND_GIANTS_BASKET:
        q = curr_quotes.get(sym) or {}
        last = float(q.get("last_price") or q.get("last") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        pct = ((last / pre - 1.0) * 100.0) if (last > 0 and pre > 0) else (float(q["pct"]) if "pct" in q else None)
        if pct is not None:
            div_rows.append((pct, label))
    if len(div_rows) < 4:
        return ""
    growth_pcts: list[float] = []
    for sym in ("000688.SH", "399006.SZ", "000852.SH"):
        q = curr_quotes.get(sym) or {}
        last = float(q.get("last_price") or q.get("last") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        if last > 0 and pre > 0:
            growth_pcts.append((last / pre - 1.0) * 100.0)
        elif "pct" in q:
            growth_pcts.append(float(q["pct"]))
    div_avg = sum(p for p, _ in div_rows) / len(div_rows)
    growth_avg = sum(growth_pcts) / len(growth_pcts) if growth_pcts else 0.0
    if div_avg <= -1.0 and (growth_avg >= 1.5 or (red_ratio or 0.0) >= 0.58):
        worst = "、".join(f"{lb}({p:+.1f}%)" for p, lb in sorted(div_rows)[:3])
        return (
            f"🐳 **【资金跷跷板：一鲸落·万物生】** 银行/神华/两桶油篮子均跌 **{div_avg:+.2f}%**（领跌：{worst}），"
            f"红利抱团放血回流双创成长（均涨 **{growth_avg:+.2f}%**），反弹延续性加分"
        )
    if div_avg >= 1.0 and (growth_avg <= -0.5 or (red_ratio is not None and red_ratio < 0.38)):
        best = "、".join(f"{lb}({p:+.1f}%)" for p, lb in sorted(div_rows, reverse=True)[:3])
        return (
            f"🩸 **【资金跷跷板：大象吸血·防二次探底】** 银行/神华/两桶油逆势拉升 **{div_avg:+.2f}%**（领涨：{best}），"
            "存量资金缩回避险壳子，成长股冲高优先减仓锁利"
        )
    return ""


def summarize_theme_etf_leadership(
    curr_quotes: dict[str, dict[str, Any]],
    *,
    red_ratio: float | None = None,
    now_hm: str = "",
    chip_regime: str = "",
    daily_bars: dict[str, list[dict[str, Any]]] | None = None,
) -> str:
    leaders = rank_deduplicated_theme_etfs(curr_quotes, min_amt_yi=0.5, top_n=4)
    if not leaders:
        return ""
    lines: list[str] = []
    for item in leaders:
        vd, pct = item["vwap_dev"], item["pct"]
        q = curr_quotes.get(item["symbol"]) or {}
        pre = float(q.get("prev_close") or 0.0)
        vwap = _resolve_vwap(q, item["last"])
        bars = (daily_bars or {}).get(item["symbol"])
        nav_pct, prev_prem_pct, nav_badge = compute_etf_nav_metrics(item["last"], pre, bars)
        eff_pct = max(pct, nav_pct) if prev_prem_pct >= 0.45 else pct
        chip_warn = check_symbol_chip_overhang(item["last"], bars)
        hw_warn = check_etf_heavyweight_divergence(item["symbol"], item["theme"], curr_quotes)
        if vd > 2.5 or eff_pct > 4.5:
            zone = "⛔偏离过高禁追·等次日回踩"
        elif (not now_hm or now_hm < "14:35") and (chip_regime == "CHIP_DUMP_LOCK" or chip_warn):
            zone = f"{chip_warn or '💣T+1筹码兑现锁死'}·禁早盘追买(等14:40)"
        elif hw_warn:
            zone = f"{hw_warn}·禁买错配ETF"
        elif (chip_regime == "POST_SURGE_PULLBACK" or prev_prem_pct >= 0.8) and vd > 0.6:
            reason = "大阳次日" if chip_regime == "POST_SURGE_PULLBACK" else "昨溢价未消"
            zone = f"⏳{reason}·等回踩均线{vwap:.3f}低吸(禁追)"
        elif (
            chip_regime == "WASHOUT_FIRST_DAY"
            and "09:45" <= now_hm <= "10:35"
            and (red_ratio is None or red_ratio >= 0.48)
            and 0.8 <= eff_pct <= 3.8
            and 0.0 <= vd <= 1.6
        ):
            zone = f"🌱冰点出清早盘先手·🎯黄金低偏离起涨窗(止损{item['last'] * 0.97:.3f})"
        elif (
            chip_regime != "CHIP_DUMP_LOCK"
            and now_hm >= "09:50"
            and (red_ratio or 0.0) >= 0.58
            and 1.0 <= eff_pct <= 4.2
            and -0.25 <= vd <= (0.6 if chip_regime == "POST_SURGE_PULLBACK" else 1.5)
        ):
            zone = f"🚀主力共振·🎯黄金低偏离起涨窗(出击止损{item['last'] * 0.97:.3f})"
        elif (
            (red_ratio is None or red_ratio >= 0.38)
            and now_hm >= "09:50"
            and 1.0 <= eff_pct <= 3.5
            and 0.0 <= vd <= 1.2
        ):
            zone = "🎯黄金低偏离起涨窗"
        else:
            zone = "👀均线上观察"
        lines.append(
            f"- **[{item['theme']}] `{item['symbol']}` {item['name']}**：现价 **{item['last']:.3f} ({pct:+.2f}%)**{nav_badge} | "
            f"VWAP乖离 **{vd:+.2f}%** | 额 {item['amt_yi']:.2f}亿 | {zone}"
        )
    return "**🏆 去重主题 ETF 主航道（同赛道仅留流动性龙头）**\n" + "\n".join(lines)


def _resolve_vwap(q: dict[str, Any], last: float) -> float:
    if "vwap" in q and float(q.get("vwap") or 0.0) > 0:
        return float(q["vwap"])
    vol = float(q.get("volume") or 0.0)
    amt = float(q.get("amount") or 0.0)
    raw = amt / vol if vol > 0 else last
    if 0.5 < (raw / last) < 1.5:
        return raw
    if 0.5 < (raw / 100.0 / last) < 1.5:
        return raw / 100.0
    return (float(q.get("high") or last) + float(q.get("low") or last) + last) / 3.0


def _collect_strong_sectors(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
) -> dict[str, tuple[float, float]]:
    sec_pcts: dict[str, list[float]] = {}
    l2_up_counts: dict[str, int] = {}
    for sym, q in curr_quotes.items():
        if not _is_equity_symbol(sym, allow_bj=True):
            continue
        last = float(q.get("last_price") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        meta = l2_map.get(sym[:6]) or {}
        sec = str(meta.get("sector") or "")
        if last > 0 and pre > 0 and sec:
            pct = (last / pre - 1.0) * 100.0
            sec_pcts.setdefault(sec, []).append(pct)
            if pct >= 2.0 and (meta.get("l2_eligible") or meta.get("is_candidate")):
                l2_up_counts[sec] = l2_up_counts.get(sec, 0) + 1
    return {
        s: (sum(1 for p in ps if p > 0) / len(ps) * 100.0, sum(ps) / len(ps))
        for s, ps in sec_pcts.items()
        if len(ps) >= 8 and ((sum(1 for p in ps if p > 0) / len(ps)) >= 0.75 or l2_up_counts.get(s, 0) >= 4)
    }


def rank_intraday_rs_leaders(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    top_n: int = 3,
) -> list[dict[str, Any]]:
    """Select intraday relative-strength cores from empirically positive-alpha pools."""
    sec_stats = _collect_sector_metrics(curr_quotes, l2_map)
    hot_secs = {
        sec
        for _, sec in sorted(
            (
                (st["conviction"], sec)
                for sec, st in sec_stats.items()
                if st["tot_n"] >= 8 and st["avg_pct"] >= 1.5 and st["red_ratio"] >= 75.0
            ),
            reverse=True,
        )[:6]
    }
    auc = compute_call_auction_mainline_metrics(curr_quotes, l2_map)
    is_panic_open = bool(auc and auc["mkt_red_pct"] < 20.0)
    for theme, _, _ in detect_confirmed_mainline_alerts(curr_quotes, l2_map):
        hot_secs.update(MAINLINE_SUPER_GROUPS.get(theme, {theme}))
    scored: list[tuple[float, str, dict[str, Any]]] = []
    for sym, q in (curr_quotes or {}).items():
        if not _is_equity_symbol(sym, allow_bj=True):
            continue
        meta = (l2_map or {}).get(sym[:6]) or {}
        if is_risk_blocked(meta):
            continue
        name = str(meta.get("name") or (q.get("ext") or {}).get("name") or q.get("name") or "")
        last = float(q.get("last_price") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        if "ST" in name or last <= 0 or pre <= 0:
            continue
        amt_yi = float(q.get("amount") or 0.0) / 1e8 if "amount" in q else float(q.get("amt_yi") or 0.0)
        if not _passes_board_liquidity(sym, amt_yi, 3.0):
            continue
        open_p = float(q.get("open") or pre)
        open_pct = (open_p / pre - 1.0) * 100.0
        pct = (last / pre - 1.0) * 100.0
        high_p = max(float(q.get("high") or last), last)
        upper_wick_pct = (high_p - last) / high_p * 100.0 if high_p > 0 else 0.0
        vwap = _resolve_vwap(q, last)
        vwap_dev = (last / vwap - 1.0) * 100.0 if vwap > 0 else 0.0
        scale = board_limit_scale(sym)
        open_ok = (
            (-0.8 <= open_pct <= 1.5)
            if is_panic_open
            else (open_pct <= (3.8 if scale == 1.0 else (5.0 if scale == 2.0 else 6.0)))
        )
        pct_max = 6.5 if scale == 1.0 else (9.5 if scale == 2.0 else 13.5)
        vwap_min = -0.20 if is_panic_open else -0.25
        vwap_cap = 2.0 if is_panic_open else (2.2 if scale == 1.0 else (2.8 if scale == 2.0 else 3.2))
        if not (
            open_ok
            and last >= open_p
            and 1.5 <= pct <= pct_max
            and vwap_min <= vwap_dev <= vwap_cap
            and is_intraday_chip_healthy(
                q, last, pre, vwap, min_retention=0.70 if (vwap_dev < 0.0 or vwap_dev > 2.2) else 0.65
            )
        ):
            continue
        sec = str(meta.get("sector") or "")
        rps = float(meta.get("rps") or 0.0)
        chans_s = "+".join(str(x).strip() for x in (meta.get("channels") or []))
        is_main = bool(
            (meta.get("l2_eligible") and "主升" in chans_s and 55.0 <= rps <= 88.0)
            or (meta.get("shadow_lane") == "pre_breakout" and 50.0 <= rps <= 88.0)
        )
        is_hot_core = bool(
            sec in hot_secs
            and (meta.get("l2_eligible") or meta.get("shadow_lane") in ("pre_breakout", "rotation_setup"))
            and rps <= 98.0
            and (not is_panic_open or (-0.8 <= open_pct <= 1.5))
        )
        is_giant = amt_yi >= 20.0 and 20.0 <= rps <= 82.0 and open_pct <= 3.0
        is_accum = bool(
            meta.get("l2_eligible")
            and meta.get("l3_eligible")
            and ("地量" in chans_s or "吸筹" in chans_s)
            and 24.0 <= rps <= 80.0
            and (int(meta.get("streak_days") or 0) >= 2 or not is_risk_blocked(meta))
        )
        tag, bonus = (
            ("🏆主升/前夜", 32.0 if sec in hot_secs else 30.0)
            if is_main
            else (
                ("🔥主线中军", 32.0)
                if is_hot_core
                else (("🏛️百亿抗跌中军", 26.0) if is_giant else (("🛡️多日蓄势RS", 16.0) if is_accum else ("", 0.0)))
            )
        )
        if not tag:
            continue
        score = bonus + min(amt_yi, 30.0) * 1.2 + pct * 2.0 - vwap_dev * 3.0
        scored.append(
            (
                score,
                sec,
                {
                    "symbol": sym,
                    "name": name,
                    "sector": sec,
                    "last": last,
                    "pct": pct,
                    "vwap": vwap,
                    "vwap_dev": vwap_dev,
                    "upper_wick_pct": upper_wick_pct,
                    "amt_yi": amt_yi,
                    "tag": tag,
                    "rps": rps,
                },
            )
        )
    scored.sort(key=lambda x: -x[0])
    picked, sec_counts = [], {}
    for _, sec, row in scored:
        if sec and sec_counts.get(sec, 0) >= 2:
            continue
        picked.append(row)
        if sec:
            sec_counts[sec] = sec_counts.get(sec, 0) + 1
        if len(picked) >= top_n:
            break
    return picked


def _eval_symbol_trajectory(
    sym: str,
    now_row: dict[str, Any],
    history: list[dict[str, Any]],
) -> dict[str, Any]:
    """Evaluate 30m sub-threshold climb slope and index-dip resilience over rolling frames."""
    hist_pts: list[tuple[dict[str, Any], tuple[float, float, float]]] = []
    for f in history or ():
        row = (f.get("q") or {}).get(sym)
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            vd = float(row[2]) if len(row) >= 3 else 0.0
            hist_pts.append((f, (float(row[0]), float(row[1]), vd)))
    pts = [p for _, p in hist_pts] + [(now_row["pct"], now_row["amt_yi"], now_row["vwap_dev"])]
    n = len(pts)
    if n < 2:
        return {
            "frames": n,
            "stealth_climb": False,
            "dip_resilient": False,
            "climb_pct": 0.0,
            "dip_excess": 0.0,
            "mono_ratio": 0.0,
            "path_dd": 0.0,
        }
    steps = [pts[i][0] - pts[i - 1][0] for i in range(1, n)]
    max_step = max(steps)
    climb_pct = pts[-1][0] - pts[0][0]
    amt_gain = pts[-1][1] - pts[0][1]
    peak, path_dd = pts[0][0], 0.0
    for p in pts:
        peak = max(peak, p[0])
        path_dd = max(path_dd, peak - p[0])
    non_drop = sum(1 for s in steps if s >= -0.15)
    pos_steps = sum(1 for s in steps if s > 0.05)
    mono_ratio = non_drop / len(steps)
    step_amts = [max(0.0, pts[i][1] - pts[i - 1][1]) for i in range(1, n)]
    even_vol = amt_gain >= 0.50 and (len(step_amts) < 3 or max(step_amts) <= amt_gain * 0.70)
    stealth_climb = bool(
        n >= 4
        and max_step < 2.4
        and climb_pct >= 1.6
        and pos_steps >= max(3, len(steps) - 1)
        and mono_ratio >= 0.75
        and path_dd <= 0.45
        and even_vol
    )
    bench = [
        min(float(f.get("cy_pct") or 0.0), float(f.get("sh_pct") or 0.0), float(f.get("med_pct") or 0.0))
        for f, _ in hist_pts
    ] + [float(now_row.get("now_bench") or 0.0)]
    best_excess, dip_resilient = 0.0, False
    for i in range(len(bench) - 1):
        idx_drop = min(bench[i + 1 :]) - bench[i]
        if idx_drop <= -0.45:
            stk_delta = pts[-1][0] - pts[i][0]
            stk_min_drop = min(p[0] for p in pts[i:]) - pts[i][0]
            excess = stk_delta - idx_drop
            if excess > best_excess:
                best_excess = excess
            if (
                stk_delta >= -0.15
                and stk_min_drop >= -0.35
                and excess >= 0.65
                and pts[-1][0] >= pts[-2][0]
                and now_row["amt_yi"] >= 1.2
            ):
                dip_resilient = True
    return {
        "frames": n,
        "stealth_climb": stealth_climb,
        "dip_resilient": dip_resilient,
        "climb_pct": climb_pct,
        "dip_excess": best_excess,
        "mono_ratio": mono_ratio,
        "path_dd": path_dd,
    }


def compute_continuous_flow_score(
    now_row: dict[str, Any],
    traj: dict[str, Any],
    sec_stat: dict[str, Any] | None,
    is_backed: bool,
    med_pct: float,
) -> float:
    """Smooth 0-100 continuous flow score replacing brittle hard-cliff cutoffs."""
    if traj["frames"] >= 3:
        slope_raw = (
            min(18.0, max(0.0, traj["climb_pct"]) * 6.5)
            + traj["mono_ratio"] * 10.0
            - min(8.0, traj.get("path_dd", 0.0) * 8.0)
            + (4.0 if traj["stealth_climb"] else 0.0)
        )
        slope_s = max(0.0, min(32.0, slope_raw))
    else:
        slope_s = max(0.0, min(16.0, max(0.0, now_row["pct"] - now_row["open_pct"]) * 5.0))
    dip_s = max(
        0.0,
        min(
            26.0,
            min(16.0, max(0.0, traj.get("dip_excess", 0.0)) * 12.0)
            + min(10.0, max(0.0, now_row["pct"] - med_pct) * 2.2),
        ),
    )
    vd = now_row["vwap_dev"]
    if 0.0 <= vd <= 1.8:
        vwap_pts = 18.0
    elif -0.35 <= vd < 0.0:
        vwap_pts = 18.0 - abs(vd) * 28.0
    elif 1.8 < vd <= 3.0:
        vwap_pts = 18.0 - (vd - 1.8) * 10.0
    else:
        vwap_pts = 2.0
    vwap_s = max(0.0, min(22.0, vwap_pts + max(0.0, 4.0 - now_row["wick"] * 2.5)))
    sec_red = float((sec_stat or {}).get("red_ratio") or 50.0)
    sec_pts = min(8.0, max(0.0, (sec_red - 45.0) * 0.22))
    liq_pts = min(6.0, now_row["amt_yi"] * 1.2)
    back_pts = 6.0 if is_backed else 0.0
    return round(min(100.0, slope_s + dip_s + vwap_s + sec_pts + liq_pts + back_pts), 1)


def scan_intraday_trajectory_flows(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    history: list[dict[str, Any]] | None,
    *,
    now_hm: str = "",
) -> tuple[str, list[tuple[str, str, dict[str, Any]]]]:
    """Detect stealth 30m climbs and index-dip resilient leaders via continuous flow scoring."""
    if not history or len(history) < 2 or not curr_quotes:
        return "", []
    import statistics

    stats = _collect_sector_metrics(curr_quotes, l2_map)
    auc = compute_call_auction_mainline_metrics(curr_quotes, l2_map)
    is_panic_open = bool(auc and auc["mkt_red_pct"] < 20.0)
    a_pcts = [
        (float(q["last_price"]) / float(q["prev_close"]) - 1.0) * 100.0
        for sym, q in curr_quotes.items()
        if _is_equity_symbol(sym, allow_bj=False)
        and float(q.get("last_price") or 0.0) > 0
        and float(q.get("prev_close") or 0.0) > 0
    ]
    med_pct = statistics.median(a_pcts) if a_pcts else 0.0
    sh_pct = _index_open_and_pct(curr_quotes, "000001.SH")[1]
    cy_pct = _index_open_and_pct(curr_quotes, "399006.SZ")[1]
    now_bench = min(sh_pct, cy_pct, med_pct)
    hits: list[tuple[float, dict[str, Any], dict[str, Any], str]] = []
    for sec, st in stats.items():
        for r in st["items"]:
            if not (
                0.6 <= r["pct"] <= 7.8 and -0.30 <= r["vwap_dev"] <= 2.7 and r["wick"] <= 1.5 and r["amt_yi"] >= 1.2
            ):
                continue
            if r["open"] > 0 and r["last"] < r["open"] * 0.997:
                continue
            if is_panic_open and not (-0.8 <= r["open_pct"] <= 1.5):
                continue
            meta = (l2_map or {}).get(r["code"]) or {}
            if is_risk_blocked(meta):
                continue
            rps = float(meta.get("rps") or 0.0)
            is_backed = bool(
                meta.get("l2_eligible")
                or meta.get("shadow_lane") in ("pre_breakout", "rotation_setup")
                or r["amt_yi"] >= 5.0
            )
            if not is_backed or (not meta.get("l2_eligible") and rps > 92.0 and r["amt_yi"] < 8.0):
                continue
            traj = _eval_symbol_trajectory(r["sym"], {**r, "now_bench": now_bench}, history)
            if not (traj["stealth_climb"] or traj["dip_resilient"]):
                continue
            score = compute_continuous_flow_score(r, traj, st, is_backed, med_pct)
            if score >= 65.0:
                hits.append((score, r, traj, _SUBSECTOR_TO_MAINLINE.get(sec, sec)))
    if not hits:
        return "", []
    hits.sort(key=lambda x: (-x[0], -x[1]["amt_yi"]))
    picked, sec_cnt = [], {}
    for score, r, traj, theme in hits:
        if sec_cnt.get(r["sec"], 0) >= 2:
            continue
        sec_cnt[r["sec"]] = sec_cnt.get(r["sec"], 0) + 1
        picked.append((score, r, traj, theme))
        if len(picked) >= 5:
            break
    lines = []
    for sc, r, tj, _ in picked:
        t_parts = []
        if tj["stealth_climb"]:
            t_parts.append(f"📈压速慢推+{tj['climb_pct']:.1f}%")
        if tj["dip_resilient"]:
            t_parts.append(f"🛡️抗跌阻尼+{tj['dip_excess']:.1f}%")
        t_lbl = "+".join(t_parts)
        lines.append(
            f"- **{r['sym']} {r['name']}** [{r['sec']}·势能 **{sc:.0f}**分]：{r['last']:.2f} (**{r['pct']:+.2f}%**) | "
            f"VWAP {r['vwap_dev']:+.2f}% | 额 {r['amt_yi']:.1f}亿 | {t_lbl}"
        )
    md = "**🌊 分时势能与抗跌阻尼榜（30m压速慢推 / 跳水强承接 · 连续势能分）**\n" + "\n".join(lines)
    l2_alerts: list[tuple[str, str, dict[str, Any]]] = []
    if now_hm >= "09:45":
        by_theme: dict[str, list[tuple[float, dict[str, Any], dict[str, Any]]]] = {}
        for sc, r, tj, th in hits:
            by_theme.setdefault(th, []).append((sc, r, tj))
        for th, grp in by_theme.items():
            grp.sort(key=lambda x: -x[0])
            if len(grp) >= 2 or any(sc >= 76.0 and r["amt_yi"] >= 3.0 for sc, r, _ in grp):
                tags = "、".join(
                    f"`{r['code']}` {r['name']}({r['pct']:+.1f}%·势能{sc:.0f}{'·📈慢推' if tj['stealth_climb'] else ''}{'·🛡️阻尼' if tj['dip_resilient'] else ''})"
                    for sc, r, tj in grp[:3]
                )
                l2_md = f"- 🌊 **【分时势能成型·绕过点位慢推/抗跌】{th}**：{len(grp)}只核心稳势走强 → {tags}"
                l2_alerts.append(
                    (
                        th,
                        l2_md,
                        {"theme": th, "count": len(grp), "top_score": grp[0][0], "top_symbol": grp[0][1]["sym"]},
                    )
                )
    return md, l2_alerts


def summarize_zero_bias_l2_leaders(
    curr_quotes: dict[str, dict[str, Any]],
    l2_map: dict[str, dict[str, Any]],
    top_n: int = 4,
) -> str:
    if not curr_quotes or not l2_map:
        return ""
    strong_secs = _collect_strong_sectors(curr_quotes, l2_map)
    auc = compute_call_auction_mainline_metrics(curr_quotes, l2_map)
    is_panic_open = bool(auc and auc["mkt_red_pct"] < 20.0)
    scored: list[tuple[float, str, str, str]] = []
    for sym, q in curr_quotes.items():
        if not _is_equity_symbol(sym, allow_bj=True):
            continue
        meta = l2_map.get(sym[:6]) or {}
        if is_risk_blocked(meta):
            continue
        sec = str(meta.get("sector") or "")
        rps = float(meta.get("rps") or 0.0)
        raw_ch = meta.get("channels") or []
        chans = [c.strip() for x in raw_ch for c in str(x).split("+") if c.strip()]
        chans_s = "+".join(chans)
        has_steady_ch = any("地量" in c or "吸筹" in c for c in chans)
        is_main_or_pre = ("主升" in chans_s and 55.0 <= rps <= 88.0) or (
            meta.get("shadow_lane") == "pre_breakout" and 50.0 <= rps <= 88.0
        )
        if not (
            (meta.get("l2_eligible") or meta.get("shadow_lane") == "pre_breakout")
            and (has_steady_ch or is_main_or_pre)
            and sec in strong_secs
        ):
            continue
        if has_steady_ch and not is_main_or_pre and (not meta.get("l3_eligible") or not (12.0 <= rps <= 80.0)):
            continue
        name = str(meta.get("name") or (q.get("ext") or {}).get("name") or q.get("name") or "")
        last = float(q.get("last_price") or q.get("price") or 0.0)
        pre = float(q.get("prev_close") or 0.0)
        if "ST" in name or last <= 0 or pre <= 0:
            continue
        pct = (last / pre - 1.0) * 100.0
        amt_yi = float(q.get("amount") or 0.0) / 1e8 if "amount" in q else float(q.get("amt_yi") or 0.0)
        vwap = _resolve_vwap(q, last)
        open_p = float(q.get("open") or pre)
        open_pct = (open_p / pre - 1.0) * 100.0
        if is_panic_open and not (-0.8 <= open_pct <= 1.5):
            continue
        high_p = max(float(q.get("high") or last), last)
        low_p = min(float(q.get("low") or last), last) if float(q.get("low") or 0.0) > 0 else last
        if not (
            1.5 <= pct <= 6.8 and _passes_board_liquidity(sym, amt_yi, 1.5) and vwap * 1.001 <= last <= vwap * 1.022
        ):
            continue
        if last < open_p or (high_p - last) / high_p > 0.012 or (high_p - low_p) / pre > 0.065:
            continue
        red_r, avg_p = strong_secs[sec]
        streak_n = int(meta.get("streak_days") or 0)
        if red_r >= 75.0:
            if pct < avg_p * 0.75:
                continue
        elif streak_n < 2 or pct < max(avg_p + 2.5, 2.0):
            continue
        rps_sweet = 18.0 if (is_main_or_pre or 24.0 <= rps <= 68.0) else 0.0
        streak_bonus = min(streak_n, 3) * 6.0
        score = (
            (20.0 if (meta.get("is_candidate") or is_main_or_pre) else 0.0)
            + rps_sweet
            + streak_bonus
            + len(chans) * 8.0
            + (pct + avg_p) * 3.0
            + min(amt_yi, 10.0) * 2.0
        )
        v_dev = (last / vwap - 1.0) * 100.0
        oh_tag = format_overhead_supply_tag(meta, last)
        f_tag = (f" [{meta['funnel_tag']}]" if meta.get("funnel_tag") else "") + (f" {oh_tag}" if oh_tag else "")
        ch_lbl = chans_s or ("前夜pre_breakout" if meta.get("shadow_lane") == "pre_breakout" else "")
        scored.append(
            (
                score,
                sec,
                sym,
                f"- **{sym} {name}** [{sec} 红{red_r:.0f}%]：现价 **{last:.2f} ({pct:+.2f}%)** | "
                f"均价 {vwap:.2f} (乖离 {v_dev:+.2f}%) | 额 {amt_yi:.1f}亿 | {ch_lbl}{f_tag} RPS={rps:.0f}",
            )
        )
    scored.sort(key=lambda x: -x[0])
    picked, seen_syms, sec_counts = [], set(), {}
    for _, sec, sym, line in scored:
        if sec_counts.get(sec, 0) >= 2:
            continue
        picked.append(line)
        seen_syms.add(sym)
        sec_counts[sec] = sec_counts.get(sec, 0) + 1
        if len(picked) >= top_n:
            break
    for r in rank_intraday_rs_leaders(curr_quotes, l2_map, top_n=top_n):
        if len(picked) >= top_n or r["symbol"] in seen_syms:
            continue
        sec = r["sector"]
        if sec and sec_counts.get(sec, 0) >= 2:
            continue
        picked.append(
            f"- **[{r['tag']}] {r['symbol']} {r['name']}** [{sec}]：现价 **{r['last']:.2f} ({r['pct']:+.2f}%)** | "
            f"VWAP乖离 **{r['vwap_dev']:+.2f}%** | 额 {r['amt_yi']:.1f}亿 | RPS={r['rps']:.0f}"
        )
        seen_syms.add(r["symbol"])
        if sec:
            sec_counts[sec] = sec_counts.get(sec, 0) + 1
    return ("**👀 全市场 L2+L3 稳健中军盘中观察池**\n" + "\n".join(picked)) if picked else ""


def main() -> None:
    parser = argparse.ArgumentParser(description="Scan 7x24 financial telegraph and map to Wyckoff L2 stocks")
    parser.add_argument("--window", type=int, default=180, help="Lookback window in minutes (default 180)")
    parser.add_argument("--max-items", type=int, default=15, help="Max catalyst flashes to print")
    parser.add_argument("--pages", type=int, default=5, help="Sina 7x24 pages to scan")
    args = parser.parse_args()

    from intraday_radar import STATE_PATH, load_wyckoff_l2_map

    l2_map = load_wyckoff_l2_map(auto_fetch=False)
    state_quotes = json.loads(STATE_PATH.read_text(encoding="utf-8")).get("quotes", {}) if STATE_PATH.exists() else {}
    lines = scan_live_telegraph_catalysts(
        l2_map,
        curr_quotes=state_quotes,
        window_minutes=args.window,
        max_items=args.max_items,
        pages=args.pages,
    )
    print(f"=== 7x24 实时电报催化与威科夫映射（过去 {args.window} 分钟，共 {len(lines)} 条）===")
    for line in lines:
        print(line)


if __name__ == "__main__":
    main()
