"""Offline unit tests for integrations.fuyao_client (no network calls)."""

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any
from unittest.mock import patch

from integrations.fuyao_client import FuyaoClient, to_thscode


class _FakeResp:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def read(self) -> bytes:
        return self._raw


def test_to_thscode_normalizes_boards() -> None:
    assert to_thscode("688981") == "688981.SH"
    assert to_thscode("510300") == "510300.SH"
    assert to_thscode("000001") == "000001.SZ"
    assert to_thscode("300454") == "300454.SZ"
    assert to_thscode("920092") == "920092.BJ"
    assert to_thscode("830001") == "830001.BJ"
    assert to_thscode("885431.ti") == "885431.TI"


def test_unconfigured_client_returns_safe_defaults_without_http() -> None:
    client = FuyaoClient(api_key="")
    assert not client.is_configured
    with patch("urllib.request.urlopen", side_effect=AssertionError("must not call HTTP")):
        assert client.get_auction_short_term_benchmark() == []
        assert client.get_auction_snapshot(["688981.SH"]) == []
        assert client.get_limit_up_statistics() == {}
        assert client.get_index_futures_basis() == []


def test_header_injection_retry_429_and_code_2004() -> None:
    seen_headers: list[tuple[str, str]] = []
    calls = {"n": 0}

    def fake_urlopen(req: Any, timeout: float = 8.0) -> _FakeResp:
        calls["n"] += 1
        seen_headers.append((req.full_url, req.get_header("X-api-key") or ""))
        if calls["n"] == 1:
            raise urllib.error.HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(b'{"code":4001,"message":"rate limit"}'),
            )
        if calls["n"] == 2:
            return _FakeResp({"code": 0, "data": {"item": [{"thscode": "000158.SZ", "auction_pct": 9.9}]}})
        return _FakeResp({"code": 2004, "message": "同花顺AI客户端专用"})

    client = FuyaoClient(api_key="test-secret-key", batch_sleep=0.0)
    with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep"):
        bench = client.get_auction_short_term_benchmark("2026-12-02")
        assert bench == [{"thscode": "000158.SZ", "auction_pct": 9.9}]
        restricted = client._get("/api/a-share/capital-flow/snapshot", {"thscode": "688981.SH"})
        assert restricted is None

    assert calls["n"] == 3
    assert all(k == "test-secret-key" for _, k in seen_headers)


def test_batch_chunking_and_futures_basis_filter() -> None:
    requested_urls: list[str] = []

    def fake_urlopen(req: Any, timeout: float = 8.0) -> _FakeResp:
        requested_urls.append(req.full_url)
        if "/api/futures/basis/" in req.full_url:
            return _FakeResp(
                {
                    "code": 0,
                    "data": {
                        "item": [
                            {"thscode": "RBZL.SHF", "default_value": "Y"},
                            {"thscode": "IMZL.CFE", "variety_name": "中证1000", "default_value": "Y"},
                            {"thscode": "IMZL.CFE", "variety_name": "中证1000", "default_value": "N"},
                            {"thscode": "IFZL.CFE", "variety_name": "沪深300", "default_value": "Y"},
                        ]
                    },
                }
            )
        return _FakeResp({"code": 0, "data": {"item": [{"thscode": "ok"}]}})

    client = FuyaoClient(api_key="k", batch_sleep=0.0)
    many_codes = [f"60{i:04d}.SH" for i in range(125)]
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        snaps = client.get_index_snapshots(many_codes)
        basis = client.get_index_futures_basis()

    assert len(snaps) == 2
    assert len([u for u in requested_urls if "prices/snapshot" in u]) == 2
    assert [x["thscode"] for x in basis] == ["IMZL.CFE", "IFZL.CFE"]
