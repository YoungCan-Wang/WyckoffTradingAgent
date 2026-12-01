"""单股成交量价格分布（Volume Profile / VPVR）与关键事件锚定均价（Anchored VWAP）。

把时间轴成交量投影到价格轴，为个股诊断（`holding_diagnostic` / `analyze_stock`）提供客观成本带：
1. 衰减 VPVR（默认 120 日、24 桶三点求积 + 反射边界 [1,2,1]/4 守恒平滑、40 日半衰期过滤远期死筹码）：
   给出筹码控制点 `POC`、70% 价值区 `VAL ~ VAH`、上方套牢筹码占比，以及现价桶相对密度（识别 `HVN` 密集带与 `LVN` 真空区）。
2. 阶段高低点双锚定 VWAP：前复权日线里 `close/high/low` 已复权而 `amount/vol` 常为除权前原值，
   统一用前复权典型价 `(H+L+C)/3` 按 `volume` 加权，分别锚定窗口内最近一次阶段最高点（套牢均价）与最低点（底仓均价）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

DEFAULT_WINDOW = 120
DEFAULT_BINS = 24
DEFAULT_HALF_LIFE = 40.0
VALUE_AREA_RATIO = 0.70
MIN_SPAN_PCT = 0.01
MIN_DIAGNOSIS_BARS = 20
LVN_DENSITY_MAX = 0.45
HVN_DENSITY_MIN = 1.50
PROFILE_VERSION = "volume_profile_v1"


@dataclass(frozen=True)
class VolumeProfileSummary:
    """单只股票的筹码支撑压力带与双锚定 VWAP 读盘摘要。"""

    window: int
    poc: float
    val: float
    vah: float
    poc_dist_pct: float
    va_pos: float
    overhead_supply_pct: float
    local_density: float
    density_zone: str  # "hvn" | "lvn" | "normal"
    avwap_high: float
    avwap_high_dist_pct: float
    avwap_high_date: str
    avwap_low: float
    avwap_low_dist_pct: float
    avwap_low_date: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": PROFILE_VERSION,
            "window": self.window,
            "poc": round(self.poc, 3),
            "val": round(self.val, 3),
            "vah": round(self.vah, 3),
            "poc_dist_pct": round(self.poc_dist_pct, 2),
            "va_pos": round(self.va_pos, 2),
            "overhead_supply_pct": round(self.overhead_supply_pct, 2),
            "local_density": round(self.local_density, 3),
            "density_zone": self.density_zone,
            "avwap_high": round(self.avwap_high, 3),
            "avwap_high_dist_pct": round(self.avwap_high_dist_pct, 2),
            "avwap_high_date": self.avwap_high_date,
            "avwap_low": round(self.avwap_low, 3),
            "avwap_low_dist_pct": round(self.avwap_low_dist_pct, 2),
            "avwap_low_date": self.avwap_low_date,
        }


def _smoothed_histogram(
    low: np.ndarray,
    high: np.ndarray,
    close: np.ndarray,
    volume: np.ndarray,
    p_min: float,
    span: float,
    n_bins: int,
    half_life: float,
) -> np.ndarray:
    """三点求积投影 + 反射边界 [1,2,1]/4 平滑，严格保持总成交量守恒。"""
    ages = np.arange(len(close) - 1, -1, -1, dtype=float)
    w_vol = volume * np.power(0.5, ages / max(float(half_life), 1.0))
    tp = (high + low + close) / 3.0
    quad_points = (
        (0.75 * low + 0.25 * high, 0.25),
        (tp, 0.50),
        (0.25 * low + 0.75 * high, 0.25),
    )
    hist = np.zeros(n_bins, dtype=float)
    for prices, share in quad_points:
        bins = np.clip(((prices - p_min) / span * n_bins), 0.0, n_bins - 1e-7).astype(np.int64)
        hist += np.bincount(bins, weights=w_vol * share, minlength=n_bins)
    padded = np.concatenate(([hist[0]], hist, [hist[-1]]))
    return 0.25 * padded[:-2] + 0.50 * padded[1:-1] + 0.25 * padded[2:]


def _expand_value_area(
    hist: np.ndarray, total_vol: float, p_min: float, bin_width: float
) -> tuple[float, float, float]:
    n_bins = len(hist)
    poc_bin = int(np.argmax(hist))
    lo_bin = poc_bin
    hi_bin = poc_bin
    covered = float(hist[poc_bin])
    target = total_vol * VALUE_AREA_RATIO
    while covered < target and (lo_bin > 0 or hi_bin < n_bins - 1):
        down_v = float(hist[lo_bin - 1]) if lo_bin > 0 else -1.0
        up_v = float(hist[hi_bin + 1]) if hi_bin < n_bins - 1 else -1.0
        if hi_bin < n_bins - 1 and (up_v >= down_v or lo_bin == 0):
            hi_bin += 1
            covered += max(up_v, 0.0)
        elif lo_bin > 0:
            lo_bin -= 1
            covered += max(down_v, 0.0)
    return p_min + (poc_bin + 0.5) * bin_width, p_min + lo_bin * bin_width, p_min + (hi_bin + 1) * bin_width


def _anchored_vwaps(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, volume: np.ndarray
) -> tuple[float, int, float, int] | None:
    win = len(high)
    idx_hi = (win - 1) - int(np.argmax(high[::-1]))
    idx_lo = (win - 1) - int(np.argmin(low[::-1]))
    tp_vol = (high + low + close) / 3.0 * volume
    den_hi = float(volume[idx_hi:].sum())
    den_lo = float(volume[idx_lo:].sum())
    if den_hi <= 0 or den_lo <= 0:
        return None
    avwap_hi = float(tp_vol[idx_hi:].sum() / den_hi)
    avwap_lo = float(tp_vol[idx_lo:].sum() / den_lo)
    if avwap_hi <= 0 or avwap_lo <= 0:
        return None
    return avwap_hi, idx_hi, avwap_lo, idx_lo


def _density_zone(local_density: float) -> str:
    if local_density <= LVN_DENSITY_MAX:
        return "lvn"
    if local_density >= HVN_DENSITY_MIN:
        return "hvn"
    return "normal"


def _clean_window_frame(df: pd.DataFrame | None, window: int) -> pd.DataFrame | None:
    if df is None or getattr(df, "empty", True):
        return None
    required = ("high", "low", "close", "volume")
    if any(col not in df.columns for col in required):
        return None
    frame = (df.sort_values("date") if "date" in df.columns else df).copy()
    for col in required:
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame = frame.dropna(subset=list(required))
    frame = frame[frame["volume"] >= 0].reset_index(drop=True)
    return frame.tail(min(int(window), len(frame))) if len(frame) >= MIN_DIAGNOSIS_BARS else None


def summarize_volume_profile(
    df: pd.DataFrame | None,
    *,
    window: int = DEFAULT_WINDOW,
    n_bins: int = DEFAULT_BINS,
    half_life: float = DEFAULT_HALF_LIFE,
) -> VolumeProfileSummary | None:
    """计算单只股票最新收盘对应的筹码支撑压力带与高低点锚定 VWAP。"""
    block = _clean_window_frame(df, window)
    if block is None:
        return None
    raw_lo = block["low"].to_numpy(dtype=float)
    raw_hi = block["high"].to_numpy(dtype=float)
    low = np.minimum(raw_lo, raw_hi)
    high = np.maximum(raw_lo, raw_hi)
    close = np.clip(block["close"].to_numpy(dtype=float), low, high)
    vol = block["volume"].to_numpy(dtype=float)
    close_now = float(block["close"].iloc[-1])
    if not np.isfinite(close_now) or close_now <= 0:
        return None

    p_min, p_max = float(low.min()), float(high.max())
    span = p_max - p_min
    if not (span > abs(close_now) * (MIN_SPAN_PCT / 100.0)):
        return None
    hist = _smoothed_histogram(low, high, close, vol, p_min, span, n_bins, half_life)
    total_vol = float(hist.sum())
    avwaps = _anchored_vwaps(high, low, close, vol)
    if total_vol <= 0 or avwaps is None:
        return None

    bin_width = span / n_bins
    poc, val, vah = _expand_value_area(hist, total_vol, p_min, bin_width)
    if poc <= 0 or vah <= val:
        return None
    avwap_hi, idx_hi, avwap_lo, idx_lo = avwaps
    b_hi = p_min + np.arange(1, n_bins + 1, dtype=float) * bin_width
    overhead = float((hist * np.clip((b_hi - close_now) / bin_width, 0.0, 1.0)).sum() / total_vol * 100.0)
    c_bin = int(np.clip(np.floor((close_now - p_min) / span * n_bins), 0, n_bins - 1))
    local_vol = float(hist[c_bin]) if p_min <= close_now <= p_max else 0.0
    density = local_vol / (total_vol / n_bins)
    dates = [str(v)[:10] for v in block["date"].tolist()] if "date" in block.columns else [""] * len(block)

    return VolumeProfileSummary(
        window=len(block),
        poc=poc,
        val=val,
        vah=vah,
        poc_dist_pct=(close_now / poc - 1.0) * 100.0,
        va_pos=(close_now - val) / (vah - val) * 100.0,
        overhead_supply_pct=overhead,
        local_density=density,
        density_zone=_density_zone(density),
        avwap_high=avwap_hi,
        avwap_high_dist_pct=(close_now / avwap_hi - 1.0) * 100.0,
        avwap_high_date=dates[idx_hi] if dates else "",
        avwap_low=avwap_lo,
        avwap_low_dist_pct=(close_now / avwap_lo - 1.0) * 100.0,
        avwap_low_date=dates[idx_lo] if dates else "",
    )
