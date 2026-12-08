"""Trade Republic candle mapping and indicator calculations with provenance."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Protocol

import pandas as pd
from stockstats import wrap


class CandleLike(Protocol):
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


class InstrumentMarketIdentity(Protocol):
    isin: str
    exchange_id: str
    ticker: str
    data_symbol: str | None

SUPPORTED_INDICATORS = frozenset({
    "close_50_sma", "close_200_sma", "close_10_ema", "macd", "macds", "macdh",
    "rsi", "boll", "boll_ub", "boll_lb", "atr", "vwma", "mfi",
})
SUPPORTED_CANDLE_RANGES = ("1d", "5d", "1m", "3m", "1y", "5y", "max")


def provider_candle_range(range_: str) -> str:
    """Map the shared MCP range to a range supported by Trade Republic."""
    if range_ not in SUPPORTED_CANDLE_RANGES:
        raise ValueError("unsupported Trade Republic candle range")
    return "max" if range_ == "5y" else range_


def select_candle_history(candles: Iterable[CandleLike], range_: str) -> list[CandleLike]:
    """Apply local range clipping when the broker only supports its max range."""
    rows = list(candles)
    if range_ not in SUPPORTED_CANDLE_RANGES:
        raise ValueError("unsupported Trade Republic candle range")
    if range_ != "5y" or not rows:
        return rows
    cutoff = rows[-1].timestamp - timedelta(days=1827)
    selected = [bar for bar in rows if bar.timestamp >= cutoff]
    return selected or [rows[-1]]


def require_fresh_candles(
    candles: Iterable[CandleLike], *, now: datetime | None = None, max_age: float = 7 * 86400
) -> list[CandleLike]:
    bars = list(candles)
    if not bars:
        raise ValueError("no Trade Republic candles were returned")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("freshness comparison time must be timezone aware")
    if max_age <= 0:
        raise ValueError("max_age must be positive")
    timestamps = [bar.timestamp for bar in bars]
    if timestamps != sorted(timestamps) or len(set(timestamps)) != len(timestamps):
        raise ValueError("Trade Republic candles must be unique and chronological")
    age = (current.astimezone(timezone.utc) - timestamps[-1]).total_seconds()
    if age < -60 or age > max_age:
        raise ValueError(
            f"stale or future Trade Republic candles; latest={timestamps[-1].isoformat()}, "
            f"age_seconds={age:.0f}, source=trade_republic"
        )
    return bars


def candles_to_frame(
    instrument: InstrumentMarketIdentity, candles: Iterable[CandleLike]
) -> pd.DataFrame:
    bars = list(candles)
    if not bars:
        raise ValueError("no Trade Republic candles were returned")
    frame = pd.DataFrame({
        "Date": [bar.timestamp.astimezone(timezone.utc).replace(tzinfo=None) for bar in bars],
        "Open": [float(bar.open) for bar in bars],
        "High": [float(bar.high) for bar in bars],
        "Low": [float(bar.low) for bar in bars],
        "Close": [float(bar.close) for bar in bars],
        "Volume": [float(bar.volume) for bar in bars],
    })
    if frame["Date"].duplicated().any() or not frame["Date"].is_monotonic_increasing:
        raise ValueError("Trade Republic candle series is duplicated or out of order")
    frame.attrs.update({
        "source": "trade_republic",
        "instrument_isin": instrument.isin,
        "exchange_id": instrument.exchange_id,
        "ticker": instrument.ticker,
        "data_symbol": instrument.data_symbol,
        "observed_at": bars[-1].timestamp.isoformat(),
    })
    return frame


def calculate_indicators(frame: pd.DataFrame, indicators: Iterable[str]) -> dict:
    requested = [name.strip().lower() for name in indicators if name.strip()]
    unsupported = sorted(set(requested) - SUPPORTED_INDICATORS)
    if unsupported:
        raise ValueError(f"unsupported indicator(s): {', '.join(unsupported)}")
    if frame.empty or not requested:
        raise ValueError("non-empty candles and at least one indicator are required")
    required = {"Date", "Open", "High", "Low", "Close", "Volume"}
    if not required.issubset(frame.columns):
        raise ValueError("candle frame is missing OHLCV columns")
    calculated = wrap(frame.copy())
    values = {}
    for name in dict.fromkeys(requested):
        series = calculated[name]
        value = series.iloc[-1]
        if pd.isna(value):
            values[name] = None
        else:
            numeric_value = float(value)
            # stockstats returns its positive-flow share as 0..1, while MFI
            # is conventionally exposed on a 0..100 oscillator scale.
            values[name] = numeric_value * 100 if name == "mfi" else numeric_value
    return {
        "indicators": values,
        "source": frame.attrs.get("source", "unknown"),
        "instrument_isin": frame.attrs.get("instrument_isin"),
        "exchange_id": frame.attrs.get("exchange_id"),
        "data_symbol": frame.attrs.get("data_symbol"),
        "as_of": frame.attrs.get("observed_at"),
        "calculated_at": datetime.now(timezone.utc).isoformat(),
    }
