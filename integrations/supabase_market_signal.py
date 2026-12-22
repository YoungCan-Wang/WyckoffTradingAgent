"""
Supabase 最新交易日市场信号读写

用途：
1) 定时任务写入 A50 / VIX / 大盘水温
2) Web 端读取最新交易日市场信号并渲染全局提示栏
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

from supabase import Client

from core.constants import TABLE_MARKET_SIGNAL_DAILY
from core.market_trade_mode import (
    KNOWN_MARKET_REGIMES,
    merge_premarket_regime,
    probe_only_regimes,
    resolve_market_trade_mode,
)
from integrations.supabase_base import create_admin_client as _get_supabase_admin_client
from integrations.supabase_base import create_read_client as _get_supabase_read_client
from integrations.supabase_base import is_admin_configured as is_supabase_admin_configured
from integrations.supabase_base import read_client_uses_admin as _read_client_uses_admin
from integrations.supabase_base import require_server_write_context, require_shared_writes_enabled
from utils.safe import finite_float as _safe_float

logger = logging.getLogger(__name__)


def _normalize_trade_date(raw: Any) -> str:
    if isinstance(raw, date):
        return raw.isoformat()
    text = str(raw or "").strip()
    if len(text) >= 10:
        return text[:10]
    return text


def market_signal_readiness(row: dict[str, Any] | None, expected_trade_date: date | str) -> dict[str, str]:
    expected = _normalize_trade_date(expected_trade_date)
    if not row:
        return {"status": "missing", "reason": "market_signal_daily 无当日记录"}
    actual = _normalize_trade_date(row.get("trade_date"))
    if not actual or actual != expected:
        return {"status": "stale", "reason": f"市场信号日期 {actual or '-'} != {expected}"}
    benchmark = str(row.get("benchmark_regime") or "").strip().upper()
    if not benchmark:
        return {"status": "partial", "reason": "当日盘后 benchmark 尚未就绪"}
    if benchmark not in KNOWN_MARKET_REGIMES:
        return {"status": "partial", "reason": f"当日 benchmark 状态无效: {benchmark}"}
    premarket = str(row.get("premarket_regime") or "").strip().upper()
    if not premarket:
        return {"status": "partial", "reason": "当日盘前风险尚未就绪"}
    if premarket not in {"NORMAL", "CAUTION", "RISK_OFF", "BLACK_SWAN"}:
        return {"status": "partial", "reason": f"当日盘前风险状态无效: {premarket}"}
    return {"status": "ready", "reason": "当日 benchmark 与盘前风险均已就绪"}


def _normalize_benchmark_slot(regime: str) -> str:
    normalized = str(regime or "").strip().upper()
    if not normalized:
        return "UNKNOWN"
    if normalized == "RISK_ON":
        return "RISK_ON"
    if normalized == "NEUTRAL":
        return "NEUTRAL"
    if normalized == "CAUTION":
        return "CAUTION"
    if normalized in {"PANIC_REPAIR_CONFIRMED", "PANIC_REPAIR_INTRADAY"}:
        return "CAUTION"
    if normalized in {"CRASH", "BLACK_SWAN"}:
        return "CRASH"
    if normalized in {"RISK_OFF", "BEAR_REBOUND", "PANIC_REPAIR"}:
        return "RISK_OFF"
    return "UNKNOWN"


def _normalize_premarket_slot(regime: str) -> str:
    normalized = str(regime or "").strip().upper()
    if normalized in {"UNKNOWN", "BLACK_SWAN", "RISK_OFF", "CAUTION", "NORMAL"}:
        return normalized
    return "UNKNOWN"


def _benchmark_state_sentence(regime: str) -> str:
    mapping = {
        "RISK_ON": "盘后市场处于过热禁追区",
        "NEUTRAL": "盘后市场仍在震荡观察",
        "CAUTION": "盘后广度转弱，需要谨慎确认",
        "RISK_OFF": "盘后市场已偏弱",
        "CRASH": "盘后市场已处在明显防守区",
        "PANIC_REPAIR": "盘后市场出现修复候选，仍需次日确认",
        "PANIC_REPAIR_CONFIRMED": "盘后修复已通过次日广度与价格确认",
        "BLACK_SWAN": "盘后市场已处在明显防守区",
        "UNKNOWN": "盘后市场状态仍待确认",
    }
    return mapping.get(str(regime or "").strip().upper(), "盘后市场状态仍待确认")


def _premarket_state_sentence(regime: str) -> str:
    mapping = {
        "UNKNOWN": "隔夜外部数据仍待确认",
        "NORMAL": "隔夜外部冲击相对平稳",
        "CAUTION": "隔夜情绪扰动已经出现",
        "RISK_OFF": "隔夜风险偏好明显转冷",
        "BLACK_SWAN": "隔夜恐慌冲击正在抬升",
    }
    return mapping.get(str(regime or "").strip().upper(), "隔夜外部环境仍待确认")


STRUCTURED_MARKET_SIGNAL_FIELDS = {
    "benchmark_slot",
    "premarket_slot",
    "market_posture_code",
    "market_posture_name",
    "wind_phrase",
    "water_phrase",
    "action_phrase",
}
CUSTOM_BANNER_FIELDS = ("banner_title", "banner_message", "banner_tone")
BENCHMARK_MERGE_FIELDS = (
    "trade_date",
    "benchmark_regime",
    "main_index_code",
    "main_index_close",
    "main_index_ma50",
    "main_index_ma200",
    "main_index_recent3_cum_pct",
    "main_index_today_pct",
    "smallcap_index_code",
    "smallcap_close",
    "smallcap_recent3_cum_pct",
)
PREMARKET_MERGE_FIELDS = ("premarket_regime", "premarket_reasons")
A50_MERGE_FIELDS = ("a50_value_date", "a50_source", "a50_close", "a50_pct_chg")
VIX_MERGE_FIELDS = ("vix_value_date", "vix_source", "vix_close", "vix_pct_chg")

UNKNOWN_MARKET_STRATEGY = {
    "posture_code": "DATA_HOLD",
    "posture_name": "数据待确认",
    "tone": "保守",
    "title": "亲爱的投资者，关键市场数据尚未完整就绪，当前先暂停新开仓。",
    "wind": "市场风向仍待数据确认",
    "water": "资金状态暂不作乐观推断",
    "action": "只管理已有仓位，禁止新开仓，等待关键数据恢复",
}


# 盘前态取不到时的文案行。以前这里没有 UNKNOWN 行，矩阵查不到就整条落到
# DATA_HOLD「禁止新开仓，等待关键数据恢复」——而执行层已按 merge_premarket_regime
# 回落 benchmark 正常放行（08-07/08-17 两天即如此）。文案必须跟着收盘态走，只在措辞里
# 交代隔夜数据缺口，不再自己加一道闸门。
MARKET_BANNER_MATRIX: dict[str, dict[str, dict[str, str]]] = {
    "UNKNOWN": {
        "RISK_ON": {
            "posture_code": "OVERHEAT_HOLD",
            "posture_name": "过热不追",
            "tone": "保守",
            "title": "亲爱的投资者，隔夜外部数据暂缺，盘后市场仍处于过热禁追区。",
            "wind": "强势风向已进入容易反转的过热阶段，隔夜参考暂时缺位",
            "water": "资金仍集中于强势方向，但新增追价的赔率不足",
            "action": "暂停新开仓，只管理已有仓位并等待过热降温",
        },
        "NEUTRAL": {
            "posture_code": "PATIENT_OBSERVE",
            "posture_name": "耐心观察",
            "tone": "谨慎",
            "title": "亲爱的投资者，隔夜外部数据暂缺，以盘后水温为准：方向仍需自己走出来。",
            "wind": "市场风向仍在试探，隔夜参考暂时缺位",
            "water": "资金在轮动中寻找下一步方向",
            "action": "不急着抢跑，耐心等更清晰的盘口与结构确认",
        },
        "RISK_OFF": {
            "posture_code": "DEFENSIVE",
            "posture_name": "收缩防线",
            "tone": "保守",
            "title": "亲爱的投资者，隔夜外部数据暂缺，盘后市场偏弱，当前仍以防守为先。",
            "wind": "偏弱风向暂未扭转，隔夜参考暂时缺位",
            "water": "资金更偏向防守而不是扩张",
            "action": "先保护本金，等待水温真正回暖后再提升进攻强度",
        },
        "CRASH": {
            "posture_code": "HARD_DEFENSE",
            "posture_name": "严防死守",
            "tone": "恶劣",
            "title": "亲爱的投资者，隔夜外部数据暂缺，盘后市场环境偏冷，不要与下行趋势硬碰硬。",
            "wind": "市场风向仍明显偏空，隔夜参考暂时缺位",
            "water": "资金仍处在避险模式",
            "action": "继续防守，避免在高波动环境中频繁试错",
        },
    },
    "BLACK_SWAN": {
        "RISK_ON": {
            "posture_code": "DEFENSIVE",
            "posture_name": "防守优先",
            "tone": "保守",
            "title": "亲爱的投资者，最新交易日大盘偏强，但隔夜恐慌冲击已显著抬升。",
            "wind": "盘面风向正在由进攻转向防守",
            "water": "避险资金正在快速回流",
            "action": "暂停新开仓，只管理已有仓位并等待过热与隔夜冲击同时缓解",
        },
        "NEUTRAL": {
            "posture_code": "HARD_DEFENSE",
            "posture_name": "严防死守",
            "tone": "恶劣",
            "title": "亲爱的投资者，最新交易日水温中性，但隔夜恐慌冲击已经压过试探空间。",
            "wind": "市场风向明显偏冷",
            "water": "资金更倾向于防守和撤离",
            "action": "以防守为先，耐心等待风险释放，不要伸手接刀",
        },
        "RISK_OFF": {
            "posture_code": "HARD_DEFENSE",
            "posture_name": "严防死守",
            "tone": "恶劣",
            "title": "亲爱的投资者，最新交易日内外部信号共振转弱，当前先守再说。",
            "wind": "弱势风向正在共振",
            "water": "流动性更偏向撤退而不是进攻",
            "action": "先把风险控制放在首位，尽量减少无谓出手",
        },
        "CRASH": {
            "posture_code": "HARD_DEFENSE",
            "posture_name": "严防死守",
            "tone": "恶劣",
            "title": "亲爱的投资者，最新交易日已处在高压防守区，当前严禁激进出手。",
            "wind": "恐慌风暴仍在场内回荡",
            "water": "避险资金继续占上风",
            "action": "严格防守，等待市场重新给出清晰修复信号",
        },
    },
    "RISK_OFF": {
        "RISK_ON": {
            "posture_code": "DEFENSIVE",
            "posture_name": "收缩防线",
            "tone": "保守",
            "title": "亲爱的投资者，最新交易日大盘偏强，但隔夜风险偏好已经转冷。",
            "wind": "盘面风向仍在上方，但阻力开始变大",
            "water": "资金从全面进攻转向去弱留强",
            "action": "停止新开仓，只做已有仓位的持有、减仓或退出管理",
        },
        "NEUTRAL": {
            "posture_code": "DEFENSIVE",
            "posture_name": "收缩防线",
            "tone": "保守",
            "title": "亲爱的投资者，最新交易日方向尚未完全明朗，隔夜风险偏冷需要优先处理。",
            "wind": "市场风向偏向谨慎",
            "water": "资金更愿意先看清再行动",
            "action": "先稳住节奏，多看少动，等待更高胜率的确认点",
        },
        "RISK_OFF": {
            "posture_code": "DEFENSIVE",
            "posture_name": "收缩防线",
            "tone": "保守",
            "title": "亲爱的投资者，最新交易日市场已偏弱，隔夜风险继续转冷。",
            "wind": "弱势风向仍在延续",
            "water": "资金持续往防守端聚集",
            "action": "以防守仓位为主，避免在弱势环境中频繁试错",
        },
        "CRASH": {
            "posture_code": "HARD_DEFENSE",
            "posture_name": "严防死守",
            "tone": "恶劣",
            "title": "亲爱的投资者，最新交易日市场处在防守区，隔夜风险继续加码。",
            "wind": "下行压力没有解除",
            "water": "场内资金仍以撤退为主",
            "action": "严格收缩战线，等风险释放充分后再讨论进攻",
        },
    },
    "CAUTION": {
        "RISK_ON": {
            "posture_code": "OVERHEAT_HOLD",
            "posture_name": "过热不追",
            "tone": "保守",
            "title": "亲爱的投资者，盘后市场过热且隔夜情绪出现扰动，当前不要追新。",
            "wind": "短线过热尚未消化，隔夜扰动进一步降低容错",
            "water": "资金集中度较高，但追涨反转风险仍在",
            "action": "暂停新开仓，只管理已有仓位并等待重新回到可执行区",
        },
        "NEUTRAL": {
            "posture_code": "PATIENT_OBSERVE",
            "posture_name": "耐心观察",
            "tone": "谨慎",
            "title": "亲爱的投资者，最新交易日水温中性，隔夜情绪扰动要求先看清方向。",
            "wind": "市场风向仍在摇摆",
            "water": "资金在试探，暂未形成明确合力",
            "action": "盘中沉着应对，先观察，再等待最清晰的结构确认",
        },
        "RISK_OFF": {
            "posture_code": "DEFENSIVE",
            "posture_name": "收缩防线",
            "tone": "保守",
            "title": "亲爱的投资者，最新交易日市场偏弱，隔夜情绪扰动会继续放大压力。",
            "wind": "偏弱风向暂未改变",
            "water": "资金更倾向于收缩而非扩张",
            "action": "保持防守姿态，只做极少量、极高确定性的试探",
        },
        "CRASH": {
            "posture_code": "HARD_DEFENSE",
            "posture_name": "严防死守",
            "tone": "恶劣",
            "title": "亲爱的投资者，最新交易日仍在防守区，隔夜情绪扰动不宜低估。",
            "wind": "弱势风向占主导",
            "water": "资金风险偏好仍在收缩",
            "action": "不急于出手，先把仓位纪律和止损纪律放在第一位",
        },
    },
    "NORMAL": {
        "RISK_ON": {
            "posture_code": "OVERHEAT_HOLD",
            "posture_name": "过热不追",
            "tone": "保守",
            "title": "亲爱的投资者，隔夜环境平稳，但盘后市场仍处于过热禁追区。",
            "wind": "强势风向已进入容易反转的过热阶段",
            "water": "资金仍集中于强势方向，但新增追价的赔率不足",
            "action": "暂停新开仓，只管理已有仓位并等待过热降温",
        },
        "NEUTRAL": {
            "posture_code": "PATIENT_OBSERVE",
            "posture_name": "耐心观察",
            "tone": "谨慎",
            "title": "亲爱的投资者，最新交易日水温中性，先等待方向自己走出来。",
            "wind": "市场风向仍在试探",
            "water": "资金在轮动中寻找下一步方向",
            "action": "不急着抢跑，耐心等更清晰的盘口与结构确认",
        },
        "RISK_OFF": {
            "posture_code": "DEFENSIVE",
            "posture_name": "收缩防线",
            "tone": "保守",
            "title": "亲爱的投资者，最新交易日市场偏弱，当前仍以防守为先。",
            "wind": "偏弱风向暂未扭转",
            "water": "资金更偏向防守而不是扩张",
            "action": "先保护本金，等待水温真正回暖后再提升进攻强度",
        },
        "CRASH": {
            "posture_code": "HARD_DEFENSE",
            "posture_name": "严防死守",
            "tone": "恶劣",
            "title": "亲爱的投资者，最新交易日市场环境偏冷，当前不要与下行趋势硬碰硬。",
            "wind": "市场风向仍明显偏空",
            "water": "资金仍处在避险模式",
            "action": "继续防守，避免在高波动环境中频繁试错",
        },
    },
}


def _select_market_strategy(
    premarket_slot: str,
    benchmark_slot: str,
    benchmark_regime: str = "",
) -> dict[str, str]:
    """选横幅文案。权限口径**必须**与执行层同源，否则横幅会写反。

    slot 只用来挑文案，不能用来判权限：它把 ``BEAR_REBOUND`` / ``PANIC_REPAIR`` 压成
    ``RISK_OFF``、``BLACK_SWAN`` 压成 ``CRASH``，而这些档位的开仓权限并不相同。权限走
    未压缩的 ``benchmark_regime`` +``resolve_market_trade_mode``（缺省回落 slot，保持
    老调用点行为）。

    修掉的两处自算——生产实测三天横幅与 trade mode 直接相反（06-18、08-07、08-17）：

    1. 用 ``stricter_market_regime`` 自算合并，把 :func:`merge_premarket_regime` 已按
       实测裁掉的「盘前 RISK_OFF/UNKNOWN 降级」又加回来。
    2. 直接比 ``EXECUTE_BLOCK_NEW_BUY_REGIMES``，漏掉 ``STEP4_BUY_ALLOW_REGIMES``
       的运维豁免（生产 ALLOW=BEAR_REBOUND）。

    ``benchmark_slot`` 为 UNKNOWN（收盘态缺失/无效）仍走 DATA_HOLD——那是真的没有可用
    判定；盘前 UNKNOWN 已不再触发它，改由矩阵的 UNKNOWN 行按收盘态给文案。
    """
    if benchmark_slot == "UNKNOWN":
        return UNKNOWN_MARKET_STRATEGY
    benchmark_key = "NEUTRAL" if benchmark_slot == "CAUTION" else benchmark_slot
    strategy = MARKET_BANNER_MATRIX.get(premarket_slot, {}).get(benchmark_key)
    if not strategy:
        return UNKNOWN_MARKET_STRATEGY
    permission_basis = str(benchmark_regime or "").strip().upper() or benchmark_slot
    trade_mode = resolve_market_trade_mode(merge_premarket_regime(permission_basis, premarket_slot))
    if not trade_mode.allow_recommendation_write:
        return {**strategy, "action": "只管理已有仓位，禁止新开仓"}
    if trade_mode.regime in probe_only_regimes():
        return {**strategy, "action": "最多一只二次确认候选执行小额 PROBE，禁止 ATTACK"}
    return strategy


def compose_market_state(row: dict[str, Any] | None) -> dict[str, str]:
    data = dict(row or {})
    benchmark_regime = str(data.get("benchmark_regime", "") or "").strip().upper()
    premarket_regime = str(data.get("premarket_regime", "") or "").strip().upper()
    benchmark_slot = _normalize_benchmark_slot(benchmark_regime)
    premarket_slot = _normalize_premarket_slot(premarket_regime)
    strategy = _select_market_strategy(premarket_slot, benchmark_slot, benchmark_regime)

    return {
        "benchmark_slot": benchmark_slot,
        "premarket_slot": premarket_slot,
        "market_posture_code": strategy["posture_code"],
        "market_posture_name": strategy["posture_name"],
        "wind_phrase": strategy["wind"],
        "water_phrase": strategy["water"],
        "action_phrase": strategy["action"],
        "banner_tone": strategy["tone"],
    }


def compose_market_banner(row: dict[str, Any] | None) -> dict[str, str]:
    data = dict(row or {})
    benchmark_regime = str(data.get("benchmark_regime", "") or "").strip().upper()
    premarket_regime = str(data.get("premarket_regime", "") or "").strip().upper()
    state = compose_market_state(data)
    title = _select_market_strategy(state["premarket_slot"], state["benchmark_slot"], benchmark_regime)["title"]
    body = (
        "以上指标按各自最新可用时间更新。"
        f"{_benchmark_state_sentence(benchmark_regime)}，{_premarket_state_sentence(premarket_regime)}。"
        f"当前{state['wind_phrase']}，{state['water_phrase']}。"
        f"{state['action_phrase']}。"
        "交易的本质是顺势而为：乘风而上，顺水推舟。"
    )

    return {
        **state,
        "banner_title": title,
        "banner_message": body,
    }


def _deep_merge_source_jobs(base: Any, patch: Any) -> dict[str, Any]:
    left = dict(base or {}) if isinstance(base, dict) else {}
    right = dict(patch or {}) if isinstance(patch, dict) else {}
    merged = dict(left)
    for key, value in right.items():
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def _custom_banner_fields(row: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in CUSTOM_BANNER_FIELDS:
        text = str((row or {}).get(key) or "").strip()
        if text:
            out[key] = text
    return out


def _is_non_empty(value: Any) -> bool:
    if value is None:
        return False
    return str(value).strip() != ""


def _pick_latest_with_fields(rows: list[dict[str, Any]], required_any: tuple[str, ...]) -> dict[str, Any] | None:
    for row in rows:
        if any(_is_non_empty(row.get(key)) for key in required_any):
            return row
    return None


def _copy_market_signal_fields(target: dict[str, Any], source: dict[str, Any] | None, fields: tuple[str, ...]) -> None:
    if not source:
        return
    for key in fields:
        target[key] = source.get(key)


def _latest_market_signal_rows(client: Client, limit: int = 120) -> list[dict[str, Any]]:
    resp = (
        client.table(TABLE_MARKET_SIGNAL_DAILY)
        .select("*")
        .order("trade_date", desc=True)
        .order("updated_at", desc=True)
        .limit(limit)
        .execute()
    )
    return [dict(row) for row in (resp.data or []) if isinstance(row, dict)]


def _merge_latest_market_signal_rows(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rows:
        return None
    merged = dict(rows[0])
    _copy_market_signal_fields(
        merged,
        _pick_latest_with_fields(rows, ("benchmark_regime", "main_index_close", "main_index_ma50", "main_index_ma200")),
        BENCHMARK_MERGE_FIELDS,
    )
    _copy_market_signal_fields(
        merged,
        _pick_latest_with_fields(rows, ("premarket_regime", "premarket_reasons")),
        PREMARKET_MERGE_FIELDS,
    )
    _copy_market_signal_fields(
        merged,
        _pick_latest_with_fields(rows, ("a50_close", "a50_pct_chg", "a50_value_date")),
        A50_MERGE_FIELDS,
    )
    _copy_market_signal_fields(
        merged,
        _pick_latest_with_fields(rows, ("vix_close", "vix_pct_chg", "vix_value_date")),
        VIX_MERGE_FIELDS,
    )
    custom_banner = _custom_banner_fields(merged)
    merged.update(compose_market_banner(merged))
    merged.update(custom_banner)
    return merged


def _normalize_row_for_upsert(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    if "trade_date" in out:
        out["trade_date"] = _normalize_trade_date(out.get("trade_date"))
    for key in [
        "main_index_close",
        "main_index_ma50",
        "main_index_ma200",
        "main_index_recent3_cum_pct",
        "main_index_today_pct",
        "smallcap_close",
        "smallcap_recent3_cum_pct",
        "a50_close",
        "a50_pct_chg",
        "vix_close",
        "vix_pct_chg",
    ]:
        if key in out:
            out[key] = _safe_float(out.get(key))
    for key in ["a50_value_date", "vix_value_date"]:
        if key in out and out.get(key):
            out[key] = _normalize_trade_date(out.get(key))
    if "premarket_reasons" in out and out.get("premarket_reasons") is None:
        out["premarket_reasons"] = []
    if "source_jobs" in out and not isinstance(out.get("source_jobs"), dict):
        out["source_jobs"] = {}
    return out


def _load_market_signal_by_trade_date(client: Client, trade_date: str) -> dict[str, Any] | None:
    resp = client.table(TABLE_MARKET_SIGNAL_DAILY).select("*").eq("trade_date", trade_date).limit(1).execute()
    if not resp.data:
        return None
    return dict(resp.data[0])


def _iter_market_signal_clients(client: Client | None = None) -> Iterator[tuple[str, Client]]:
    """按 (来源标签, 客户端) 逐个产出读取通道，anon 读空时兜底到 service role。

    market_signal_daily 有 RLS，anon 读它返回的是 0 行而不是报错，跟「表里
    真没有这天」完全同形。这里之所以是生成器：admin 客户端只在前一个通道
    没读到时才创建，server job 场景 read client 本身已经是 service role，
    不必再连一次。
    """
    if client is not None:
        yield "caller", client
        return
    try:
        yield "read", _get_supabase_read_client()
    except Exception:
        logger.debug("failed to create supabase read client", exc_info=True)
    if _read_client_uses_admin() or not is_supabase_admin_configured():
        return
    try:
        yield "admin", _get_supabase_admin_client()
    except Exception:
        logger.debug("failed to create supabase admin client", exc_info=True)


_UPSERT_MAX_RETRIES = 3


def _build_merged_row(existing: dict[str, Any], trade_date_text: str, patch: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    merged.update(_normalize_row_for_upsert(dict(patch or {})))
    merged["trade_date"] = trade_date_text
    merged["source_jobs"] = _deep_merge_source_jobs(
        existing.get("source_jobs"),
        patch.get("source_jobs") if isinstance(patch, dict) else None,
    )
    custom_banner = _custom_banner_fields(patch)
    merged.update(compose_market_banner(merged))
    merged.update(custom_banner)
    merged["updated_at"] = datetime.now(UTC).isoformat()
    return merged


def _write_merged_row(client: Client, merged: dict[str, Any]) -> None:
    require_shared_writes_enabled("upsert market signal row")
    try:
        client.table(TABLE_MARKET_SIGNAL_DAILY).upsert(
            _normalize_row_for_upsert(merged),
            on_conflict="trade_date",
        ).execute()
    except Exception:
        fallback = {k: v for k, v in merged.items() if k not in STRUCTURED_MARKET_SIGNAL_FIELDS}
        client.table(TABLE_MARKET_SIGNAL_DAILY).upsert(
            _normalize_row_for_upsert(fallback),
            on_conflict="trade_date",
        ).execute()


def _row_unchanged_since_read(client: Client, trade_date_text: str, expected_updated_at: Any) -> bool:
    """Best-effort optimistic-lock check: re-read the row right before writing and bail out
    (to retry with a fresh snapshot) if another writer already updated it concurrently."""
    latest = _load_market_signal_by_trade_date(client, trade_date_text)
    if latest is None:
        return expected_updated_at is None
    return latest.get("updated_at") == expected_updated_at


def _is_premarket_regime_check_error(exc: BaseException) -> bool:
    text = str(exc)
    return "market_signal_daily_premarket_regime_check" in text or (
        "23514" in text and "premarket_regime" in text.lower()
    )


def _salvage_patch_without_premarket_regime(patch: dict[str, Any]) -> dict[str, Any]:
    """Keep successfully fetched A50/VIX/banner fields when DATA_GAP cannot pass the DB CHECK."""
    return {key: value for key, value in patch.items() if key != "premarket_regime"}


def upsert_market_signal_daily(trade_date: date | str, patch: dict[str, Any]) -> bool:
    if not is_supabase_admin_configured():
        return False
    require_server_write_context("upsert market_signal_daily")
    trade_date_text = _normalize_trade_date(trade_date)
    try:
        client = _get_supabase_admin_client()
        for attempt in range(_UPSERT_MAX_RETRIES):
            existing = _load_market_signal_by_trade_date(client, trade_date_text) or {}
            merged = _build_merged_row(existing, trade_date_text, patch)
            if _row_unchanged_since_read(client, trade_date_text, existing.get("updated_at")):
                _write_merged_row(client, merged)
                return True
            logger.debug(
                "[supabase_market_signal] concurrent update detected for %s, retrying (%d/%d)",
                trade_date_text,
                attempt + 1,
                _UPSERT_MAX_RETRIES,
            )
        # Retries exhausted: write anyway so the job's own data isn't silently dropped, but a
        # concurrent writer may have raced us between the last check and this final write.
        existing = _load_market_signal_by_trade_date(client, trade_date_text) or {}
        _write_merged_row(client, _build_merged_row(existing, trade_date_text, patch))
        return True
    except Exception as e:
        if _try_salvage_data_gap_without_regime(trade_date_text, patch, e):
            return False
        logger.warning("[supabase_market_signal] upsert_market_signal_daily failed: %s", e)
        return False


def _try_salvage_data_gap_without_regime(trade_date_text: str, patch: dict[str, Any], exc: BaseException) -> bool:
    """On DATA_GAP CHECK reject, persist sibling fields and keep ok=False for the job.

    Production CHECK historically omitted DATA_GAP while judge_regime emits it on VIX/A50
    fetch gaps. Returning False without salvage dropped already-fetched A50 rows and left
    the GH job green. Salvage keeps quotes/banner; callers must still fail the run until
    ``scripts/print_market_signal_premarket_check_ddl.py`` is applied.
    """
    if str((patch or {}).get("premarket_regime") or "").strip().upper() != "DATA_GAP":
        return False
    if not _is_premarket_regime_check_error(exc):
        return False
    salvage = _salvage_patch_without_premarket_regime(patch)
    if not salvage:
        return False
    try:
        client = _get_supabase_admin_client()
        existing = _load_market_signal_by_trade_date(client, trade_date_text) or {}
        _write_merged_row(client, _build_merged_row(existing, trade_date_text, salvage))
    except Exception as salvage_exc:
        logger.warning(
            "[supabase_market_signal] DATA_GAP salvage write failed for %s: %s",
            trade_date_text,
            salvage_exc,
        )
        return False
    logger.error(
        "[supabase_market_signal] DATA_GAP rejected by CHECK on %s; salvaged A50/VIX/banner "
        "without premarket_regime. Apply scripts/print_market_signal_premarket_check_ddl.py",
        trade_date_text,
    )
    return True


def load_market_signal_daily(trade_date: date | str, client: Client | None = None) -> dict[str, Any] | None:
    trade_date_text = _normalize_trade_date(trade_date)
    for source, sb in _iter_market_signal_clients(client):
        try:
            row = _load_market_signal_by_trade_date(sb, trade_date_text)
            if row:
                _log_admin_rescue(source, "load_market_signal_daily", trade_date_text)
                return row
        except Exception as e:
            logger.debug("[supabase_market_signal] load_market_signal_daily failed for client: %s", e)
            continue
    return None


def load_latest_market_signal_daily(client: Client | None = None) -> dict[str, Any] | None:
    for source, sb in _iter_market_signal_clients(client):
        try:
            if sb is None:
                continue
            merged = _merge_latest_market_signal_rows(_latest_market_signal_rows(sb))
            if merged:
                _log_admin_rescue(source, "load_latest_market_signal_daily", str(merged.get("trade_date", "")))
                return merged
        except Exception as e:
            logger.debug("[supabase_market_signal] load_latest_market_signal_daily failed for client: %s", e)
            continue
    return None


def _log_admin_rescue(source: str, fn: str, trade_date_text: str) -> None:
    """兜底通道读到东西时喊一声：说明 anon 通道刚才被 RLS 读空了。

    下游 step4_market 把「读不到行」直接折成 regime=UNKNOWN（禁买态），
    所以这条是禁买究竟出于市场还是出于权限的唯一区分依据。
    """
    if source != "admin":
        return
    logger.warning(
        "[supabase_market_signal] %s: anon 读到 0 行,已用 service key 重读到 trade_date=%s;"
        "该进程读 market_signal_daily 走的是 RLS,禁买态可能是权限而非市场",
        fn,
        trade_date_text or "unknown",
    )
