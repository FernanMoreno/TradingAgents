"""Trade Republic candle mapping and indicator calculations with provenance."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from statistics import median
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
    currency: str | None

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
    bars = validate_candle_series(candles)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("freshness comparison time must be timezone aware")
    if max_age <= 0:
        raise ValueError("max_age must be positive")
    age = (current.astimezone(timezone.utc) - bars[-1].timestamp.astimezone(timezone.utc)).total_seconds()
    if age < -60 or age > max_age:
        raise ValueError(
            f"stale or future Trade Republic candles; latest={bars[-1].timestamp.isoformat()}, "
            f"age_seconds={age:.0f}, source=trade_republic"
        )
    return bars


def validate_candle_series(
    candles: Iterable[CandleLike], *, decision_cutoff: datetime | None = None,
    expected_interval_seconds: int | None = None,
) -> list[CandleLike]:
    """Reject malformed, out-of-order, future, or wrong-interval OHLCV rows."""
    bars = list(candles)
    if not bars:
        raise ValueError("no Trade Republic candles were returned")
    if decision_cutoff is not None:
        if decision_cutoff.tzinfo is None or decision_cutoff.utcoffset() is None:
            raise ValueError("decision cutoff must be timezone aware")
        decision_cutoff = decision_cutoff.astimezone(timezone.utc)
    if expected_interval_seconds is not None and (
        type(expected_interval_seconds) is not int or expected_interval_seconds <= 0
    ):
        raise ValueError("expected candle interval must be a positive number of seconds")

    timestamps = []
    for bar in bars:
        timestamp = getattr(bar, "timestamp", None)
        if not isinstance(timestamp, datetime) or timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("Trade Republic candle timestamp must include a timezone")
        timestamp = timestamp.astimezone(timezone.utc)
        timestamps.append(timestamp)
        if decision_cutoff is not None and timestamp > decision_cutoff:
            raise ValueError("Trade Republic candle is after the decision cutoff")

        prices = {}
        for field in ("open", "high", "low", "close"):
            value = getattr(bar, field, None)
            if isinstance(value, bool):
                raise ValueError("Trade Republic candle prices must be finite and positive")
            try:
                number = Decimal(str(value))
            except Exception:
                raise ValueError("Trade Republic candle prices must be finite and positive") from None
            if not number.is_finite() or number <= 0:
                raise ValueError("Trade Republic candle prices must be finite and positive")
            prices[field] = number
        if prices["high"] < max(prices["open"], prices["low"], prices["close"]):
            raise ValueError("Trade Republic candle OHLC range is inconsistent")
        if prices["low"] > min(prices["open"], prices["high"], prices["close"]):
            raise ValueError("Trade Republic candle OHLC range is inconsistent")
        volume = getattr(bar, "volume", None)
        if isinstance(volume, bool):
            raise ValueError("Trade Republic candle volume must be finite and non-negative")
        try:
            volume_number = Decimal(str(volume))
        except Exception:
            raise ValueError("Trade Republic candle volume must be finite and non-negative") from None
        if not volume_number.is_finite() or volume_number < 0:
            raise ValueError("Trade Republic candle volume must be finite and non-negative")

    if timestamps != sorted(timestamps) or len(set(timestamps)) != len(timestamps):
        raise ValueError("Trade Republic candles must be unique and chronological")
    if expected_interval_seconds is not None:
        for before, after in zip(timestamps, timestamps[1:], strict=False):
            gap = (after - before).total_seconds()
            multiples = round(gap / expected_interval_seconds)
            if multiples < 1 or abs(gap - multiples * expected_interval_seconds) > max(
                1.0, expected_interval_seconds * 0.05
            ):
                raise ValueError("Trade Republic candle interval does not match the requested interval")
    return bars


def candles_to_frame(
    instrument: InstrumentMarketIdentity,
    candles: Iterable[CandleLike],
    *,
    decision_cutoff: datetime | None = None,
    expected_interval_seconds: int | None = None,
    requested_range: str | None = None,
) -> pd.DataFrame:
    bars = validate_candle_series(
        candles,
        decision_cutoff=decision_cutoff,
        expected_interval_seconds=expected_interval_seconds,
    )
    currency = getattr(instrument, "currency", None)
    if currency is not None:
        if not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency.strip()):
            raise ValueError("selected instrument currency must be a three-letter ISO code")
        currency = currency.strip().upper()
        candle_currencies = {
            str(value).strip().upper() for value in (getattr(bar, "currency", None) for bar in bars)
            if value is not None
        }
        if candle_currencies and candle_currencies != {currency}:
            raise ValueError("Trade Republic candle currency does not match the selected listing")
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
        "currency": currency,
        "observed_at": bars[-1].timestamp.isoformat(),
        "decision_cutoff": decision_cutoff.isoformat() if decision_cutoff else None,
        "requested_range": requested_range,
    })
    return frame


def candle_coverage(frame: pd.DataFrame, requested_range: str | None = None) -> dict:
    """Describe observed history without claiming an exchange-calendar coverage rate."""
    if frame.empty or "Date" not in frame:
        raise ValueError("non-empty candle dates are required for coverage")
    timestamps = pd.to_datetime(frame["Date"], errors="coerce", utc=True)
    if timestamps.isna().any() or timestamps.duplicated().any() or not timestamps.is_monotonic_increasing:
        raise ValueError("candle coverage requires unique chronological timestamps")
    intervals = [
        (right - left).total_seconds()
        for left, right in zip(timestamps, timestamps[1:], strict=False)
    ]
    currency = frame.attrs.get("currency")
    currency_confirmed = isinstance(currency, str) and bool(re.fullmatch(r"[A-Z]{3}", currency))
    return {
        "status": "available",
        "requested_range": requested_range,
        "from": timestamps.iloc[0].isoformat(),
        "to": timestamps.iloc[-1].isoformat(),
        "data_timestamp": timestamps.iloc[-1].isoformat(),
        "bar_count": len(timestamps),
        "interval_seconds": median(intervals) if intervals else None,
        "interval_status": "measured" if intervals else "insufficient_observations",
        "interval_basis": "median observed timestamp spacing" if intervals else None,
        "largest_gap_seconds": max(intervals) if intervals else None,
        "coverage_rate": None,
        "coverage_rate_reason": "exchange calendar is not available",
        "currency": currency if currency_confirmed else None,
        "currency_status": "confirmed" if currency_confirmed else "unavailable",
        "listing": {
            "isin": frame.attrs.get("instrument_isin"),
            "exchange_id": frame.attrs.get("exchange_id"),
            "ticker": frame.attrs.get("ticker"),
        },
    }


def calculate_indicators(
    frame: pd.DataFrame,
    indicators: Iterable[str],
    *,
    decision_cutoff: datetime | None = None,
    expected_interval_seconds: int | None = None,
    requested_range: str | None = None,
) -> dict:
    requested = [name.strip().lower() for name in indicators if name.strip()]
    unsupported = sorted(set(requested) - SUPPORTED_INDICATORS)
    if unsupported:
        raise ValueError(f"unsupported indicator(s): {', '.join(unsupported)}")
    if frame.empty or not requested:
        raise ValueError("non-empty candles and at least one indicator are required")
    required = {"Date", "Open", "High", "Low", "Close", "Volume"}
    if not required.issubset(frame.columns):
        raise ValueError("candle frame is missing OHLCV columns")
    validated = frame.copy()
    dates = pd.to_datetime(validated["Date"], errors="coerce", utc=True)
    if dates.isna().any() or dates.duplicated().any() or not dates.is_monotonic_increasing:
        raise ValueError("candle frame must have unique chronological timestamps")
    if decision_cutoff is not None:
        if decision_cutoff.tzinfo is None or decision_cutoff.utcoffset() is None:
            raise ValueError("decision cutoff must be timezone aware")
        if (dates > pd.Timestamp(decision_cutoff).tz_convert("UTC")).any():
            raise ValueError("candle frame contains data after the decision cutoff")
    if expected_interval_seconds is not None:
        if type(expected_interval_seconds) is not int or expected_interval_seconds <= 0:
            raise ValueError("expected candle interval must be a positive number of seconds")
        for before, after in zip(dates, dates.iloc[1:], strict=False):
            gap = (after - before).total_seconds()
            multiples = round(gap / expected_interval_seconds)
            if multiples < 1 or abs(gap - multiples * expected_interval_seconds) > max(
                1.0, expected_interval_seconds * 0.05
            ):
                raise ValueError("candle frame interval does not match the requested interval")
    for column in ("Open", "High", "Low", "Close", "Volume"):
        values = pd.to_numeric(validated[column], errors="coerce")
        if values.isna().any() or not values.map(lambda value: Decimal(str(value)).is_finite()).all():
            raise ValueError("candle frame contains non-finite OHLCV values")
        if column == "Volume":
            if (values < 0).any():
                raise ValueError("candle volume must be non-negative")
        elif (values <= 0).any():
            raise ValueError("candle prices must be positive")
        validated[column] = values
    if ((validated["High"] < validated[["Open", "Close", "Low"]].max(axis=1))
            | (validated["Low"] > validated[["Open", "Close", "High"]].min(axis=1))).any():
        raise ValueError("candle frame OHLC range is inconsistent")
    calculated = wrap(validated)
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
    coverage = candle_coverage(frame, requested_range or frame.attrs.get("requested_range"))
    if decision_cutoff is not None:
        coverage["decision_cutoff"] = decision_cutoff.astimezone(timezone.utc).isoformat()
    return {
        "indicators": values,
        "source": frame.attrs.get("source", "unknown"),
        "instrument_isin": frame.attrs.get("instrument_isin"),
        "exchange_id": frame.attrs.get("exchange_id"),
        "data_symbol": frame.attrs.get("data_symbol"),
        "as_of": frame.attrs.get("observed_at"),
        "data_timestamp": frame.attrs.get("observed_at"),
        "currency": frame.attrs.get("currency"),
        "coverage": coverage,
        "calculated_at": datetime.now(timezone.utc).isoformat(),
    }
