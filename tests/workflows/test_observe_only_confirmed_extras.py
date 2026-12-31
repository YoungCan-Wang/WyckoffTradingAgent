"""Data-quality observe_only must cover Step2.5 confirmed extras."""

from __future__ import annotations

from core.market_trade_mode import resolve_trade_mode_with_data_quality
from workflows.daily_job_common import Step2StageResult
from workflows.daily_job_runtime import DailyJobConfig
from workflows.daily_job_step2 import merge_confirmed_signals, persist_step2_outputs
from workflows.shadow_ledger_job import _buy_candidates
from workflows.step4_pipeline import _rule_eligible_step4_candidate


def _selected_observe_only() -> dict:
    return {
        "code": "000001",
        "name": "平安银行",
        "tag": "SOS | 正式候选",
        "status": "confirmed",
        "signal_status": "confirmed",
        "signal_type": "sos",
        "trade_readiness": "observe_only",
        "data_quality_status": "degraded",
        "selection_source": "formal",
    }


def _confirmed_extra() -> dict:
    return {
        "code": "000002",
        "name": "万科A",
        "tag": "SOS(跨日确认)",
        "status": "confirmed",
        "signal_status": "confirmed",
        "signal_type": "sos",
        "selection_source": "signal_confirmed",
    }


def _cfg() -> DailyJobConfig:
    return DailyJobConfig(
        webhook="",
        wecom_webhook="",
        dingtalk_webhook="",
        provider="gemini",
        api_key="",
        model="",
        llm_base_url="",
        base_url_env_key="GEMINI_BASE_URL",
        step4_provider="efficiency",
        step4_api_key="",
        step4_model="",
        step4_base_url="",
        step3_skip_llm=True,
        skip_step4=True,
        historical_replay=False,
        preview_only=True,
        logs_path="",
    )


def test_merge_confirmed_signals_stamps_observe_only_on_extras() -> None:
    symbols = [_selected_observe_only()]
    details = {
        "metrics": {
            "data_quality": {
                "status": "degraded",
                "trade_readiness": "observe_only",
                "reasons": ["ohlcv_coverage<95%"],
            }
        }
    }

    merge_confirmed_signals(symbols, details, [_confirmed_extra()])

    by_code = {item["code"]: item for item in symbols}
    assert by_code["000002"]["trade_readiness"] == "observe_only"
    assert by_code["000002"]["data_quality_status"] == "degraded"
    for regime in ("NEUTRAL", "BEAR_REBOUND", "RISK_ON"):
        assert _rule_eligible_step4_candidate(by_code["000001"], regime) is False
        assert _rule_eligible_step4_candidate(by_code["000002"], regime) is False
        assert _buy_candidates(symbols, "", {"regime": regime}) == []


def test_persist_step2_outputs_keeps_data_quality_observe_only_trade_mode(monkeypatch) -> None:
    import workflows.daily_job_step2 as step2_module

    captured: dict[str, object] = {}
    monkeypatch.setattr(step2_module, "persist_step2_observations", lambda *_a, **_k: None)
    monkeypatch.setattr(step2_module, "run_signal_confirmation", lambda *_a, **_k: [])
    monkeypatch.setattr(step2_module, "run_springboard_scoring", lambda *_a, **_k: 0)
    monkeypatch.setattr(step2_module, "latest_trade_date_str", lambda: "2026-06-01")
    monkeypatch.setattr(step2_module.daily_persistence, "persist_benchmark_context", lambda *_a, **_k: True)
    monkeypatch.setattr(
        step2_module.daily_persistence,
        "step3_review_symbols",
        lambda symbols, **_k: symbols,
    )

    def fake_persist_recommendations(*_args, **kwargs):
        captured["trade_mode"] = kwargs["trade_mode"]
        return 20260601, [], True

    monkeypatch.setattr(
        step2_module.daily_persistence,
        "persist_recommendations",
        fake_persist_recommendations,
    )

    result = Step2StageResult(
        ok=True,
        symbols_info=[_selected_observe_only()],
        benchmark_context={"regime": "NEUTRAL"},
        details={
            "metrics": {
                "data_quality": {
                    "status": "degraded",
                    "trade_readiness": "observe_only",
                    "reasons": ["turnover_coverage<95%"],
                }
            },
            "selected_for_ai": ["000001"],
            "triggers": {},
            "all_df_map": {},
        },
        summary_item={},
        blocking_failure=False,
    )

    recommend_date, _payload, persistence_ok = persist_step2_outputs(result, _cfg())

    assert recommend_date == 20260601
    assert persistence_ok is True
    mode = captured["trade_mode"]
    assert mode.mode == "observe_only"
    assert mode.allow_ai_review is True
    assert mode.allow_recommendation_write is False
    assert result.details["trade_mode"]["mode"] == "observe_only"
    assert result.details["trade_mode"]["allow_recommendation_write"] is False


def test_resolve_trade_mode_with_data_quality_overrides_neutral_mainline() -> None:
    mode = resolve_trade_mode_with_data_quality(
        "NEUTRAL",
        {"trade_readiness": "observe_only", "reasons": ["sector_coverage<95%"]},
    )
    assert mode.mode == "observe_only"
    assert mode.allow_recommendation_write is False
    assert mode.allow_ai_review is True
