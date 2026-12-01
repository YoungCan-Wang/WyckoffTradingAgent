"""Tests for single-stock decayed Volume Profile (VPVR) and dual-anchored VWAP."""

from __future__ import annotations

import pandas as pd
import pytest

from agents import diagnosis_tools
from core.holding_diagnostic import diagnose_one_stock, format_diagnostic_text
from core.volume_profile import (
    HVN_DENSITY_MIN,
    LVN_DENSITY_MAX,
    summarize_volume_profile,
)


def _single_ohlcv(closes: list[float], volumes: list[float], *, spread: float = 0.15) -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-01", periods=len(closes))
    return pd.DataFrame(
        {
            "date": [d.strftime("%Y-%m-%d") for d in dates],
            "open": closes,
            "high": [c + spread for c in closes],
            "low": [max(0.01, c - spread) for c in closes],
            "close": closes,
            "volume": volumes,
        }
    )


class TestVolumeProfileSemantics:
    def test_distinguishes_heavy_overhead_distribution_from_bottom_accumulation(self):
        closes = [10.0] * 30 + [14.0] * 30 + [11.0] * 10
        top_heavy = _single_ohlcv(closes, [1000.0] * 30 + [20000.0] * 30 + [2000.0] * 10)
        bottom_accum = _single_ohlcv(closes, [20000.0] * 30 + [1000.0] * 30 + [2000.0] * 10)

        vp_top = summarize_volume_profile(top_heavy)
        vp_bot = summarize_volume_profile(bottom_accum)

        assert vp_top is not None and vp_bot is not None
        assert vp_top.poc > 13.0
        assert vp_bot.poc < 11.0
        assert vp_top.overhead_supply_pct > 75.0
        assert vp_bot.overhead_supply_pct < 35.0

    def test_detects_lvn_vacuum_and_hvn_cluster(self):
        closes_lvn = [10.0] * 25 + [20.0] * 25 + [15.0]
        vols_lvn = [10000.0] * 25 + [10000.0] * 25 + [100.0]
        lvn_summary = summarize_volume_profile(_single_ohlcv(closes_lvn, vols_lvn, spread=0.1))

        closes_hvn = [10.0] * 5 + [20.0] * 5 + [15.0] * 40
        vols_hvn = [2000.0] * 5 + [2000.0] * 5 + [25000.0] * 40
        hvn_summary = summarize_volume_profile(_single_ohlcv(closes_hvn, vols_hvn, spread=0.1))

        assert lvn_summary is not None and hvn_summary is not None
        assert lvn_summary.density_zone == "lvn"
        assert lvn_summary.local_density <= LVN_DENSITY_MAX
        assert hvn_summary.density_zone == "hvn"
        assert hvn_summary.local_density >= HVN_DENSITY_MIN

    def test_exponential_decay_discounts_stale_dead_chips(self):
        closes = [10.0] * 20 + [13.0] * 80 + [16.0] * 20
        vols = [12000.0] * 20 + [500.0] * 80 + [10000.0] * 20
        vp = summarize_volume_profile(_single_ohlcv(closes, vols, spread=0.15))

        assert vp is not None
        assert vp.poc > 15.0

    def test_anchored_vwap_matches_exact_typical_price_formula(self):
        closes = [12.0] * 30
        closes[10] = 20.0
        closes[20] = 8.0
        closes[-1] = 14.0
        vols = [1000.0 * (i + 1) for i in range(30)]
        df = _single_ohlcv(closes, vols, spread=0.2)

        vp = summarize_volume_profile(df)
        assert vp is not None
        tp = (df["high"] + df["low"] + df["close"]) / 3.0
        expected_hi = float((tp.iloc[10:] * df["volume"].iloc[10:]).sum() / df["volume"].iloc[10:].sum())
        expected_lo = float((tp.iloc[20:] * df["volume"].iloc[20:]).sum() / df["volume"].iloc[20:].sum())

        assert vp.avwap_high == pytest.approx(expected_hi, abs=1e-6)
        assert vp.avwap_low == pytest.approx(expected_lo, abs=1e-6)
        assert vp.avwap_high_date == df["date"].iloc[10]
        assert vp.avwap_low_date == df["date"].iloc[20]

    def test_rejects_short_or_flat_data_and_wires_into_diagnosis_payload(self):
        assert summarize_volume_profile(_single_ohlcv([10.0] * 30, [1000.0] * 30, spread=0.0)) is None
        assert summarize_volume_profile(_single_ohlcv([10.0 + 0.1 * i for i in range(10)], [1000.0] * 10)) is None

        closes = [10.0 + 0.05 * i + (0.3 if i % 2 else -0.3) for i in range(80)]
        diag = diagnose_one_stock("600000", "浦发银行", 11.5, _single_ohlcv(closes, [15000.0] * 80))
        payload = diagnosis_tools._diagnostic_payload(diag, format_diagnostic_text(diag), "2024-04-19", {})

        assert diag.volume_profile is not None
        assert payload["volume_profile"]["version"] == "volume_profile_v1"
        assert "筹码带(" in payload["formatted_text"]
        assert "锚定VWAP:" in payload["formatted_text"]
