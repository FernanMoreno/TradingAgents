from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

from tradingagents.dataflows.traderepublic_market_data import (
    calculate_indicators,
    candles_to_frame,
    provider_candle_range,
    require_fresh_candles,
    select_candle_history,
    validate_candle_series,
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


def test_money_flow_index_uses_the_standard_zero_to_one_hundred_scale():
    instrument = InstrumentIdentity(
        isin="US0378331005", exchange_id="LSX", ticker="AAPL", data_symbol="AAPL"
    )
    frame = candles_to_frame(instrument, _candles())

    result = calculate_indicators(frame, ["mfi"])

    assert result["indicators"]["mfi"] == pytest.approx(100.0)


def test_shared_candle_validation_rejects_bad_ohlc_future_rows_and_wrong_intervals():
    valid = _candles(start=datetime(2026, 12, 1, tzinfo=timezone.utc), count=2)
    invalid_ohlc = SimpleNamespace(
        timestamp=valid[0].timestamp,
        open=Decimal("10"), high=Decimal("9"), low=Decimal("8"),
        close=Decimal("9"), volume=Decimal("1"),
    )
    with pytest.raises(ValueError, match="OHLC range"):
        validate_candle_series([invalid_ohlc])
    with pytest.raises(ValueError, match="after the decision cutoff"):
        validate_candle_series(
            valid, decision_cutoff=datetime(2026, 12, 1, 12, tzinfo=timezone.utc),
        )
    with pytest.raises(ValueError, match="interval does not match"):
        validate_candle_series(valid, expected_interval_seconds=36000)


def test_market_analysis_reports_measured_interval_listing_currency_and_data_time():
    instrument = InstrumentIdentity(
        isin="US0378331005", exchange_id="LSX", ticker="AAPL", currency="EUR",
    )
    frame = candles_to_frame(
        instrument, _candles(start=datetime(2026, 12, 1, tzinfo=timezone.utc), count=4),
        requested_range="1d",
    )

    result = calculate_indicators(frame, ["rsi"])

    assert result["data_timestamp"] == "2026-12-04T00:00:00+00:00"
    assert result["currency"] == "EUR"
    assert result["coverage"]["interval_seconds"] == 86400
    assert result["coverage"]["coverage_rate"] is None
    assert result["coverage"]["listing"]["exchange_id"] == "LSX"


def test_five_year_history_maps_to_broker_max_and_clips_locally():
    bars = _candles(start=datetime(2014, 12, 1, tzinfo=timezone.utc), count=4383)

    selected = select_candle_history(bars, "5y")

    assert provider_candle_range("5y") == "max"
    assert selected[0].timestamp >= bars[-1].timestamp - timedelta(days=1827)
    assert selected[-1] == bars[-1]
    assert len(selected) < len(bars)
    with pytest.raises(ValueError, match="unsupported.*range"):
        provider_candle_range("5y-old")


def test_bad_indicator_or_empty_candles_is_rejected():
    with pytest.raises(ValueError, match="unsupported indicator"):
        calculate_indicators(pd.DataFrame(), ["not_an_indicator"])
