from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import ValidationError

from tradingagents.execution.broker.traderepublic.models import (
    Candle,
    InstrumentIdentity,
    TradeRepublicOrderRequest,
)
from tradingagents.execution.broker.traderepublic.protocol import apply_delta, parse_frame


def test_instrument_keeps_isin_exchange_and_data_symbol_separate():
    instrument = InstrumentIdentity(
        isin="US0378331005",
        exchange_id="LSX",
        ticker="AAPL",
        name="Apple Inc.",
        currency="USD",
        data_symbol="AAPL",
    )

    assert instrument.isin == "US0378331005"
    assert instrument.exchange_id == "LSX"
    assert instrument.data_symbol == "AAPL"


def test_invalid_isin_or_exchange_is_rejected():
    with pytest.raises(ValidationError):
        InstrumentIdentity(isin="US0378331004", exchange_id="LSX", ticker="AAPL")
    with pytest.raises(ValidationError):
        InstrumentIdentity(isin="US0378331005", exchange_id="", ticker="AAPL")


def test_candle_validates_ohlc_and_utc_timestamp():
    candle = Candle(
        timestamp=datetime(2026, 12, 4, tzinfo=timezone.utc),
        open=Decimal("10.0"),
        high=Decimal("11.0"),
        low=Decimal("9.0"),
        close=Decimal("10.5"),
        volume=Decimal("100"),
    )
    assert candle.timestamp.tzinfo == timezone.utc

    with pytest.raises(ValidationError):
        Candle(
            timestamp=datetime(2026, 12, 4),
            open=10,
            high=9,
            low=8,
            close=8.5,
            volume=-1,
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"order_type": "limit", "limit_price": None, "stop_price": None},
        {"order_type": "stop_market", "limit_price": 10, "stop_price": 9},
        {"order_type": "market", "limit_price": 10, "stop_price": None},
    ],
)
def test_order_request_rejects_mismatched_price_fields(kwargs):
    with pytest.raises(ValidationError):
        TradeRepublicOrderRequest(
            isin="US0378331005",
            exchange_id="LSX",
            side="buy",
            quantity=Decimal("1"),
            **kwargs,
        )


def test_order_payload_uses_uuid_and_both_warning_acknowledgements():
    order = TradeRepublicOrderRequest(
        isin="US0378331005",
        exchange_id="LSX",
        side="buy",
        quantity=Decimal("1.5"),
        order_type="limit",
        limit_price=Decimal("200.25"),
    )

    payload = order.to_payload()
    UUID(payload["clientProcessId"])
    assert payload["type"] == "simpleCreateOrder"
    assert payload["warningsShown"] == ["userExperience"]
    assert payload["acceptedWarnings"] == ["userExperience"]
    assert payload["parameters"]["instrumentId"] == "US0378331005"
    assert payload["parameters"]["mode"] == "limit"
    assert payload["parameters"]["size"] == 1.5


def test_protocol_parser_and_delta_reconstruct_response():
    frame = parse_frame('3 A {"value":10}')
    assert frame.sub_id == "3"
    assert frame.code == "A"
    assert frame.body == '{"value":10}'
    assert apply_delta('{"value":10}', '=11\t+}') == '{"value":10}'


def test_protocol_parser_rejects_malformed_frames():
    assert parse_frame("connected") is None
    with pytest.raises(ValueError):
        apply_delta("{}", "!invalid")
