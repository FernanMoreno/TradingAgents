"""Earnings dates for the gate's blackout window (spec 046).

A source answers with what it knows or ``None``; it never guesses. The operator's own
dates are confirmed. Yahoo's next date is a projection until close to the release, so
it only counts when it lies within the blackout window. Anything missing, unusable or
broken is "unknown", and unknown never blocks.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from tradingagents.execution.bounded_read import bounded_read
from tradingagents.execution.config import EarningsBlackout, ExecutionConfig

FETCH_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class EarningsInfo:
    next_date: date | None
    last_date: date | None
    source: str
    confirmed: bool


class EarningsSource(Protocol):
    def lookup(self, ticker: str, as_of: str, days_before: int) -> EarningsInfo | None: ...


def _day(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def split_dates(values, as_of: date) -> tuple[date | None, date | None]:
    """(nearest date on or after ``as_of``, latest date before it); bad items are skipped."""
    days = {d for d in (_day(v) for v in values or ()) if d is not None}
    upcoming = [d for d in days if d >= as_of]
    past = [d for d in days if d < as_of]
    return (min(upcoming) if upcoming else None, max(past) if past else None)


def assess(info, as_of: str, policy: EarningsBlackout) -> dict:
    """Pure window check. ``status`` is inside, outside or unknown; unknown never blocks."""
    unknown = {"status": "unknown", "reason": "earnings_date_unknown"}
    day = _day(as_of)
    if day is None or not isinstance(info, EarningsInfo):
        return unknown
    window = {"days_before": policy.days_before, "days_after": policy.days_after}
    base = {"source": info.source, "confirmed": info.confirmed, "window": window}
    if info.next_date is not None and info.next_date >= day:
        away = (info.next_date - day).days
        if away <= policy.days_before:
            return {"status": "inside", "date": info.next_date.isoformat(), "days_away": away, **base}
    if info.last_date is not None and info.last_date < day:
        since = (day - info.last_date).days
        if since <= policy.days_after:
            return {"status": "inside", "date": info.last_date.isoformat(), "days_away": -since, **base}
    if info.next_date is not None and info.next_date >= day:
        return {"status": "outside", "date": info.next_date.isoformat(),
                "days_away": (info.next_date - day).days, **base}
    return unknown


class ConfigEarnings:
    """The operator's own dates: confirmed by definition."""

    def __init__(self, policy: EarningsBlackout):
        self._dates = policy.dates

    def lookup(self, ticker: str, as_of: str, days_before: int) -> EarningsInfo | None:
        day = _day(as_of)
        known = self._dates.get(ticker.strip().upper())
        if day is None or not known:
            return None
        next_date, last_date = split_dates(known, day)
        return EarningsInfo(next_date, last_date, "config", True)


class YahooEarnings:
    """Yahoo dates, bounded by a timeout and cached per instance. Not confirmed."""

    def __init__(self, fetcher=None, timeout_seconds: float = FETCH_TIMEOUT_SECONDS):
        self._fetch = fetcher or self._dates
        self._timeout = timeout_seconds
        self._in_flight = threading.Lock()
        self._cache: dict[tuple[str, str, int], EarningsInfo | None] = {}

    @staticmethod
    def _dates(ticker: str, timeout_seconds: float):
        import yfinance as yf

        frame = yf.Ticker(ticker).get_earnings_dates(limit=12)
        if frame is None or getattr(frame, "empty", True):
            return []
        return [_day(index) for index in frame.index]

    def lookup(self, ticker: str, as_of: str, days_before: int) -> EarningsInfo | None:
        key = (ticker.strip().upper(), as_of, days_before)
        if key in self._cache:
            return self._cache[key]
        day = _day(as_of)
        if day is None:
            return None
        try:
            values = bounded_read(lambda: self._fetch(key[0], self._timeout), self._timeout,
                                  self._in_flight)
            next_date, last_date = split_dates(values, day)
        except Exception:
            return None  # not cached: a later call may succeed
        if next_date is not None and (next_date - day).days > days_before:
            next_date = None  # a far date is a projection: drop it rather than trust it
        info = EarningsInfo(next_date, last_date, "yahoo", False) if (next_date or last_date) else None
        self._cache[key] = info
        return info


class _Layered:
    """Operator dates first; Yahoo only when the operator gave no upcoming date."""

    def __init__(self, *sources: EarningsSource):
        self._sources = sources

    def lookup(self, ticker: str, as_of: str, days_before: int) -> EarningsInfo | None:
        found = None
        for source in self._sources:
            info = source.lookup(ticker, as_of, days_before)
            if info is None:
                continue
            if info.next_date is not None:
                return info
            found = found or info
        return found


def earnings_source(config: ExecutionConfig) -> EarningsSource | None:
    """A source only when the operator enabled the blackout; otherwise nothing is read."""
    policy = config.earnings_blackout
    if policy is None:
        return None
    sources: list[EarningsSource] = [ConfigEarnings(policy)]
    if policy.use_yahoo:
        sources.append(YahooEarnings())
    return _Layered(*sources)
