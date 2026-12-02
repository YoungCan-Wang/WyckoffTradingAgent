"""THS Fuyao (同花顺扶摇) financial data REST API client."""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

FUYAO_BASE_URL = "https://fuyao.aicubes.cn"
DEFAULT_CIRCUIT_PATH = Path("/tmp/wyckoff_fuyao_circuit.json")
_USER_AGENT = "WyckoffTradingAgent/1.0"
_INDEX_BASIS_CODES = frozenset({"IHZL.CFE", "IFZL.CFE", "ICZL.CFE", "IMZL.CFE"})
_OK_CODES = frozenset({0, 200, None})
_THS_SUFFIXES = (".SH", ".SZ", ".BJ", ".TI")
_CIRCUIT_BASE_COOLDOWN_S = 180.0
_CIRCUIT_MAX_COOLDOWN_S = 600.0


def to_thscode(symbol: str) -> str:
    """Normalize a 6-digit or suffixed equity/ETF code into THS `CODE.EX` format."""
    text = str(symbol or "").strip().upper()
    if not text:
        return ""
    if text.endswith(_THS_SUFFIXES) or "." in text:
        return text
    if text.startswith(("6", "5", "9")):
        return f"{text}.SH" if not text.startswith(("92",)) else f"{text}.BJ"
    if text.startswith(("8", "43")):
        return f"{text}.BJ"
    return f"{text}.SZ"


def _normalize_thscode_list(codes: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for code in codes or ():
        norm = to_thscode(code)
        if norm:
            seen.setdefault(norm, None)
    return list(seen.keys())


def _chunks(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _extract_error_body(exc: urllib.error.HTTPError) -> dict[str, Any]:
    try:
        raw = exc.read().decode("utf-8", errors="ignore")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


class FuyaoClient:
    """Lightweight REST client for THS Fuyao (`https://fuyao.aicubes.cn`)."""

    def __init__(
        self,
        api_key: str | None = None,
        timeout: float = 8.0,
        batch_sleep: float = 0.15,
        base_url: str = FUYAO_BASE_URL,
        fast_fail: bool = False,
        max_wall_seconds: float | None = None,
        circuit_path: Path | None = None,
    ) -> None:
        raw_key = os.environ.get("FUYAO_API_KEY", "") if api_key is None else api_key
        self.api_key = str(raw_key or "").strip()
        self.timeout = max(float(timeout), 0.5)
        self.batch_sleep = max(float(batch_sleep), 0.0)
        self.base_url = base_url.rstrip("/")
        self.fast_fail = bool(fast_fail)
        self._deadline = (
            (time.monotonic() + max(float(max_wall_seconds), 0.5)) if max_wall_seconds is not None else None
        )
        if circuit_path is not None:
            self.circuit_path: Path | None = Path(circuit_path)
        elif os.environ.get("PYTEST_CURRENT_TEST"):
            self.circuit_path = None
        else:
            self.circuit_path = DEFAULT_CIRCUIT_PATH

    @property
    def is_configured(self) -> bool:
        """Return True when an API key is available."""
        return bool(self.api_key)

    def _load_circuit(self) -> dict[str, Any]:
        if self.circuit_path is None or not self.circuit_path.exists():
            return {"failures": 0, "open_until": 0.0, "trips": 0}
        try:
            data = json.loads(self.circuit_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "failures": int(data.get("failures") or 0),
                    "open_until": float(data.get("open_until") or 0.0),
                    "trips": int(data.get("trips") or 0),
                }
        except Exception:
            pass
        return {"failures": 0, "open_until": 0.0, "trips": 0}

    def _circuit_is_open(self) -> bool:
        return time.time() < float(self._load_circuit()["open_until"])

    def _record_circuit_outcome(
        self,
        *,
        ok: bool = False,
        rate_limited: bool = False,
        transport_error: bool = False,
    ) -> None:
        if self.circuit_path is None:
            return
        state = self._load_circuit()
        if ok:
            if state["failures"] == 0 and state["trips"] == 0 and state["open_until"] == 0.0:
                return
            next_state = {"failures": 0, "open_until": 0.0, "trips": 0}
        elif rate_limited or (transport_error and state["failures"] + 1 >= 2):
            trips = state["trips"] + 1
            cooldown = min(_CIRCUIT_BASE_COOLDOWN_S * (2 ** (trips - 1)), _CIRCUIT_MAX_COOLDOWN_S)
            next_state = {"failures": 0, "open_until": time.time() + cooldown, "trips": trips}
            logger.warning("Fuyao circuit opened cooldown=%.0fs trips=%d", cooldown, trips)
        elif transport_error:
            next_state = {"failures": state["failures"] + 1, "open_until": 0.0, "trips": state["trips"]}
        else:
            return
        try:
            self.circuit_path.write_text(json.dumps(next_state), encoding="utf-8")
        except Exception:
            pass

    def _remaining_timeout(self) -> float | None:
        if self._deadline is None:
            return self.timeout
        remaining = self._deadline - time.monotonic()
        if remaining <= 0.15:
            return None
        return min(self.timeout, remaining)

    def _request_json(self, url: str, timeout_s: float) -> tuple[int, dict[str, Any] | None]:
        req = urllib.request.Request(
            url,
            headers={"X-api-key": self.api_key, "User-Agent": _USER_AGENT},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                parsed = json.loads(raw)
                return int(getattr(resp, "status", 200)), parsed if isinstance(parsed, dict) else None
        except urllib.error.HTTPError as exc:
            return int(exc.code), _extract_error_body(exc)
        except Exception as exc:
            logger.warning("Fuyao HTTP error path=%s err=%s", url.split("?")[0], exc)
            return 0, None

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not self.is_configured or self._circuit_is_open():
            return None
        clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        qs = f"?{urllib.parse.urlencode(clean_params)}" if clean_params else ""
        url = f"{self.base_url}{path}{qs}"
        attempts = 1 if self.fast_fail else 2
        for attempt in range(attempts):
            eff_timeout = self._remaining_timeout()
            if eff_timeout is None:
                return None
            status, body = self._request_json(url, eff_timeout)
            if status == 0 or body is None or status >= 500:
                self._record_circuit_outcome(transport_error=True)
                return None
            code = body.get("code")
            if status == 429 or code == 4001:
                if not self.fast_fail and attempt == 0:
                    time.sleep(0.6)
                    continue
                self._record_circuit_outcome(rate_limited=True)
                return None
            if status == 200 and code in _OK_CODES:
                self._record_circuit_outcome(ok=True)
                return body.get("data")
            log_fn = logger.debug if code == 3002 else logger.warning
            log_fn("Fuyao API failed path=%s status=%s code=%s", path, status, code)
            return None
        return None

    def _collect_batched_items(
        self,
        path: str,
        param_name: str,
        codes: list[str],
        batch_size: int,
        extra_params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        norm = _normalize_thscode_list(codes)
        if not norm or self._circuit_is_open():
            return []
        out: list[dict[str, Any]] = []
        for idx, chunk in enumerate(_chunks(norm, batch_size)):
            if self._circuit_is_open() or self._remaining_timeout() is None:
                break
            if idx > 0 and self.batch_sleep > 0:
                time.sleep(self.batch_sleep)
            params = dict(extra_params or {})
            params[param_name] = ",".join(chunk)
            data = self._get(path, params)
            items = data.get("item") if isinstance(data, dict) else None
            if isinstance(items, list):
                out.extend(x for x in items if isinstance(x, dict))
        return out

    def get_auction_short_term_benchmark(self, date_iso: str = "") -> list[dict[str, Any]]:
        """Fetch daily short-term call-auction benchmark bellwethers."""
        data = self._get("/api/a-share/auction/short-term-benchmark", {"date": date_iso})
        items = data.get("item") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def get_auction_snapshot(self, thscodes: list[str], stage: str = "final") -> list[dict[str, Any]]:
        """Batch-fetch call-auction snapshots (matched price/pct/amount & unmatched surplus)."""
        return self._collect_batched_items(
            "/api/a-share/auction/snapshot",
            "thscodes",
            thscodes,
            batch_size=100,
            extra_params={"stage": stage},
        )

    def get_auction_opportunities(
        self,
        date_iso: str = "",
        thscodes: list[str] | None = None,
        exclude_st: bool = True,
        size: int = 20,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        """Fetch structured call-auction warning signals (抢筹/砸盘/买一剩余大 etc.)."""
        params: dict[str, Any] = {
            "date": date_iso,
            "exclude_st": str(bool(exclude_st)).lower(),
            "page": max(int(page), 1),
            "size": min(max(int(size), 1), 20),
        }
        if thscodes:
            norm = _normalize_thscode_list(thscodes)[:50]
            if norm:
                params["thscodes"] = ",".join(norm)
        data = self._get("/api/a-share/special-data/auction-stock-opportunities", params)
        items = data.get("item") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def get_limit_up_statistics(self, date_iso: str = "") -> dict[str, Any]:
        """Fetch market seal rate and consecutive limit-up promotion statistics."""
        data = self._get("/api/a-share/special-data/limit-up-statistics", {"date": date_iso})
        return data if isinstance(data, dict) else {}

    def get_limit_up_pool(
        self,
        date_ms: int | None = None,
        size: int = 100,
        sort_field: str = "seal_money",
        sort_dir: str = "desc",
    ) -> list[dict[str, Any]]:
        """Fetch sealed limit-up pool sorted by seal amount or seal time."""
        data = self._get(
            "/api/a-share/special-data/limit-up-pool",
            {
                "date_ms": date_ms,
                "page": 1,
                "size": min(max(int(size), 1), 200),
                "sort_field": sort_field,
                "sort_dir": sort_dir,
            },
        )
        items = data.get("item") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def get_limit_break_pool(self, date_ms: int | None = None, size: int = 50) -> list[dict[str, Any]]:
        """Fetch broken limit-up (炸板) pool."""
        data = self._get(
            "/api/a-share/special-data/limit-break-pool",
            {"date_ms": date_ms, "page": 1, "size": min(max(int(size), 1), 200)},
        )
        items = data.get("item") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def get_limit_down_pool(self, date_ms: int | None = None, size: int = 50) -> list[dict[str, Any]]:
        """Fetch limit-down stock pool."""
        data = self._get(
            "/api/a-share/special-data/limit-down-pool",
            {"date_ms": date_ms, "page": 1, "size": min(max(int(size), 1), 200)},
        )
        items = data.get("item") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def get_abnormal_monitor_list(self, state: str = "current", size: int = 30) -> list[dict[str, Any]]:
        """Fetch active or historical exchange abnormal/focus regulatory monitor list."""
        data = self._get(
            "/api/a-share/special-data/abnormal-monitor-list",
            {"state": state, "page": 1, "size": min(max(int(size), 1), 30)},
        )
        items = data.get("item") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def get_anomaly_analysis_stock(self, thscodes: list[str]) -> list[dict[str, Any]]:
        """Batch-query THS structured intraday anomaly explanations (industry + company)."""
        return self._collect_batched_items(
            "/api/a-share/special-data/anomaly-analysis-stock",
            "thscodes",
            thscodes,
            batch_size=50,
        )

    def get_hot_stocks(self, period: str = "day", limit: int = 30) -> list[dict[str, Any]]:
        """Fetch THS hot-stock popularity ranking (`day` or `hour`)."""
        data = self._get(
            "/api/a-share/special-data/hot-stock-list",
            {"period": period, "limit": min(max(int(limit), 1), 100)},
        )
        items = data.get("item") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def get_skyrocket_stocks(self, period: str = "hour", limit: int = 20) -> list[dict[str, Any]]:
        """Fetch THS popularity surging (飙升榜) list (`hour` or `day`)."""
        data = self._get(
            "/api/a-share/special-data/skyrocket-list",
            {"period": period, "limit": min(max(int(limit), 1), 100)},
        )
        items = data.get("item") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def get_dragon_tiger_list(self, board_type: str = "org", date_iso: str = "") -> dict[str, Any]:
        """Fetch Dragon-Tiger list (`all`, `org`, or `hot_money`)."""
        data = self._get(
            "/api/a-share/special-data/dragon-tiger-list",
            {"board_type": board_type, "date": date_iso},
        )
        return data if isinstance(data, dict) else {}

    def get_ths_concept_catalog(self, tag: str = "cn_concept") -> list[dict[str, Any]]:
        """Fetch THS index catalog (`cn_concept`, `industry`, `region`, `tszs`)."""
        data = self._get("/api/a-share-index/catalog/ths-index-list", {"tag": tag})
        items = data.get("item") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def get_index_snapshots(self, thscodes: list[str]) -> list[dict[str, Any]]:
        """Batch-fetch index/concept price & turnover snapshots (100 codes per call)."""
        return self._collect_batched_items(
            "/api/a-share-index/prices/snapshot",
            "thscodes",
            thscodes,
            batch_size=100,
        )

    def get_stock_concepts(self, thscodes: list[str], concept_type: str = "cn_concept") -> list[dict[str, Any]]:
        """Reverse-lookup THS concepts/industries owned by each stock (up to 100 per call)."""
        return self._collect_batched_items(
            "/api/a-share-index/constituents/ths-index-list-by-stock",
            "thscode",
            thscodes,
            batch_size=100,
            extra_params={"type": concept_type} if concept_type else None,
        )

    def get_index_futures_basis(self) -> list[dict[str, Any]]:
        """Fetch latest CFFEX equity index futures basis (IH/IF/IC/IM main continuous)."""
        data = self._get("/api/futures/basis/main-continuous-latest")
        items = data.get("item") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        return [
            x
            for x in items
            if isinstance(x, dict)
            and str(x.get("thscode") or "") in _INDEX_BASIS_CODES
            and str(x.get("default_value") or "Y") == "Y"
        ]

    def get_news_flash(self, tag_id: int = 21103, seq: str = "0") -> list[dict[str, Any]]:
        """Fetch THS 7x24 flash stream (`tag_id=21103` for A-share channel)."""
        data = self._get("/api/news/flash/list", {"tag_id": int(tag_id), "seq": str(seq)})
        items = data.get("items") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def get_stock_timeline(self, thscode: str, size: int = 10) -> list[dict[str, Any]]:
        """Fetch per-stock news/notices/two-way margin/Q&A timeline."""
        norm = to_thscode(thscode)
        if not norm:
            return []
        data = self._get(
            "/api/news/stock/timeline-list",
            {"thscode": norm, "offset": "first", "size": min(max(int(size), 1), 100)},
        )
        items = data.get("items") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
