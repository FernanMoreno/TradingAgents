"""Average daily volume for the gate's liquidity limit (spec 045).

The gate asks a ``LiquiditySource`` for ADV as of the decision date. Only completed
daily bars dated before that date count, so a half-finished session never inflates
volume. Anything missing, stale or broken is reported as ``None`` and the gate
fails closed.
"""

from __future__ import annotations

import math
import threading
from datetime import date, datetime
from typing import Protocol

from tradingagents.execution.bounded_read import bounded_read
from tradingagents.execution.config import ExecutionConfig

MAX_LAG_DAYS = 7          # the latest completed bar may be at most this old
FETCH_TIMEOUT_SECONDS = 10.0


class LiquiditySource(Protocol):
    def adv(self, ticker: str, as_of: str, window_days: int) -> float | None: ...


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def mean_volume(rows, as_of: str, window_days: int) -> float | None:
    """Mean volume of the last ``window_days`` bars before ``as_of``, or None if unusable.

    ``rows`` are ``(date, volume)`` pairs. Needs at least half the window, and the
    newest bar must be recent enough that the figure still describes the instrument.
    """
    limit = _day(as_of)
    if limit is None:
        return None
    bars = {}
    for raw_day, raw_volume in rows:
        day = _day(raw_day)
        try:
            volume = float(raw_volume)
        except (TypeError, ValueError):
            continue
        if day is None or day >= limit or not math.isfinite(volume) or volume <= 0:
            continue
        bars[day] = volume
    window = [bars[d] for d in sorted(bars)][-window_days:]
    if len(window) < max(1, window_days // 2):
        return None
    if (limit - max(bars)).days > MAX_LAG_DAYS:
        return None
    return sum(window) / len(window)


class YahooLiquidity:
    """ADV from Yahoo daily history, bounded by a timeout and cached per instance."""

    def __init__(self, history_fetcher=None, timeout_seconds: float = FETCH_TIMEOUT_SECONDS):
        self._fetch = history_fetcher or self._history
        self._timeout = timeout_seconds
        self._in_flight = threading.Lock()
        self._cache: dict[tuple[str, str, int], float | None] = {}

    @staticmethod
    def _history(ticker: str, timeout_seconds: float):
        import yfinance as yf

        frame = yf.Ticker(ticker).history(period="6mo", interval="1d", auto_adjust=False,
                                          timeout=timeout_seconds)
        if frame is None or getattr(frame, "empty", True) or "Volume" not in frame.columns:
            return []
        return [(index.date().isoformat() if isinstance(index, datetime) or hasattr(index, "date")
                 else str(index), volume) for index, volume in frame["Volume"].items()]

    def adv(self, ticker: str, as_of: str, window_days: int) -> float | None:
        key = (ticker.strip().upper(), as_of, window_days)
        if key in self._cache:
            return self._cache[key]
        try:
            rows = bounded_read(lambda: self._fetch(key[0], self._timeout), self._timeout,
                                self._in_flight)
            value = mean_volume(rows, as_of, window_days)
        except Exception:
            return None  # not cached: a later call may succeed
        self._cache[key] = value
        return value


def liquidity_source(config: ExecutionConfig) -> LiquiditySource | None:
    """A source only when the operator enabled the limit; otherwise nothing is read."""
    if config.limits.max_adv_participation_pct is None:
        return None
    return YahooLiquidity()
