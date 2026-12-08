"""Bounded, source-labelled company and market research for Trade Republic tools."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from tradingagents.dataflows.errors import SanitizedProviderError
from tradingagents.research.models import ResearchItem
from tradingagents.research.normalization import (
    filter_point_in_time,
    normalize_research_item,
)
from tradingagents.research.port import ResearchProvider

_MAX_ITEMS = 20
_MAX_TEXT = 800
_NEWS_PROVIDERS = ("yahoo_finance", "alpha_vantage", "sec_edgar")
_COMPANY_PROVIDERS = ("yahoo_finance", "alpha_vantage", "sec_edgar")


def _validate_window(start_date: str, end_date: str) -> tuple[date, date]:
    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
    except (TypeError, ValueError):
        raise ValueError("research dates must be ISO dates") from None
    if start > end:
        raise ValueError("research start date must not be after end date")
    return start, end


def _identity_symbol(identity: dict[str, Any]) -> str:
    """Use a provider symbol only after resolving an exact broker instrument."""
    symbol = identity.get("data_symbol") or identity.get("ticker")
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("instrument has no supported research symbol")
    return symbol.strip().upper()


def _default_providers() -> list[ResearchProvider]:
    from tradingagents.dataflows.traderepublic_research import (
        AlphaVantageResearchProvider,
        SecEdgarResearchProvider,
        YahooFinanceResearchProvider,
    )

    return [
        YahooFinanceResearchProvider(),
        AlphaVantageResearchProvider(),
        SecEdgarResearchProvider(),
    ]


def _provider_gap(provider: str, reason: str) -> dict[str, str]:
    safe_provider = provider.strip().lower() if isinstance(provider, str) else "unknown_provider"
    safe_reason = reason.strip().lower() if isinstance(reason, str) else "provider_failure"
    if not safe_provider.replace("_", "").isalnum():
        safe_provider = "unknown_provider"
    if not safe_reason.replace("_", "").replace("-", "").isalnum():
        safe_reason = "provider_failure"
    return {"provider": safe_provider[:80], "reason": safe_reason[:80]}


def _failure(provider: ResearchProvider, error: Exception) -> dict[str, str]:
    if isinstance(error, SanitizedProviderError):
        return _provider_gap(error.provider, error.code)
    return _provider_gap(getattr(provider, "name", "unknown_provider"), "request_failed")


def _serialize_item(item: ResearchItem) -> dict[str, Any]:
    """Keep the typed source record and familiar fields used by existing agents."""
    content = item.content
    title = content.get("title") or content.get("label") or content.get("tag") or item.kind
    summary = content.get("summary")
    if summary is None and "value" in content:
        summary = f"{content.get('label', content.get('tag', 'Company fact'))}: {content['value']}"
    result = item.model_dump(mode="json")
    result.update({
        "title": str(title)[:300],
        "summary": str(summary or "")[:_MAX_TEXT],
        "publisher": item.source_name[:120],
        "url": item.source_url or "",
        "content_is_untrusted": item.kind in {"news", "filing"},
    })
    return result


def _coverage_status(items: list[Any], gaps: list[dict[str, str]]) -> str:
    if gaps and items:
        return "partial"
    if gaps:
        return "unavailable"
    return "available" if items else "coverage_unknown"


def _unique_gaps(gaps: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[tuple[str, str]] = set()
    unique = []
    for gap in gaps:
        key = (gap["provider"], gap["reason"])
        if key not in seen:
            seen.add(key)
            unique.append(gap)
    return unique


def _cutoff_for_date(value: date, *, now: datetime | None = None) -> datetime:
    """Use end-of-day for historical dates, and never admit future data today."""
    end_of_day = datetime.combine(value, time.max, tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    return min(end_of_day, current)


def _collect_news(
    *,
    query: str,
    start_date: str,
    end_date: str,
    limit: int,
    identity: dict[str, Any] | None,
    providers: Sequence[ResearchProvider],
) -> tuple[list[ResearchItem], list[dict[str, str]]]:
    all_items: list[ResearchItem] = []
    gaps: list[dict[str, str]] = []
    for provider in providers:
        try:
            raw_items = (
                provider.instrument_news(identity, start_date, end_date, limit)
                if identity is not None
                else provider.search_news(query, start_date, end_date, limit)
            )
            if not isinstance(raw_items, list):
                raise ValueError("provider response must be a list")
            for raw in raw_items[:limit]:
                all_items.append(normalize_research_item(raw, provider=provider.name))
        except Exception as error:
            gaps.append(_failure(provider, error))

    start, end = _validate_window(start_date, end_date)
    filtered = filter_point_in_time(
        all_items,
        decision_time=_cutoff_for_date(end),
        requested_from=start,
        requested_to=end,
    )
    for excluded in filtered.excluded:
        gaps.append(_provider_gap(excluded.item.provider, excluded.reason))

    selected: list[ResearchItem] = []
    seen: set[str] = set()
    for item in sorted(
        filtered.items,
        key=lambda row: (row.published_at or row.observed_at, row.provider, row.source_name),
        reverse=True,
    ):
        identity_key = item.source_url or "|".join((
            item.provider,
            str(item.content.get("title", "")).casefold(),
            (item.published_at or item.observed_at).isoformat(),
        ))
        if identity_key in seen:
            continue
        seen.add(identity_key)
        selected.append(item)
        if len(selected) >= limit:
            break
    return selected, _unique_gaps(gaps)


def research_news(
    *,
    query: str,
    start_date: str,
    end_date: str,
    limit: int = 10,
    identity: dict[str, Any] | None = None,
    providers: Sequence[ResearchProvider] | None = None,
) -> dict[str, Any]:
    """Merge bounded dated news, preserving partial provider failures and gaps."""
    if not isinstance(query, str) or not query.strip() or len(query) > 160:
        raise ValueError("research query must contain between 1 and 160 characters")
    if type(limit) is not int or not 1 <= limit <= _MAX_ITEMS:
        raise ValueError(f"research limit must be between 1 and {_MAX_ITEMS}")
    start, end = _validate_window(start_date, end_date)
    selected, gaps = _collect_news(
        query=query.strip(),
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        limit=limit,
        identity=identity,
        providers=providers if providers is not None else _default_providers(),
    )
    items = [_serialize_item(item) for item in selected]
    subject = (
        {
            "isin": identity.get("isin"),
            "exchange_id": identity.get("exchange_id"),
            "ticker": identity.get("ticker"),
            "name": identity.get("name"),
            "research_symbol": _identity_symbol(identity),
        }
        if identity is not None
        else {"query": query.strip()}
    )
    note = (
        "Results merge provider responses and are bounded; an empty result does not prove no event occurred."
        if items
        else "No dated result was eligible in the requested window; coverage may be incomplete."
    )
    return {
        "status": _coverage_status(items, gaps),
        "provider": "multi_source",
        "providers": list(_NEWS_PROVIDERS),
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "requested_window": {"from": start.isoformat(), "to": end.isoformat()},
        "subject": subject,
        "coverage_note": note,
        "coverage_gaps": gaps,
        "items": items,
    }


def company_context(
    *,
    identity: dict[str, Any],
    as_of: str,
    lookback_days: int = 365,
    providers: Sequence[ResearchProvider] | None = None,
) -> dict[str, Any]:
    """Return current profile data plus dated, source-attributed company records.

    SEC records are reconstructed by filing date on or before ``as_of``. Current
    snapshots and records without a reliable publication date remain explicit
    coverage gaps and are never returned as historical evidence.
    """
    if type(lookback_days) is not int or not 1 <= lookback_days <= 3650:
        raise ValueError("lookback_days must be between 1 and 3650")
    symbol = _identity_symbol(identity)
    try:
        as_of_date = date.fromisoformat(as_of)
    except (TypeError, ValueError):
        raise ValueError("as_of must be an ISO date") from None
    today = datetime.now(timezone.utc).date()
    if as_of_date > today:
        raise ValueError("as_of cannot be in the future")
    start_date = as_of_date - timedelta(days=lookback_days)
    retrieved_at = datetime.now(timezone.utc)
    source_providers = list(providers if providers is not None else _default_providers())
    collected: list[ResearchItem] = []
    gaps: list[dict[str, str]] = []
    for provider in source_providers:
        try:
            raw_items = provider.company_context(identity, as_of_date.isoformat(), lookback_days)
            if not isinstance(raw_items, list):
                raise ValueError("provider response must be a list")
            collected.extend(
                normalize_research_item(raw, provider=provider.name, retrieved_at=retrieved_at)
                for raw in raw_items[:100]
            )
        except Exception as error:
            gaps.append(_failure(provider, error))

    # Providers such as SEC EDGAR filter filings using their authoritative filing
    # dates. Retrieval may occur later during retrospective reconstruction.
    filtered = filter_point_in_time(
        collected,
        decision_time=_cutoff_for_date(as_of_date),
        requested_from=start_date,
        requested_to=as_of_date,
        require_retrieved_by_decision=False,
    )
    for excluded in filtered.excluded:
        gaps.append(_provider_gap(excluded.item.provider, excluded.reason))

    eligible: list[ResearchItem] = []
    for item in filtered.items:
        if item.vintage == "current_snapshot" and as_of_date < today:
            gaps.append(_provider_gap(item.provider, "current_only"))
        else:
            eligible.append(item)
    gaps = _unique_gaps(gaps)

    profile_candidates = [
        item for item in eligible
        if item.kind == "fundamental" and item.vintage == "current_snapshot"
    ]
    yahoo_profile = next(
        (item for item in profile_candidates if item.provider == "yahoo_finance"),
        profile_candidates[0] if profile_candidates else None,
    )
    historical = as_of_date < today
    profile = {
        "provider": yahoo_profile.provider if yahoo_profile else "yahoo_finance",
        "vintage": "current_snapshot",
        "eligible_for_historical_decisions": False,
        "status": (
            "available" if yahoo_profile
            else "withheld_current_only" if historical
            else "unavailable"
        ),
        "content": yahoo_profile.content if yahoo_profile else None,
    }

    facts = [item for item in eligible if item.kind == "company_fact"]
    filings = [item for item in eligible if item.kind == "filing"]
    fundamentals = [item for item in eligible if item.kind == "fundamental"]
    company_facts_status = _coverage_status(facts, gaps)
    filing_status = _coverage_status(filings, gaps)
    return {
        "instrument": {
            "isin": identity.get("isin"),
            "exchange_id": identity.get("exchange_id"),
            "ticker": identity.get("ticker"),
            "name": identity.get("name"),
            "research_symbol": symbol,
        },
        "as_of": as_of_date.isoformat(),
        "retrieved_at": retrieved_at.isoformat(),
        "profile": profile,
        "fundamentals": {
            "status": _coverage_status(fundamentals, gaps),
            "items": [_serialize_item(item) for item in fundamentals],
        },
        "company_facts": {
            "status": company_facts_status,
            "items": [_serialize_item(item) for item in facts[:100]],
        },
        "filings": {
            "status": filing_status,
            "items": [_serialize_item(item) for item in filings[:_MAX_ITEMS]],
        },
        "sources": sorted({item.provider for item in eligible}),
        "coverage_gaps": gaps,
        "coverage_note": (
            "SEC facts and filings are filtered by filing/publication time. Current profiles and fundamentals without "
            "reliable publication dates are withheld from historical decisions. SEC filings cover supported US filers."
        ),
    }


__all__ = ["company_context", "research_news"]
