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
        self._filters: list[tuple[str, Any]] = []
        self._pending_insert: dict[str, Any] | list[dict[str, Any]] | None = None
        self._pending_upsert: dict[str, Any] | list[dict[str, Any]] | None = None
        self._pending_update: dict[str, Any] | None = None
        self._conflict: str = ""

    def select(self, _cols: str = "*"):
        return self

    def eq(self, col: str, val: Any):
        self._filters.append((col, val))
        return self

    def limit(self, _n: int):
        return self

    def insert(self, payload: dict[str, Any] | list[dict[str, Any]]):
        self._pending_insert = payload
        return self

    def update(self, payload: dict[str, Any]):
        self._pending_update = payload
        return self

    def delete(self):
        self._pending_delete = True
        return self

    def upsert(self, payload: dict[str, Any] | list[dict[str, Any]], on_conflict: str = ""):
        self._pending_upsert = payload
        self._conflict = on_conflict
        return self

    def execute(self) -> _FakeResponse:
        rows = self._store.setdefault(self._name, [])
        if self._pending_insert is not None:
            items = self._pending_insert if isinstance(self._pending_insert, list) else [self._pending_insert]
            rows.extend(items)
            return _FakeResponse(items)
        if getattr(self, "_pending_delete", False):
            kept = [row for row in rows if not all(row.get(k) == v for k, v in self._filters)]
            removed = [row for row in rows if all(row.get(k) == v for k, v in self._filters)]
            rows[:] = kept
            return _FakeResponse(removed)
        if self._pending_update is not None:
            matched: list[dict[str, Any]] = []
            for idx, existing in enumerate(rows):
                if all(existing.get(k) == v for k, v in self._filters):
                    rows[idx] = {**existing, **self._pending_update}
                    matched.append(rows[idx])
            return _FakeResponse(matched)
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
        matched = [row for row in rows if all(row.get(k) == v for k, v in self._filters)]
        return _FakeResponse(matched)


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

    first = supabase_shadow.topup_shadow_cash(400_000.0, deposit_id="topup-400k", as_of=date(2026, 12, 4))
    assert first["applied"] is True
    assert first["cash"] == pytest.approx(484317.55)
    assert first["equity"] == pytest.approx(484317.55)
    assert first["initial_capital"] == pytest.approx(500000.0)
    assert first["pnl_total"] == pytest.approx(-15682.45)

    second = supabase_shadow.topup_shadow_cash(400_000.0, deposit_id="topup-400k", as_of=date(2026, 12, 4))
    assert second["applied"] is False
    assert second["reason"] == "already_applied"
    assert second["cash"] == pytest.approx(484317.55)
    assert len(store["shadow_events"]) == 1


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


def _seed_shadow_store(*, cash: float, initial_capital: float) -> dict[str, list[dict[str, Any]]]:
    return {
        "shadow_account": [
            {
                "account_id": SHADOW_ACCOUNT_ID,
                "cash": cash,
                "equity": cash,
                "market_value": 0.0,
                "initial_capital": initial_capital,
                "as_of": "2026-12-03",
            }
        ],
        "shadow_positions": [],
        "shadow_events": [],
        "shadow_nav_daily": [],
        "shadow_trade_plans": [],
    }


def test_topup_cas_credits_post_trade_cash_not_stale_load(monkeypatch):
    """Order B: session already spent cash; stale topup load must not restore pre-trade cash."""
    store = _seed_shadow_store(cash=100_000.0, initial_capital=100_000.0)
    monkeypatch.setattr(supabase_shadow, "_configured", lambda: True)
    monkeypatch.setattr(supabase_shadow, "_table", lambda name: _FakeTable(store, name))

    # Concurrent funnel session persisted a buy before topup CAS wrote.
    store["shadow_account"][0].update(
        {"cash": 50_000.0, "equity": 100_000.0, "market_value": 50_000.0, "as_of": "2026-12-04"}
    )
    store["shadow_positions"].append(
        {
            "account_id": SHADOW_ACCOUNT_ID,
            "code": "600519",
            "name": "茅台",
            "shares": 100,
            "sellable_shares": 0,
            "avg_cost": 500.0,
            "buy_dt": "2026-12-04",
            "last_mark": 500.0,
            "stop_loss": 460.0,
        }
    )

    result = supabase_shadow.topup_shadow_cash(400_000.0, deposit_id="race-b", as_of=date(2026, 12, 4))
    assert result["applied"] is True
    assert result["prev_cash"] == pytest.approx(50_000.0)
    assert result["cash"] == pytest.approx(450_000.0)
    assert result["initial_capital"] == pytest.approx(500_000.0)
    assert store["shadow_account"][0]["cash"] == pytest.approx(450_000.0)
    assert len(store["shadow_positions"]) == 1


def test_persist_session_absorbs_intervening_topup(monkeypatch):
    """Order A: topup landed after load/trade; session persist must keep the credit."""
    from core.shadow_ledger import ShadowPlan, ShadowPosition

    store = _seed_shadow_store(cash=100_000.0, initial_capital=100_000.0)
    monkeypatch.setattr(supabase_shadow, "_configured", lambda: True)
    monkeypatch.setattr(supabase_shadow, "_table", lambda name: _FakeTable(store, name))

    # Topup completed while the funnel session held a pre-topup book in memory.
    store["shadow_account"][0].update(
        {
            "cash": 500_000.0,
            "equity": 500_000.0,
            "initial_capital": 500_000.0,
            "as_of": "2026-12-04",
        }
    )
    traded = ShadowBook(
        cash=50_000.0,
        initial_capital=100_000.0,
        positions={
            "600519": ShadowPosition(
                code="600519",
                name="茅台",
                shares=100,
                sellable_shares=0,
                avg_cost=500.0,
                buy_dt=date(2026, 12, 4),
                last_mark=500.0,
                stop_loss=460.0,
            )
        },
    )
    nav = {"cash": 50_000.0, "market_value": 50_000.0, "equity": 100_000.0, "pnl_total": 0.0, "pnl_day": 0.0}
    fill = ShadowPlan(
        plan_key=f"{SHADOW_ACCOUNT_ID}:2026-12-03:buy:600519",
        code="600519",
        name="茅台",
        action="buy",
        signal_date=date(2026, 12, 3),
        status="filled",
        entry_date=date(2026, 12, 4),
        entry_price=500.0,
        qty=100,
    )
    supabase_shadow.persist_shadow_session(
        account_id=SHADOW_ACCOUNT_ID,
        as_of=date(2026, 12, 4),
        book=traded,
        fills=[fill],
        new_plans=[],
        nav=nav,
    )
    acc = store["shadow_account"][0]
    assert acc["initial_capital"] == pytest.approx(500_000.0)
    assert acc["cash"] == pytest.approx(450_000.0)
    assert traded.cash == pytest.approx(450_000.0)
    assert len(store["shadow_positions"]) == 1
