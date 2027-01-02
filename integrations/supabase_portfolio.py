"""
Supabase 投资组合读写（脚本侧）
用途：
1) 读取 USER_LIVE 持仓状态给 Step4 使用
2) 记录 AI 订单建议与每日净值快照
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from supabase import Client

from core.buy_dt import (
    POSITION_EXISTS_ERROR,
    POSITION_MISSING_ERROR,
    buy_dt_error,
)
from core.constants import (
    TABLE_DAILY_NAV,
    TABLE_PORTFOLIO_POSITIONS,
    TABLE_PORTFOLIOS,
    TABLE_TRADE_ORDERS,
    TABLE_USER_SETTINGS,
)
from core.trade_fill import BUY, Fill, Holding, apply_fill
from integrations.planet_membership import PLANET_MEMBERSHIP_URL, is_active_planet_member
from integrations.supabase_base import create_admin_client as _get_supabase_admin_client
from integrations.supabase_base import is_admin_configured as is_supabase_configured
from integrations.supabase_base import require_server_write_context

logger = logging.getLogger(__name__)

# Partial commit after position write. Must not embed upstream auth/JWT text — callers
# that auth-retry on keyword match would otherwise re-apply the same fill.
PARTIAL_FILL_WRITE_MSG = "持仓已更新但现金写入失败，请手动核对可用现金，勿重复回填同一笔成交"
# 同样不得含 invalid/expired/token 等词：with_auth_retry 按关键字判重登，命中会把同一笔回填再写一遍。
MEMBERSHIP_WRITE_DENIED_MSG = (
    f"云端持仓保存是星球会员能力（账号未开通或已到期），本次没有写入。了解并加入：{PLANET_MEMBERSHIP_URL}"
)
# update_free_cash 命中 0 行且无法确认是会员墙时用；不得含 auth 重登关键字。
CASH_WRITE_MISSING_ERROR = "现金未写入（组合不存在或未命中任何行），请核对后重试"


@dataclass(frozen=True)
class FillWriteResult:
    ok: bool
    message: str
    position_committed: bool = False


@dataclass(frozen=True)
class EquityRefreshResult:
    ok: bool
    total_equity: float | None
    message: str


def load_user_settings_admin(user_id: str) -> dict[str, Any] | None:
    user_id = str(user_id or "").strip()
    if not user_id or not is_supabase_configured():
        return None
    try:
        client = _get_supabase_admin_client()
        resp = client.table(TABLE_USER_SETTINGS).select("*").eq("user_id", user_id).limit(1).execute()
        if not resp.data:
            return None
        row = resp.data[0] or {}
        if not isinstance(row, dict):
            return None
        return row
    except Exception as e:
        logger.warning("[supabase_portfolio] load_user_settings_admin failed: %s", e)
        return None


def _normalize_buy_dt_text(raw: Any) -> str:
    text = str(raw or "").strip()
    if re.fullmatch(r"\d{8}", text):
        return text
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text.replace("-", "")
    return text


def compute_portfolio_state_signature(
    free_cash: float | int | None,
    positions: list[dict[str, Any]] | None,
) -> str:
    from core.portfolio_symbol import normalize_portfolio_code

    normalized_positions: list[dict[str, Any]] = []
    for row in positions or []:
        code = normalize_portfolio_code(str(row.get("code", "") or ""))
        if not code:
            continue
        normalized_positions.append(
            {
                "code": code,
                "shares": int(row.get("shares", 0) or 0),
                "cost_price": round(float(row.get("cost_price", row.get("cost", 0.0)) or 0.0), 4),
                "buy_dt": _normalize_buy_dt_text(row.get("buy_dt")),
            }
        )
    normalized_positions.sort(key=lambda x: x["code"])
    payload = {
        "free_cash": round(float(free_cash or 0.0), 2),
        "positions": normalized_positions,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def extract_state_signature_from_run_id(run_id: Any) -> str:
    text = str(run_id or "").strip()
    m = re.search(r"_sig([0-9a-fA-F]{8,40})$", text)
    return m.group(1).lower() if m else ""


def _is_active_trade_order_status(status: Any) -> bool:
    return str(status or "").strip().upper() not in {"", "CANCELLED", "CANCELED"}


def load_portfolio_state(portfolio_id: str = "USER_LIVE", client: Client | None = None) -> dict[str, Any] | None:
    """
    返回格式：
    {
      "portfolio_id": "...",
      "free_cash": 12345.6,
      "total_equity": 23456.7 | None,
      "positions": [{"code","name","cost","buy_dt","shares"}, ...]
    }
    """
    if client is None and not is_supabase_configured():
        return None
    try:
        client = client or _get_supabase_admin_client()
        p_resp = (
            client.table(TABLE_PORTFOLIOS)
            .select("portfolio_id,free_cash,total_equity,updated_at")
            .eq("portfolio_id", portfolio_id)
            .limit(1)
            .execute()
        )
        if not p_resp.data:
            return None
        p = p_resp.data[0]
        pos_resp = (
            client.table(TABLE_PORTFOLIO_POSITIONS)
            .select("code,name,shares,cost_price,buy_dt,stop_loss,updated_at")
            .eq("portfolio_id", portfolio_id)
            .order("code")
            .execute()
        )
        positions: list[dict[str, Any]] = []
        latest_updates: list[str] = [str(p.get("updated_at", "") or "").strip()]
        for row in pos_resp.data or []:
            row_updated_at = str(row.get("updated_at", "") or "").strip()
            if row_updated_at:
                latest_updates.append(row_updated_at)
            positions.append(
                {
                    "code": str(row.get("code", "")).strip(),
                    "name": str(row.get("name", "")).strip(),
                    "cost": float(row.get("cost_price", 0.0) or 0.0),
                    "buy_dt": str(row.get("buy_dt", "") or "").strip(),
                    "shares": int(row.get("shares", 0) or 0),
                    "stop_loss": (float(row["stop_loss"]) if row.get("stop_loss") is not None else None),
                    "updated_at": row_updated_at,
                }
            )
        state_updated_at = max((x for x in latest_updates if x), default="")
        return {
            "portfolio_id": str(p.get("portfolio_id")),
            "free_cash": float(p.get("free_cash", 0.0) or 0.0),
            "total_equity": (float(p["total_equity"]) if p.get("total_equity") is not None else None),
            "updated_at": str(p.get("updated_at", "") or "").strip(),
            "state_updated_at": state_updated_at,
            "state_signature": compute_portfolio_state_signature(p.get("free_cash", 0.0), positions),
            "positions": positions,
        }
    except Exception as e:
        logger.warning("[supabase_portfolio] load_portfolio_state failed: %s", e)
        return None


def build_user_live_portfolio_id(user_id: str) -> str:
    user_id = str(user_id or "").strip()
    return f"USER_LIVE:{user_id}"


def list_step4_targets(target_user_id: str | None = None) -> list[dict[str, Any]]:
    """
    自动发现可执行 Step4 的用户目标：
    - 来自 user_settings（必须有 user_id / tg_bot_token / tg_chat_id）
    - 自动映射 portfolio_id=USER_LIVE:<user_id>
    - 仅返回 Supabase 中已存在且结构可用的 portfolio
    """
    if not is_supabase_configured():
        return []
    try:
        client = _get_supabase_admin_client()
        query = client.table(TABLE_USER_SETTINGS).select("user_id,tg_bot_token,tg_chat_id,gemini_api_key,gemini_model")
        target_user_id = str(target_user_id or "").strip()
        if target_user_id:
            query = query.eq("user_id", target_user_id).limit(1)
        resp = query.execute()
        targets: list[dict[str, Any]] = []
        for row in resp.data or []:
            user_id = str(row.get("user_id", "") or "").strip()
            if target_user_id and user_id != target_user_id:
                continue
            tg_bot_token = str(row.get("tg_bot_token", "") or "").strip()
            tg_chat_id = str(row.get("tg_chat_id", "") or "").strip()
            if not user_id or not tg_bot_token or not tg_chat_id:
                continue
            portfolio_id = build_user_live_portfolio_id(user_id)
            p = load_portfolio_state(portfolio_id)
            if not isinstance(p, dict):
                continue
            if p.get("free_cash") is None or not isinstance(p.get("positions"), list):
                continue
            targets.append(
                {
                    "user_id": user_id,
                    "portfolio_id": portfolio_id,
                    "tg_bot_token": tg_bot_token,
                    "tg_chat_id": tg_chat_id,
                    "gemini_api_key": str(row.get("gemini_api_key", "") or "").strip(),
                    "gemini_model": str(row.get("gemini_model", "") or "").strip(),
                }
            )
        return targets
    except Exception as e:
        logger.warning("[supabase_portfolio] list_step4_targets failed: %s", e)
        return []


def _is_full_oms_idempotency_row(row: dict[str, Any]) -> bool:
    """完整 OMS 跑次才参与幂等；降级保护工单（model=degraded:*）不能挡住同日补跑。"""
    if not _is_active_trade_order_status(row.get("status")):
        return False
    model = str(row.get("model") or "").strip().lower()
    return not model.startswith("degraded:")


# PostgREST pages; hard single-shot limits previously dropped active EXIT/BUY rows
# after same-day degraded floods or repeated supersedes left hundreds of CANCELLED.
_TRADE_ORDER_PAGE = 500
_CANCEL_ID_CHUNK = 100


def check_daily_run_exists(
    portfolio_id: str,
    trade_date: str,
    state_signature: str | None = None,
) -> bool:
    """
    检查当日是否已存在同一持仓快照下的有效交易订单（幂等性检查）。
    返回 True 表示当前快照已运行过。
    """
    if not is_supabase_configured():
        return False
    try:
        client = _get_supabase_admin_client()
        expected_sig = str(state_signature or "").strip().lower()
        for row in _iter_trade_order_pages(
            client,
            select="run_id,status,created_at,model",
            portfolio_id=portfolio_id,
            trade_date=trade_date,
            exclude_cancelled=True,
            order_by=("created_at", True),
        ):
            if not _is_full_oms_idempotency_row(row):
                continue
            if not expected_sig:
                return True
            if extract_state_signature_from_run_id(row.get("run_id")) == expected_sig:
                return True
        return False
    except Exception as e:
        logger.warning("[supabase_portfolio] check_daily_run_exists failed: %s", e)
        return False


def _stop_update_want_code(code: object) -> str:
    from core.portfolio_symbol import normalize_portfolio_code

    raw = str(code or "").strip()
    return normalize_portfolio_code(raw) or raw.upper()


def _apply_position_stop_updates(
    portfolio_id: str,
    updates: list[dict[str, Any]],
    client: Client,
) -> int:
    """按库内真实 code 写止损；命中持仓却 0 行则抛错。

    Step4 / set_stop_loss 侧传入的是规范化码（``00700.HK``），库里可能仍是历史
    ``700.HK`` / 大小写变体。只 ``eq`` 规范码时 PostgREST 0 行仍算成功，ATR 上移
    止损失落库，次日强制 EXIT 继续用旧 stop。新开仓工单尚无持仓行时跳过——止损
    留在 ``trade_orders``，由 ``record_fill`` 建仓时从 APPROVED PROBE/ATTACK 工单写入。
    """
    state = load_portfolio_state(portfolio_id, client=client)
    if state is None:
        # A failed read is not evidence that these are unfilled new-entry orders.
        raise RuntimeError(f"无法读取组合，止损未写入: portfolio={portfolio_id}")
    positions = list(state.get("positions") or [])
    written = 0
    for item in updates:
        code = str(item.get("code") or "").strip()
        if not code or "stop_loss" not in item:
            continue
        want = _stop_update_want_code(code)
        row = _find_position_for_fill(positions, want)
        if row is None:
            continue
        db_code = str(row.get("code") or "").strip()
        response = (
            client.table(TABLE_PORTFOLIO_POSITIONS)
            .update({"stop_loss": item.get("stop_loss")})
            .eq("portfolio_id", portfolio_id)
            .eq("code", db_code)
            .execute()
        )
        if not getattr(response, "data", None):
            raise RuntimeError(f"止损更新未命中持仓行: portfolio={portfolio_id} code={db_code}")
        written += 1
    return written


def set_position_stops(
    portfolio_id: str,
    updates: list[dict[str, Any]],
    client: Client | None = None,
) -> tuple[bool, int]:
    """按用户 JWT 写止损价，只碰 stop_loss 列。返回 (成功, 写入条数)。

    与 update_position_stops 的区别：那个走 server_job admin 上下文（Step4 用），
    这个走用户自己的 client，供 CLI/桌面端的 set_stop_loss 工具调用。
    """
    if not updates:
        return True, 0
    try:
        write_client = _resolve_write_client(client, "set portfolio stop losses")
        return True, _apply_position_stop_updates(portfolio_id, updates, write_client)
    except Exception as e:
        logger.warning("[supabase_portfolio] set_position_stops failed: %s", e)
        return False, 0


def update_position_stops(portfolio_id: str, updates: list[dict[str, Any]]) -> bool:
    """批量更新持仓止损价。updates: [{"code": "...", "stop_loss": 12.34}, ...]"""
    if not is_supabase_configured() or not updates:
        return False
    require_server_write_context("update portfolio stop losses")
    try:
        client = _get_supabase_admin_client()
        _apply_position_stop_updates(portfolio_id, updates, client)
        return True
    except Exception as e:
        logger.warning("[supabase_portfolio] update_position_stops failed: %s", e)
        return False


def _ensure_portfolio_exists(portfolio_id: str, client: Client) -> None:
    """确保 portfolios 行存在，不存在则创建。

    必须用 insert，不能用带 ``free_cash=0`` 的 upsert。

    ``select`` 为空到真正落库之间不是原子的：另一个并发写入（常见是
    ``set_cash``）可能已经建好行并写入真实现金。若这里再 upsert
    ``free_cash=0``，PostgREST 默认 merge-duplicates 会把已写入的现金覆盖成 0。
    本地 SQLite 路径用的是 ``INSERT OR IGNORE``，云端必须同等保守——冲突时
    什么都不改，而不是把现金清零。
    """
    resp = client.table(TABLE_PORTFOLIOS).select("portfolio_id").eq("portfolio_id", portfolio_id).limit(1).execute()
    if resp.data:
        return
    try:
        client.table(TABLE_PORTFOLIOS).insert(
            {"portfolio_id": portfolio_id, "free_cash": 0, "name": "我的持仓"},
        ).execute()
    except Exception as exc:
        if _is_unique_violation(exc):
            return
        raise


def _resolve_write_client(client: Client | None, operation: str) -> Client:
    if client is not None:
        return client
    require_server_write_context(operation)
    return _get_supabase_admin_client()


def refresh_portfolio_total_equity(
    portfolio_id: str,
    client: Client | None = None,
) -> EquityRefreshResult:
    """Revalue every holding at the latest quote and persist the CNY total."""
    from core.portfolio_valuation import calculate_portfolio_valuation
    from integrations.portfolio_market_value import load_portfolio_marks

    try:
        client = _resolve_write_client(client, "refresh portfolio total equity")
        state = load_portfolio_state(portfolio_id, client=client)
        if state is None:
            return EquityRefreshResult(False, None, f"未找到组合 {portfolio_id}")
        positions = list(state.get("positions") or [])
        if positions:
            api_key = portfolio_tickflow_key(portfolio_id, client)
            if not api_key:
                return EquityRefreshResult(False, None, "未配置 TickFlow API Key")
            prices, rates = load_portfolio_marks(positions, api_key)
        else:
            prices, rates = {}, {"CNY": 1.0}
        valuation = calculate_portfolio_valuation(float(state.get("free_cash", 0.0) or 0.0), positions, prices, rates)
        payload = {"total_equity": valuation.total_equity, "updated_at": datetime.now(UTC).isoformat()}
        client.table(TABLE_PORTFOLIOS).update(payload).eq("portfolio_id", portfolio_id).execute()
        return EquityRefreshResult(True, valuation.total_equity, f"总权益已刷新为 {valuation.total_equity:,.2f}")
    except Exception as exc:
        logger.warning("[supabase_portfolio] refresh total_equity failed: %s", exc)
        return EquityRefreshResult(False, None, str(exc))


def portfolio_tickflow_key(portfolio_id: str, client: Client) -> str:
    fallback = os.getenv("TICKFLOW_API_KEY", "").strip()
    prefix, separator, user_id = str(portfolio_id or "").partition(":")
    if prefix != "USER_LIVE" or not separator or not user_id:
        return fallback
    response = client.table(TABLE_USER_SETTINGS).select("tickflow_api_key").eq("user_id", user_id).limit(1).execute()
    rows = response.data or []
    return str(rows[0].get("tickflow_api_key", "") or "").strip() if rows else fallback


def _mutation_message(message: str, portfolio_id: str, client: Client, refresh_equity: bool) -> str:
    if not refresh_equity:
        return message
    refreshed = refresh_portfolio_total_equity(portfolio_id, client=client)
    suffix = refreshed.message if refreshed.ok else f"总权益刷新失败：{refreshed.message}"
    return f"{message}；{suffix}"


def _base_position_row(portfolio_id: str, position: dict[str, Any]) -> tuple[str, dict[str, Any]] | tuple[None, str]:
    from core.portfolio_symbol import normalize_portfolio_code

    code = normalize_portfolio_code(str(position.get("code", "")))
    if not code:
        return None, f"无效的股票代码: {position.get('code', '')}"
    row = {
        "portfolio_id": portfolio_id,
        "code": code,
        "name": str(position.get("name", "") or "").strip(),
        "shares": int(position.get("shares", 0) or 0),
        "cost_price": float(position.get("cost_price", 0) or 0),
    }
    # Optional: record_fill seeds entry stops from the APPROVED PROBE/ATTACK ticket.
    # Omit the key entirely when absent so update_position does not clear an existing stop.
    if "stop_loss" in position:
        raw_stop = position.get("stop_loss")
        if raw_stop is not None:
            stop = float(raw_stop)
            if stop > 0:
                row["stop_loss"] = stop
    return code, row


def _with_validated_buy_dt(
    row: dict[str, Any], position: dict[str, Any], *, required: bool
) -> tuple[dict[str, Any], str]:
    buy_dt = str(position.get("buy_dt", "") or "").strip()
    error = buy_dt_error(buy_dt, required=required)
    if error:
        return row, error
    if buy_dt:
        row["buy_dt"] = buy_dt
    return row, ""


def _is_unique_violation(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "duplicate" in text or "23505" in text or "unique constraint" in text


def _failure_text(exc: BaseException) -> str:
    return MEMBERSHIP_WRITE_DENIED_MSG if "row-level security" in str(exc).lower() else str(exc)


def _write_denied(portfolio_id: str, client: Client) -> bool:
    """update/delete 被 RLS 拒绝时不报错，只是命中 0 行，和「行不存在」同形，只能靠会员状态区分。"""
    owner = portfolio_id.split(":", 1)[1] if ":" in portfolio_id else ""
    return is_active_planet_member(client, owner) is False


def upsert_position(
    portfolio_id: str,
    position: dict[str, Any],
    client: Client | None = None,
    *,
    refresh_equity: bool = True,
) -> tuple[bool, str]:
    """成交回填兜底：先 update，仅当持仓不存在且 buy_dt 合法时才 insert。"""
    ok, msg = update_position(portfolio_id, position, client=client, refresh_equity=refresh_equity)
    if ok or msg != POSITION_MISSING_ERROR:
        return ok, msg
    return insert_position(portfolio_id, position, client=client, refresh_equity=refresh_equity)


def insert_position(
    portfolio_id: str,
    position: dict[str, Any],
    client: Client | None = None,
    *,
    refresh_equity: bool = True,
) -> tuple[bool, str]:
    """Insert-only. Missing or invalid buy_dt fails without writing."""
    code, row = _base_position_row(portfolio_id, position)
    if code is None:
        return False, str(row)
    row, error = _with_validated_buy_dt(row, position, required=True)
    if error:
        return False, error
    try:
        client = _resolve_write_client(client, "insert portfolio position")
        _ensure_portfolio_exists(portfolio_id, client)
        existing_rows = _list_position_rows(portfolio_id, client)
        if existing_rows is None:
            return False, f"无法读取持仓，拒绝新增: portfolio={portfolio_id}"
        if _find_position_for_fill(existing_rows, code) is not None:
            return False, POSITION_EXISTS_ERROR
        client.table(TABLE_PORTFOLIO_POSITIONS).insert(row).execute()
        return True, _mutation_message(f"{code} 已新增", portfolio_id, client, refresh_equity)
    except Exception as e:
        logger.warning("[supabase_portfolio] insert_position failed: %s", e)
        if _is_unique_violation(e):
            return False, POSITION_EXISTS_ERROR
        return False, _failure_text(e)


def update_position(
    portfolio_id: str,
    position: dict[str, Any],
    client: Client | None = None,
    *,
    refresh_equity: bool = True,
) -> tuple[bool, str]:
    """Update-only. Does not insert a missing row. Empty buy_dt leaves the original date."""
    code, row = _base_position_row(portfolio_id, position)
    if code is None:
        return False, str(row)
    row, error = _with_validated_buy_dt(row, position, required=False)
    if error:
        return False, error
    try:
        client = _resolve_write_client(client, "update portfolio position")
        existing_rows = _list_position_rows(portfolio_id, client)
        if existing_rows is None:
            return False, f"无法读取持仓，拒绝更新: portfolio={portfolio_id}"
        matched = _find_position_for_fill(existing_rows, code)
        if matched is None:
            return False, POSITION_MISSING_ERROR
        db_code = str(matched.get("code") or "").strip()
        response = (
            client.table(TABLE_PORTFOLIO_POSITIONS)
            .update(row)
            .eq("portfolio_id", portfolio_id)
            .eq("code", db_code)
            .execute()
        )
        if not getattr(response, "data", None):
            return False, MEMBERSHIP_WRITE_DENIED_MSG if _write_denied(portfolio_id, client) else POSITION_MISSING_ERROR
        return True, _mutation_message(f"{code} 已更新", portfolio_id, client, refresh_equity)
    except Exception as e:
        logger.warning("[supabase_portfolio] update_position failed: %s", e)
        return False, _failure_text(e)


def delete_position(
    portfolio_id: str,
    code: str,
    client: Client | None = None,
    *,
    refresh_equity: bool = True,
) -> tuple[bool, str]:
    """删除单个持仓。

    必须按库内真实 ``code`` 主键删，并在 0 行时失败。``record_fill`` 清仓会先
    按规范化码命中持仓，再调这里；若只按规范码 ``eq`` 且不看返回行数，遇到历史
    未补零/大小写不一致的港美代码会「删空成功」后仍给现金入账，仓位却还在。
    """
    targets = _position_delete_targets(code)
    if not targets:
        return False, f"无效的股票代码: {code}"
    try:
        client = _resolve_write_client(client, "delete portfolio position")
        deleted = _delete_position_rows(client, portfolio_id, targets)
        if not deleted:
            return False, MEMBERSHIP_WRITE_DENIED_MSG if _write_denied(portfolio_id, client) else POSITION_MISSING_ERROR
        return True, _mutation_message(f"{deleted} 已删除", portfolio_id, client, refresh_equity)
    except Exception as e:
        logger.warning("[supabase_portfolio] delete_position failed: %s", e)
        return False, _failure_text(e)


def _list_position_rows(portfolio_id: str, client: Client) -> list[dict[str, Any]] | None:
    """Read position rows for alias matching. None = read failed (fail closed)."""
    try:
        response = (
            client.table(TABLE_PORTFOLIO_POSITIONS)
            .select("code,name,shares,cost_price,buy_dt,stop_loss")
            .eq("portfolio_id", portfolio_id)
            .execute()
        )
        return list(response.data or [])
    except Exception as exc:
        logger.warning("[supabase_portfolio] list positions failed for %s: %s", portfolio_id, exc)
        return None


def _position_delete_targets(code: str) -> list[str]:
    from core.portfolio_symbol import normalize_portfolio_code

    raw = str(code or "").strip()
    canonical = normalize_portfolio_code(raw) or raw.upper()
    targets: list[str] = []
    for candidate in (raw, canonical, raw.upper()):
        text = str(candidate or "").strip()
        if text and text not in targets:
            targets.append(text)
    return targets


def _delete_position_rows(client: Client, portfolio_id: str, targets: list[str]) -> str:
    deleted = ""
    for target in targets:
        response = (
            client.table(TABLE_PORTFOLIO_POSITIONS)
            .delete()
            .eq("portfolio_id", portfolio_id)
            .eq("code", target)
            .execute()
        )
        if getattr(response, "data", None):
            deleted = target
    return deleted


def _persist_filled_holding(
    portfolio_id: str,
    existing: dict[str, Any] | None,
    holding: Holding,
    client: Client,
    *,
    stop_loss: float | None = None,
) -> tuple[bool, str]:
    payload: dict[str, Any] = {
        "code": holding.code,
        "name": holding.name,
        "shares": holding.shares,
        "cost_price": holding.cost_price,
        "buy_dt": holding.buy_dt,
    }
    # Step4 cannot write stops for brand-new entries (no position row yet); the stop
    # lives on trade_orders until fill. Seed only when the holding still has none —
    # never lower a stop the user or a later HOLD already raised.
    if stop_loss is not None and stop_loss > 0 and _position_stop_missing(existing):
        payload["stop_loss"] = float(stop_loss)
    writer = insert_position if existing is None else update_position
    return writer(portfolio_id, payload, client=client, refresh_equity=False)


def _position_stop_missing(existing: dict[str, Any] | None) -> bool:
    if existing is None:
        return True
    raw = existing.get("stop_loss")
    if raw is None:
        return True
    try:
        return float(raw) <= 0
    except (TypeError, ValueError):
        return True


def _as_iso_trade_date(raw: str) -> str | None:
    from core.buy_dt import parse_buy_dt

    parsed = parse_buy_dt(str(raw or "").strip())
    return parsed.strftime("%Y-%m-%d") if parsed else None


def _trading_sessions_after(start: date, end: date) -> int:
    """Count A-share sessions in (start, end]. Next session after ``start`` → 1."""
    if end <= start:
        return 0
    calendar_gap = (end - start).days
    if calendar_gap > 25:
        return calendar_gap
    from utils.trading_clock import is_a_share_trading_day

    cur = start
    count = 0
    while cur < end:
        cur += timedelta(days=1)
        if is_a_share_trading_day(cur):
            count += 1
    return count


def _entry_stop_ticket_recent(ticket_day: date, fill_day: date) -> bool:
    """Whether an APPROVED entry ticket is recent enough to seed a fill stop.

    Overnight / weekend fills stay inside 5 calendar days. National Day and
    Spring Festival push the next session past that window, so also accept a
    fill within 2 trading sessions when the calendar gap is still ≤15 days.
    """
    gap = (fill_day - ticket_day).days
    if gap < 0:
        return False
    if gap <= 5:
        return True
    if gap > 15:
        return False
    return 1 <= _trading_sessions_after(ticket_day, fill_day) <= 2


def _approved_entry_stop_loss(
    client: Client,
    portfolio_id: str,
    code: str,
    trade_date: str,
) -> float | None:
    """Read the protective stop from a recent APPROVED PROBE/ATTACK ticket.

    Fill may land the morning after Step4 (ticket ``trade_date`` = T, fill date = T+1),
    so exact-date match is preferred; otherwise same-code tickets in the recent
    overnight / next-session window count (incl. long holiday calendar gaps).
    """
    from core.portfolio_symbol import normalize_portfolio_code

    fill_iso = _as_iso_trade_date(trade_date)
    if not fill_iso:
        return None
    want = normalize_portfolio_code(code) or str(code).strip().upper()
    try:
        rows = (
            client.table(TABLE_TRADE_ORDERS)
            .select("code,action,status,stop_loss,trade_date,created_at")
            .eq("portfolio_id", portfolio_id)
            .eq("status", "APPROVED")
            .in_("action", ["PROBE", "ATTACK"])
            .order("trade_date", desc=True)
            .limit(100)
            .execute()
            .data
            or []
        )
    except Exception as exc:
        logger.warning("[supabase_portfolio] entry stop lookup failed: %s", exc)
        return None
    fill_day = datetime.strptime(fill_iso, "%Y-%m-%d").date()
    exact: float | None = None
    recent: float | None = None
    for row in rows:
        raw_code = str(row.get("code") or "").strip()
        if (normalize_portfolio_code(raw_code) or raw_code.upper()) != want:
            continue
        try:
            stop = float(row["stop_loss"]) if row.get("stop_loss") is not None else None
        except (TypeError, ValueError):
            stop = None
        if stop is None or stop <= 0:
            continue
        ticket_iso = _as_iso_trade_date(str(row.get("trade_date") or ""))
        if ticket_iso == fill_iso:
            exact = stop
            break
        if ticket_iso and recent is None:
            ticket_day = datetime.strptime(ticket_iso, "%Y-%m-%d").date()
            if _entry_stop_ticket_recent(ticket_day, fill_day):
                recent = stop
    return exact if exact is not None else recent


def _seedable_entry_stop(client: Client, portfolio_id: str, fill: Fill) -> float | None:
    stop = _approved_entry_stop_loss(client, portfolio_id, fill.code, fill.trade_date)
    if stop is None or stop < fill.price:
        return stop
    # 写进持仓的止损绕过新仓保护期，不低于成交价时下一轮 Step4 会直接强制 EXIT。
    logger.warning(
        "[supabase_portfolio] entry stop %s >= fill price %s for %s, not seeded", stop, fill.price, fill.code
    )
    return None


def _canonicalize_fill(fill: Fill) -> Fill | None:
    """CLI 可能传入大小写/补零不一致的港美代码；写路径必须先收成账本规范码。"""
    from core.portfolio_symbol import normalize_portfolio_code

    code = normalize_portfolio_code(fill.code)
    if not code:
        return None
    if code == fill.code:
        return fill
    return Fill(
        code=code,
        side=fill.side,
        shares=fill.shares,
        price=fill.price,
        trade_date=fill.trade_date,
        name=fill.name,
    )


def _fill_fx_to_cny(code: str) -> float:
    """回填用的报价币→人民币汇率；缺汇率时抛 ValueError，由 record_fill 转成失败结果。"""
    from core.portfolio_valuation import portfolio_currency
    from integrations.portfolio_market_value import load_cny_rates

    currency = portfolio_currency(code)
    if currency == "CNY":
        return 1.0
    rate = float(load_cny_rates({currency}).get(currency, 0.0) or 0.0)
    if rate <= 0:
        raise ValueError(f"缺少 {currency}->CNY 汇率，拒绝回填以免把外币金额写入人民币现金")
    return rate


def _find_position_for_fill(positions: list[dict[str, Any]], code: str) -> dict[str, Any] | None:
    from core.portfolio_symbol import normalize_portfolio_code

    for row in positions:
        raw = str(row.get("code", "") or "").strip()
        if (normalize_portfolio_code(raw) or raw.upper()) == code:
            return row
    return None


def record_fill(portfolio_id: str, fill: Fill, client: Client | None = None) -> FillWriteResult:
    """把一笔真实成交写回持仓与现金。

    先读当前状态再算，所以必须串行调用；同一账户并发回填会互相覆盖。人工录入的
    使用场景下这个约束是成立的，换成自动对接券商前需要改成带版本号的乐观锁。

    港美报价是外币、``free_cash`` 是人民币：落库前必须拿到正汇率，否则拒绝回填，
    避免把美元/港元名义金额直接写入人民币现金。
    """
    fill = _canonicalize_fill(fill)
    if fill is None:
        return FillWriteResult(False, "无效的股票代码：A股用6位数字，港股用00700.HK，美股用AAPL.US")
    try:
        fx_to_cny = _fill_fx_to_cny(fill.code)
        client = _resolve_write_client(client, "record trade fill")
        state = load_portfolio_state(portfolio_id, client=client)
        if state is None:
            return FillWriteResult(False, f"未找到组合 {portfolio_id}")
        row = _find_position_for_fill(state["positions"], fill.code)
        holding = (
            Holding(
                code=fill.code,
                name=str(row.get("name", "") or ""),
                shares=int(row.get("shares", 0) or 0),
                cost_price=float(row.get("cost", 0) or 0),
                buy_dt=str(row.get("buy_dt", "") or ""),
            )
            if row
            else None
        )
        result = apply_fill(holding, float(state["free_cash"]), fill, fx_to_cny=fx_to_cny)
    except ValueError as exc:
        return FillWriteResult(False, str(exc))
    except Exception as exc:
        logger.warning("[supabase_portfolio] record_fill failed: %s", exc)
        return FillWriteResult(False, str(exc))

    if result.holding is None:
        # 用库内原码删：find 已按 normalize 命中，delete 若只 eq 规范码会漏删旧键。
        db_code = str((row or {}).get("code") or fill.code)
        ok, msg = delete_position(portfolio_id, db_code, client=client, refresh_equity=False)
    else:
        entry_stop = None
        if fill.side == BUY and _position_stop_missing(row):
            entry_stop = _seedable_entry_stop(client, portfolio_id, fill)
        ok, msg = _persist_filled_holding(portfolio_id, row, result.holding, client, stop_loss=entry_stop)
    if not ok:
        return FillWriteResult(False, f"持仓写入失败：{msg}")
    ok, msg = update_free_cash(portfolio_id, result.cash, client=client, refresh_equity=False)
    if not ok:
        logger.warning("[supabase_portfolio] cash write failed after position update: %s", msg)
        return FillWriteResult(False, PARTIAL_FILL_WRITE_MSG, position_committed=True)
    refresh = refresh_portfolio_total_equity(portfolio_id, client=client)
    refresh_msg = refresh.message if refresh.ok else f"总权益刷新失败：{refresh.message}"
    return FillWriteResult(
        True,
        f"{result.note}；可用现金 {result.cash:,.2f}；{refresh_msg}",
        position_committed=True,
    )


def update_free_cash(
    portfolio_id: str,
    free_cash: float,
    client: Client | None = None,
    *,
    refresh_equity: bool = True,
) -> tuple[bool, str]:
    """更新可用资金。"""
    try:
        client = _resolve_write_client(client, "update portfolio cash")
        _ensure_portfolio_exists(portfolio_id, client)
        response = (
            client.table(TABLE_PORTFOLIOS).update({"free_cash": free_cash}).eq("portfolio_id", portfolio_id).execute()
        )
        # RLS 拒绝时 PostgREST 返回空 data 且不报错；会员查询失败时也不能当成已写入。
        if not getattr(response, "data", None):
            return False, (
                MEMBERSHIP_WRITE_DENIED_MSG if _write_denied(portfolio_id, client) else CASH_WRITE_MISSING_ERROR
            )
        message = f"可用资金已更新为 {free_cash:,.2f}"
        return True, _mutation_message(message, portfolio_id, client, refresh_equity)
    except Exception as e:
        logger.warning("[supabase_portfolio] update_free_cash failed: %s", e)
        return False, _failure_text(e)


def save_ai_trade_orders(
    *,
    run_id: str,
    portfolio_id: str,
    model: str,
    trade_date: str,
    market_view: str,
    orders: list[dict[str, Any]],
) -> bool:
    if not is_supabase_configured():
        return False
    if not orders:
        return True
    require_server_write_context("insert trade_orders")
    try:
        client = _get_supabase_admin_client()
        payload: list[dict[str, Any]] = []
        for o in orders:
            payload.append(
                {
                    "run_id": run_id,
                    "portfolio_id": portfolio_id,
                    "trade_date": trade_date,
                    "model": model,
                    "market_view": market_view or "",
                    "code": str(o.get("code", "")).strip(),
                    "name": str(o.get("name", "")).strip(),
                    "action": str(o.get("action", "")).strip(),
                    "status": str(o.get("status", "")).strip(),
                    "shares": int(o.get("shares", 0) or 0),
                    "price_hint": (float(o["price_hint"]) if o.get("price_hint") is not None else None),
                    "amount": float(o.get("amount", 0.0) or 0.0),
                    "stop_loss": (float(o["stop_loss"]) if o.get("stop_loss") is not None else None),
                    "max_loss": float(o.get("max_loss", 0.0) or 0.0),
                    "drawdown_ratio": float(o.get("drawdown_ratio", 0.0) or 0.0),
                    "reason": str(o.get("reason", "") or ""),
                    "tape_condition": str(o.get("tape_condition", "") or ""),
                    "invalidate_condition": str(o.get("invalidate_condition", "") or ""),
                    "created_at": datetime.now(UTC).isoformat(),
                }
            )
        client.table(TABLE_TRADE_ORDERS).insert(payload).execute()
        return True
    except Exception as e:
        logger.warning("[supabase_portfolio] save_ai_trade_orders failed: %s", e)
        return False


def _iter_trade_order_pages(
    client: Client,
    *,
    select: str,
    portfolio_id: str,
    trade_date: str | None = None,
    only_run_id: str | None = None,
    exclude_run_id: str | None = None,
    actions: tuple[str, ...] | None = None,
    exclude_cancelled: bool = False,
    order_by: tuple[str, bool] = ("created_at", True),
    page_size: int = _TRADE_ORDER_PAGE,
):
    """Yield trade_orders rows with pagination; never silently drop a page."""
    offset = 0
    order_col, descending = order_by
    while True:
        query = client.table(TABLE_TRADE_ORDERS).select(select).eq("portfolio_id", portfolio_id)
        if trade_date:
            query = query.eq("trade_date", trade_date)
        if only_run_id:
            query = query.eq("run_id", only_run_id)
        elif exclude_run_id:
            query = query.neq("run_id", exclude_run_id)
        if actions:
            query = query.in_("action", list(actions))
        if exclude_cancelled:
            # Skip already-cancelled history so supersede scans stay on live tickets.
            query = query.not_.in_("status", ["CANCELLED", "CANCELED"])
        # 同日大量工单时单靠 order_col 有并列，跨页会漏行或重复，id 兜底保证顺序稳定。
        query = query.order(order_col, desc=descending).order("id").range(offset, offset + page_size - 1)
        batch = list(query.execute().data or [])
        yield from batch
        if len(batch) < page_size:
            return
        offset += page_size


def _cancel_trade_order_ids(client: Client, active_rows: list[tuple[Any, str]]) -> None:
    """按 id 分块取消；中段失败时把已取消行恢复到原 status，避免半截 supersede。"""
    done: list[tuple[Any, str]] = []
    try:
        for start in range(0, len(active_rows), _CANCEL_ID_CHUNK):
            chunk = active_rows[start : start + _CANCEL_ID_CHUNK]
            ids = [row_id for row_id, _status in chunk]
            client.table(TABLE_TRADE_ORDERS).update({"status": "CANCELLED"}).in_("id", ids).execute()
            done.extend(chunk)
    except Exception:
        _restore_trade_order_statuses(client, done)
        raise


def _restore_trade_order_statuses(client: Client, rows: list[tuple[Any, str]]) -> None:
    by_status: dict[str, list[Any]] = {}
    for row_id, status in rows:
        key = str(status or "").strip() or "APPROVED"
        by_status.setdefault(key, []).append(row_id)
    for status, ids in by_status.items():
        for start in range(0, len(ids), _CANCEL_ID_CHUNK):
            chunk = ids[start : start + _CANCEL_ID_CHUNK]
            try:
                client.table(TABLE_TRADE_ORDERS).update({"status": status}).in_("id", chunk).execute()
            except Exception:
                logger.exception(
                    "[supabase_portfolio] restore trade_orders after partial cancel failed: status=%s count=%s",
                    status,
                    len(chunk),
                )


def cancel_trade_orders(
    *,
    portfolio_id: str,
    trade_date: str,
    exclude_run_id: str | None = None,
    only_run_id: str | None = None,
    raise_on_error: bool = False,
) -> int:
    if not is_supabase_configured():
        return 0
    require_server_write_context("cancel trade_orders")
    try:
        client = _get_supabase_admin_client()
        active_rows = [
            (row["id"], str(row.get("status") or ""))
            for row in _iter_trade_order_pages(
                client,
                select="id,status,run_id",
                portfolio_id=portfolio_id,
                trade_date=trade_date,
                only_run_id=only_run_id,
                exclude_run_id=exclude_run_id,
                exclude_cancelled=True,
            )
            if row.get("id") is not None and _is_active_trade_order_status(row.get("status"))
        ]
        if active_rows:
            _cancel_trade_order_ids(client, active_rows)
        return len(active_rows)
    except Exception as e:
        logger.warning("[supabase_portfolio] cancel_trade_orders failed: %s", e)
        if raise_on_error:
            raise
        return 0


def load_recent_trade_orders(
    portfolio_id: str,
    *,
    limit: int = 200,
    min_run_dates: int = 15,
) -> list[dict]:
    """近期工单，用于识别反复发出却没被执行的离场建议。

    按 trade_date 分页直至覆盖足够多个 OMS 运行日。同日 HOLD/NO_TRADE/降级工单
    若只取固定 limit 行，会把跨日 EXIT 历史挤出窗口，未执行止损审计与 ATTACK
    冻结会静默失效。
    """
    if not is_supabase_configured():
        return []
    try:
        client = _get_supabase_admin_client()
        rows: list[dict] = []
        run_dates: set[str] = set()
        floor = max(int(limit), 1)
        date_goal = max(int(min_run_dates), 1)
        # Same-day floods can be huge; keep a hard ceiling so a pathological table
        # cannot unbounded-load the Step4 process.
        hard_cap = max(floor * 25, date_goal * _TRADE_ORDER_PAGE, 2000)
        for row in _iter_trade_order_pages(
            client,
            select="code,name,action,status,trade_date",
            portfolio_id=portfolio_id,
            order_by=("trade_date", True),
        ):
            rows.append(row)
            day = str(row.get("trade_date") or "").strip()[:10]
            if day:
                run_dates.add(day)
            if len(run_dates) >= date_goal and len(rows) >= floor:
                break
            if len(rows) >= hard_cap:
                break
        return rows
    except Exception as e:
        logger.warning("[supabase_portfolio] load_recent_trade_orders failed: %s", e)
        return []


def upsert_daily_nav(
    *,
    portfolio_id: str,
    trade_date: str,
    free_cash: float,
    total_equity: float,
    positions_value: float,
    day_pnl: float | None = None,
    day_pnl_pct: float | None = None,
    position_day_pnl: list[dict[str, Any]] | None = None,
) -> bool:
    if not is_supabase_configured():
        return False
    require_server_write_context("upsert daily_nav")
    try:
        client = _get_supabase_admin_client()
        payload = {
            "portfolio_id": portfolio_id,
            "trade_date": trade_date,
            "free_cash": float(free_cash),
            "positions_value": float(positions_value),
            "total_equity": float(total_equity),
            "updated_at": datetime.now(UTC).isoformat(),
        }
        if day_pnl is not None:
            payload["day_pnl"] = float(day_pnl)
            payload["day_pnl_pct"] = float(day_pnl_pct or 0.0)
            payload["position_day_pnl"] = list(position_day_pnl or [])
        client.table(TABLE_DAILY_NAV).upsert(
            payload,
            on_conflict="portfolio_id,trade_date",
        ).execute()
        return True
    except Exception as e:
        logger.warning("[supabase_portfolio] upsert_daily_nav failed: %s", e)
        return False


def load_daily_nav_day_pnl(portfolio_id: str, trade_date: str) -> dict[str, Any] | None:
    """读取已落库的当日盈亏；缺列或未计算时返回 None，不补算。"""
    if not portfolio_id or not trade_date or not is_supabase_configured():
        return None
    try:
        client = _get_supabase_admin_client()
        resp = (
            client.table(TABLE_DAILY_NAV)
            .select("day_pnl,day_pnl_pct,position_day_pnl")
            .eq("portfolio_id", portfolio_id)
            .eq("trade_date", trade_date)
            .limit(1)
            .execute()
        )
        row = (resp.data or [None])[0]
        if not isinstance(row, dict) or row.get("day_pnl") is None:
            return None
        positions = row.get("position_day_pnl") or []
        return {
            "day_pnl": float(row["day_pnl"]),
            "day_pnl_pct": float(row.get("day_pnl_pct") or 0.0),
            "positions": list(positions) if isinstance(positions, list) else [],
        }
    except Exception as e:
        logger.warning("[supabase_portfolio] load_daily_nav_day_pnl failed: %s", e)
        return None
