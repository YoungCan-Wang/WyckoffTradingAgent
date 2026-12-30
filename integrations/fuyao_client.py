"""Read-only Tonghuashun Fuyao API adapter for Step3 context and RAG fallback."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import requests

from core.candidate_metadata import code6
from integrations.tickflow_client import normalize_cn_symbol
from utils.safe import safe_float

logger = logging.getLogger(__name__)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
FUYAO_DEFAULT_BASE_URL = "https://fuyao.aicubes.cn"
_TIMELINE_PAGE_SIZE = 30
# Official cursor docs: replay data.offset until has_more=false; cap pages for rate limits.
_TIMELINE_MAX_PAGES = 10


@dataclass(frozen=True)
class FuyaoStep3Context:
    market_line: str = ""
    stock_lines: dict[str, str] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return not self.market_line and not self.stock_lines

    def snapshot_fingerprint(self) -> dict[str, Any]:
        if self.is_empty():
            return {}
        return {
            "market_line": self.market_line,
            "stock_lines": dict(sorted(self.stock_lines.items())),
        }


def resolve_fuyao_api_key(explicit_key: str | None = None) -> str:
    if explicit_key is not None:
        return explicit_key.strip()
    return (os.getenv("FUYAO_API_KEY") or os.getenv("HITHINK_FINANCE_API_KEY") or "").strip()


def _fuyao_base_url() -> str:
    raw = (
        (os.getenv("FUYAO_BASE_URL") or os.getenv("HITHINK_FINANCE_BASE_URL") or FUYAO_DEFAULT_BASE_URL)
        .strip()
        .rstrip("/")
    )
    return raw or FUYAO_DEFAULT_BASE_URL


def _fuyao_timeout_seconds() -> float:
    raw = safe_float(os.getenv("FUYAO_TIMEOUT_SECONDS"), 5.0) or 5.0
    return max(min(raw, 20.0), 1.0)


def fuyao_get(
    path: str,
    params: dict[str, Any] | None = None,
    *,
    api_key: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any] | None:
    key = resolve_fuyao_api_key(api_key)
    if not key:
        return None
    url = f"{_fuyao_base_url()}{path}"
    try:
        resp = requests.get(
            url,
            headers={"X-api-key": key},
            params=params,
            timeout=timeout or _fuyao_timeout_seconds(),
        )
    except requests.RequestException as exc:
        logger.warning("[fuyao] request failed path=%s err=%s", path, type(exc).__name__)
        return None
    if resp.status_code != 200:
        logger.warning("[fuyao] http status=%s path=%s", resp.status_code, path)
        return None
    try:
        payload = resp.json()
    except ValueError:
        logger.warning("[fuyao] invalid json path=%s", path)
        return None
    if not isinstance(payload, dict) or payload.get("code") != 0:
        code = payload.get("code") if isinstance(payload, dict) else "invalid"
        logger.warning("[fuyao] business code=%s path=%s", code, path)
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else None


def fetch_fuyao_stock_timeline_news(
    code: str,
    *,
    lookback_days: int = 7,
    as_of_day: date | None = None,
    api_key: str | None = None,
) -> list[dict[str, str]]:
    """Fetch single-stock timeline news for RAG veto fallback when Eastmoney returns empty."""
    thscode = normalize_cn_symbol(code)
    if not thscode or "." not in thscode:
        return []
    anchor_end = (
        datetime.combine(as_of_day, time(23, 59, 59, 999000), tzinfo=_SHANGHAI)
        if as_of_day is not None
        else datetime.now(_SHANGHAI)
    )
    cutoff_dt = anchor_end - timedelta(days=max(int(lookback_days), 1))
    raw_items = _fetch_timeline_pages(thscode, cutoff_dt=cutoff_dt, anchor_end=anchor_end, api_key=api_key)
    return _parse_timeline_items(raw_items, cutoff_dt, anchor_end, strict_ts=as_of_day is not None)


def _timeline_item_dedupe_key(row: dict[str, Any]) -> str:
    return (
        str(row.get("id") or "").strip()
        or str(row.get("jump_url") or "").strip()
        or str(row.get("title") or "").strip()
    )


def _fetch_timeline_pages(
    thscode: str,
    *,
    cutoff_dt: datetime,
    anchor_end: datetime,
    api_key: str | None,
) -> list[Any]:
    """Follow official cursor pagination; stop past lookback or when has_more is false."""
    offset = "first"
    collected: list[Any] = []
    seen: set[str] = set()
    for _ in range(_TIMELINE_MAX_PAGES):
        data = fuyao_get(
            "/api/news/stock/timeline-list",
            params={"thscode": thscode, "offset": offset, "size": _TIMELINE_PAGE_SIZE},
            api_key=api_key,
        )
        if not data:
            break
        items = data.get("items") or []
        if not isinstance(items, list) or not items:
            break
        page_in_window = False
        page_has_dated = False
        for row in items:
            if not isinstance(row, dict):
                continue
            key = _timeline_item_dedupe_key(row)
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            pub_dt = _ms_to_shanghai(row.get("publish_time_ms"))
            if pub_dt is not None:
                page_has_dated = True
                if pub_dt < cutoff_dt or pub_dt > anchor_end:
                    continue
                page_in_window = True
            collected.append(row)
        if page_has_dated and not page_in_window:
            break
        if not data.get("has_more"):
            break
        next_offset = str(data.get("offset") or "").strip()
        if not next_offset or next_offset == offset:
            break
        offset = next_offset
    return collected


def _parse_timeline_items(
    items: list[Any],
    cutoff_dt: datetime,
    anchor_end: datetime,
    *,
    strict_ts: bool,
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        pub_dt = _ms_to_shanghai(row.get("publish_time_ms"))
        if pub_dt is None:
            if strict_ts:
                continue
            pub_iso = ""
        else:
            if pub_dt < cutoff_dt or pub_dt > anchor_end:
                continue
            pub_iso = pub_dt.isoformat(timespec="seconds")
        title = str(row.get("title") or "").strip()
        summary = str(row.get("summary") or "").strip()
        if not title and not summary:
            continue
        out.append(
            {
                "title": title,
                "content": summary,
                "url": str(row.get("jump_url") or "").strip(),
                "pub_date": pub_iso,
            }
        )
    return out


def _ms_to_shanghai(raw_ms: Any) -> datetime | None:
    val = safe_float(raw_ms)
    if val is None or val <= 0:
        return None
    try:
        return datetime.fromtimestamp(val / 1000.0, tz=_SHANGHAI)
    except (OverflowError, OSError, ValueError):
        return None


def fetch_fuyao_step3_context(
    codes: list[str],
    *,
    trade_date: date,
    historical_replay: bool = False,
    api_key: str | None = None,
) -> FuyaoStep3Context:
    """Fetch post-market Fuyao reference facts for Step3 candidates without altering L1-L4 scores."""
    key = resolve_fuyao_api_key(api_key)
    clean_codes = [c for raw in codes if (c := code6(raw))]
    if not key or not clean_codes:
        return FuyaoStep3Context()
    date_iso = trade_date.isoformat()
    market_line = _fetch_limit_up_line(date_iso, key)
    monitor_map = {} if historical_replay else _fetch_abnormal_monitor_map(key)
    thscodes = [sym for c in clean_codes if "." in (sym := normalize_cn_symbol(c))]
    anomaly_map = {} if historical_replay else _fetch_anomaly_reason_map(thscodes, key)
    stock_lines: dict[str, str] = {}
    for c in clean_codes:
        line = _build_single_stock_fact_line(
            c,
            normalize_cn_symbol(c),
            trade_date=trade_date,
            anomaly_text=anomaly_map.get(c, ""),
            monitor_label=monitor_map.get(c, ""),
            api_key=key,
        )
        if line:
            stock_lines[c] = line
    return FuyaoStep3Context(market_line=market_line, stock_lines=stock_lines)


def _fetch_limit_up_line(date_iso: str, api_key: str) -> str:
    data = fuyao_get("/api/a-share/special-data/limit-up-statistics", {"date": date_iso}, api_key=api_key)
    if not data:
        return ""
    returned_date = str(data.get("trade_date") or "").strip()
    if returned_date and returned_date != date_iso:
        return ""
    limit_up = safe_float(data.get("limit_up_stock_count"))
    touched = safe_float(data.get("touched_limit_up_stock_count"))
    broken = safe_float(data.get("open_stock_count"))
    seal_rate = safe_float(data.get("seal_rate"))
    parts: list[str] = []
    if limit_up is not None and touched is not None:
        head = f"涨停 {int(limit_up)} 家 / 曾触板 {int(touched)} 家"
        tail_bits = []
        if seal_rate is not None:
            tail_bits.append(f"封板率 {seal_rate * 100:.1f}%")
        if broken is not None:
            tail_bits.append(f"炸板 {int(broken)} 家")
        parts.append(f"{head}（{'，'.join(tail_bits)}）" if tail_bits else head)
    promo = _format_board_promotions(data.get("page_boards") or [], data.get("exact_boards") or [])
    if promo:
        parts.append(promo)
    return " | ".join(parts)


def _format_board_promotions(page_boards: list[Any], exact_boards: list[Any]) -> str:
    bits: list[str] = []
    for row in page_boards:
        if not isinstance(row, dict):
            continue
        level = str(row.get("board_level") or "")
        rate = safe_float(row.get("promotion_rate"))
        cnt = safe_float(row.get("stock_count"))
        if level == "two" and rate is not None and cnt is not None:
            bits.append(f"二板 {int(cnt)} 家(晋级率 {rate * 100:.0f}%)")
        elif level == "five_plus" and cnt is not None and int(cnt) > 0:
            bits.append(f"五板及以上 {int(cnt)} 家")
    max_board = max(
        (int(b) for row in exact_boards if isinstance(row, dict) if (b := safe_float(row.get("board_num")))),
        default=0,
    )
    if max_board > 0:
        bits.append(f"最高板 {max_board} 板")
    return " | ".join(bits)


def _fetch_abnormal_monitor_map(api_key: str) -> dict[str, str]:
    data = fuyao_get(
        "/api/a-share/special-data/abnormal-monitor-list",
        {"state": "current", "page": 1, "size": 30},
        api_key=api_key,
    )
    if not data:
        return {}
    out: dict[str, str] = {}
    for row in data.get("item") or []:
        if not isinstance(row, dict):
            continue
        c = code6(row.get("thscode"))
        if c:
            out[c] = str(row.get("monitor_label") or "重点监控").strip()
    return out


def _fetch_anomaly_reason_map(thscodes: list[str], api_key: str) -> dict[str, str]:
    if not thscodes:
        return {}
    data = fuyao_get(
        "/api/a-share/special-data/anomaly-analysis-stock",
        {"thscodes": ",".join(thscodes[:50])},
        api_key=api_key,
    )
    if not data:
        return {}
    out: dict[str, str] = {}
    for row in data.get("item") or []:
        if not isinstance(row, dict):
            continue
        c = code6(row.get("thscode"))
        if not c or c in out:
            continue
        tag = str(row.get("tag_name") or "异动").strip()
        content = " ".join(str(row.get("analysis_content") or "").split())[:72]
        kws = [str(k).strip() for k in (row.get("keyword_list") or []) if str(k).strip()][:3]
        kw_suffix = f"[{'/'.join(kws)}]" if kws else ""
        if content or kw_suffix:
            out[c] = f"当日{tag}解读: {content}{kw_suffix}".strip()
    return out


def _build_single_stock_fact_line(
    code: str,
    thscode: str,
    *,
    trade_date: date,
    anomaly_text: str,
    monitor_label: str,
    api_key: str,
) -> str:
    _ = code
    if not thscode or "." not in thscode:
        return ""
    date_iso = trade_date.isoformat()
    parts: list[str] = []
    if monitor_label:
        parts.append(f"监管状态: {monitor_label}")
    dt_text = _fetch_dragon_tiger_org_text(thscode, date_iso, api_key)
    if dt_text:
        parts.append(dt_text)
    if anomaly_text:
        parts.append(anomaly_text)
    rank_text = _fetch_hot_rank_text(thscode, trade_date, api_key)
    if rank_text:
        parts.append(rank_text)
    return " | ".join(parts)


def _fetch_dragon_tiger_org_text(thscode: str, date_iso: str, api_key: str) -> str:
    data = fuyao_get(
        "/api/a-share/special-data/dragon-tiger-stock-institution",
        {"thscode": thscode, "date": date_iso},
        api_key=api_key,
    )
    if not data:
        return ""
    rows = [
        row
        for row in (data.get("item") or [])
        if isinstance(row, dict) and str(row.get("end_date") or date_iso) <= date_iso
    ]
    if not rows:
        return ""
    chosen = next((r for r in rows if safe_float(r.get("range_days")) == 1), rows[0])
    days = int(safe_float(chosen.get("range_days"), 1) or 1)
    net_val = safe_float(chosen.get("org_net_value"))
    buy_n = int(safe_float(chosen.get("org_buy_num"), 0) or 0)
    sell_n = int(safe_float(chosen.get("org_sell_num"), 0) or 0)
    if net_val is None and buy_n == 0 and sell_n == 0:
        return ""
    net_wan = (net_val or 0.0) / 1e4
    return f"龙虎榜机构({days}日): 买{buy_n}家/卖{sell_n}家, 净额 {net_wan:+.0f}万"


def _fetch_hot_rank_text(thscode: str, trade_date: date, api_key: str) -> str:
    end_iso = trade_date.isoformat()
    start_iso = (trade_date - timedelta(days=6)).isoformat()
    data = fuyao_get(
        "/api/a-share/special-data/hot-stock-rank-trend",
        {"thscode": thscode, "start_date": start_iso, "end_date": end_iso},
        api_key=api_key,
    )
    if not data:
        return ""
    pts = [
        (str(r.get("date") or ""), int(rank))
        for r in (data.get("item") or [])
        if isinstance(r, dict)
        if (rank := safe_float(r.get("rank"))) is not None and int(rank) > 0
        if str(r.get("date") or "") <= end_iso
    ]
    if not pts:
        return ""
    pts.sort(key=lambda item: item[0])
    latest_rank = pts[-1][1]
    if len(pts) >= 2:
        delta = pts[-2][1] - latest_rank
        delta_txt = f", 较前日{'升' if delta > 0 else '降'}{abs(delta)}位" if delta != 0 else ""
    else:
        delta_txt = ""
    return f"同花顺热榜: 第{latest_rank}名{delta_txt}"
