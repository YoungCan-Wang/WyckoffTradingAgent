"""RAG 防雷关键词提取 eval — 覆盖主语校验 + ST 精确匹配的各类边界场景。"""

from __future__ import annotations

import pytest

from integrations.rag_veto import _extract_hits_strict, _is_about_this_stock, _st_mentions_this_stock

KEYWORDS = ["立案", "调查", "证监会", "处罚", "违规", "造假", "退市", "st", "*st", "减持", "业绩预亏", "业绩下滑"]


class TestExtractHitsStrict:
    """非 ST 关键词：单股新闻源直接匹配，无需主语校验。"""

    def test_real_negative_no_stock_name(self):
        hits, _ = _extract_hits_strict(["公司被证监会立案调查"], KEYWORDS, "000001", "平安银行")
        assert "立案" in hits
        assert "调查" in hits
        assert "证监会" in hits

    def test_real_reduce_no_stock_name(self):
        hits, _ = _extract_hits_strict(["股东李某减持1.5%股份"], KEYWORDS, "002119", "康强电子")
        assert "减持" in hits

    def test_performance_warning(self):
        hits, _ = _extract_hits_strict(["公司发布业绩预亏公告"], KEYWORDS, "600001", "邯郸钢铁")
        assert "业绩预亏" in hits

    def test_no_keyword_no_hit(self):
        hits, _ = _extract_hits_strict(["公司发布正常经营公告"], KEYWORDS, "000001", "平安银行")
        assert hits == []

    def test_evidence_returns_title(self):
        _, ev = _extract_hits_strict(["重大事项公告\n公司被立案调查详情..."], KEYWORDS, "000001", "平安银行")
        assert "重大事项公告" in ev


class TestScanOneFailClosed:
    def test_runtime_status_reports_resolved_provider_model(self, monkeypatch):
        from integrations import rag_veto as mod

        monkeypatch.setattr(mod, "RAG_SEMANTIC_API_KEY", "")
        monkeypatch.setattr(mod, "RAG_SEMANTIC_MODEL", "")
        monkeypatch.setattr(mod, "RAG_SEMANTIC_BASE_URL", "")
        monkeypatch.setattr(mod, "RAG_SEMANTIC_PROVIDER", "efficiency")
        monkeypatch.setenv("EFFICIENCY_API_KEY", "eff-key")
        monkeypatch.setenv("EFFICIENCY_MODEL", "eff-model")

        status = mod.get_rag_veto_runtime_status()

        assert status["semantic_provider"] == "efficiency"
        assert status["semantic_model"] == "eff-model"
        assert status["semantic_error"] is None

    def test_keyword_hit_vetoes_when_semantic_config_missing(self, monkeypatch):
        from integrations import rag_veto as mod

        monkeypatch.setattr(mod, "RAG_SEMANTIC_VETO_ENABLED", True)
        monkeypatch.setattr(mod, "RAG_SEMANTIC_API_KEY", "")
        monkeypatch.setattr(mod, "RAG_SEMANTIC_MODEL", "")
        monkeypatch.setattr(mod, "RAG_SEMANTIC_BASE_URL", "")
        monkeypatch.setattr(mod, "RAG_SEMANTIC_PROVIDER", "")
        monkeypatch.setattr(
            mod,
            "_fetch_news_akshare",
            lambda _code, as_of_day=None: [{"title": "重大事项公告", "content": "公司被证监会立案调查"}],
        )

        result = mod._scan_one("000001", "平安银行", KEYWORDS)

        assert result.veto is True
        assert {"立案", "调查", "证监会"}.issubset(set(result.hits))
        assert result.semantic_checked is False
        assert result.error == "semantic_disabled:missing_RAG_SEMANTIC_*_config"

    def test_keyword_hit_uses_provider_fallback_for_semantic_check(self, monkeypatch):
        from integrations import llm_client
        from integrations import rag_veto as mod

        captured: dict[str, str] = {}

        def fake_call_llm(**kwargs):
            captured.update({k: str(v) for k, v in kwargs.items() if k in {"provider", "api_key", "model", "base_url"}})
            return '{"is_extreme_negative": false, "reason": "澄清公告"}'

        monkeypatch.setattr(mod, "RAG_SEMANTIC_VETO_ENABLED", True)
        monkeypatch.setattr(mod, "RAG_SEMANTIC_API_KEY", "")
        monkeypatch.setattr(mod, "RAG_SEMANTIC_MODEL", "")
        monkeypatch.setattr(mod, "RAG_SEMANTIC_BASE_URL", "")
        monkeypatch.setattr(mod, "RAG_SEMANTIC_PROVIDER", "efficiency")
        monkeypatch.setenv("EFFICIENCY_API_KEY", "eff-key")
        monkeypatch.setenv("EFFICIENCY_MODEL", "eff-model")
        monkeypatch.setenv("EFFICIENCY_BASE_URL", "https://llm.example/v1")
        monkeypatch.setattr(
            mod,
            "_fetch_news_akshare",
            lambda _code, as_of_day=None: [{"title": "澄清公告", "content": "公司澄清未被证监会立案调查"}],
        )
        monkeypatch.setattr(llm_client, "call_llm", fake_call_llm)

        result = mod._scan_one("000001", "平安银行", KEYWORDS)

        assert result.veto is False
        assert result.semantic_checked is True
        assert result.semantic_negative is False
        assert result.error is None
        assert captured == {
            "provider": "efficiency",
            "api_key": "eff-key",
            "model": "eff-model",
            "base_url": "https://llm.example/v1",
        }


class TestStMentionsThisStock:
    """ST 关键词精确匹配：只有 *ST/ST + 本股名称前缀才算命中。"""

    def test_stock_is_st(self):
        assert _st_mentions_this_stock("*st平安今日跌停", "000001", "平安银行") is True

    def test_stock_is_st_with_space(self):
        assert _st_mentions_this_stock("*st 平安将被退市", "000001", "平安银行") is True

    def test_other_st_stock(self):
        assert _st_mentions_this_stock("*st东园被调查", "000001", "平安银行") is False

    def test_other_st_in_mixed_article(self):
        text = "平安银行公告称业务正常。*st东园被调查。"
        assert _st_mentions_this_stock(text, "000001", "平安银行") is False

    def test_st_stock_self_name_starts_with_st(self):
        assert _st_mentions_this_stock("*st美格被处罚", "002881", "*ST美格") is True

    def test_empty_name_returns_false(self):
        assert _st_mentions_this_stock("*st某某跌停", "000001", "") is False


class TestMixedArticleScenarios:
    """混合文章场景：本股 + 其他 ST 股同时出现。"""

    def test_mixed_only_hits_non_st_keyword(self):
        articles = ["平安银行公告称业务正常。*ST东园被调查。"]
        hits, _ = _extract_hits_strict(articles, KEYWORDS, "000001", "平安银行")
        assert "调查" in hits
        assert "*st" not in hits
        assert "st" not in hits

    def test_aggregated_article_other_st_no_hit(self):
        articles = ["龙虎榜: *ST美利跌停, 比亚迪涨5%"]
        hits, _ = _extract_hits_strict(articles, KEYWORDS, "002594", "比亚迪")
        assert "*st" not in hits
        assert "st" not in hits

    def test_self_st_in_aggregated_hits(self):
        articles = ["龙虎榜: *ST比亚今日涨停"]
        hits, _ = _extract_hits_strict(articles, KEYWORDS, "002594", "比亚迪")
        assert "*st" in hits

    def test_multiple_articles_independent(self):
        articles = [
            "公司正常经营公告",
            "股东减持2%股份",
            "*ST东园被立案",
        ]
        hits, _ = _extract_hits_strict(articles, KEYWORDS, "600100", "同方股份")
        assert "减持" in hits
        assert "立案" in hits
        assert "*st" not in hits


class TestIsAboutThisStock:
    """_is_about_this_stock 辅助函数。"""

    def test_code_match(self):
        assert _is_about_this_stock("002119今日涨停", "002119", "康强电子") is True

    def test_name_match(self):
        assert _is_about_this_stock("康强电子发布公告", "002119", "康强电子") is True

    def test_st_name_cleaned(self):
        assert _is_about_this_stock("美格智能公告", "002881", "*ST美格") is True

    def test_no_match(self):
        assert _is_about_this_stock("某公司发布公告", "000001", "平安银行") is False


class TestRealWorldCases:
    """从实际误判案例回归。"""

    @pytest.mark.parametrize(
        "code,name,article,should_hit_st",
        [
            ("002881", "美格智能", "45只股上午收盘涨停(附股)\n...*ST东园涨停...", False),
            ("000759", "中百集团", "241只股短线走稳\n...*ST某某...", False),
            ("603075", "热威股份", "277只个股流通市值不足20亿元\n*ST小股跌停", False),
            ("002815", "崇达技术", "87股筹码连续3期集中\n*ST崇达被调查", True),
        ],
    )
    def test_st_false_positive_regression(self, code, name, article, should_hit_st):
        hits, _ = _extract_hits_strict([article], KEYWORDS, code, name)
        if should_hit_st:
            assert "*st" in hits or "st" in hits
        else:
            assert "*st" not in hits and "st" not in hits


def test_merge_news_combines_sources_and_deduplicates_urls():
    from integrations.rag_veto import _merge_news

    local = [{"title": "本地旧标题", "url": "https://example.com/a", "pub_date": "2026-07-10"}]
    remote = [
        {"title": "远程同链接", "url": "https://example.com/a", "pub_date": "2026-07-11"},
        {"title": "远程新增", "url": "https://example.com/b", "pub_date": "2026-07-12"},
    ]

    merged = _merge_news(local, remote)

    assert [item["url"] for item in merged] == ["https://example.com/b", "https://example.com/a"]


def test_scan_one_fetches_remote_news(monkeypatch):
    from integrations import rag_veto as mod

    monkeypatch.setattr(
        mod,
        "_fetch_news_akshare",
        lambda _code, as_of_day=None: [
            {"title": "公司公告", "url": "https://example.com/a"},
            {"title": "监管立案调查", "url": "https://example.com/b"},
        ],
    )
    monkeypatch.setattr(mod, "_semantic_veto_decision", lambda *_args, **_kwargs: mod.SemanticDecision(veto=False))

    result = mod._scan_one("600000", "浦发银行", ["立案调查"])

    assert result.search_source == "akshare"
    assert result.raw_result_count == 2


def test_scan_one_falls_back_to_fuyao_when_akshare_empty_or_errors(monkeypatch):
    from integrations import fuyao_client
    from integrations import rag_veto as mod

    def _raise_akshare(_code: str, as_of_day=None):
        raise RuntimeError("eastmoney connection reset")

    monkeypatch.setattr(mod, "_fetch_news_akshare", _raise_akshare)
    monkeypatch.setattr(fuyao_client, "resolve_fuyao_api_key", lambda *_a, **_kw: "fuyao-key")
    monkeypatch.setattr(
        fuyao_client,
        "fetch_fuyao_stock_timeline_news",
        lambda *_a, **_kw: [
            {"title": "关于公司被证监会立案调查的公告", "content": "公司收到立案告知书", "url": "https://fuyao/1"}
        ],
    )
    monkeypatch.setattr(
        mod,
        "_semantic_veto_decision",
        lambda *_a, **_kw: mod.SemanticDecision(veto=True, checked=True, negative=True, reason="监管立案"),
    )

    result = mod._scan_one("600000", "浦发银行", KEYWORDS)

    assert result.search_source == "fuyao_fallback"
    assert result.veto is True
    assert "立案" in result.hits


def test_scan_one_does_not_call_fuyao_when_akshare_has_news(monkeypatch):
    from integrations import fuyao_client
    from integrations import rag_veto as mod

    monkeypatch.setattr(
        mod,
        "_fetch_news_akshare",
        lambda _code, as_of_day=None: [{"title": "日常经营公告", "content": "一切正常", "url": "https://em/1"}],
    )
    monkeypatch.setattr(
        fuyao_client,
        "fetch_fuyao_stock_timeline_news",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("fuyao must not run when akshare succeeded")),
    )

    result = mod._scan_one("600000", "浦发银行", KEYWORDS)

    assert result.search_source == "akshare"
    assert result.veto is False


def test_akshare_news_replay_drops_future_and_undated_rows(monkeypatch):
    """END_CALENDAR_DAY replay must not look-ahead-veto with post-as-of Eastmoney headlines."""
    import sys
    from datetime import date
    from types import SimpleNamespace

    import pandas as pd

    from integrations import rag_veto as mod

    monkeypatch.setenv("END_CALENDAR_DAY", "2026-06-01")
    frame = pd.DataFrame(
        [
            {"新闻标题": "同期立案调查", "新闻内容": "2026-05-30 公告", "发布时间": "2026-05-30 10:00:00"},
            {"新闻标题": "未来立案调查", "新闻内容": "回放后才发布", "发布时间": "2026-11-20 09:00:00"},
            {"新闻标题": "无时间戳立案调查", "新闻内容": "缺发布时间", "发布时间": None},
        ]
    )
    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(stock_news_em=lambda symbol: frame))

    rows = mod._fetch_news_akshare("600000", as_of_day=date(2026, 6, 1))
    assert [row["title"] for row in rows] == ["同期立案调查"]


def test_merged_news_passes_explicit_as_of_to_akshare(monkeypatch):
    from datetime import date

    from integrations import rag_veto as mod

    monkeypatch.setenv("END_CALENDAR_DAY", "2026-06-01")
    seen: dict[str, object] = {}

    def _fake_akshare(code: str, *, as_of_day=None):
        seen["code"] = code
        seen["as_of_day"] = as_of_day
        return [{"title": "同期立案调查", "content": "x", "url": "https://em/asof"}]

    monkeypatch.setattr(mod, "_fetch_news_akshare", _fake_akshare)
    news, source, errors = mod._fetch_merged_news("600000", "浦发银行")
    assert source == "akshare"
    assert errors == []
    assert seen == {"code": "600000", "as_of_day": date(2026, 6, 1)}
    assert news[0]["title"] == "同期立案调查"
