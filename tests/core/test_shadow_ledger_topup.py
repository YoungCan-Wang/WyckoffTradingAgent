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


def test_topup_shadow_cash_repairs_torn_write_after_event_claim(monkeypatch):
    """Event claimed but account upsert killed mid-flight must finish on retry."""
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
        "shadow_events": [
            {
                "event_key": f"{SHADOW_ACCOUNT_ID}:deposit:topup-400k",
                "account_id": SHADOW_ACCOUNT_ID,
                "payload": {
                    "deposit_id": "topup-400k",
                    "amount": 400000.0,
                    "prev_cash": 84317.55,
                    "new_cash": 484317.55,
                    "prev_initial_capital": 100000.0,
                    "new_initial_capital": 500000.0,
                },
            }
        ],
        "shadow_nav_daily": [],
    }
    monkeypatch.setattr(supabase_shadow, "_configured", lambda: True)
    monkeypatch.setattr(supabase_shadow, "_table", lambda name: _FakeTable(store, name))

    repaired = supabase_shadow.topup_shadow_cash(400_000.0, deposit_id="topup-400k", as_of=date(2026, 12, 4))
    assert repaired["applied"] is True
    assert repaired["reason"] == "repaired_incomplete"
    assert repaired["cash"] == pytest.approx(484317.55)
    assert repaired["initial_capital"] == pytest.approx(500000.0)
    assert repaired["pnl_total"] == pytest.approx(-15682.45)
    assert store["shadow_account"][0]["cash"] == pytest.approx(484317.55)
    assert store["shadow_account"][0]["initial_capital"] == pytest.approx(500000.0)
    assert len(store["shadow_events"]) == 1

    again = supabase_shadow.topup_shadow_cash(400_000.0, deposit_id="topup-400k", as_of=date(2026, 12, 4))
    assert again["applied"] is False
    assert again["reason"] == "already_applied"
    assert again["cash"] == pytest.approx(484317.55)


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
