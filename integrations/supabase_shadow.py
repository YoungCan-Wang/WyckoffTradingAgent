"""影子账本表读写。只碰 shadow_*，禁止写入 USER_LIVE 实盘表。"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from core.constants import (
    TABLE_SHADOW_ACCOUNT,
    TABLE_SHADOW_EVENTS,
    TABLE_SHADOW_NAV_DAILY,
    TABLE_SHADOW_POSITIONS,
    TABLE_SHADOW_TRADE_PLANS,
)
from core.shadow_ledger import INITIAL_CAPITAL, SHADOW_ACCOUNT_ID, ShadowBook, ShadowPlan, ShadowPosition
from integrations.supabase_base import create_admin_client as _admin
from integrations.supabase_base import is_admin_configured as _configured
from integrations.supabase_base import require_server_write_context

logger = logging.getLogger(__name__)

_PAGE_SIZE = 1000

_LIVE_TABLES = frozenset({"portfolios", "portfolio_positions", "trade_orders", "daily_nav"})
_SHADOW_TABLES = frozenset(
    {
        TABLE_SHADOW_ACCOUNT,
        TABLE_SHADOW_POSITIONS,
        TABLE_SHADOW_EVENTS,
        TABLE_SHADOW_NAV_DAILY,
        TABLE_SHADOW_TRADE_PLANS,
    }
)


def assert_shadow_account(account_id: str) -> str:
    text = str(account_id or "").strip()
    if not text.startswith("USER_SHADOW:"):
        raise ValueError(f"影子账本拒绝非 USER_SHADOW 账户: {account_id}")
    if text.startswith("USER_LIVE"):
        raise ValueError("影子账本禁止写入 USER_LIVE")
    return text


def _table(name: str):
    if name in _LIVE_TABLES or name not in _SHADOW_TABLES:
        raise ValueError(f"影子账本禁止访问表 {name}")
    require_server_write_context(f"write {name}")
    return _admin().table(name)


def seed_shadow_account(account_id: str = SHADOW_ACCOUNT_ID) -> None:
    if not _configured():
        return
    account_id = assert_shadow_account(account_id)
    existing = _table(TABLE_SHADOW_ACCOUNT).select("account_id").eq("account_id", account_id).limit(1).execute()
    if existing.data:
        return
    _table(TABLE_SHADOW_ACCOUNT).insert(
        {
            "account_id": account_id,
            "cash": INITIAL_CAPITAL,
            "equity": INITIAL_CAPITAL,
            "market_value": 0,
            "initial_capital": INITIAL_CAPITAL,
        }
    ).execute()


def _money_or_default(value: object, default: float) -> float:
    # ``0`` is a real cash balance after a fill that exhausts the book; ``x or default``
    # would treat it as missing and reinflate to INITIAL_CAPITAL on the next session.
    if value is None or value == "":
        return float(default)
    return float(value)


def load_shadow_book(account_id: str = SHADOW_ACCOUNT_ID) -> ShadowBook:
    account_id = assert_shadow_account(account_id)
    seed_shadow_account(account_id)
    acc = (_table(TABLE_SHADOW_ACCOUNT).select("*").eq("account_id", account_id).limit(1).execute().data or [{}])[0]
    rows = _table(TABLE_SHADOW_POSITIONS).select("*").eq("account_id", account_id).execute().data or []
    positions = {str(row["code"]): _row_to_position(row) for row in rows if int(row.get("shares") or 0) > 0}
    return ShadowBook(
        cash=_money_or_default(acc.get("cash"), INITIAL_CAPITAL),
        initial_capital=_money_or_default(acc.get("initial_capital"), INITIAL_CAPITAL),
        positions=positions,
    )


def load_planned(account_id: str = SHADOW_ACCOUNT_ID) -> list[ShadowPlan]:
    account_id = assert_shadow_account(account_id)
    rows = (
        _table(TABLE_SHADOW_TRADE_PLANS).select("*").eq("account_id", account_id).eq("status", "planned").execute().data
        or []
    )
    return [_row_to_plan(row) for row in rows]


def load_filled_trade_events(account_id: str = SHADOW_ACCOUNT_ID) -> list[dict[str, Any]]:
    """全部 buy/sell 流水（分页读满，截断会让回合配错对）。"""
    account_id = assert_shadow_account(account_id)
    rows: list[dict[str, Any]] = []
    while True:
        page = (
            _table(TABLE_SHADOW_EVENTS)
            .select("event_key,as_of,code,name,event_type,price,qty,payload")
            .eq("account_id", account_id)
            .in_("event_type", ["buy", "sell"])
            .order("as_of")
            .order("event_key")
            .range(len(rows), len(rows) + _PAGE_SIZE - 1)
            .execute()
            .data
            or []
        )
        rows.extend(page)
        if len(page) < _PAGE_SIZE:
            return rows


def merge_event_payload(account_id: str, event_key: str, patch: dict[str, Any], current: dict[str, Any]) -> bool:
    """返回是否真的改到一行；过滤条件落空时 update 不报错，只返回空 data。"""
    account_id = assert_shadow_account(account_id)
    result = (
        _table(TABLE_SHADOW_EVENTS)
        .update({"payload": {**current, **patch}})
        .eq("account_id", account_id)
        .eq("event_key", event_key)
        .execute()
    )
    return bool(result.data)


def persist_shadow_session(
    *,
    account_id: str,
    as_of: date,
    book: ShadowBook,
    fills: list[ShadowPlan],
    new_plans: list[ShadowPlan],
    nav: dict[str, float],
) -> None:
    if not _configured():
        raise RuntimeError("Supabase 未配置，影子账本无法落库")
    account_id = assert_shadow_account(account_id)
    seed_shadow_account(account_id)
    # 先落计划状态再改账本：plan status 是成交幂等闸。若先写 cash/positions
    # 再 upsert plans 失败，下次 load_planned 仍会捞到旧 planned，买单被再兑一次。
    _upsert_plans(account_id, fills + new_plans)
    _upsert_account(account_id, as_of, book, nav)
    _replace_positions(account_id, book)
    _insert_events(account_id, as_of, fills)
    _upsert_nav(account_id, as_of, nav)


def _upsert_account(account_id: str, as_of: date, book: ShadowBook, nav: dict[str, float]) -> None:
    _table(TABLE_SHADOW_ACCOUNT).upsert(
        {
            "account_id": account_id,
            "cash": nav["cash"],
            "equity": nav["equity"],
            "market_value": nav["market_value"],
            "initial_capital": book.initial_capital,
            "as_of": as_of.isoformat(),
        },
        on_conflict="account_id",
    ).execute()


def topup_shadow_cash(
    amount: float,
    *,
    deposit_id: str,
    as_of: date,
    account_id: str = SHADOW_ACCOUNT_ID,
) -> dict[str, Any]:
    """Idempotently credit cash and initial_capital on a shadow account without distorting PnL."""
    if not _configured():
        raise RuntimeError("Supabase 未配置，影子账本无法充值")
    clean_id = str(deposit_id or "").strip()
    if not clean_id:
        raise ValueError("deposit_id 不能为空")
    delta = round(float(amount), 2)
    if delta <= 0:
        raise ValueError("充值金额必须大于 0")
    account_id = assert_shadow_account(account_id)
    dep_key = f"{account_id}:deposit:{clean_id}"
    existing = (
        _table(TABLE_SHADOW_EVENTS)
        .select("event_key,payload")
        .eq("account_id", account_id)
        .eq("event_key", dep_key)
        .limit(1)
        .execute()
        .data
        or []
    )
    if existing:
        # Event is the claim token and may land before cash/nav; finish a torn write on retry.
        return _reconcile_existing_topup(account_id, dep_key, as_of, existing[0])

    book = load_shadow_book(account_id)
    prev_cash, prev_cap = round(book.cash, 2), round(book.initial_capital, 2)
    book.cash = round(book.cash + delta, 2)
    book.initial_capital = round(book.initial_capital + delta, 2)
    nav = book_nav_summary(book)
    # Claim deposit_id before mutating balances so a crash mid-write can repair via reconcile.
    _record_deposit_event(account_id, dep_key, clean_id, as_of, delta, prev_cash, prev_cap, book)
    _upsert_account(account_id, as_of, book, nav)
    _upsert_topup_nav(account_id, as_of, nav)
    return {
        "applied": True,
        "event_key": dep_key,
        "amount": delta,
        "prev_cash": prev_cash,
        "prev_initial_capital": prev_cap,
        **nav,
    }


def _reconcile_existing_topup(
    account_id: str,
    dep_key: str,
    as_of: date,
    event_row: dict[str, Any],
) -> dict[str, Any]:
    payload = event_row.get("payload") if isinstance(event_row.get("payload"), dict) else {}
    expected_cap = round(float(payload.get("new_initial_capital") or 0.0), 2)
    expected_delta = round(float(payload.get("amount") or 0.0), 2)
    book = load_shadow_book(account_id)
    # initial_capital only rises via top-up, so it is the durable "balances landed" signal.
    if expected_cap > 0 and round(book.initial_capital, 2) + 0.01 < expected_cap:
        need = round(expected_cap - book.initial_capital, 2)
        prev_cash, prev_cap = round(book.cash, 2), round(book.initial_capital, 2)
        book.cash = round(book.cash + need, 2)
        book.initial_capital = expected_cap
        nav = book_nav_summary(book)
        _upsert_account(account_id, as_of, book, nav)
        _upsert_topup_nav(account_id, as_of, nav)
        return {
            "applied": True,
            "reason": "repaired_incomplete",
            "event_key": dep_key,
            "amount": expected_delta or need,
            "prev_cash": prev_cash,
            "prev_initial_capital": prev_cap,
            **nav,
        }
    return {"applied": False, "reason": "already_applied", "event_key": dep_key, **book_nav_summary(book)}


def book_nav_summary(book: ShadowBook) -> dict[str, float]:
    from core.shadow_ledger import book_nav

    nav = book_nav(book)
    return {**nav, "initial_capital": round(book.initial_capital, 2)}


def _record_deposit_event(
    account_id: str,
    dep_key: str,
    deposit_id: str,
    as_of: date,
    delta: float,
    prev_cash: float,
    prev_cap: float,
    book: ShadowBook,
) -> None:
    _table(TABLE_SHADOW_EVENTS).insert(
        {
            "event_key": dep_key,
            "account_id": account_id,
            "as_of": as_of.isoformat(),
            "code": "CASH",
            "name": "现金充值",
            "event_type": "deposit",
            "price": delta,
            "qty": 1,
            "fees": {},
            "reason": f"cash_topup:+{delta:,.2f} (id={deposit_id})",
            "payload": {
                "deposit_id": deposit_id,
                "amount": delta,
                "prev_cash": prev_cash,
                "new_cash": book.cash,
                "prev_initial_capital": prev_cap,
                "new_initial_capital": book.initial_capital,
            },
        }
    ).execute()


def _upsert_topup_nav(account_id: str, as_of: date, nav: dict[str, float]) -> None:
    existing = (
        _table(TABLE_SHADOW_NAV_DAILY)
        .select("pnl_day")
        .eq("account_id", account_id)
        .eq("as_of", as_of.isoformat())
        .limit(1)
        .execute()
        .data
        or []
    )
    pnl_day = float(existing[0].get("pnl_day") or 0.0) if existing else 0.0
    _upsert_nav(
        account_id,
        as_of,
        {
            "cash": nav["cash"],
            "market_value": nav["market_value"],
            "equity": nav["equity"],
            "pnl_day": round(pnl_day, 2),
            "pnl_total": nav["pnl_total"],
        },
    )


def _replace_positions(account_id: str, book: ShadowBook) -> None:
    """先 upsert 再删多余行，避免 delete-then-insert 中段失败把仓位抹成空。

    ``persist_shadow_session`` 会先把计划标成 filled。若此处先删光再 insert 失败，
    仓位已空且成交不会重放，纸面账本永久丢仓。
    """
    rows = [_position_row(account_id, pos) for pos in book.positions.values() if pos.shares > 0]
    keep = {str(row["code"]) for row in rows}
    if rows:
        _table(TABLE_SHADOW_POSITIONS).upsert(rows, on_conflict="account_id,code").execute()
    existing = _table(TABLE_SHADOW_POSITIONS).select("code").eq("account_id", account_id).execute().data or []
    drop = [str(row.get("code") or "") for row in existing if str(row.get("code") or "") not in keep]
    for code in drop:
        if code:
            _table(TABLE_SHADOW_POSITIONS).delete().eq("account_id", account_id).eq("code", code).execute()


def _upsert_plans(account_id: str, plans: list[ShadowPlan]) -> None:
    if not plans:
        return
    _table(TABLE_SHADOW_TRADE_PLANS).upsert(
        [_plan_row(account_id, plan) for plan in plans],
        on_conflict="plan_key",
    ).execute()


def _insert_events(account_id: str, as_of: date, fills: list[ShadowPlan]) -> None:
    from core.shadow_ledger import event_key

    rows = []
    for plan in fills:
        # event_type 按 schema 是 buy/sell，不是 filled/skipped。
        # 用 status 当 type/key 时，同日同股同量的买+卖会 upsert 互盖。
        rows.append(
            {
                "event_key": event_key(
                    account_id,
                    as_of,
                    plan.action,
                    plan.code,
                    plan.qty,
                    status=plan.status,
                    plan_key=plan.plan_key,
                ),
                "account_id": account_id,
                "as_of": as_of.isoformat(),
                "code": plan.code,
                "name": plan.name,
                "event_type": plan.action,
                "price": plan.entry_price,
                "qty": plan.qty,
                "fees": plan.fees,
                "reason": plan.fill_reason,
                "payload": {
                    "action": plan.action,
                    "plan_key": plan.plan_key,
                    "status": plan.status,
                },
            }
        )
    if rows:
        _table(TABLE_SHADOW_EVENTS).upsert(rows, on_conflict="event_key").execute()


def _upsert_nav(account_id: str, as_of: date, nav: dict[str, float]) -> None:
    _table(TABLE_SHADOW_NAV_DAILY).upsert(
        {"account_id": account_id, "as_of": as_of.isoformat(), **nav},
        on_conflict="account_id,as_of",
    ).execute()


def _row_to_position(row: dict[str, Any]) -> ShadowPosition:
    return ShadowPosition(
        code=str(row.get("code") or ""),
        name=str(row.get("name") or ""),
        shares=int(row.get("shares") or 0),
        sellable_shares=int(row.get("sellable_shares") or 0),
        avg_cost=float(row.get("avg_cost") or 0),
        buy_dt=_as_date(row.get("buy_dt")),
        last_mark=_opt_float(row.get("last_mark")),
        stop_loss=_opt_float(row.get("stop_loss")),
    )


def _row_to_plan(row: dict[str, Any]) -> ShadowPlan:
    return ShadowPlan(
        plan_key=str(row.get("plan_key") or ""),
        code=str(row.get("code") or ""),
        name=str(row.get("name") or ""),
        action=str(row.get("action") or ""),
        signal_date=_as_date(row.get("signal_date")) or date.today(),
        suggested_price=_opt_float(row.get("suggested_price")),
        stop_price=_opt_float(row.get("stop_price")),
        shares_hint=int(row.get("shares_hint") or 0),
        reason=str(row.get("reason") or ""),
        status=str(row.get("status") or "planned"),
        fill_reason=str(row.get("fill_reason") or ""),
        entry_date=_as_date(row.get("entry_date")),
        entry_price=_opt_float(row.get("entry_price")),
    )


def _position_row(account_id: str, pos: ShadowPosition) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "code": pos.code,
        "name": pos.name,
        "shares": pos.shares,
        "sellable_shares": pos.sellable_shares,
        "avg_cost": pos.avg_cost,
        "buy_dt": pos.buy_dt.isoformat() if pos.buy_dt else None,
        "last_mark": pos.last_mark,
        "stop_loss": pos.stop_loss,
    }


def _plan_row(account_id: str, plan: ShadowPlan) -> dict[str, Any]:
    return {
        "plan_key": plan.plan_key,
        "account_id": account_id,
        "code": plan.code,
        "name": plan.name,
        "action": plan.action,
        "status": plan.status,
        "signal_date": plan.signal_date.isoformat(),
        "entry_mode": "next_open",
        "suggested_price": plan.suggested_price,
        "stop_price": plan.stop_price,
        "shares_hint": plan.shares_hint,
        "reason": plan.reason,
        "entry_date": plan.entry_date.isoformat() if plan.entry_date else None,
        "entry_price": plan.entry_price,
        "fill_reason": plan.fill_reason,
    }


def _as_date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _opt_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number
