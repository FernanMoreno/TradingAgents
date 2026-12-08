"""Timestamp normalization and point-in-time eligibility for research records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from tradingagents.research.models import ResearchItem


@dataclass(frozen=True)
class ExcludedResearchItem:
    item: ResearchItem
    reason: str


@dataclass(frozen=True)
class ResearchFilterResult:
    items: list[ResearchItem]
    excluded: list[ExcludedResearchItem]


def normalize_timestamp(value: datetime | str | None) -> datetime | None:
    """Return UTC, preserve missing timestamps, and reject naive source times."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("research timestamp must be ISO-8601") from None
    if not isinstance(value, datetime):
        raise ValueError("research timestamp must be a datetime or ISO-8601 string")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("research timestamp must include a timezone")
    return value.astimezone(timezone.utc)


def _date(value: date | str | None, field: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be an ISO date") from None


def normalize_research_item(
    value: ResearchItem | dict[str, Any],
    *,
    provider: str | None = None,
    source_name: str | None = None,
    retrieved_at: datetime | str | None = None,
) -> ResearchItem:
    """Validate an item and fill only provider identity and retrieval time.

    Missing publication/observation timestamps stay missing; fetch time is never
    substituted for a source timestamp.
    """
    raw = value.model_dump(mode="python") if isinstance(value, ResearchItem) else dict(value)
    if provider is not None:
        raw["provider"] = provider
    if source_name is not None:
        raw["source_name"] = source_name
    if raw.get("retrieved_at") is None:
        observed_retrieval = normalize_timestamp(retrieved_at)
        if observed_retrieval is None:
            raise ValueError("retrieved_at is required for normalized research items")
        raw["retrieved_at"] = observed_retrieval
    for field in ("retrieved_at", "observed_at", "published_at", "valid_from", "valid_to"):
        if raw.get(field) is not None:
            raw[field] = normalize_timestamp(raw[field])
    return ResearchItem.model_validate(raw)


def filter_point_in_time(
    items: list[ResearchItem],
    *,
    decision_time: datetime | str,
    requested_from: date | str | None = None,
    requested_to: date | str | None = None,
    require_retrieved_by_decision: bool = True,
) -> ResearchFilterResult:
    """Split eligible items from future, current-only, unknown, and out-of-window data.

    Historical SEC-style records may be fetched today and still be valid for an
    earlier decision when their source publication date is authoritative and
    the provider has already filtered the source records by that date. Callers
    may disable the retrieval-time gate only for those reconstructed records.
    """
    cutoff = normalize_timestamp(decision_time)
    if cutoff is None:
        raise ValueError("decision_time is required")
    start = _date(requested_from, "requested_from")
    end = _date(requested_to, "requested_to")
    if start is not None and end is not None and start > end:
        raise ValueError("requested_from cannot be after requested_to")

    eligible: list[ResearchItem] = []
    excluded: list[ExcludedResearchItem] = []
    for item in items:
        if item.vintage == "current_snapshot":
            reason = "current_only"
        elif require_retrieved_by_decision and item.retrieved_at > cutoff:
            reason = "retrieved_after_decision"
        else:
            source_time = item.published_at or item.observed_at or item.valid_from
            if source_time is None:
                reason = "missing_source_timestamp"
            elif source_time > cutoff:
                reason = "after_decision_time"
            elif start is not None and source_time.date() < start or end is not None and source_time.date() > end:
                reason = "outside_requested_window"
            else:
                eligible.append(item)
                continue
        excluded.append(ExcludedResearchItem(item=item, reason=reason))
    return ResearchFilterResult(items=eligible, excluded=excluded)


__all__ = [
    "ExcludedResearchItem", "ResearchFilterResult", "filter_point_in_time",
    "normalize_research_item", "normalize_timestamp",
]
