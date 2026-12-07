"""The watch accepts only fresh, timestamped market marks from explicit sources."""

import time
from datetime import datetime, timezone

import pandas as pd
import pytest
from pydantic import ValidationError

import tradingagents.execution.market_data as market_data_module
from tradingagents.execution.market_data import (
    MarketDataError,
    MarketDataProvider,
    MarketDataTimeout,
    YFinanceVixAdapter,
)
from tradingagents.execution.models import EquityMarketMark, StockMarketSnapshot, VixMarketMark


def _equity(symbol, observed_at, *, previous_close=None, bid=100, ask=101):
    return EquityMarketMark(symbol=symbol, bid=bid, ask=ask, observed_at=observed_at,
                            previous_close=previous_close, source="trade_republic")


class _StockSource:
    def __init__(self, snapshot=None, error=None):
        self.snapshot = snapshot
        self.error = error
        self.calls = []

    def market_snapshot(self, symbols, timeout_seconds):
        self.calls.append((list(symbols), timeout_seconds))
        if self.error is not None:
            raise self.error
        return self.snapshot


class _VixSource:
    def __init__(self, mark):
        self.mark = mark
        self.calls = []

    def latest_vix(self, timeout_seconds):
        self.calls.append(timeout_seconds)
        return self.mark


def test_fetch_preserves_vendor_event_time_and_spy_previous_close():
    now = 1_800_000_000.0
    stock = _StockSource(StockMarketSnapshot(quotes={
        "AAPL": _equity("AAPL", now - 2),
        "SPY": _equity("SPY", now - 1, previous_close=500),
    }))
    vix = _VixSource(None)
    provider = MarketDataProvider(stocks=stock, vix=vix)

    result = provider.fetch(["AAPL", "SPY"], now=now, max_quote_age_seconds=60,
                            provider_timeout_seconds=4, include_vix=False)

    assert result.quotes["AAPL"].observed_at == now - 2
    assert result.quotes["SPY"].previous_close == 500
    assert stock.calls == [(["AAPL", "SPY"], 4)]
    assert vix.calls == []


def test_vix_only_fetch_does_not_require_or_call_stock_vendor():
    now = 1_800_000_000.0
    stock = _StockSource(error=AssertionError("VIX-only watch must not query stocks"))
    vix = _VixSource(VixMarketMark(value=32, observed_at=now - 1))

    result = MarketDataProvider(stocks=stock, vix=vix).fetch(
        [], now=now, max_quote_age_seconds=60, provider_timeout_seconds=4,
        include_vix=True,
    )

    assert result.quotes == {} and result.vix.value == 32
    assert stock.calls == [] and len(vix.calls) == 1
    assert 0 < vix.calls[0] <= 4


def test_fetch_checks_quote_freshness_against_time_after_stock_request(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(market_data_module.time, "time", lambda: clock["now"])
    stock = _StockSource(StockMarketSnapshot(quotes={
        "AAPL": _equity("AAPL", 100.5),
    }))
    stock.market_snapshot = lambda symbols, timeout: (
        clock.update(now=101.0) or stock.snapshot
    )
    provider = MarketDataProvider(stocks=stock)

    result = provider.fetch(["AAPL"], max_quote_age_seconds=2,
                            provider_timeout_seconds=5)

    assert result.quotes["AAPL"].observed_at == 100.5


def test_fetch_rejects_quote_that_aged_during_stock_request(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(market_data_module.time, "time", lambda: clock["now"])
    stock = _StockSource(StockMarketSnapshot(quotes={
        "AAPL": _equity("AAPL", 90.0),
    }))
    stock.market_snapshot = lambda symbols, timeout: (
        clock.update(now=200.0) or stock.snapshot
    )
    provider = MarketDataProvider(stocks=stock)

    result = provider.fetch(["AAPL"], max_quote_age_seconds=60,
                            provider_timeout_seconds=5)
    assert result.errors["AAPL"] == "stale"


def test_vix_receives_only_remaining_total_provider_budget(monkeypatch):
    monotonic = iter([10.0, 12.0, 14.0, 14.0])
    monkeypatch.setattr(market_data_module.time, "monotonic", lambda: next(monotonic))
    stock = _StockSource(StockMarketSnapshot(quotes={
        "SPY": _equity("SPY", 99.0, previous_close=500),
    }))
    vix = _VixSource(VixMarketMark(symbol="^VIX", value=30, observed_at=99,
                                   source="yfinance"))

    MarketDataProvider(stocks=stock, vix=vix).fetch(
        ["SPY"], now=100, max_quote_age_seconds=60,
        provider_timeout_seconds=5, include_vix=True,
    )

    assert stock.calls == [(["SPY"], 5)]
    assert vix.calls == [1]


def test_fetch_stops_before_vix_when_stock_request_exhausts_total_budget(monkeypatch):
    monotonic = iter([10.0, 15.0])
    monkeypatch.setattr(market_data_module.time, "monotonic", lambda: next(monotonic))
    stock = _StockSource(StockMarketSnapshot(quotes={
        "SPY": _equity("SPY", 99.0, previous_close=500),
    }))
    vix = _VixSource(VixMarketMark(symbol="^VIX", value=30, observed_at=99,
                                   source="yfinance"))

    with pytest.raises(MarketDataTimeout):
        MarketDataProvider(stocks=stock, vix=vix).fetch(
            ["SPY"], now=100, max_quote_age_seconds=60,
            provider_timeout_seconds=5, include_vix=True,
        )

    assert vix.calls == []


def test_fetch_rechecks_stock_freshness_after_slow_vix_request(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(market_data_module.time, "time", lambda: clock["now"])
    stock = _StockSource(StockMarketSnapshot(quotes={
        "SPY": _equity("SPY", 90.5, previous_close=500),
    }))

    class SlowVixSource:
        def latest_vix(self, timeout_seconds):
            clock["now"] = 102.0
            return VixMarketMark(symbol="^VIX", value=30, observed_at=101.5,
                                 source="yfinance")

    result = MarketDataProvider(stocks=stock, vix=SlowVixSource()).fetch(
        ["SPY"], max_quote_age_seconds=10, provider_timeout_seconds=5,
        include_vix=True,
    )

    assert result.errors["SPY"] == "stale"
    assert result.vix.value == 30


@pytest.mark.parametrize("values", [
    {"bid": 0},
    {"ask": -1},
    {"bid": 102, "ask": 101},
    {"bid": float("nan")},
    {"previous_close": 0},
    {"source": ""},
])
def test_equity_mark_rejects_malformed_prices_and_source(values):
    params = {"symbol": "SPY", "bid": 100, "ask": 101, "observed_at": 10,
              "previous_close": 500, "source": "trade_republic"} | values

    with pytest.raises(ValidationError):
        EquityMarketMark.model_validate(params)


def test_provider_reports_missing_symbols_and_spy_without_previous_close():
    now = 1_800_000_000.0
    provider = MarketDataProvider(stocks=_StockSource(StockMarketSnapshot(quotes={
        "AAPL": _equity("AAPL", now - 1),
    })))
    missing = provider.fetch(["AAPL", "SPY"], now=now, max_quote_age_seconds=60,
                             provider_timeout_seconds=4)
    assert set(missing.quotes) == {"AAPL"}
    assert missing.errors == {"SPY": "missing"}

    provider = MarketDataProvider(stocks=_StockSource(StockMarketSnapshot(quotes={
        "SPY": _equity("SPY", now - 1),
    })))
    result = provider.fetch(["SPY"], now=now, max_quote_age_seconds=60,
                            provider_timeout_seconds=4)
    assert result.quotes["SPY"].previous_close is None
    assert result.errors == {"SPY": "previous_close_missing"}


@pytest.mark.parametrize("observed_at", [1_799_999_930.0, 1_800_000_001.0])
def test_provider_rejects_stale_or_future_equity_event_time(observed_at):
    now = 1_800_000_000.0
    provider = MarketDataProvider(stocks=_StockSource(StockMarketSnapshot(quotes={
        "AAPL": _equity("AAPL", observed_at),
    })))

    result = provider.fetch(["AAPL"], now=now, max_quote_age_seconds=60,
                            provider_timeout_seconds=4)
    assert result.quotes["AAPL"].observed_at == observed_at
    assert result.errors["AAPL"] == ("stale" if observed_at < now - 60 else "future")


def test_vix_failure_does_not_discard_fresh_equity_marks():
    now = 1_800_000_000.0
    stock = _StockSource(StockMarketSnapshot(quotes={
        "SPY": _equity("SPY", now - 1, previous_close=500),
    }))

    class FailedVixSource:
        def latest_vix(self, timeout_seconds):
            raise MarketDataError("vendor body must not escape")

    result = MarketDataProvider(stocks=stock, vix=FailedVixSource()).fetch(
        ["SPY"], now=now, max_quote_age_seconds=60,
        provider_timeout_seconds=4, include_vix=True,
    )

    assert result.quotes["SPY"].previous_close == 500
    assert result.vix is None
    assert result.errors == {"^VIX": "unavailable"}


def test_fresh_equity_and_stale_equity_are_returned_independently():
    now = 1_800_000_000.0
    stock = _StockSource(StockMarketSnapshot(quotes={
        "AAPL": _equity("AAPL", now - 120),
        "MSFT": _equity("MSFT", now - 1),
    }))

    result = MarketDataProvider(stocks=stock).fetch(
        ["AAPL", "MSFT"], now=now, max_quote_age_seconds=60,
        provider_timeout_seconds=4,
    )

    assert set(result.quotes) == {"AAPL", "MSFT"}
    assert result.errors == {"AAPL": "stale"}


def test_configured_vix_is_fresh_and_unconfigured_vix_is_not_requested():
    now = 1_800_000_000.0
    stock = _StockSource(StockMarketSnapshot(quotes={"SPY": _equity(
        "SPY", now - 1, previous_close=500)}))
    vix_mark = VixMarketMark(symbol="^VIX", value=32, observed_at=now - 3,
                             source="yfinance")
    vix = _VixSource(vix_mark)
    provider = MarketDataProvider(stocks=stock, vix=vix)

    assert provider.fetch(["SPY"], now=now, max_quote_age_seconds=60,
                          provider_timeout_seconds=4, include_vix=False).vix is None
    result = provider.fetch(["SPY"], now=now, max_quote_age_seconds=60,
                            provider_timeout_seconds=4, include_vix=True)
    assert result.vix.value == 32
    assert result.vix.observed_at == now - 3
    assert len(vix.calls) == 1 and 0 < vix.calls[0] <= 4


def test_provider_timeout_is_typed_and_does_not_fallback_or_retry():
    stock = _StockSource(error=TimeoutError("provider timeout"))
    vix = _VixSource(VixMarketMark(symbol="^VIX", value=30, observed_at=100,
                                   source="yfinance"))
    provider = MarketDataProvider(stocks=stock, vix=vix)

    with pytest.raises(MarketDataTimeout, match="market data request timed out"):
        provider.fetch(["AAPL"], now=100, max_quote_age_seconds=10,
                       provider_timeout_seconds=2, include_vix=True)
    assert len(stock.calls) == 1
    assert vix.calls == []


def test_yfinance_adapter_uses_intraday_event_timestamp_and_explicit_timeout():
    observed_at = datetime(2026, 10, 7, 14, 30, tzinfo=timezone.utc)
    captured = {}

    def history(timeout_seconds):
        captured["timeout_seconds"] = timeout_seconds
        return pd.DataFrame({"Close": [31.5]}, index=[observed_at])

    mark = YFinanceVixAdapter(history_fetcher=history).latest_vix(timeout_seconds=3)

    assert mark.symbol == "^VIX"
    assert mark.value == 31.5
    assert mark.observed_at == observed_at.timestamp()
    assert mark.source == "yfinance"
    assert captured == {"timeout_seconds": 3}


def test_yfinance_adapter_enforces_wall_clock_timeout_for_stalled_fetcher():
    def stalled_history(timeout_seconds):
        time.sleep(0.2)
        return pd.DataFrame({"Close": [31.5]}, index=[datetime.now(timezone.utc)])

    started = time.monotonic()
    with pytest.raises(MarketDataTimeout):
        YFinanceVixAdapter(history_fetcher=stalled_history).latest_vix(timeout_seconds=0.02)

    assert time.monotonic() - started < 0.15


def test_yfinance_adapter_rejects_missing_or_invalid_intraday_values():
    empty = YFinanceVixAdapter(history_fetcher=lambda timeout_seconds: pd.DataFrame())
    with pytest.raises(MarketDataError, match="no intraday VIX mark"):
        empty.latest_vix(timeout_seconds=3)

    invalid = YFinanceVixAdapter(history_fetcher=lambda timeout_seconds: pd.DataFrame(
        {"Close": [float("nan")]}, index=[datetime.now(timezone.utc)]))
    with pytest.raises(MarketDataError, match="invalid intraday VIX mark"):
        invalid.latest_vix(timeout_seconds=3)
