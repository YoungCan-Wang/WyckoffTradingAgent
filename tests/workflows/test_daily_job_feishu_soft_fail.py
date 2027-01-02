"""Feishu notify failure must not skip Step2 persistence or Step3 AI marks."""

from __future__ import annotations

from workflows.daily_job_common import Step2StageResult
from workflows.daily_job_runtime import DailyJobConfig
from workflows.daily_job_step2 import persist_step2_outputs, run_step2_stage
from workflows.daily_job_step3 import STEP3_REASON_MAP, run_step3_stage


def _cfg() -> DailyJobConfig:
    return DailyJobConfig(
        webhook="https://feishu.example/hook",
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


def test_run_step2_stage_persists_compute_ok_when_feishu_fails(monkeypatch) -> None:
    import workflows.daily_job_step2 as step2_module

    def fake_run_step2(webhook, *, notify=True, return_details=False, include_financial_metrics=True):
        assert notify is True
        assert webhook == "https://feishu.example/hook"
        details = {"triggers": {"spring": ["000001"]}, "all_df_map": {}, "selected_for_ai": ["000001"]}
        # Funnel returns notify failure after computation finished.
        return False, [{"code": "000001", "name": "平安银行"}], {"regime": "NEUTRAL"}, details

    monkeypatch.setattr(step2_module, "_run_step2", lambda run_step2, webhook, suppress: fake_run_step2(webhook))

    result = run_step2_stage(lambda *a, **k: None, "https://feishu.example/hook", False, "")

    assert result.ok is True
    assert result.blocking_failure is True
    assert result.summary_item["ok"] is False
    assert result.summary_item["err"] == "飞书发送失败"
    assert result.symbols_info == [{"code": "000001", "name": "平安银行"}]
    assert result.details["selected_for_ai"] == ["000001"]


def test_persist_step2_outputs_runs_when_feishu_blocked_but_compute_ok(monkeypatch) -> None:
    import workflows.daily_job_step2 as step2_module

    calls: list[str] = []
    monkeypatch.setattr(step2_module, "persist_step2_observations", lambda *_a, **_k: calls.append("obs"))
    monkeypatch.setattr(step2_module, "run_signal_confirmation", lambda *_a, **_k: calls.append("confirm") or [])
    monkeypatch.setattr(step2_module, "run_springboard_scoring", lambda *_a, **_k: 0)
    monkeypatch.setattr(step2_module, "latest_trade_date_str", lambda: "2026-12-18")
    monkeypatch.setattr(
        step2_module.daily_persistence,
        "persist_benchmark_context",
        lambda *_a, **_k: calls.append("benchmark") or True,
    )
    monkeypatch.setattr(
        step2_module.daily_persistence,
        "step3_review_symbols",
        lambda symbols, **_k: symbols,
    )
    monkeypatch.setattr(
        step2_module.daily_persistence,
        "persist_recommendations",
        lambda *_a, **_k: (calls.append("recs") or 20261218, [{"code": "000001"}], True),
    )

    step2 = Step2StageResult(
        ok=True,
        symbols_info=[{"code": "000001", "name": "平安银行", "signal_status": "confirmed"}],
        benchmark_context={"regime": "NEUTRAL"},
        details={"triggers": {}, "all_df_map": {}, "selected_for_ai": ["000001"]},
        summary_item={"ok": False, "err": "飞书发送失败"},
        blocking_failure=True,
    )

    recommend_date, payload, persistence_ok = persist_step2_outputs(step2, _cfg())

    assert recommend_date == 20261218
    assert payload == [{"code": "000001"}]
    assert persistence_ok is True
    assert calls == ["benchmark", "obs", "confirm", "recs"]
    assert "step3_symbols_info" in step2.details


def test_step3_feishu_failed_still_marks_springboards_authoritative() -> None:
    report = "## 💀 逻辑破产\n- 无\n\n## ⏳ 储备营地\n- 无\n\n## 🏹 处于起跳板\n- 000001 平安银行：确认起跳\n"

    def fake_run_step3(*_args, **_kwargs):
        return False, "feishu_failed", report

    result = run_step3_stage(
        symbols_info=[{"code": "000001", "name": "平安银行", "signal_status": "confirmed"}],
        benchmark_context={"regime": "NEUTRAL"},
        run_step3=fake_run_step3,
        cfg=_cfg(),
    )

    assert result.summary_item["ok"] is False
    assert result.summary_item["err"] == STEP3_REASON_MAP["feishu_failed"]
    assert result.blocking_failure is True
    assert result.ai_mark_authoritative is True
    assert result.springboard_codes == ["000001"]
