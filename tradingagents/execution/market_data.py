"""Bounded, timestamp-preserving market data for the deterministic watch."""

from __future__ import annotations

import math
import re
import threading
import time
from datetime import datetime
from typing import Protocol

from tradingagents.execution.bounded_read import bounded_read
from tradingagents.execution.broker.port import (
    BrokerNotSent,
    BrokerUnknownResult,
    StockMarketDataPort,
)
from tradingagents.execution.models import (
    EquityMarketMark,
    MarketDataSnapshot,
    StockMarketSnapshot,
    VixMarketMark,
)

_EQUITY_SYMBOL = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")


class MarketDataError(RuntimeError):
    """A provider returned unavailable or invalid watch data."""


class MarketDataTimeout(MarketDataError):
    """A provider request exceeded its configured time budget."""


class StaleMarketData(MarketDataError):
    """A vendor mark is too old or comes from the future."""


class VixMarketDataPort(Protocol):
    def latest_vix(self, timeout_seconds: float) -> VixMarketMark: ...


class MarketDataProvider:
    """Fetches only requested marks, validates event time, and never falls back."""

    def __init__(self, stocks: StockMarketDataPort, vix: VixMarketDataPort | None = None):
        self.stocks = stocks
        self.vix = vix

    @staticmethod
    def _positive_finite(name: str, value: float) -> float:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            raise ValueError(f"{name} must be finite and positive")
        return float(value)

    @classmethod
    def _age(cls, observed_at: float, now: float, max_age_seconds: float, label: str) -> float:
        observed_at = cls._positive_finite(f"{label} event time", observed_at)
        age = now - observed_at
        if age < 0:
            raise StaleMarketData(f"{label} event time is in the future")
        if age > max_age_seconds:
            raise StaleMarketData(f"{label} quote is stale")
        return age

    def fetch(self, symbols: list[str], *, max_quote_age_seconds: float,
              provider_timeout_seconds: float, include_vix: bool = False,
              now: float | None = None) -> MarketDataSnapshot:
        max_age = self._positive_finite("max quote age", max_quote_age_seconds)
        timeout = self._positive_finite("provider timeout", provider_timeout_seconds)
        fixed_now = None if now is None else self._positive_finite("current time", now)
        if not isinstance(symbols, (list, tuple)) or (not symbols and not include_vix):
            raise ValueError("at least one equity symbol or VIX mark is required")
        requested = [symbol.strip().upper() for symbol in symbols
                     if isinstance(symbol, str) and symbol.strip()]
        if len(requested) != len(symbols) or len(set(requested)) != len(requested):
            raise ValueError("equity symbols must be unique non-empty values")
        if any(not _EQUITY_SYMBOL.fullmatch(symbol) for symbol in requested):
            raise ValueError("market data request contains a non-equity symbol")
        deadline = time.monotonic() + timeout
        if requested:
            try:
                stock_snapshot = self.stocks.market_snapshot(requested, timeout)
            except (TimeoutError, BrokerNotSent, BrokerUnknownResult) as exc:
                raise MarketDataTimeout("market data request timed out") from exc
            except Exception as exc:
                raise MarketDataError("market data request failed") from exc
            if time.monotonic() >= deadline:
                raise MarketDataTimeout("market data request timed out")
            if not isinstance(stock_snapshot, StockMarketSnapshot):
                raise MarketDataError("market data provider returned an invalid snapshot")
        else:
            stock_snapshot = StockMarketSnapshot(quotes={})
        quotes: dict[str, EquityMarketMark] = {}
        errors: dict[str, str] = {}
        for symbol in requested:
            mark = stock_snapshot.quotes.get(symbol)
            if mark is None:
                errors[symbol] = "missing"
                continue
            if mark.symbol != symbol:
                errors[symbol] = "invalid"
                continue
            quotes[symbol] = mark
            if symbol == "SPY" and mark.previous_close is None:
                errors[symbol] = "previous_close_missing"

        vix_mark = None
        if include_vix:
            if self.vix is None:
                errors["^VIX"] = "unavailable"
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    errors["^VIX"] = "timeout"
                else:
                    try:
                        vix_mark = self.vix.latest_vix(remaining)
                    except MarketDataTimeout:
                        errors["^VIX"] = "timeout"
                    except TimeoutError:
                        errors["^VIX"] = "timeout"
                    except Exception:
                        errors["^VIX"] = "unavailable"
                    if vix_mark is not None and (
                            not isinstance(vix_mark, VixMarketMark)
                            or vix_mark.symbol != "^VIX"):
                        vix_mark = None
                        errors["^VIX"] = "invalid"
                    elif time.monotonic() >= deadline:
                        vix_mark = None
                        errors["^VIX"] = "timeout"
        checked_at = time.time() if fixed_now is None else fixed_now
        for symbol, mark in quotes.items():
            try:
                self._age(mark.observed_at, checked_at, max_age, symbol)
            except StaleMarketData as exc:
                errors[symbol] = "future" if "future" in str(exc) else "stale"
            except ValueError:
                errors[symbol] = "invalid"
        if vix_mark is not None:
            try:
                self._age(vix_mark.observed_at, checked_at, max_age, "VIX")
            except StaleMarketData as exc:
                errors["^VIX"] = "future" if "future" in str(exc) else "stale"
            except ValueError:
                errors["^VIX"] = "invalid"
        return MarketDataSnapshot(quotes=quotes, vix=vix_mark, errors=errors)


class YFinanceVixAdapter:
    """Read the latest timestamped intraday VIX close with an explicit HTTP timeout."""

    def __init__(self, history_fetcher=None):
        self.history_fetcher = history_fetcher or self._history
        self._in_flight = threading.Lock()

    @staticmethod
    def _history(timeout_seconds: float):
        import yfinance as yf

        return yf.Ticker("^VIX").history(period="1d", interval="1m", prepost=False,
                                          auto_adjust=False, timeout=timeout_seconds)

    def latest_vix(self, timeout_seconds: float) -> VixMarketMark:
        timeout = MarketDataProvider._positive_finite("provider timeout", timeout_seconds)
        try:
            history = bounded_read(
                lambda: self.history_fetcher(timeout_seconds=timeout), timeout, self._in_flight)
        except TimeoutError as exc:
            raise MarketDataTimeout("VIX request timed out") from exc
        except Exception as exc:
            raise MarketDataError("VIX provider request failed") from exc
        if (history is None or getattr(history, "empty", True)
                or "Close" not in getattr(history, "columns", ())):
            raise MarketDataError("no intraday VIX mark")
        try:
            observed = history.index[-1]
            if hasattr(observed, "to_pydatetime"):
                observed = observed.to_pydatetime()
            if not isinstance(observed, datetime) or observed.tzinfo is None:
                raise ValueError("VIX event timestamp must include a timezone")
            value = float(history["Close"].iloc[-1])
            if not math.isfinite(value) or value <= 0:
                raise ValueError("VIX mark must be finite and positive")
            return VixMarketMark(symbol="^VIX", value=value,
                                 observed_at=observed.timestamp(), source="yfinance")
        except (TypeError, ValueError, IndexError, KeyError) as exc:
            raise MarketDataError("invalid intraday VIX mark") from exc
