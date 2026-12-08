"""Bounded, source-labelled company and market research for Trade Republic tools."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

_MAX_ITEMS = 20
_MAX_TEXT = 800


def _validate_window(start_date: str, end_date: str) -> None:
    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    if start > end:
        raise ValueError("research start date must not be after end date")


def _identity_symbol(identity: dict[str, Any]) -> str:
    """Use a provider symbol only after resolving an exact broker instrument."""
    symbol = identity.get("data_symbol") or identity.get("ticker")
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("instrument has no supported research symbol")
    return symbol.strip().upper()


def _serialize_news(item, *, provider: str) -> dict[str, Any]:
    return {
        "title": str(item.title)[:300],
        "summary": str(item.summary or "")[:_MAX_TEXT],
        "publisher": str(item.publisher or "")[:120],
        "url": str(item.link or "")[:500],
        "published_at": item.pub_date.isoformat() if item.pub_date else None,
        "provider": provider,
        "content_is_untrusted": True,
    }


def research_news(
    *,
    query: str,
    start_date: str,
    end_date: str,
    limit: int = 10,
    identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return bounded, dated Yahoo news for a resolved instrument or text query."""
    if not isinstance(query, str) or not query.strip() or len(query) > 160:
        raise ValueError("research query must contain between 1 and 160 characters")
    if type(limit) is not int or not 1 <= limit <= _MAX_ITEMS:
        raise ValueError(f"research limit must be between 1 and {_MAX_ITEMS}")
    _validate_window(start_date, end_date)
    retrieved_at = datetime.now(timezone.utc).isoformat()
    provider = "yahoo_finance"
    try:
        from tradingagents.dataflows.yfinance_news import (
            fetch_news_items,
            search_news_items,
        )

        if identity is not None:
            symbol = _identity_symbol(identity)
            items = fetch_news_items(symbol, start_date, end_date, limit=limit)
            subject = {
                "isin": identity.get("isin"),
                "exchange_id": identity.get("exchange_id"),
                "ticker": identity.get("ticker"),
                "name": identity.get("name"),
            }
        else:
            items = search_news_items(query, start_date, end_date, limit=limit)
            subject = {"query": query.strip()}
    except Exception as exc:
        return {
            "status": "unavailable",
            "provider": provider,
            "retrieved_at": retrieved_at,
            "requested_window": {"from": start_date, "to": end_date},
            "subject": {"query": query.strip()},
            "coverage_note": f"Provider request failed ({type(exc).__name__}).",
            "items": [],
        }

    serialized = [_serialize_news(item, provider=provider) for item in items[:limit]]
    return {
        "status": "available" if serialized else "coverage_unknown",
        "provider": provider,
        "retrieved_at": retrieved_at,
        "requested_window": {"from": start_date, "to": end_date},
        "subject": subject,
        "coverage_note": (
            "Yahoo search results are bounded and relevance-ranked; an empty result does not prove no news."
            if not serialized
            else "Results are bounded to the provider response and requested publication window."
        ),
        "items": serialized,
    }


def company_context(
    *,
    identity: dict[str, Any],
    as_of: str,
    lookback_days: int = 365,
) -> dict[str, Any]:
    """Return current profile data and dated SEC filing metadata when available.

    The profile is explicitly current-only. Historical evaluators must use
    scenario-local point-in-time fixtures instead of this network adapter.
    """
    if type(lookback_days) is not int or not 1 <= lookback_days <= 3650:
        raise ValueError("lookback_days must be between 1 and 3650")
    symbol = _identity_symbol(identity)
    as_of_date = date.fromisoformat(as_of)
    today = datetime.now(timezone.utc).date()
    start_date = (as_of_date - timedelta(days=lookback_days)).isoformat()
    retrieved_at = datetime.now(timezone.utc).isoformat()

    profile: dict[str, Any] = {
        "provider": "yahoo_finance",
        "vintage": "current_snapshot",
        "eligible_for_historical_decisions": False,
        "status": "unavailable",
        "content": None,
    }
    try:
        if as_of_date >= today:
            from tradingagents.dataflows.y_finance import get_fundamentals

            content = get_fundamentals(symbol, curr_date=as_of) or ""
            if "NO_DATA_AVAILABLE" not in content and "DATA_UNAVAILABLE" not in content:
                profile.update(status="available", content=str(content)[:6000])
        else:
            profile["status"] = "withheld_current_only"
    except Exception as exc:
        profile["status"] = f"unavailable:{type(exc).__name__}"

    filings: list[dict[str, Any]] = []
    filing_status = "unavailable"
    try:
        from tradingagents.dataflows.sec_edgar import fetch_8k_items

        items = fetch_8k_items(symbol, start_date, as_of)
        filings = [_serialize_news(item, provider="sec_edgar") for item in items[:_MAX_ITEMS]]
        for item in filings:
            item["kind"] = "filing_metadata"
            item["vintage"] = "point_in_time"
        filing_status = "available" if filings else "no_supported_filings"
    except Exception as exc:
        filing_status = f"unavailable:{type(exc).__name__}"

    return {
        "instrument": {
            "isin": identity.get("isin"),
            "exchange_id": identity.get("exchange_id"),
            "ticker": identity.get("ticker"),
            "name": identity.get("name"),
            "research_symbol": symbol,
        },
        "as_of": as_of,
        "retrieved_at": retrieved_at,
        "profile": profile,
        "filings": {"status": filing_status, "items": filings},
        "coverage_note": (
            "SEC coverage is limited to supported US filers; 8-K results contain filing metadata, "
            "not the complete filing text. The Yahoo profile is current-only."
        ),
    }
