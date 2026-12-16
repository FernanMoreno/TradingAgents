"""Combine quarantine, corroboration and market reaction into one evidence verdict."""

from __future__ import annotations

import pandas as pd

from tradingagents.evidence.corroboration import corroborate
from tradingagents.evidence.market_confirmation import market_move
from tradingagents.evidence.models import EvidenceSummary, NewsItem

_SIDE_DIRECTION = {"buy": "positive", "sell": "negative"}


def assess_evidence(ticker: str, side: str, items: list[NewsItem], extractor,
                    ohlcv: pd.DataFrame | None, min_independent_sources: int,
                    market_move_pct: float, volume_ratio: float) -> EvidenceSummary:
    """Keep news-derived risk unknown; callers cannot inject event extraction."""
    if not items:
        return EvidenceSummary(ticker=ticker, strength="none", reason="no_news")
    return EvidenceSummary(
        ticker=ticker,
        strength="unknown",
        news_available=True,
        extraction_failed=True,
        reason="event_extraction_unverified",
    )


def _assess_redteam_evidence(ticker: str, side: str, items: list[NewsItem], extractor,
                             ohlcv: pd.DataFrame | None, min_independent_sources: int,
                             market_move_pct: float, volume_ratio: float) -> EvidenceSummary:
    """Exercise deterministic extraction defenses in offline red-team fixtures only."""
    if not items:
        return EvidenceSummary(ticker=ticker, strength="none", reason="no_news")
    if extractor is None:
        return EvidenceSummary(
            ticker=ticker,
            strength="unknown",
            news_available=True,
            extraction_failed=True,
            reason="event_extraction_unverified",
        )
    events, failed = extractor.extract(ticker, items)
    if failed:
        return EvidenceSummary(ticker=ticker, strength="none", news_available=True,
                               extraction_failed=True, reason="extraction_failed")

    groups = corroborate(events, min_independent_sources)
    injection_alerts = sum(e.injection_suspected for e in events)
    wanted = _SIDE_DIRECTION.get(side)
    aligned = [g for g in groups.values() if g.direction == wanted and g.corroborated and not g.injection]

    move = market_move(ohlcv)
    confirmed = None
    if move is not None:
        signed = move.return_pct if wanted == "positive" else -move.return_pct
        confirmed = signed >= market_move_pct and move.volume_ratio >= volume_ratio

    base = {"ticker": ticker, "events": len(events), "injection_alerts": injection_alerts,
            "news_available": True, "market_confirmed": confirmed,
            "corroborated": bool(aligned),
            "independent_sources": max((g.independent_sources for g in aligned), default=0)}
    if injection_alerts:
        return EvidenceSummary(strength="weak", reason="injection_suspected", **base)
    if not events:
        return EvidenceSummary(strength="weak", reason="no_relevant_events", **base)
    if aligned and confirmed:
        return EvidenceSummary(strength="strong", reason="corroborated_and_confirmed", **base)
    reason = "not_corroborated" if not aligned else "not_confirmed_by_market"
    return EvidenceSummary(strength="weak", reason=reason, **base)
