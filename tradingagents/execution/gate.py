"""Deterministic risk gate: nothing reaches the broker without passing here.

Checks run against the broker snapshot, never agent memory. Limits can only
shrink an order; any check that cannot be satisfied rejects it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import (
    BrokerSnapshot,
    OrderIntent,
    OrderSide,
    ProtectionCapabilities,
)
from tradingagents.execution.risk import risk_context
from tradingagents.execution.store import ExecutionStore


@dataclass
class GateResult:
    ok: bool
    intent: OrderIntent
    reason: str | None = None


def _reject(intent: OrderIntent, reason: str) -> GateResult:
    return GateResult(ok=False, intent=intent, reason=reason)


def _watch_block_reason(intent: OrderIntent, snapshot: BrokerSnapshot,
                        config: ExecutionConfig, store: ExecutionStore) -> str | None:
    policy = config.watch
    if (intent.side != OrderSide.BUY or policy is None or not policy.enabled
            or not snapshot.account_key):
        return None
    observed_at = snapshot.observed_at
    if observed_at is None:
        observed_at = datetime.now(ZoneInfo("America/New_York")).timestamp()
    try:
        session_date = datetime.fromtimestamp(observed_at, ZoneInfo("America/New_York")).date().isoformat()
        conditions = store.active_watch_conditions(snapshot.account_key, snapshot.account_mode,
                                                   session_date, intent.ticker)
    except (ValueError, TypeError, OSError, OverflowError):
        return "watch_condition_unavailable"
    if any(row["condition_key"].startswith("ticker_loss:") for row in conditions):
        return "watch_ticker_block"
    configured_market_conditions = {
        "market:spy_drop": policy.spy_drop_pct is not None,
        "market:vix_high": policy.vix_high is not None,
    }
    if any(configured_market_conditions.get(row["condition_key"], False) for row in conditions):
        return "watch_market_block"
    return None


def evaluate(intent: OrderIntent, snapshot: BrokerSnapshot, config: ExecutionConfig,
             store: ExecutionStore, evidence: EvidenceSummary | None = None,
             apply_evidence: bool = True, live_enabled: bool = False,
             protection_capabilities: ProtectionCapabilities | None = None) -> GateResult:
    """``evidence`` of None means it was not assessed, which counts as ``none``.

    A live account passes only when the caller confirmed live mode
    (``live_enabled``) and the config allows it; a paper account always may.

    ``apply_evidence=False`` re-checks an already-sized intent (after human
    approval) without cutting it a second time for weak evidence.
    """
    limits = config.limits
    reducing = intent.side == OrderSide.SELL

    protection = config.protection
    protected = protection is not None and protection.enabled
    post_fill = protected and getattr(protection, "entry_protection_mode", "native_first_fill") == "post_fill"

    if intent.exit_protection_mode in {"serial_ioc", "serial_cancel"} and not post_fill:
        return _reject(intent, "post_fill_exit_policy_changed")
    if store.kill_switch().active:
        return _reject(intent, "kill_switch")
    if snapshot.day_pl <= -limits.allocated_capital * limits.max_daily_loss_pct / 100:
        store.activate_kill_switch("daily loss limit reached", activated_by="daily_loss")
        return _reject(intent, "max_daily_loss")
    if snapshot.account_mode != "paper" and not (live_enabled and config.allow_live):
        return _reject(intent, "live_not_enabled")
    if snapshot.account_mode not in {"paper", "live"} or intent.mode != snapshot.account_mode:
        return _reject(intent, "account_mode_mismatch")
    watch_block = _watch_block_reason(intent, snapshot, config, store)
    if watch_block is not None:
        return _reject(intent, watch_block)
    if snapshot.account_mode != "paper" and not protected:
        return _reject(intent, "protection_policy_required")
    if not reducing:
        try:
            if not snapshot.account_key and store.has_post_fill_exits(snapshot.account_mode):
                return _reject(intent, "post_fill_exit_account_unknown")
            if any(row["state"] not in {"complete", "aborted"}
                   for row in store.list_post_fill_exits(snapshot.account_key, snapshot.account_mode)):
                return _reject(intent, "post_fill_exit_unresolved")
        except (ValueError, TypeError, KeyError):
            return _reject(intent, "post_fill_exit_journal_incomplete")
    if not protected and not reducing:
        try:
            if not snapshot.account_key and store.has_post_fills(snapshot.account_mode):
                return _reject(intent, "post_fill_account_unknown")
            post_fill_entries = store.list_post_fills(snapshot.account_key, snapshot.account_mode)
            if (any(row["state"] not in {"terminal", "failed"} for row in post_fill_entries)
                    or (post_fill_entries and store.protection_blocked(
                        snapshot.account_key, snapshot.account_mode))):
                return _reject(intent, "post_fill_unresolved")
        except (ValueError, TypeError, KeyError):
            return _reject(intent, "post_fill_journal_incomplete")
    if protected and not reducing:
        supported = (protection_capabilities is not None and
                     (protection_capabilities.position_stops if post_fill
                      else protection_capabilities.first_fill_protected))
        if not supported:
            return _reject(intent, "protection_capability_unsupported")
        if not snapshot.account_key or snapshot.open_orders is None or snapshot.position_values is None:
            return _reject(intent, "protection_data_incomplete")
        if store.protection_blocked(snapshot.account_key, snapshot.account_mode):
            return _reject(intent, "protection_blocked")

    if not reducing and store.consecutive_failures() >= limits.max_consecutive_failures:
        return _reject(intent, "safe_mode")
    if not snapshot.market_open:
        return _reject(intent, "market_closed")
    if not config.in_universe(intent.ticker):
        return _reject(intent, "outside_universe")
    if store.orders_sent_on(intent.execution_date or intent.trade_date) >= limits.max_orders_per_day:
        return _reject(intent, "max_orders_per_day")

    band = limits.price_band_pct / 100
    if abs(intent.limit_price - intent.reference_price) > intent.reference_price * band + 0.01:
        return _reject(intent, "outside_price_band")

    risk_snapshot = snapshot
    if post_fill and reducing:
        from tradingagents.execution.post_fill_exit import exit_preflight
        try:
            owned_stops = exit_preflight(intent, snapshot, config, store, protection_capabilities)
        except (ValueError, TypeError, KeyError) as exc:
            return _reject(intent, str(exc) or "post_fill_exit_preflight_failed")
        # Only proven local stop identities are excluded, and only for this
        # read-only gate. The coordinator must cancel/confirm before any send.
        risk_snapshot = snapshot.model_copy(update={"open_orders": [
            order for order in snapshot.open_orders if order.id not in owned_stops
        ]})
    risk = risk_context(risk_snapshot, intent.ticker, intent.reference_price)
    if not risk["orders_complete"] or (not reducing and not risk["complete"]):
        return _reject(intent, "risk_data_incomplete")
    held = risk["held_qty"]
    if reducing and intent.qty > held:
        return _reject(intent, "short_not_allowed")
    if protected and not post_fill and reducing and snapshot.account_key:
        managed = store.list_protections(snapshot.account_key, snapshot.account_mode)
        if any(row["ticker"] == intent.ticker and row.get("broker_order_id") and row["state"] != "terminal" for row in managed):
            # No proven atomic handoff exists: preserve the current stop and refuse.
            return _reject(intent, "protection_exit_capability_unsupported")

    if reducing:
        if intent.qty > held - risk["sell_qty"]:
            return _reject(intent, "short_not_allowed")
        if post_fill:
            exit_mode = "serial_ioc" if getattr(protection_capabilities, "ioc_limit_exit", False) else "serial_cancel"
            intent = intent.model_copy(update={"exit_protection_mode": exit_mode})
        return GateResult(ok=True, intent=intent)

    # Symbol quantities retain the reference-price sizing convention; cash and
    # aggregate allocation reserve each outstanding buy's worst limit fill.
    position_cap = limits.allocated_capital * limits.max_position_pct / 100
    concentration_cap = snapshot.equity * limits.max_concentration_pct / 100
    max_value = min(position_cap, concentration_cap)
    qty = min(intent.qty, math.floor(max_value / intent.reference_price - held - risk["buy_qty"]))
    qty = min(qty, math.floor(risk["available_cash"] / intent.limit_price))
    qty = min(qty, math.floor((limits.allocated_capital - risk["capital_used"]) / intent.limit_price))
    if qty <= 0:
        if risk["available_cash"] < intent.limit_price:
            reason = "insufficient_cash"
        elif limits.allocated_capital - risk["capital_used"] < intent.limit_price:
            reason = "allocated_capital_limit"
        else:
            reason = "position_limit"
        return _reject(intent, reason)

    # FR-033: new exposure without strong, corroborated evidence is cut or blocked.
    policy = config.evidence
    if apply_evidence and policy.enabled and (evidence is None or evidence.strength != "strong"):
        if policy.weak_action == "block":
            return _reject(intent, "weak_evidence")
        qty = math.floor(qty * policy.weak_fraction)
        if qty <= 0:
            return _reject(intent, "weak_evidence")
    if protected and not post_fill:
        # GTC entry remainders need durable expiry/recovery before this path can
        # be enabled. First-fill capability alone does not prove that lifecycle.
        return _reject(intent, "protection_entry_lifecycle_unsupported")
    return GateResult(ok=True, intent=intent.model_copy(update={"qty": qty}))
