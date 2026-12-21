"""Leak-warning codes must not become springboard / is_ai_recommended."""

from __future__ import annotations

from tools.report_parser import extract_operation_pool_codes, extract_step3_verdicts
from workflows.daily_job_step3 import parse_step3_springboards
from workflows.step3_llm import _append_leak_warning

_TREND_BODY = """## 💀 逻辑破产
- 无

## ⏳ 储备营地
- 600001 与同业 000001 对比偏弱

## 🏹 处于起跳板
- 无
"""


def test_append_leak_warning_closes_springboard_before_codes():
    """No 反面证据 → open springboard; peer heading must cut before leak codes."""
    report = _append_leak_warning("Trend", _TREND_BODY, ["600001"])
    allowed = ["600001", "000001"]
    assert "## 跨轨泄漏告警" in report
    assert extract_operation_pool_codes(report, allowed) == []
    assert extract_step3_verdicts(report, allowed).get("000001") != "springboard"


def test_legacy_blockquote_leak_still_poisons_open_springboard():
    """Document the failure mode if the peer heading is omitted."""
    poisoned = _TREND_BODY + "\n\n> ⚠ 以下代码不在Trend轨输入集中，可能为模型幻觉: 000001\n"
    assert extract_operation_pool_codes(poisoned, ["600001", "000001"]) == ["000001"]


def test_parse_step3_springboards_ignores_leak_warning_codes():
    report = _append_leak_warning("Trend", _TREND_BODY, ["600001"])
    symbols = [
        {"code": "600001", "signal_status": "confirmed"},
        {"code": "000001", "signal_status": "confirmed"},
    ]
    assert parse_step3_springboards(report, symbols, None) == ([], {})
