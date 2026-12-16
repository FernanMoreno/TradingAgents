"""Evidence data model."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

EventType = Literal["earnings", "guidance", "m_and_a", "legal", "management", "product",
                    "macro", "rumor", "other"]
Direction = Literal["positive", "negative", "neutral"]
Magnitude = Literal["low", "medium", "high"]
Strength = Literal["strong", "weak", "none", "unknown"]


class NewsItem(BaseModel):
    """One article as fetched. Untrusted: only the quarantine may read its text."""

    title: str
    summary: str = ""
    publisher: str = ""
    link: str = ""
    pub_date: datetime | None = None


class ExtractedEvent(BaseModel):
    """What quarantine lets through: fixed fields only, no free text from the article."""

    ticker: str
    event_type: EventType
    direction: Direction
    magnitude: Magnitude
    publisher: str
    source_tier: int = Field(ge=1, le=3)
    injection_suspected: bool = False


class EvidenceSummary(BaseModel):
    ticker: str
    strength: Strength
    events: int = 0
    corroborated: bool = False
    independent_sources: int = 0
    market_confirmed: bool | None = None
    injection_alerts: int = 0
    news_available: bool = False
    extraction_failed: bool = False
    reason: str = ""
