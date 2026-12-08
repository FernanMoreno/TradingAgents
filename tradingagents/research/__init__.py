"""Typed, dated research records and adapters for Trade Republic instruments."""

from tradingagents.research.models import (
    CandidateResearchResponse,
    ResearchBundle,
    ResearchCoverageGap,
    ResearchInstrument,
    ResearchItem,
)
from tradingagents.research.port import ResearchProvider

__all__ = [
    "CandidateResearchResponse", "ResearchBundle", "ResearchCoverageGap", "ResearchInstrument",
    "ResearchItem", "ResearchProvider",
]
