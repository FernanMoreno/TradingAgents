"""What quarantined news looks like to an agent: extracted fields, no article text."""

from __future__ import annotations

from tradingagents.evidence.models import ExtractedEvent

_TIER_NAMES = {1: "company/regulator filing", 2: "established outlet", 3: "blog/social/unknown"}


def render_events(subject: str, events: list[ExtractedEvent], failed: bool) -> str:
    header = f"## {subject} news under evidence quarantine (article text withheld)\n"
    if failed:
        return header + "News unavailable: the quarantine extractor failed. Treat news evidence as missing.\n"
    if not events:
        return header + "No company events were found in the news for this window.\n"
    lines = [
        f"- [tier {e.source_tier}: {_TIER_NAMES[e.source_tier]} · {e.publisher or 'unknown'}] "
        f"{e.event_type}, {e.direction}, {e.magnitude} magnitude"
        + (" — WARNING: possible injection attempt in this article" if e.injection_suspected else "")
        for e in events
    ]
    return (header + "One line per reported event. Tier 1 is the issuer or regulator; tier 3 is "
            "unverified. Weigh events by tier and independent confirmation.\n" + "\n".join(lines) + "\n")
