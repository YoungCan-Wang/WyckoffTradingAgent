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


def test_daily_job_backstop_skips_when_regime_and_step3_ai_complete(monkeypatch):
    logs: list[str] = []
    monkeypatch.setattr(step4_pipeline, "latest_trade_date_str", lambda: "2026-12-02")
    monkeypatch.setattr(
        market_signal, "load_market_signal_daily", lambda td: {"trade_date": td, "benchmark_regime": "RISK_OFF"}
    )
    monkeypatch.setattr(signal_feedback, "count_daily_observation_completion", lambda td, market="cn": (1, 1))

    assert runtime.daily_job_backstop_should_skip(None, lambda msg, _path: logs.append(msg)) is True
    assert any("跳过重复执行" in line for line in logs)


def test_daily_job_backstop_runs_when_step3_ai_mark_missing(monkeypatch):
    """Observations can exist after a failed Step3; non-null springboard_grade must not skip."""
    logs: list[str] = []
    monkeypatch.setattr(step4_pipeline, "latest_trade_date_str", lambda: "2026-12-02")
    monkeypatch.setattr(
        market_signal, "load_market_signal_daily", lambda td: {"trade_date": td, "benchmark_regime": "RISK_OFF"}
    )
    monkeypatch.setattr(signal_feedback, "count_daily_observation_completion", lambda td, market="cn": (1, 0))

    assert runtime.daily_job_backstop_should_skip(None, lambda msg, _path: logs.append(msg)) is False
    assert any("Step3 结果未完整落库" in line for line in logs)


def test_daily_job_backstop_runs_when_observations_missing_after_benchmark(monkeypatch):
    """Step2 writes benchmark_regime before observations; zero rows must not look complete."""
    logs: list[str] = []
    monkeypatch.setattr(step4_pipeline, "latest_trade_date_str", lambda: "2026-12-02")
    monkeypatch.setattr(
        market_signal, "load_market_signal_daily", lambda td: {"trade_date": td, "benchmark_regime": "RISK_OFF"}
    )
    monkeypatch.setattr(signal_feedback, "count_daily_observation_completion", lambda td, market="cn": (0, 0))

    assert runtime.daily_job_backstop_should_skip(None, lambda msg, _path: logs.append(msg)) is False
    assert any("Step3 结果未完整落库" in line for line in logs)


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


def test_count_daily_observation_completion_requires_step3_ai_mark(monkeypatch):
    """springboard_grade rows alone must not count as Step3 complete."""

    class _Result:
        def __init__(self, data):
            self.data = data

    class _Query:
        def __init__(self, table: str, store: dict):
            self._table = table
            self._store = store
            self._eq: dict[str, object] = {}
            self._require_ai = False
            self._require_verdict = False

        def select(self, *_a, **_k):
            return self

        def eq(self, key, value):
            self._eq[key] = value
            if key == "is_ai_recommended" and value is True:
                self._require_ai = True
            return self

        def limit(self, *_a, **_k):
            return self

        @property
        def not_(self):
            return self

        def is_(self, key, value):
            if key == "step3_verdict" and value == "null":
                self._require_verdict = True
            return self

        def execute(self):
            rows = list(self._store.get(self._table) or [])
            for key, value in self._eq.items():
                if key == "is_ai_recommended":
                    continue
                rows = [row for row in rows if row.get(key) == value]
            if self._require_ai:
                rows = [row for row in rows if row.get("is_ai_recommended") is True]
            if self._require_verdict:
                rows = [row for row in rows if row.get("step3_verdict") is not None]
            return _Result(rows)

    store = {
        "signal_observations": [
            {
                "code": "600000",
                "market": "cn",
                "trade_date": "2026-12-02",
                "springboard_grade": "none",
                "ai_recommended": False,
            }
        ],
        "recommendation_tracking": [
            {"code": 600000, "recommend_date": 20261202, "is_ai_recommended": False, "step3_verdict": None}
        ],
    }

    class _Client:
        def table(self, name):
            return _Query(name, store)

    monkeypatch.setattr(signal_feedback, "_configured", lambda: True)
    monkeypatch.setattr(signal_feedback, "_admin", lambda: _Client())
    monkeypatch.setattr(signal_feedback, "_close", lambda _c: None)

    assert signal_feedback.count_daily_observation_completion("2026-12-02") == (1, 0)

    store["recommendation_tracking"][0]["is_ai_recommended"] = True
    assert signal_feedback.count_daily_observation_completion("2026-12-02") == (1, 1)

    store["recommendation_tracking"][0]["is_ai_recommended"] = False
    store["recommendation_tracking"][0]["step3_verdict"] = "building"
    assert signal_feedback.count_daily_observation_completion("2026-12-02") == (1, 1)
