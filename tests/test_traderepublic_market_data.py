from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pandas as pd
import pytest

from tradingagents.dataflows.traderepublic_market_data import (
    calculate_indicators,
    candles_to_frame,
    require_fresh_candles,
)
from tradingagents.execution.broker.traderepublic.models import Candle, InstrumentIdentity


def _candles(*, start=None, count=240):
    start = start or datetime(2026, 12, 1, tzinfo=timezone.utc)
    return [
        Candle(
            timestamp=start + timedelta(days=index),
            open=Decimal(100 + index),
            high=Decimal(102 + index),
            low=Decimal(99 + index),
            close=Decimal("101") + index,
            volume=Decimal(1000 + index),
        )
        for index in range(count)
    ]


def test_market_data_preserves_broker_identity_source_and_candle_freshness():
    instrument = InstrumentIdentity(
        isin="US0378331005", exchange_id="LSX", ticker="AAPL", data_symbol="AAPL"
    )
    bars = _candles(start=datetime(2026, 12, 5, tzinfo=timezone.utc), count=3)
    frame = candles_to_frame(instrument, bars)

    assert list(frame.columns) == ["Date", "Open", "High", "Low", "Close", "Volume"]
    assert frame.attrs["source"] == "trade_republic"
    assert frame.attrs["instrument_isin"] == "US0378331005"
    assert frame.attrs["data_symbol"] == "AAPL"
    require_fresh_candles(bars, now=datetime(2026, 12, 7, tzinfo=timezone.utc), max_age=3 * 86400)


def test_stale_candles_are_refused_with_source_context():
    bars = _candles(start=datetime(2026, 11, 1, tzinfo=timezone.utc), count=2)
    with pytest.raises(ValueError, match="stale.*trade_republic"):
        require_fresh_candles(
            bars, now=datetime(2026, 12, 7, tzinfo=timezone.utc), max_age=7 * 86400
        )


def test_existing_stockstats_indicators_run_over_trade_republic_candles():
    instrument = InstrumentIdentity(
        isin="US0378331005", exchange_id="LSX", ticker="AAPL", data_symbol="AAPL"
    )
    frame = candles_to_frame(instrument, _candles())
    result = calculate_indicators(frame, ["rsi", "macd"])

    assert result["source"] == "trade_republic"
    assert result["instrument_isin"] == "US0378331005"
    assert "rsi" in result["indicators"]
    assert "macd" in result["indicators"]


def test_bad_indicator_or_empty_candles_is_rejected():
    with pytest.raises(ValueError, match="unsupported indicator"):
        calculate_indicators(pd.DataFrame(), ["not_an_indicator"])
