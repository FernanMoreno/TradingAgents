"""Deterministic risk gate: nothing reaches the broker without passing here.

Checks run against the broker snapshot, never agent memory. Limits can only
shrink an order; any check that cannot be satisfied rejects it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import BrokerSnapshot, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore


@dataclass
class GateResult:
    ok: bool
    intent: OrderIntent
    reason: str | None = None


def _reject(intent: OrderIntent, reason: str) -> GateResult:
    return GateResult(ok=False, intent=intent, reason=reason)


def evaluate(intent: OrderIntent, snapshot: BrokerSnapshot, config: ExecutionConfig,
             store: ExecutionStore, evidence: EvidenceSummary | None = None,
             apply_evidence: bool = True, live_enabled: bool = False) -> GateResult:
    """``evidence`` of None means it was not assessed, which counts as ``none``.

    A live account passes only when the caller confirmed live mode
    (``live_enabled``) and the config allows it; a paper account always may.

    ``apply_evidence=False`` re-checks an already-sized intent (after human
    approval) without cutting it a second time for weak evidence.
    """
    limits = config.limits
    reducing = intent.side == OrderSide.SELL

    if store.kill_switch().active:
        return _reject(intent, "kill_switch")
    if snapshot.day_pl <= -limits.allocated_capital * limits.max_daily_loss_pct / 100:
        store.activate_kill_switch("daily loss limit reached", activated_by="daily_loss")
        return _reject(intent, "max_daily_loss")
    if snapshot.account_mode != "paper" and not (live_enabled and config.allow_live):
        return _reject(intent, "live_not_enabled")
    if not reducing and store.consecutive_failures() >= limits.max_consecutive_failures:
        return _reject(intent, "safe_mode")
    if not snapshot.market_open:
        return _reject(intent, "market_closed")
    if not config.in_universe(intent.ticker):
        return _reject(intent, "outside_universe")
    if store.orders_sent_on(intent.trade_date) >= limits.max_orders_per_day:
        return _reject(intent, "max_orders_per_day")

    band = limits.price_band_pct / 100
    if abs(intent.limit_price - intent.reference_price) > intent.reference_price * band + 0.01:
        return _reject(intent, "outside_price_band")

    held = snapshot.position_qty(intent.ticker)
    if reducing:
        if intent.qty > held:
            return _reject(intent, "short_not_allowed")
        return GateResult(ok=True, intent=intent)

    # Exposure caps are valued at the reference price, like the sizing table;
    # cash must cover the worst fill, i.e. the limit price.
    position_cap = limits.allocated_capital * limits.max_position_pct / 100
    concentration_cap = snapshot.equity * limits.max_concentration_pct / 100
    max_value = min(position_cap, concentration_cap)
    qty = min(intent.qty, math.floor(max_value / intent.reference_price) - int(held))
    qty = min(qty, math.floor(snapshot.cash / intent.limit_price))
    if qty <= 0:
        reason = "insufficient_cash" if snapshot.cash < intent.limit_price else "position_limit"
        return _reject(intent, reason)

    # FR-033: new exposure without strong, corroborated evidence is cut or blocked.
    policy = config.evidence
    if apply_evidence and policy.enabled and (evidence is None or evidence.strength != "strong"):
        if policy.weak_action == "block":
            return _reject(intent, "weak_evidence")
        qty = math.floor(qty * policy.weak_fraction)
        if qty <= 0:
            return _reject(intent, "weak_evidence")
    return GateResult(ok=True, intent=intent.model_copy(update={"qty": qty}))
