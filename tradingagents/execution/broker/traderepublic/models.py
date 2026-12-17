"""Validated domain values for the Trade Republic adapter."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_ISIN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_EXCHANGE = re.compile(r"^[A-Z0-9]{2,8}$")


def valid_isin(value: str) -> bool:
    """Check ISIN syntax and its ISO 6166 check digit."""
    if not isinstance(value, str) or not _ISIN.fullmatch(value):
        return False
    expanded = "".join(str(int(char, 36)) for char in value)
    total = 0
    for index, char in enumerate(reversed(expanded)):
        digit = int(char)
        if index % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def _positive_number(value: Decimal, label: str) -> Decimal:
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{label} must be finite and positive")
    return value


class InstrumentIdentity(BaseModel):
    """Keep the broker key separate from exchange and market-data symbols."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    isin: str
    exchange_id: str
    ticker: str
    name: str | None = None
    currency: str | None = None
    listing_currency: str | None = None
    data_symbol: str | None = None

    @field_validator("isin")
    @classmethod
    def _valid_isin(cls, value: str) -> str:
        normalized = value.upper()
        if not valid_isin(normalized):
            raise ValueError("instrument ISIN is invalid")
        return normalized

    @field_validator("exchange_id")
    @classmethod
    def _valid_exchange(cls, value: str) -> str:
        normalized = value.upper()
        if not _EXCHANGE.fullmatch(normalized):
            raise ValueError("instrument exchange id is invalid")
        return normalized

    @field_validator("ticker", "currency", "listing_currency", "data_symbol")
    @classmethod
    def _normalize_symbols(cls, value: str | None) -> str | None:
        return value.upper() if value is not None else value

    @field_validator("ticker")
    @classmethod
    def _ticker_required(cls, value: str) -> str:
        if not value:
            raise ValueError("instrument ticker is required")
        return value

    @field_validator("currency", "listing_currency")
    @classmethod
    def _valid_currency(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Z]{3}", value):
            raise ValueError("instrument currencies must be three-letter ISO codes")
        return value


class Candle(BaseModel):
    """A complete OHLCV candle with an explicit UTC observation time."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = Field(ge=0)
    source: str = "trade_republic"

    @field_validator("timestamp")
    @classmethod
    def _utc_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("candle timestamp must be timezone aware")
        return value.astimezone(timezone.utc)

    @field_validator("open", "high", "low", "close")
    @classmethod
    def _positive_prices(cls, value: Decimal) -> Decimal:
        return _positive_number(value, "candle price")

    @field_validator("volume")
    @classmethod
    def _finite_volume(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value < 0:
            raise ValueError("candle volume must be finite and non-negative")
        return value

    @model_validator(mode="after")
    def _consistent_ohlc(self):
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("candle high is below another OHLC value")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("candle low is above another OHLC value")
        if not self.source.strip():
            raise ValueError("candle source is required")
        return self


class TradeRepublicOrderRequest(BaseModel):
    """Order payload accepted by the Trade Republic ``simpleCreateOrder`` flow."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    isin: str
    exchange_id: str
    side: Literal["buy", "sell"]
    quantity: Decimal = Field(gt=0)
    order_type: Literal["market", "limit", "stop_market"]
    limit_price: Decimal | None = Field(default=None, gt=0)
    stop_price: Decimal | None = Field(default=None, gt=0)
    expiry: Literal["gfd", "gtd", "gtc"] = "gfd"
    expiry_date: date | None = None
    sell_fractions: bool = False
    client_process_id: str = Field(default_factory=lambda: str(uuid4()))

    @field_validator("isin")
    @classmethod
    def _valid_isin(cls, value: str) -> str:
        normalized = value.upper()
        if not valid_isin(normalized):
            raise ValueError("order ISIN is invalid")
        return normalized

    @field_validator("exchange_id")
    @classmethod
    def _valid_exchange(cls, value: str) -> str:
        normalized = value.upper()
        if not _EXCHANGE.fullmatch(normalized):
            raise ValueError("order exchange id is invalid")
        return normalized

    @field_validator("quantity", "limit_price", "stop_price")
    @classmethod
    def _finite_order_numbers(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and not value.is_finite():
            raise ValueError("order values must be finite")
        return value

    @field_validator("client_process_id")
    @classmethod
    def _uuid_client_id(cls, value: str) -> str:
        from uuid import UUID

        parsed = UUID(value)
        return str(parsed)

    @model_validator(mode="after")
    def _valid_order_shape(self):
        if self.order_type == "limit":
            if self.limit_price is None or self.stop_price is not None:
                raise ValueError("limit order requires only limit_price")
        elif self.order_type == "stop_market":
            if self.stop_price is None or self.limit_price is not None:
                raise ValueError("stop-market order requires only stop_price")
        elif self.limit_price is not None or self.stop_price is not None:
            raise ValueError("market order accepts no limit or stop price")
        if self.expiry == "gtd":
            if self.expiry_date is None or self.expiry_date <= date.today():
                raise ValueError("gtd order requires a future expiry_date")
        elif self.expiry_date is not None:
            raise ValueError("expiry_date is only valid for gtd orders")
        if self.order_type == "market" and self.expiry != "gfd":
            raise ValueError("market orders only support gfd expiry")
        if self.sell_fractions and not (self.side == "sell" and self.order_type == "market"):
            raise ValueError("sell_fractions only applies to market sell orders")
        return self

    def to_payload(self) -> dict:
        """Build the exact broker payload; JSON numbers remain numbers."""
        from uuid import UUID

        params: dict = {
            "instrumentId": self.isin,
            "exchangeId": self.exchange_id,
            "expiry": {"type": self.expiry},
            "mode": {"stop_market": "stopMarket"}.get(self.order_type, self.order_type),
            "size": float(self.quantity),
            "type": self.side,
        }
        if self.expiry == "gtd":
            params["expiry"]["value"] = self.expiry_date.isoformat()
        if self.order_type == "limit":
            params["limit"] = float(self.limit_price)
        elif self.order_type == "stop_market":
            params["stop"] = float(self.stop_price)
        else:
            params["sellFractions"] = self.sell_fractions
        return {
            "type": "simpleCreateOrder",
            "clientProcessId": str(UUID(self.client_process_id)),
            "warningsShown": ["userExperience"],
            "acceptedWarnings": ["userExperience"],
            "parameters": params,
        }


class MoneyAmount(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    amount: Decimal
    currency: str


class PositionSnapshot(BaseModel):
    instrument: InstrumentIdentity
    quantity: Decimal
    current_value: MoneyAmount | None = None
    current_value_source: Literal["broker_reported", "fresh_listing_quote"] | None = None
    current_value_observed_at: datetime | None = None
    average_price: MoneyAmount | None = None


class OrderSnapshot(BaseModel):
    order_id: str
    status: str
    instrument: InstrumentIdentity | None = None
    side: Literal["buy", "sell"] | None = None
    quantity: Decimal | None = None
    filled_quantity: Decimal = Decimal("0")
    order_type: str | None = None
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    expiry: str | None = None
    order_class: str | None = None
    parent_order_id: str | None = None
    client_process_id: str | None = None


class AccountSnapshot(BaseModel):
    available_cash: MoneyAmount
    total_cash: MoneyAmount
    positions: list[PositionSnapshot]
    orders: list[OrderSnapshot]
    observed_at: datetime
    account_key: str | None = None
    equity: MoneyAmount | None = None
    equity_is_estimated: bool = False
    day_pl: MoneyAmount | None = None
    source: str = "trade_republic"


class WatchlistSnapshot(BaseModel):
    id: str
    name: str
    items: list[InstrumentIdentity]


class QuoteSnapshot(BaseModel):
    instrument: InstrumentIdentity
    bid: Decimal
    ask: Decimal
    last: Decimal | None = None
    currency: str | None = None
    last_observed_at: datetime | None = None
    observed_at: datetime
    source: str = "trade_republic"

    @model_validator(mode="after")
    def _valid_spread(self):
        if self.bid <= 0 or self.ask <= 0 or self.ask < self.bid:
            raise ValueError("quote is invalid or crossed")
        if self.last is not None and self.last <= 0:
            raise ValueError("quote last price must be positive")
        if self.currency is not None and not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("quote currency must be a three-letter ISO code")
        return self


class OrderAcknowledgement(BaseModel):
    status: Literal["succeeded", "failed"]
    order_id: str | None = None
    message: str | None = None


def parse_decimal(value, label: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label} is missing or invalid")
    try:
        number = Decimal(str(value))
    except Exception as exc:
        raise ValueError(f"{label} is not numeric") from exc
    if not number.is_finite():
        raise ValueError(f"{label} is not finite")
    return number
