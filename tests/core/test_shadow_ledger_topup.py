from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
import pytest

import integrations.supabase_shadow as supabase_shadow
from core.shadow_ledger import SHADOW_ACCOUNT_ID, ShadowBook, propose_buy_plans, run_shadow_session


class _FakeResponse:
    def __init__(self, data: list[dict[str, Any]] | None = None):
        self.data = data or []


class _FakeTable:
    def __init__(self, store: dict[str, list[dict[str, Any]]], name: str):
        self._store = store
        self._name = name
        self._filters: list[tuple[str, str, Any]] = []
        self._pending_insert: dict[str, Any] | list[dict[str, Any]] | None = None
        self._pending_upsert: dict[str, Any] | list[dict[str, Any]] | None = None
        self._pending_delete = False
        self._conflict: str = ""

    def select(self, _cols: str = "*"):
        return self

    def eq(self, col: str, val: Any):
        self._filters.append(("eq", col, val))
        return self

    def gt(self, col: str, val: Any):
        self._filters.append(("gt", col, val))
        return self

    def limit(self, _n: int):
        return self

    def insert(self, payload: dict[str, Any] | list[dict[str, Any]]):
        self._pending_insert = payload
        return self

    def upsert(self, payload: dict[str, Any] | list[dict[str, Any]], on_conflict: str = ""):
        self._pending_upsert = payload
        self._conflict = on_conflict
        return self

    def delete(self):
        self._pending_delete = True
        return self

    def execute(self) -> _FakeResponse:
        rows = self._store.setdefault(self._name, [])
        if self._pending_insert is not None:
            items = self._pending_insert if isinstance(self._pending_insert, list) else [self._pending_insert]
            rows.extend(items)
            return _FakeResponse(items)
        if self._pending_upsert is not None:
            items = self._pending_upsert if isinstance(self._pending_upsert, list) else [self._pending_upsert]
            keys = [k.strip() for k in self._conflict.split(",") if k.strip()]
            for item in items:
                replaced = False
                for idx, existing in enumerate(rows):
                    if keys and all(existing.get(k) == item.get(k) for k in keys):
                        rows[idx] = {**existing, **item}
                        replaced = True
                        break
                if not replaced:
                    rows.append(dict(item))
            return _FakeResponse(items)
        if self._pending_delete:
            kept: list[dict[str, Any]] = []
            removed: list[dict[str, Any]] = []
            for row in rows:
                if _row_matches(row, self._filters):
                    removed.append(row)
                else:
                    kept.append(row)
            self._store[self._name] = kept
            return _FakeResponse(removed)
        matched = [row for row in rows if _row_matches(row, self._filters)]
        return _FakeResponse(matched)


def _row_matches(row: dict[str, Any], filters: list[tuple[str, str, Any]]) -> bool:
    for op, col, val in filters:
        cell = row.get(col)
        if op == "eq" and cell != val:
            return False
        if op == "gt" and not (str(cell or "") > str(val)):
            return False
    return True


def test_topup_shadow_cash_is_idempotent_and_preserves_pnl(monkeypatch):
    store: dict[str, list[dict[str, Any]]] = {
        "shadow_account": [
            {
                "account_id": SHADOW_ACCOUNT_ID,
                "cash": 84317.55,
                "equity": 84317.55,
                "market_value": 0.0,
                "initial_capital": 100000.0,
                "as_of": "2026-12-03",
            }
        ],
        "shadow_positions": [],
        "shadow_events": [],
        "shadow_nav_daily": [],
    }
    monkeypatch.setattr(supabase_shadow, "_configured", lambda: True)
    monkeypatch.setattr(supabase_shadow, "_table", lambda name: _FakeTable(store, name))
    monkeypatch.setattr(supabase_shadow, "resolve_shadow_nav_as_of", lambda as_of: as_of)

    first = supabase_shadow.topup_shadow_cash(400_000.0, deposit_id="topup-400k", as_of=date(2026, 12, 4))
    assert first["applied"] is True
    assert first["cash"] == pytest.approx(484317.55)
    assert first["equity"] == pytest.approx(484317.55)
    assert first["initial_capital"] == pytest.approx(500000.0)
    assert first["pnl_total"] == pytest.approx(-15682.45)
    assert first["nav_as_of"] == "2026-12-04"
    assert store["shadow_nav_daily"][0]["as_of"] == "2026-12-04"

    second = supabase_shadow.topup_shadow_cash(400_000.0, deposit_id="topup-400k", as_of=date(2026, 12, 4))
    assert second["applied"] is False
    assert second["reason"] == "already_applied"
    assert second["cash"] == pytest.approx(484317.55)
    assert len(store["shadow_events"]) == 1


def test_weekend_topup_books_nav_on_latest_trade_date(monkeypatch):
    """周六充值不得留下日历日净值行，否则周日盘后只写周五会留下过期尾巴。"""
    store: dict[str, list[dict[str, Any]]] = {
        "shadow_account": [
            {
                "account_id": SHADOW_ACCOUNT_ID,
                "cash": 84317.55,
                "equity": 84317.55,
                "market_value": 0.0,
                "initial_capital": 100000.0,
                "as_of": "2026-12-03",
            }
        ],
        "shadow_positions": [],
        "shadow_events": [],
        "shadow_nav_daily": [
            {
                "account_id": SHADOW_ACCOUNT_ID,
                "as_of": "2026-12-03",
                "cash": 84317.55,
                "market_value": 0.0,
                "equity": 84317.55,
                "pnl_day": 0.0,
                "pnl_total": -15682.45,
            }
        ],
    }
    monkeypatch.setattr(supabase_shadow, "_configured", lambda: True)
    monkeypatch.setattr(supabase_shadow, "_table", lambda name: _FakeTable(store, name))
    monkeypatch.setattr(
        supabase_shadow,
        "resolve_shadow_nav_as_of",
        lambda as_of: date(2026, 12, 4) if as_of == date(2026, 12, 5) else as_of,
    )

    result = supabase_shadow.topup_shadow_cash(400_000.0, deposit_id="weekend-topup", as_of=date(2026, 12, 5))
    assert result["applied"] is True
    assert result["as_of"] == "2026-12-05"
    assert result["nav_as_of"] == "2026-12-04"
    assert store["shadow_events"][0]["as_of"] == "2026-12-05"
    assert store["shadow_account"][0]["as_of"] == "2026-12-04"
    nav_dates = sorted(row["as_of"] for row in store["shadow_nav_daily"])
    assert nav_dates == ["2026-12-03", "2026-12-04"]
    friday = next(row for row in store["shadow_nav_daily"] if row["as_of"] == "2026-12-04")
    assert friday["equity"] == pytest.approx(484317.55)


def test_persist_shadow_session_prunes_nav_after_trade_date(monkeypatch):
    store: dict[str, list[dict[str, Any]]] = {
        "shadow_account": [{"account_id": SHADOW_ACCOUNT_ID}],
        "shadow_positions": [],
        "shadow_events": [],
        "shadow_trade_plans": [],
        "shadow_nav_daily": [
            {
                "account_id": SHADOW_ACCOUNT_ID,
                "as_of": "2026-12-04",
                "cash": 1.0,
                "market_value": 0.0,
                "equity": 1.0,
                "pnl_day": 0.0,
                "pnl_total": 0.0,
            },
            {
                "account_id": SHADOW_ACCOUNT_ID,
                "as_of": "2026-12-05",
                "cash": 2.0,
                "market_value": 0.0,
                "equity": 2.0,
                "pnl_day": 0.0,
                "pnl_total": 0.0,
            },
        ],
    }
    monkeypatch.setattr(supabase_shadow, "_configured", lambda: True)
    monkeypatch.setattr(supabase_shadow, "seed_shadow_account", lambda _aid: None)
    monkeypatch.setattr(supabase_shadow, "_table", lambda name: _FakeTable(store, name))

    supabase_shadow.persist_shadow_session(
        account_id=SHADOW_ACCOUNT_ID,
        as_of=date(2026, 12, 4),
        book=ShadowBook(cash=486003.90, initial_capital=500000.0),
        fills=[],
        new_plans=[],
        nav={
            "cash": 486003.90,
            "market_value": 0.0,
            "equity": 486003.90,
            "pnl_day": 1686.35,
            "pnl_total": -13996.10,
        },
    )
    dates = sorted(row["as_of"] for row in store["shadow_nav_daily"])
    assert dates == ["2026-12-04"]
    assert store["shadow_nav_daily"][0]["equity"] == pytest.approx(486003.90)


def test_shadow_position_sizing_scales_automatically_with_topped_up_cash():
    bars = {
        "002281": pd.DataFrame(
            [
                {"date": "2026-12-04", "open": 49.5, "high": 50.5, "low": 49.0, "close": 50.0},
                {"date": "2026-12-07", "open": 50.0, "high": 51.0, "low": 49.8, "close": 50.8},
            ]
        )
    }
    candidates = [{"code": "002281", "name": "光迅科技", "stop_loss": 46.0}]

    small_book = ShadowBook(cash=84317.55, initial_capital=100000.0)
    small_plans = propose_buy_plans(small_book, candidates, bars, date(2026, 12, 4), SHADOW_ACCOUNT_ID)
    assert small_plans[0].shares_hint == 400  # ~21,079 budget / 50 = 400 shares

    topped_book = ShadowBook(cash=484317.55, initial_capital=500000.0)
    topped_plans = propose_buy_plans(topped_book, candidates, bars, date(2026, 12, 4), SHADOW_ACCOUNT_ID)
    assert topped_plans[0].shares_hint == 2400  # ~121,079 budget / 50 = 2400 shares (6x lots)

    # Even a pre-existing plan scales up to the new equity/4 budget when filled at next open
    session = run_shadow_session(topped_book, small_plans, [], bars, date(2026, 12, 7))
    assert session.fills[0].status == "filled"
    assert session.fills[0].qty == 2400
