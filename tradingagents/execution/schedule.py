"""Unattended runs over a list of tickers (US5).

A scheduled run checks the market clock first so a closed market costs no LLM
calls, and one ticker failing (quota, vendor outage) never stops the others.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from tradingagents.execution.audit import AuditLog

logger = logging.getLogger(__name__)


@dataclass
class RunSummary:
    results: list = field(default_factory=list)   # (ticker, RunOutcome)
    errors: list = field(default_factory=list)    # (ticker, message)
    skipped_reason: str | None = None


def run_universe(tickers: list[str], run_one: Callable, market_open: Callable[[], bool] | None,
                 audit: AuditLog) -> RunSummary:
    """Run ``run_one(ticker)`` for each ticker. ``market_open`` None skips the clock check."""
    summary = RunSummary()
    if market_open is not None and not market_open():
        summary.skipped_reason = "market_closed"
        audit.append("run_skipped", {"reason": "market_closed", "tickers": tickers})
        return summary
    for ticker in tickers:
        try:
            summary.results.append((ticker, run_one(ticker)))
        except Exception as exc:  # one ticker's failure must not cost the rest of the run
            message = str(exc) or type(exc).__name__
            logger.warning("scheduled run failed for %s: %s", ticker, message)
            audit.append("ticker_error", {"ticker": ticker, "error": message})
            summary.errors.append((ticker, message))
    return summary
