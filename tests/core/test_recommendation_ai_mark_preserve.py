"""Regression: same-day funnel re-run must not wipe is_ai_recommended."""

from __future__ import annotations

from core.recommendation_payload import build_recommendation_payload
from workflows.daily_job_common import Step3StageResult
from workflows.daily_job_step3 import mark_step3_outputs, parse_step3_springboards


def test_step2_payload_omits_is_ai_recommended():
    rows = build_recommendation_payload(
        20261004,
        [{"code": "600519", "name": "贵州茅台", "initial_price": 1800.0, "score": 9.0}],
        {},
        {},
    )
    assert rows
    assert "is_ai_recommended" not in rows[0]


def test_mark_step3_outputs_skips_when_not_authoritative(monkeypatch):
    calls: list[object] = []

    class _Cfg:
        logs_path = None
        preview_only = False

        def suppress_shared_side_effects(self) -> bool:
            return self.preview_only

    monkeypatch.setattr(
        "workflows.daily_job_persistence.mark_step3_recommendations",
        lambda *args, **kwargs: calls.append(("mark", args, kwargs)),
    )
    step3 = Step3StageResult(
        report_text="",
        springboard_codes=[],
        springboard_updates={},
        summary_item={"ok": False, "err": "llm_failed"},
        ai_mark_authoritative=False,
    )
    mark_step3_outputs(20261004, [{"code": 600519}], step3, _Cfg())
    assert calls == []


def test_persist_observations_omits_ai_flag_when_step3_not_authoritative(monkeypatch):
    """Same-day re-run with failed Step3 must not upsert ai_recommended=False."""
    from workflows.daily_job_common import Step2StageResult
    from workflows.daily_job_step3 import persist_step3_signal_observations

    captured: dict[str, object] = {}

    class _Cfg:
        logs_path = None
        preview_only = False

        def suppress_shared_side_effects(self) -> bool:
            return self.preview_only

    def _fake_persist(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return True

    monkeypatch.setattr(
        "workflows.daily_signal_observations.persist_signal_observations",
        _fake_persist,
    )
    monkeypatch.setattr(
        "workflows.daily_job_step3.latest_trade_date_str",
        lambda: "2026-12-12",
    )
    step2 = Step2StageResult(
        ok=True,
        symbols_info=[{"code": "600519"}],
        benchmark_context={"regime": "NEUTRAL"},
        details={"triggers": {"sos": [("600519", 1.0)]}},
        summary_item={"ok": True},
        blocking_failure=False,
    )
    step3 = Step3StageResult(
        report_text="",
        springboard_codes=[],
        springboard_updates={},
        summary_item={"ok": False, "err": "llm_failed"},
        ai_mark_authoritative=False,
    )
    assert persist_step3_signal_observations(step2, step3, _Cfg()) is True
    assert captured["kwargs"]["preserve_ai_recommended"] is True


def test_persist_signal_observations_strips_ai_recommended_when_preserving(monkeypatch):
    import integrations.supabase_signal_feedback as signal_feedback
    from workflows.daily_signal_observations import persist_signal_observations

    written: list[list[dict]] = []
    monkeypatch.setattr(
        signal_feedback,
        "upsert_signal_observations",
        lambda rows: written.append(rows) or len(rows),
    )
    ok = persist_signal_observations(
        {"triggers": {"sos": [("600519", 1.0)]}, "selected_for_ai": ["600519"]},
        {"regime": "NEUTRAL"},
        [],
        None,
        trade_date="2026-12-12",
        preserve_ai_recommended=True,
    )
    assert ok is True
    assert written and all("ai_recommended" not in row for row in written[0])


def test_mark_step3_outputs_runs_when_authoritative_empty_pool(monkeypatch):
    calls: list[object] = []

    class _Cfg:
        logs_path = None
        preview_only = False

        def suppress_shared_side_effects(self) -> bool:
            return self.preview_only

    monkeypatch.setattr(
        "workflows.daily_job_persistence.mark_step3_recommendations",
        lambda *args, **kwargs: calls.append(args[1]),
    )
    monkeypatch.setattr(
        "workflows.daily_signal_observations.apply_step3_springboard_updates",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "workflows.daily_job_persistence.write_recommendation_backup",
        lambda *args, **kwargs: None,
    )
    step3 = Step3StageResult(
        report_text="ok",
        springboard_codes=[],
        springboard_updates={},
        summary_item={"ok": True, "err": None},
        ai_mark_authoritative=True,
    )
    mark_step3_outputs(20261004, [{"code": 600519}], step3, _Cfg())
    assert calls == [[]]


def test_parse_step3_springboards_returns_none_on_failure(monkeypatch):
    def _boom(**_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("tools.report_parser.extract_operation_pool_codes", _boom)
    assert parse_step3_springboards("report", [{"code": "600519"}], None) is None


def test_parse_step3_springboards_empty_input_is_not_authoritative(monkeypatch):
    """Hard-defense / allow_ai_review=False sends zero symbols into Step3.

    The empty status report still says 处于起跳板/- 无, and extract short-circuits
    to [] when allowed_codes is empty. That must not become authoritative [] and
    wipe same-day is_ai_recommended from a morning success.
    """
    calls: list[object] = []

    def _extract(**_kwargs):
        calls.append("extract")
        return []

    monkeypatch.setattr("tools.report_parser.extract_operation_pool_codes", _extract)
    monkeypatch.setattr("tools.report_parser.extract_operation_pool_springboards", lambda **_kwargs: {})
    empty_report = (
        "# 🏛️ Alpha 投委会机密电报：威科夫盘面审判\n\n"
        "> ⚪ **本轮未执行三阵营模型审判**：上游实际送入 Step3 的候选为 0。\n\n"
        "## 🏹 处于起跳板\n"
        "- 无（未执行模型审判，不表示任何风险结论）"
    )
    assert parse_step3_springboards(empty_report, [], None) is None
    assert parse_step3_springboards(empty_report, [{"code": ""}], None) is None
    assert calls == []


def test_parse_step3_springboards_no_model_status_with_input_is_not_authoritative(monkeypatch):
    """RAG/quality can empty selected_codes while Step3 input stays non-empty.

    send_empty_step3_report still returns ok with「未执行三阵营模型审判」and
    处于起跳板/- 无. That must not wipe morning is_ai_recommended on re-run.
    """
    calls: list[object] = []

    def _extract(**_kwargs):
        calls.append("extract")
        return []

    monkeypatch.setattr("tools.report_parser.extract_operation_pool_codes", _extract)
    monkeypatch.setattr("tools.report_parser.extract_operation_pool_springboards", lambda **_kwargs: {})
    status_report = (
        "# 🏛️ Alpha 投委会机密电报：威科夫盘面审判\n\n"
        "> ⚪ **本轮未执行三阵营模型审判**：Step3 收到 3 只候选，RAG 防雷后无剩余候选，"
        "未调用三阵营模型。\n\n"
        "## 🏹 处于起跳板\n"
        "- 无（未执行模型审判，不表示任何风险结论）"
    )
    symbols = [
        {"code": "600519", "candidate_status": "confirmed"},
        {"code": "000001", "candidate_status": "confirmed"},
    ]
    assert parse_step3_springboards(status_report, symbols, None) is None
    assert calls == []


def test_parse_step3_springboards_skip_llm_preview_is_not_authoritative(monkeypatch):
    calls: list[object] = []

    def _extract(**_kwargs):
        calls.append("extract")
        return []

    monkeypatch.setattr("tools.report_parser.extract_operation_pool_codes", _extract)
    monkeypatch.setattr("tools.report_parser.extract_operation_pool_springboards", lambda **_kwargs: {})
    preview = "# 🧪 Step3 模型输入预演（未调用大模型）\n\n- 输入股票数: `2`\n- 模式: `STEP3_SKIP_LLM=1`\n"
    assert parse_step3_springboards(preview, [{"code": "600519"}], None) is None
    assert calls == []


def test_parse_step3_springboards_confirm_filter_empty_is_not_authoritative():
    """#548: extracted codes all blocked as unconfirmed must not wipe AI marks.

    Same-day re-run often re-feeds morning springboards via selected_for_ai without
    signal_status=confirmed. Model still lists them; confirm-filter drops all.
    """
    report = "# 审判\n## 🏹 处于起跳板\n- 600519 贵州茅台：确认起跳\n- 000001 平安银行：确认起跳\n"
    symbols = [
        {"code": "600519", "name": "贵州茅台", "signal_status": "pending", "selected_for_ai": True},
        {"code": "000001", "name": "平安银行", "selected_for_ai": True},
    ]
    assert parse_step3_springboards(report, symbols, None) is None


def test_parse_step3_springboards_true_empty_extraction_is_authoritative():
    """Model listed none under 起跳板 → authoritative empty pool (clear false)."""
    report = "# 审判\n## 🏹 处于起跳板\n- 无\n"
    symbols = [{"code": "600519", "signal_status": "confirmed"}]
    result = parse_step3_springboards(report, symbols, None)
    assert result == ([], {})


def test_parse_step3_springboards_bold_only_labels_are_not_authoritative():
    """Bold camp labels pass old substring checks but extraction needs # headings."""
    report = (
        "**逻辑破产**\n- 600001 放量破位\n\n"
        "**储备营地**\n- 600002 差量能\n\n"
        "**处于起跳板**\n- 600519 贵州茅台：确认起跳\n"
    )
    symbols = [
        {"code": "600519", "signal_status": "confirmed"},
        {"code": "600001", "signal_status": "confirmed"},
        {"code": "600002", "signal_status": "confirmed"},
    ]
    assert parse_step3_springboards(report, symbols, None) is None


def test_parse_step3_springboards_system_fallback_only_is_not_authoritative():
    report = (
        "# 审判\n"
        "## 💀 逻辑破产（系统兜底）\n- 无\n\n"
        "## ⏳ 储备营地（系统兜底）\n- 无\n\n"
        "## 🏹 处于起跳板（系统兜底）\n- 无（模型未输出可操作标的，保持耐心观察）\n"
    )
    symbols = [{"code": "600519", "signal_status": "confirmed"}]
    assert parse_step3_springboards(report, symbols, None) is None


def test_run_step3_stage_empty_input_does_not_authoritative_mark():
    from workflows.daily_job_step3 import run_step3_stage

    class _Cfg:
        logs_path = None
        webhook = ""
        api_key = "k"
        model = "m"
        provider = "p"
        llm_base_url = ""
        wecom_webhook = ""
        dingtalk_webhook = ""

    def fake_run_step3(symbols_info, *_args, **_kwargs):
        assert symbols_info == []
        return True, "ok", "# 空研报\n## 🏹 处于起跳板\n- 无"

    result = run_step3_stage(
        symbols_info=[],
        benchmark_context={"regime": "CRASH"},
        run_step3=fake_run_step3,
        cfg=_Cfg(),
    )
    assert result.summary_item["ok"] is True
    assert result.ai_mark_authoritative is False
    assert result.springboard_codes == []
