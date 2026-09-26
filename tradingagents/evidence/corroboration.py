"""Independent corroboration of extracted events."""

from __future__ import annotations

from dataclasses import dataclass

from tradingagents.evidence.models import ExtractedEvent


@dataclass
class EventGroup:
    event_type: str
    direction: str
    independent_sources: int
    tier1: bool
    injection: bool
    corroborated: bool


def corroborate(events: list[ExtractedEvent], min_independent_sources: int) -> dict[tuple[str, str], EventGroup]:
    """Group by (type, direction). Tier-1 corroborates alone; tier-3 never counts;
    the same publisher counts once however many times it repeats the story."""
    grouped: dict[tuple[str, str], list[ExtractedEvent]] = {}
    for event in events:
        grouped.setdefault((event.event_type, event.direction), []).append(event)

    # A tier-1 filing proves an event of its type happened even when it states
    # no direction (an 8-K lists items, not their effect), so it confirms every
    # group of that type; outlets supply the direction.
    tier1_types = {e.event_type for e in events if e.source_tier == 1}

    result = {}
    for key, group in grouped.items():
        credible = {e.publisher.strip().lower() for e in group if e.source_tier <= 2 and e.publisher}
        tier1 = key[0] in tier1_types
        result[key] = EventGroup(
            event_type=key[0], direction=key[1], independent_sources=len(credible), tier1=tier1,
            injection=any(e.injection_suspected for e in group),
            corroborated=tier1 or len(credible) >= min_independent_sources,
        )
    return result
