"""Provider port for normalized, dated research items."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from tradingagents.research.models import ResearchItem


@runtime_checkable
class ResearchProvider(Protocol):
    """Typed provider boundary consumed by the Trade Republic research service."""

    name: str

    def search_news(self, query: str, start: str, end: str, limit: int) -> list[ResearchItem]: ...

    def instrument_news(
        self, instrument: dict, start: str, end: str, limit: int
    ) -> list[ResearchItem]: ...

    def company_context(
        self, instrument: dict, as_of: str, lookback_days: int
    ) -> list[ResearchItem]: ...


__all__ = ["ResearchProvider"]
