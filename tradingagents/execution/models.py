"""Execution data model: intents, their states, and the broker's view of the account."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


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
    trade_date: str
    side: OrderSide
    qty: int = Field(ge=0)
    limit_price: float = Field(gt=0)
    reference_price: float = Field(gt=0)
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


class BrokerSnapshot(BaseModel):
    """The broker's account at one instant; the only source of truth for holdings."""

    cash: float
    equity: float
    day_pl: float = 0.0
    positions: dict[str, float] = Field(default_factory=dict)
    market_open: bool
    account_mode: str

    def position_qty(self, ticker: str) -> float:
        return self.positions.get(ticker.strip().upper(), 0.0)


class BrokerOrder(BaseModel):
    id: str
    client_order_id: str
    status: str
    filled_qty: float = 0.0


class MarketClock(BaseModel):
    is_open: bool
    next_close: float | None = None    # epoch seconds of the next close, when the broker says
