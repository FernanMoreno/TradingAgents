"""Execution data model: intents, their states, and the broker's view of the account."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

TERMINAL_ORDER_STATUSES = frozenset({"filled", "canceled", "expired", "rejected", "replaced"})


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class IntentState(str, Enum):
    PROPOSED = "proposed"
    REJECTED_BY_GATE = "rejected_by_gate"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    UNKNOWN = "unknown"
    FAILED = "failed"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class OrderIntent(BaseModel):
    intent_id: str
    client_order_id: str
    run_id: str
    ticker: str
    # Trade Republic orders are keyed by broker identity; ticker remains the
    # strategy/data symbol used by the existing risk and analysis layers.
    instrument_isin: str | None = Field(default=None, pattern=r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
    exchange_id: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,8}$")
    instrument_currency: str | None = Field(default=None, min_length=3, max_length=3)
    trade_date: str
    # Actual UTC submission day; analysis date and deterministic IDs stay intact.
    execution_date: str | None = None
    side: OrderSide
    qty: int = Field(ge=0)
    order_type: Literal["limit", "market"] = "limit"
    # For market orders this is the risk/reference bound used for sizing and
    # final quote revalidation; it is not sent to the venue as a limit price.
    limit_price: float = Field(gt=0)
    reference_price: float = Field(gt=0)
    entry_protection_mode: Literal["native_first_fill", "post_fill"] | None = None
    exit_protection_mode: Literal["serial_ioc", "serial_cancel"] | None = None
    stop_loss_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    rating: str
    sizing_source: str
    mode: str
    state: IntentState = IntentState.PROPOSED
    reason: str | None = None
    # Approval (US2): set when the intent waits for a human.
    expires_at: float | None = None
    nonce: str | None = None
    policy_hash: str | None = None
    approval_reason: str | None = None
    evidence_strength: str | None = None
    # Voting (spec 026): "2/3 agree (Buy, Buy, Hold)" and the agreeing share.
    vote_summary: str | None = None
    vote_agreement: float | None = None
    mandate_id: str | None = Field(default=None, max_length=80)
    mandate_revision: int | None = Field(default=None, ge=1)
    operator_client: str | None = Field(default=None, max_length=32)
    client_request_id: str | None = Field(default=None, max_length=128)
    decision_id: str | None = Field(default=None, max_length=80)
    origin: str | None = Field(default=None, max_length=32)


class CancellationRequest(BaseModel):
    """Auditable owner approval request for one exact broker order cancellation."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    request_id: str = Field(min_length=1, max_length=80)
    account_key: str = Field(min_length=1, max_length=160)
    mode: Literal["paper", "live"]
    order_id: str = Field(min_length=1, max_length=160)
    instrument_isin: str = Field(pattern=r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
    exchange_id: str = Field(pattern=r"^[A-Z0-9]{2,8}$")
    side: OrderSide
    quantity: Decimal = Field(gt=0)
    filled_quantity: Decimal = Field(ge=0)
    order_type: Literal["limit", "market", "stop_market"]
    status_before: str = Field(min_length=1, max_length=40)
    state: Literal[
        "pending_approval", "approved", "denied", "approval_expired", "superseded",
        "rejected", "expired", "cancel_pending", "canceled", "filled", "unknown",
    ] = "pending_approval"
    requested_at: datetime
    expires_at: datetime
    nonce: str = Field(min_length=8, max_length=64)
    status_after: str | None = Field(default=None, max_length=40)
    reason: str | None = Field(default=None, max_length=160)
    policy_hash: str | None = Field(default=None, max_length=64)
    mandate_id: str | None = Field(default=None, max_length=80)
    mandate_revision: int | None = Field(default=None, ge=1)
    operator_client: str | None = Field(default=None, max_length=32)
    client_request_id: str | None = Field(default=None, max_length=128)
    decision_id: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def _valid_times_and_fill(self):
        for field in ("requested_at", "expires_at"):
            value = getattr(self, field)
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{field} must include a timezone")
            setattr(self, field, value.astimezone(timezone.utc))
        if self.expires_at <= self.requested_at:
            raise ValueError("cancellation request expiry must follow its request time")
        if self.filled_quantity > self.quantity:
            raise ValueError("filled quantity cannot exceed the order quantity")
        return self


class ProtectionCapabilities(BaseModel):
    position_stops: bool = False
    native_oto: bool = False
    first_fill_protected: bool = False
    atomic_protected_exit: bool = False
    # API protocol support only; individual accounts may still reject IOC.
    ioc_limit_exit: bool = False
    # A GFD limit/market order can close only after owned stops are canceled;
    # the coordinator cancels its remainder and restores coverage.
    single_order_exit: bool = False


class StopSpec(BaseModel):
    client_order_id: str = Field(min_length=1)
    account_key: str = Field(min_length=1)
    mode: Literal["paper", "live"]
    symbol: str = Field(min_length=1)
    instrument_isin: str | None = Field(default=None, pattern=r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
    exchange_id: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,8}$")
    qty: int = Field(gt=0, strict=True)
    stop_price: float = Field(gt=0, allow_inf_nan=False)
    time_in_force: Literal["gtc"] = "gtc"


class BrokerOrder(BaseModel):
    id: str
    client_order_id: str
    status: str
    filled_qty: float = 0.0
    # Optional for historical acknowledgement compatibility.
    symbol: str | None = None
    instrument_isin: str | None = None
    exchange_id: str | None = None
    side: OrderSide | None = None
    qty: float | None = None
    limit_price: float | None = None

    order_type: str | None = None
    stop_price: float | None = None
    time_in_force: str | None = None
    parent_order_id: str | None = None
    order_class: str | None = None
    protection_active: bool | None = None
    filled_avg_price: float | None = None
    filled_at: float | None = None
    canceled_at: float | None = None
    activated_at: float | None = None
    legs: list[BrokerOrder] = Field(default_factory=list)


class BrokerSnapshot(BaseModel):
    """Broker holdings and outstanding commitments; None means unavailable."""

    cash: float
    equity: float
    equity_estimated: bool = False
    day_pl: float = 0.0
    positions: dict[str, float] = Field(default_factory=dict)
    position_values: dict[str, float] | None = None
    position_values_estimated: bool = False
    open_orders: list[BrokerOrder] | None = None
    market_open: bool
    account_mode: str
    currency: str = "USD"
    account_key: str | None = None
    session_timezone: str = "America/New_York"
    position_avg_prices: dict[str, float] | None = None
    # Exact listing metadata keyed by the broker's position symbol.
    position_instruments: dict[str, dict[str, str | None]] | None = None
    # Instrument currency by symbol, as the broker reports it for held positions and open
    # orders (spec 047). None when the broker does not say; a symbol it never held is absent.
    instrument_currencies: dict[str, str] | None = None
    observed_at: float | None = None

    def position_qty(self, ticker: str) -> float:
        return self.positions.get(ticker.strip().upper(), 0.0)


class MarketClock(BaseModel):
    is_open: bool
    next_close: float | None = None    # epoch seconds of the next close, when the broker says


class EquityMarketMark(BaseModel):
    """Timestamped stock quote used for deterministic risk decisions."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    symbol: str = Field(min_length=1)
    bid: float = Field(gt=0)
    ask: float = Field(gt=0)
    observed_at: float = Field(gt=0)
    source: str = Field(min_length=1)
    previous_close: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _valid_quote(self):
        if self.symbol != self.symbol.strip().upper():
            raise ValueError("equity market mark symbol must be canonical uppercase")
        if not self.source.strip():
            raise ValueError("equity market mark source is required")
        if self.ask < self.bid:
            raise ValueError("equity market mark ask cannot be below bid")
        return self


class VixMarketMark(BaseModel):
    """Timestamped intraday VIX observation; never sourced from a daily close."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    symbol: str = Field(default="^VIX", min_length=1)
    value: float = Field(gt=0)
    observed_at: float = Field(gt=0)
    source: str = Field(default="yfinance", min_length=1)

    @model_validator(mode="after")
    def _valid_vix(self):
        if self.symbol != "^VIX":
            raise ValueError("VIX market mark symbol must be ^VIX")
        if not self.source.strip():
            raise ValueError("VIX market mark source is required")
        return self


class StockMarketSnapshot(BaseModel):
    """A request-scoped set of normalized stock market marks."""

    model_config = ConfigDict(extra="forbid")

    quotes: dict[str, EquityMarketMark]

    @model_validator(mode="after")
    def _keys_match_symbols(self):
        if any(key != key.strip().upper() or key != mark.symbol
               for key, mark in self.quotes.items()):
            raise ValueError("stock market snapshot keys must match canonical quote symbols")
        return self


class MarketDataSnapshot(BaseModel):
    """Validated marks and per-symbol skip reasons for one watch pass."""

    model_config = ConfigDict(extra="forbid")

    quotes: dict[str, EquityMarketMark]
    vix: VixMarketMark | None = None
    errors: dict[str, Literal[
        "missing", "stale", "future", "invalid", "unavailable", "timeout",
        "previous_close_missing",
    ]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _valid_error_keys(self):
        import re

        equity_symbol = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")
        if any(key != "^VIX" and not equity_symbol.fullmatch(key)
               for key in self.errors):
            raise ValueError("market data error keys must be canonical symbols")
        return self
