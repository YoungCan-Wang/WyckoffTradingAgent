from __future__ import annotations

import argparse
from datetime import date

import integrations.supabase_market_signal as market_signal
import integrations.supabase_signal_feedback as signal_feedback
import workflows.daily_job_runtime as runtime
import workflows.step4_pipeline as step4_pipeline


def _dummy_cfg(*, replay: bool = False, preview: bool = False) -> runtime.DailyJobConfig:
    return runtime.DailyJobConfig(
        webhook="",
        wecom_webhook="",
        dingtalk_webhook="",
        provider="deepseek",
        api_key="k",
        model="m",
        llm_base_url="https://api.deepseek.com",
        base_url_env_key="DEEPSEEK_BASE_URL",
        step4_provider="deepseek",
        step4_api_key="k",
        step4_model="m",
        step4_base_url="https://api.deepseek.com",
        step3_skip_llm=False,
        skip_step4=True,
        historical_replay=replay,
        preview_only=preview,
        logs_path=None,
    )


def test_daily_job_backstop_skips_when_regime_and_step3_observations_exist(monkeypatch):
    logs: list[str] = []
    monkeypatch.setattr(step4_pipeline, "latest_trade_date_str", lambda: "2026-12-02")
    monkeypatch.setattr(
        market_signal, "load_market_signal_daily", lambda td: {"trade_date": td, "benchmark_regime": "RISK_OFF"}
    )
    monkeypatch.setattr(signal_feedback, "count_daily_observation_completion", lambda td, market="cn": (1, 1))

    assert runtime.daily_job_backstop_should_skip(None, lambda msg, _path: logs.append(msg)) is True
    assert any("跳过重复执行" in line for line in logs)


def test_daily_job_backstop_runs_when_step3_grading_incomplete(monkeypatch):
    logs: list[str] = []
    monkeypatch.setattr(step4_pipeline, "latest_trade_date_str", lambda: "2026-12-02")
    monkeypatch.setattr(
        market_signal, "load_market_signal_daily", lambda td: {"trade_date": td, "benchmark_regime": "RISK_OFF"}
    )
    monkeypatch.setattr(signal_feedback, "count_daily_observation_completion", lambda td, market="cn": (1, 0))

    assert runtime.daily_job_backstop_should_skip(None, lambda msg, _path: logs.append(msg)) is False
    assert any("Step3 观察样本未完整落库" in line for line in logs)


def test_daily_job_backstop_runs_when_observations_missing_after_benchmark(monkeypatch):
    """Step2 writes benchmark_regime before observations; zero rows must not look complete."""
    logs: list[str] = []
    monkeypatch.setattr(step4_pipeline, "latest_trade_date_str", lambda: "2026-12-02")
    monkeypatch.setattr(
        market_signal, "load_market_signal_daily", lambda td: {"trade_date": td, "benchmark_regime": "RISK_OFF"}
    )
    monkeypatch.setattr(signal_feedback, "count_daily_observation_completion", lambda td, market="cn": (0, 0))

    assert runtime.daily_job_backstop_should_skip(None, lambda msg, _path: logs.append(msg)) is False
    assert any("Step3 观察样本未完整落库" in line for line in logs)


def test_daily_job_backstop_ignores_legacy_regime_alias(monkeypatch):
    logs: list[str] = []
    monkeypatch.setattr(step4_pipeline, "latest_trade_date_str", lambda: "2026-12-02")
    monkeypatch.setattr(market_signal, "load_market_signal_daily", lambda td: {"trade_date": td, "regime": "RISK_OFF"})

    assert runtime.daily_job_backstop_should_skip(None, lambda msg, _path: logs.append(msg)) is False
    assert any("盘后市场信号尚未落库" in line for line in logs)


def test_daily_job_backstop_runs_when_postmarket_regime_missing(monkeypatch):
    logs: list[str] = []
    monkeypatch.setattr(step4_pipeline, "latest_trade_date_str", lambda: "2026-12-02")
    monkeypatch.setattr(
        market_signal, "load_market_signal_daily", lambda td: {"trade_date": td, "premarket_regime": "NORMAL"}
    )

    assert runtime.daily_job_backstop_should_skip(None, lambda msg, _path: logs.append(msg)) is False
    assert any("盘后市场信号尚未落库" in line for line in logs)


def test_preflight_honors_backstop_flag(monkeypatch):
    monkeypatch.setattr(runtime, "missing_llm_config", lambda *args: [])
    monkeypatch.setattr(runtime, "resolve_end_calendar_day", lambda: date(2026, 12, 2))
    monkeypatch.setattr(runtime, "non_trading_skip_message", lambda _d: None)
    monkeypatch.setattr(runtime, "daily_job_backstop_should_skip", lambda _logs, _fn: True)

    args = argparse.Namespace(dry_run=False, backstop=True)
    assert runtime.daily_job_preflight_exit_code(args, _dummy_cfg(), lambda *_a: None) == 0
