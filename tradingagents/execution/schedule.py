"""Unattended runs over a list of tickers (US5).

A scheduled run checks the market clock first so a closed market costs no LLM
calls, and one ticker failing (quota, vendor outage) never stops the others.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from tradingagents.execution.audit import AuditLog

logger = logging.getLogger(__name__)


@dataclass
class RunSummary:
    results: list = field(default_factory=list)   # (ticker, RunOutcome)
    errors: list = field(default_factory=list)    # (ticker, message)
    skipped_reason: str | None = None
    skipped: list = field(default_factory=list)   # (ticker, reason): not started (spec 031)


def _skip(summary: RunSummary, audit: AuditLog, ticker: str, reason: str) -> None:
    audit.append("ticker_skipped", {"ticker": ticker, "reason": reason})
    summary.skipped.append((ticker, reason))


def run_universe(tickers: list[str], run_one: Callable, market_open: Callable[[], bool] | None,
                 audit: AuditLog, governor=None) -> RunSummary:
    """Run ``run_one(ticker)`` for each ticker. ``market_open`` None skips the clock check."""
    summary = RunSummary()
    if market_open is not None and not market_open():
        summary.skipped_reason = "market_closed"
        audit.append("run_skipped", {"reason": "market_closed", "tickers": tickers})
        return summary
    for ticker in tickers:
        if governor is not None and (reason := governor.enter(ticker)):
            _skip(summary, audit, ticker, reason)
            continue
        try:
            summary.results.append((ticker, run_one(ticker)))
        except Exception as exc:  # one ticker's failure must not cost the rest of the run
            message = str(exc) or type(exc).__name__
            logger.warning("scheduled run failed for %s: %s", ticker, message)
            audit.append("ticker_error", {"ticker": ticker, "error": message})
            summary.errors.append((ticker, message))
        finally:
            if governor is not None:
                governor.leave()
    return summary


def run_universe_parallel(tickers: list[str], make_run_one: Callable[[], Callable], workers: int,
                          market_open: Callable[[], bool] | None, audit: AuditLog,
                          governor=None) -> RunSummary:
    """Like ``run_universe`` with up to ``workers`` tickers at once.

    ``make_run_one()`` is called once per worker thread: a graph keeps per-run
    state, so threads never share one. Results come back in universe order.
    """
    summary = RunSummary()
    if market_open is not None and not market_open():
        summary.skipped_reason = "market_closed"
        audit.append("run_skipped", {"reason": "market_closed", "tickers": tickers})
        return summary
    local = threading.local()

    def one(ticker):
        if governor is not None and (reason := governor.enter(ticker)):
            return ("skipped", reason)
        try:
            if not hasattr(local, "run_one"):
                local.run_one = make_run_one()
            return local.run_one(ticker)
        finally:
            if governor is not None:
                governor.leave()

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ticker") as pool:
        futures = {pool.submit(one, ticker): (i, ticker) for i, ticker in enumerate(tickers)}
        done = []
        for future in as_completed(futures):
            i, ticker = futures[future]
            try:
                done.append((i, ticker, future.result(), None))
            except Exception as exc:  # one ticker's failure must not cost the rest of the run
                done.append((i, ticker, None, str(exc) or type(exc).__name__))
    for _i, ticker, outcome, message in sorted(done, key=lambda d: d[0]):
        if message is None and isinstance(outcome, tuple) and outcome[:1] == ("skipped",):
            _skip(summary, audit, ticker, outcome[1])
        elif message is None:
            summary.results.append((ticker, outcome))
        else:
            logger.warning("scheduled run failed for %s: %s", ticker, message)
            audit.append("ticker_error", {"ticker": ticker, "error": message})
            summary.errors.append((ticker, message))
    return summary
