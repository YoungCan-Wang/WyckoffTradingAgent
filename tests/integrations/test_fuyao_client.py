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


def test_circuit_breaker_fast_fail_and_half_open_recovery(tmp_path: Any) -> None:
    from pathlib import Path

    circuit = Path(tmp_path) / "fuyao_circuit.json"
    calls = {"n": 0}

    def rate_limit_urlopen(req: Any, timeout: float = 8.0) -> _FakeResp:
        calls["n"] += 1
        return _FakeResp({"code": 4001, "message": "rate limit"})

    c1 = FuyaoClient(api_key="k", fast_fail=True, circuit_path=circuit)
    with patch("urllib.request.urlopen", side_effect=rate_limit_urlopen), patch("time.sleep") as m_sleep:
        assert c1.get_limit_up_statistics("2026-12-02") == {}
    assert calls["n"] == 1
    m_sleep.assert_not_called()

    # Second process sharing circuit file must skip HTTP immediately while open
    c2 = FuyaoClient(api_key="k", fast_fail=True, circuit_path=circuit)
    with patch("urllib.request.urlopen", side_effect=AssertionError("circuit should be open")):
        assert c2.get_auction_short_term_benchmark() == []

    # Expired cooldown allows half-open probe and resets circuit on success
    state = json.loads(circuit.read_text(encoding="utf-8"))
    state["open_until"] = 1.0
    circuit.write_text(json.dumps(state), encoding="utf-8")
    with patch("urllib.request.urlopen", return_value=_FakeResp({"code": 0, "data": {"seal_rate": 0.7}})):
        res = c2.get_limit_up_statistics()
    assert res == {"seal_rate": 0.7}
    assert json.loads(circuit.read_text(encoding="utf-8"))["trips"] == 0


def test_transport_timeouts_trip_after_two_and_business_codes_do_not_trip(tmp_path: Any) -> None:
    from pathlib import Path

    circuit = Path(tmp_path) / "circuit_timeout.json"
    cli = FuyaoClient(api_key="k", circuit_path=circuit)

    # Business codes 3002 & 2004 must NOT open the circuit
    with patch("urllib.request.urlopen", return_value=_FakeResp({"code": 3002, "message": "empty"})):
        assert cli.get_auction_opportunities() == []
    with patch("urllib.request.urlopen", return_value=_FakeResp({"code": 2004, "message": "client only"})):
        assert cli._get("/api/a-share/capital-flow/snapshot") is None
    assert not cli._circuit_is_open()

    # 1st timeout increments failure, 2nd trips circuit
    with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
        assert cli.get_limit_up_statistics() == {}
        assert not cli._circuit_is_open()
        assert cli.get_limit_up_statistics() == {}
    assert cli._circuit_is_open()


def test_max_wall_seconds_stops_chunked_batch(tmp_path: Any) -> None:
    from pathlib import Path

    cli = FuyaoClient(
        api_key="k",
        timeout=5.0,
        batch_sleep=0.0,
        max_wall_seconds=1.0,
        circuit_path=Path(tmp_path) / "c.json",
    )
    # Force deadline already near expiry after first chunk
    cli._deadline = 100.0
    times = iter([99.5, 99.6, 99.95, 100.1])
    seen: list[str] = []

    def fake_open(req: Any, timeout: float = 5.0) -> _FakeResp:
        seen.append(req.full_url)
        return _FakeResp({"code": 0, "data": {"item": [{"thscode": "ok"}]}})

    with (
        patch("time.monotonic", side_effect=lambda: next(times, 100.2)),
        patch("urllib.request.urlopen", side_effect=fake_open),
    ):
        out = cli.get_index_snapshots([f"60{i:04d}.SH" for i in range(150)])
    assert len(seen) == 1
    assert len(out) == 1
