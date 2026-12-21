"""Unit tests for Tonghuashun Fuyao read-only client and Step3 context assembly."""

from __future__ import annotations

from datetime import date
from typing import Any

import requests

from integrations import fuyao_client as mod


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_fuyao_get_skips_network_when_key_missing(monkeypatch) -> None:
    monkeypatch.delenv("HITHINK_FINANCE_API_KEY", raising=False)
    monkeypatch.delenv("FUYAO_API_KEY", raising=False)
    called = False

    def _forbid_get(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("network must not be called without API key")

    monkeypatch.setattr(requests, "get", _forbid_get)
    assert mod.fuyao_get("/api/a-share/special-data/limit-up-statistics") is None
    assert called is False


def test_resolve_fuyao_api_key_prefers_fuyao_env_over_hithink_fallback(monkeypatch) -> None:
    monkeypatch.setenv("FUYAO_API_KEY", "fuyao-secret")
    monkeypatch.setenv("HITHINK_FINANCE_API_KEY", "hithink-secret")
    assert mod.resolve_fuyao_api_key() == "fuyao-secret"

    monkeypatch.delenv("FUYAO_API_KEY", raising=False)
    assert mod.resolve_fuyao_api_key() == "hithink-secret"


def test_fuyao_get_soft_fails_on_rate_limit_business_error_and_exception(monkeypatch) -> None:
    monkeypatch.setattr(requests, "get", lambda *_a, **_kw: _FakeResponse(429, {"code": 4001}))
    assert mod.fuyao_get("/api/test", api_key="test-key") is None

    monkeypatch.setattr(requests, "get", lambda *_a, **_kw: _FakeResponse(200, {"code": 2003, "data": None}))
    assert mod.fuyao_get("/api/test", api_key="test-key") is None

    def _raise_timeout(*_a, **_kw):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(requests, "get", _raise_timeout)
    assert mod.fuyao_get("/api/test", api_key="test-key") is None


def test_fetch_fuyao_stock_timeline_news_respects_replay_cutoff_and_upper_bound(monkeypatch) -> None:
    # 2026-10-10 12:00 CST = 1791604800000; 2026-10-12 18:00 CST = 1791799200000 (future relative to 10-11)
    # 2026-09-20 12:00 CST = 1789876800000 (older than 7d lookback)
    items = [
        {
            "title": "目标日内公告",
            "summary": "公司收到问询函",
            "publish_time_ms": 1791604800000,
            "jump_url": "https://example.com/in-window",
        },
        {
            "title": "未来新闻不得泄露",
            "summary": "未来立案调查",
            "publish_time_ms": 1791799200000,
            "jump_url": "https://example.com/future",
        },
        {
            "title": "超期旧闻",
            "summary": "旧事项",
            "publish_time_ms": 1789876800000,
            "jump_url": "https://example.com/old",
        },
        {
            "title": "无时间戳条目在回放中丢弃",
            "summary": "缺失时间",
            "publish_time_ms": None,
            "jump_url": "https://example.com/no-ts",
        },
    ]
    monkeypatch.setattr(mod, "fuyao_get", lambda *_a, **_kw: {"items": items, "has_more": False})

    news = mod.fetch_fuyao_stock_timeline_news(
        "300033",
        lookback_days=7,
        as_of_day=date(2026, 10, 11),
        api_key="test-key",
    )

    assert len(news) == 1
    assert news[0]["title"] == "目标日内公告"
    assert news[0]["url"] == "https://example.com/in-window"


def test_fetch_fuyao_stock_timeline_news_follows_has_more_until_lookback(monkeypatch) -> None:
    """Page-1 fluff must not hide in-window veto news that only appears after cursor pagination."""
    calls: list[dict[str, Any] | None] = []
    # 2026-10-10 12:00 CST in-window; 2026-09-20 12:00 CST older than 7d lookback from 10-11
    pages = {
        "first": {
            "items": [
                {
                    "id": "p1-fluff",
                    "title": "股价异动解读",
                    "summary": "短线情绪回暖",
                    "publish_time_ms": 1791604800000,
                    "jump_url": "https://example.com/fluff",
                }
            ],
            "has_more": True,
            "offset": "cursor-page-2",
        },
        "cursor-page-2": {
            "items": [
                {
                    "id": "p2-veto",
                    "title": "证监会立案调查",
                    "summary": "因涉嫌信披违规被立案",
                    "publish_time_ms": 1791518400000,  # 2026-10-09 12:00 CST
                    "jump_url": "https://example.com/veto",
                },
                {
                    "id": "p1-fluff",  # adjacent-page duplicate per API contract
                    "title": "股价异动解读",
                    "summary": "短线情绪回暖",
                    "publish_time_ms": 1791604800000,
                    "jump_url": "https://example.com/fluff",
                },
            ],
            "has_more": True,
            "offset": "cursor-page-3",
        },
        "cursor-page-3": {
            "items": [
                {
                    "id": "p3-old",
                    "title": "超窗旧闻",
                    "summary": "旧事项",
                    "publish_time_ms": 1789876800000,
                    "jump_url": "https://example.com/old",
                }
            ],
            "has_more": True,
            "offset": "cursor-page-4",
        },
    }

    def _fake_get(path: str, params: dict[str, Any] | None = None, **_kwargs) -> dict[str, Any] | None:
        assert path == "/api/news/stock/timeline-list"
        assert params is not None
        calls.append(params)
        return pages.get(str(params.get("offset")))

    monkeypatch.setattr(mod, "fuyao_get", _fake_get)
    news = mod.fetch_fuyao_stock_timeline_news(
        "300033",
        lookback_days=7,
        as_of_day=date(2026, 10, 11),
        api_key="test-key",
    )

    assert [c.get("offset") for c in calls] == ["first", "cursor-page-2", "cursor-page-3"]
    assert [row["title"] for row in news] == ["股价异动解读", "证监会立案调查"]
    assert news[1]["url"] == "https://example.com/veto"


def test_fetch_fuyao_step3_context_live_formats_market_and_stock_facts(monkeypatch) -> None:
    calls: list[tuple[str, dict[str, Any] | None]] = []

    def _fake_fuyao_get(path: str, params: dict[str, Any] | None = None, **_kwargs) -> dict[str, Any] | None:
        calls.append((path, params))
        if path == "/api/a-share/special-data/limit-up-statistics":
            return {
                "trade_date": "2026-10-12",
                "seal_rate": 0.648,
                "open_stock_count": 25,
                "limit_up_stock_count": 46,
                "touched_limit_up_stock_count": 71,
                "page_boards": [
                    {"board_level": "two", "stock_count": 14, "promotion_rate": 0.25},
                    {"board_level": "five_plus", "stock_count": 3, "promotion_rate": 0.75},
                ],
                "exact_boards": [{"board_num": 7, "stock_count": 1}],
            }
        if path == "/api/a-share/special-data/abnormal-monitor-list":
            return {"item": [{"thscode": "603986.SH", "monitor_label": "严重异动"}]}
        if path == "/api/a-share/special-data/anomaly-analysis-stock":
            return {
                "item": [
                    {
                        "thscode": "603986.SH",
                        "tag_name": "涨停",
                        "analysis_content": "存储芯片价格上行带动业绩预期修复",
                        "keyword_list": ["存储芯片", "半导体"],
                    }
                ]
            }
        if path == "/api/a-share/special-data/dragon-tiger-stock-institution":
            return {
                "thscode": "603986.SH",
                "trade_date": "2026-10-12",
                "item": [
                    {
                        "range_days": 1,
                        "end_date": "2026-10-12",
                        "org_buy_num": 3,
                        "org_sell_num": 1,
                        "org_net_value": 84_200_000.0,
                    }
                ],
            }
        if path == "/api/a-share/special-data/hot-stock-rank-trend":
            return {
                "item": [
                    {"date": "2026-10-11", "rank": 100},
                    {"date": "2026-10-12", "rank": 12},
                ]
            }
        return None

    monkeypatch.setattr(mod, "fuyao_get", _fake_fuyao_get)
    ctx = mod.fetch_fuyao_step3_context(
        ["603986"],
        trade_date=date(2026, 10, 12),
        historical_replay=False,
        api_key="test-key",
    )

    assert "涨停 46 家 / 曾触板 71 家（封板率 64.8%，炸板 25 家）" in ctx.market_line
    assert "二板 14 家(晋级率 25%)" in ctx.market_line
    assert "最高板 7 板" in ctx.market_line
    stock_line = ctx.stock_lines["603986"]
    assert "监管状态: 严重异动" in stock_line
    assert "龙虎榜机构(1日): 买3家/卖1家, 净额 +8420万" in stock_line
    assert "当日涨停解读: 存储芯片价格上行带动业绩预期修复[存储芯片/半导体]" in stock_line
    assert "同花顺热榜: 第12名, 较前日升88位" in stock_line


def test_fetch_fuyao_step3_context_replay_skips_realtime_only_endpoints(monkeypatch) -> None:
    called_paths: list[str] = []

    def _fake_fuyao_get(path: str, params: dict[str, Any] | None = None, **_kwargs) -> dict[str, Any] | None:
        _ = params
        called_paths.append(path)
        if path == "/api/a-share/special-data/dragon-tiger-stock-institution":
            return {
                "item": [
                    {
                        "range_days": 1,
                        "end_date": "2026-10-15",  # future relative to 2026-10-12, must be filtered out
                        "org_buy_num": 5,
                        "org_sell_num": 0,
                        "org_net_value": 99_000_000.0,
                    }
                ]
            }
        return None

    monkeypatch.setattr(mod, "fuyao_get", _fake_fuyao_get)
    ctx = mod.fetch_fuyao_step3_context(
        ["000001"],
        trade_date=date(2026, 10, 12),
        historical_replay=True,
        api_key="test-key",
    )

    assert "/api/a-share/special-data/abnormal-monitor-list" not in called_paths
    assert "/api/a-share/special-data/anomaly-analysis-stock" not in called_paths
    assert ctx.stock_lines == {}
