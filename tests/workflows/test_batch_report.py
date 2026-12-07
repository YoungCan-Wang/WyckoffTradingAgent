"""Batch report payload helper tests."""

from __future__ import annotations

import warnings

import pandas as pd


def test_generate_stock_payload_includes_structure_and_conflict_context():
    """模型输入需要保留 TR 边界、A/B/C 释义、冲突提示与 VSA 标签。"""
    from tools.report_builder import generate_stock_payload

    dates = pd.date_range("2026-04-01", periods=25, freq="D")
    rows = []
    for idx, date in enumerate(dates):
        close = 10.0 + idx * 0.03
        rows.append(
            {
                "date": date.strftime("%Y-%m-%d"),
                "open": close - 0.05,
                "high": close + 0.10,
                "low": close - 0.10,
                "close": close,
                "volume": 1000,
                "amount": close * 1000,
            }
        )
    rows[-1].update({"open": 10.2, "high": 12.0, "low": 10.0, "close": 12.0, "volume": 3000})
    payload = generate_stock_payload(
        "300001",
        "测试股份",
        "sos",
        pd.DataFrame(rows),
        exit_signal="stop_loss",
        exit_price=10.5,
        exit_reason="主升趋势破位",
        springboard_grade="B+C",
        candidate_source="二次确认",
        signal_status="confirmed",
        confirm_date="2026-05-10",
        confirm_reason="缩量站稳",
    )

    assert "[结构支撑/阻力] Creek(箱体上沿)" in payload
    assert "[候选类型] 冲突复核" in payload
    assert "[交易闸门] 来源:二次确认 | 跨日确认:confirmed" in payload
    assert "[冲突提示]" in payload
    assert "B+C（B=放量高收突破 + C=支撑多次测试）" in payload
    assert "宽幅高收放量" in payload
    assert "放量突破" in payload


def test_generate_stock_payload_flat_range_does_not_warn():
    from tools.report_builder import generate_stock_payload

    rows = []
    for idx, date in enumerate(pd.date_range("2026-04-01", periods=25, freq="D")):
        close = 10.0 + idx * 0.03
        rows.append(
            {
                "date": date.strftime("%Y-%m-%d"),
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": 1000,
                "amount": close * 1000,
            }
        )

    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        payload = generate_stock_payload("300001", "测试股份", "sos", pd.DataFrame(rows))

    assert "[结构支撑/阻力]" in payload
    assert "[盘后席位与盘面事实]" not in payload


def test_step3_inputs_inject_fuyao_market_and_stock_facts():
    from workflows.step3_inputs import build_step3_benchmark_lines, build_step3_track_inputs

    rows = [
        {
            "date": date.strftime("%Y-%m-%d"),
            "open": 10.0,
            "high": 10.2,
            "low": 9.9,
            "close": 10.1,
            "volume": 1000,
            "amount": 10100,
        }
        for date in pd.date_range("2026-04-01", periods=25, freq="D")
    ]
    selected_df = pd.DataFrame([{"code": "603986", "name": "兆易创新", "track": "Trend", "tag": "sos"}])
    track_inputs = build_step3_track_inputs(
        selected_df,
        {"603986": pd.DataFrame(rows)},
        [],
        {},
        fuyao_stock_lines={"603986": "龙虎榜机构(1日): 买3家/卖0家, 净额 +6200万"},
    )
    bench_lines = build_step3_benchmark_lines(
        {"regime": "BEAR_REBOUND", "close": 3300.0},
        {},
        fuyao_market_line="涨停 52 家 / 曾触板 65 家（封板率 80.0%，炸板 13 家）",
    )

    assert (
        "[盘后席位与盘面事实] 龙虎榜机构(1日): 买3家/卖0家, 净额 +6200万" in track_inputs.payloads_by_track["Trend"][0]
    )
    assert "[短线接力情绪 / Fuyao Sentiment]" in bench_lines
    assert "涨停 52 家 / 曾触板 65 家（封板率 80.0%，炸板 13 家）" in bench_lines


def test_load_step3_fuyao_context_propagates_replay_and_soft_fails(monkeypatch):
    from datetime import date
    from types import SimpleNamespace

    from integrations.fuyao_client import FuyaoStep3Context
    from workflows import step3_batch_report as mod
    from workflows.step3_runtime_config import Step3RuntimeConfig

    selected_df = pd.DataFrame([{"code": "603986"}])
    window = SimpleNamespace(end_trade_date=date(2026, 10, 12))
    captured: dict[str, object] = {}

    monkeypatch.setenv("FUYAO_API_KEY", "test-key")
    monkeypatch.setenv("END_CALENDAR_DAY", "2026-10-12")

    def _fake_fetch(codes, *, trade_date, historical_replay=False, **_kw):
        captured.update(codes=codes, trade_date=trade_date, historical_replay=historical_replay)
        return FuyaoStep3Context(market_line="涨停 40 家", stock_lines={"603986": "龙虎榜机构(1日): 净额 +1000万"})

    monkeypatch.setattr(mod, "fetch_fuyao_step3_context", _fake_fetch)
    ctx = mod._load_step3_fuyao_context(selected_df, window, Step3RuntimeConfig(enable_fuyao_context=True))
    assert captured == {"codes": ["603986"], "trade_date": date(2026, 10, 12), "historical_replay": True}
    assert ctx.market_line == "涨停 40 家"

    monkeypatch.delenv("END_CALENDAR_DAY", raising=False)
    captured.clear()
    live_ctx = mod._load_step3_fuyao_context(selected_df, window, Step3RuntimeConfig(enable_fuyao_context=True))
    assert captured == {"codes": ["603986"], "trade_date": date(2026, 10, 12), "historical_replay": False}
    assert live_ctx.market_line == "涨停 40 家"

    disabled_ctx = mod._load_step3_fuyao_context(selected_df, window, Step3RuntimeConfig(enable_fuyao_context=False))
    assert disabled_ctx.is_empty()

    def _boom(*_a, **_kw):
        raise RuntimeError("upstream boom")

    monkeypatch.setattr(mod, "fetch_fuyao_step3_context", _boom)
    fallback_ctx = mod._load_step3_fuyao_context(selected_df, window, Step3RuntimeConfig(enable_fuyao_context=True))
    assert fallback_ctx.is_empty()
