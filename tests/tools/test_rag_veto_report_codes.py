from __future__ import annotations

from tools.report_parser import extract_rag_vetoed_codes
from workflows.step3_reporting import _report_with_rag_veto_section


def test_extract_rag_vetoed_codes_from_final_and_pre_sections() -> None:
    report = (
        "## 🛡️ RAG 防雷执行摘要（前置）\n- veto 剔除: 1\n\n"
        "## 🛑 RAG 防雷已剔除（前置）\n- 600000 浦发银行: 命中 立案\n\n---\n"
        "## 🏹 处于起跳板\n- 000001\n\n"
        "## 🛑 RAG 防雷剔除清单\n- 600519 贵州茅台: 命中 调查"
    )
    assert extract_rag_vetoed_codes(report, ["000001", "600000", "600519"]) == ["600000", "600519"]


def test_report_with_rag_veto_section_appends_once() -> None:
    lines = ["- 600000 浦发银行: 命中 立案"]
    once = _report_with_rag_veto_section("## 🏹 处于起跳板\n- 000001", lines)
    assert "RAG 防雷剔除清单" in once
    assert "600000" in once
    twice = _report_with_rag_veto_section(once, lines)
    assert twice.count("RAG 防雷剔除清单") == 1
