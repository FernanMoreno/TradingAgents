"""Deterministic risk gate: nothing reaches the broker without passing here.

Checks run against the broker snapshot, never agent memory. Limits can only
shrink an order; any check that cannot be satisfied rejects it.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.earnings import assess
from tradingagents.execution.models import (
    BrokerSnapshot,
    OrderIntent,
    OrderSide,
    ProtectionCapabilities,
)
from tradingagents.execution.risk import currency_exposure, currency_of, group_value, risk_context
from tradingagents.execution.session_clock import session_date
from tradingagents.execution.store import ExecutionStore


@dataclass
class GateResult:
    ok: bool
    intent: OrderIntent
    reason: str | None = None
    liquidity: dict | None = None  # {adv, pct, window_days} when the ADV limit was checked
    earnings: dict | None = None  # {status, date, source, ...} when the blackout was checked


def _reject(intent: OrderIntent, reason: str, earnings: dict | None = None) -> GateResult:
    return GateResult(ok=False, intent=intent, reason=reason, earnings=earnings)


def _drawdown_block_reason(intent: OrderIntent, snapshot: BrokerSnapshot,
                           config: ExecutionConfig, store: ExecutionStore,
                           *, persist_observation: bool = True) -> str | None:
    """Halt new buys once equity is ``max_drawdown_pct`` below its recorded peak.

    The halt is persistent (cleared only by the operator reset) and never blocks
    a sell. It does not use the kill switch, which would also block sells.
    """
    limit = config.limits.max_drawdown_pct
    if limit is None:
        return None
    reducing = intent.side == OrderSide.SELL
    if not snapshot.account_key:
        return None if reducing else "max_drawdown_unverifiable"
    if persist_observation:
        state = store.observe_equity(snapshot.account_key, snapshot.account_mode, snapshot.equity, limit)
    else:
        state = store.drawdown_state(snapshot.account_key, snapshot.account_mode)
        if state is None:
            return None if reducing else "max_drawdown_unverifiable"
        if not isinstance(snapshot.equity, (int, float)) or not math.isfinite(snapshot.equity):
            return None if reducing else "max_drawdown_unverifiable"
        projected = max(0.0, (state.peak - snapshot.equity) / state.peak * 100)
        state = state.model_copy(update={
            "equity": float(snapshot.equity),
            "drawdown_pct": projected,
            "halted": state.halted or projected >= limit,
            "newly_halted": False,
        })
    if persist_observation and state.newly_halted:
        AuditLog(store).append("drawdown_halt", {
            "account_key": snapshot.account_key, "mode": snapshot.account_mode,
            "peak": state.peak, "equity": state.equity,
            "drawdown_pct": state.drawdown_pct, "limit_pct": limit,
        }, intent_id=intent.intent_id)
    if reducing:
        return None
    if not state.usable:
        return "max_drawdown_unverifiable"
    return "max_drawdown" if state.halted else None


def _group_cut(intent: OrderIntent, snapshot: BrokerSnapshot, config: ExecutionConfig,
               qty: int) -> tuple[str | None, int]:
    """Keep a correlated group within its cap (spec 044): a (reject reason, quantity) pair."""
    cap_pct = config.limits.max_group_pct
    group = config.group_of(intent.ticker) if cap_pct is not None else None
    if group is None:
        return None, qty
    current = group_value(snapshot, config.groups[group])
    if current is None:
        return "risk_data_incomplete", qty
    room = config.limits.allocated_capital * cap_pct / 100 - current
    qty = min(qty, math.floor(room / intent.limit_price))
    return ("group_limit", qty) if qty <= 0 else (None, qty)


def _currency_cut(intent: OrderIntent, snapshot: BrokerSnapshot, config: ExecutionConfig,
                  qty: int) -> tuple[str | None, int]:
    """Keep one non-base currency within its cap (spec 047): a (reject reason, quantity) pair."""
    cap_pct = config.limits.max_currency_pct
    if cap_pct is None:
        return None, qty
    currency = currency_of(snapshot, config.currencies, intent.ticker)
    if currency is None:
        return "risk_data_incomplete", qty
    if currency == (snapshot.currency or "").strip().upper():
        return None, qty  # the account's own currency carries no FX risk
    exposure = currency_exposure(snapshot, config.currencies)
    if exposure is None:
        return "risk_data_incomplete", qty
    room = config.limits.allocated_capital * cap_pct / 100 - exposure.get(currency, 0.0)
    qty = min(qty, math.floor(room / intent.limit_price))
    return ("currency_limit", qty) if qty <= 0 else (None, qty)


def _adv_cut(intent: OrderIntent, config: ExecutionConfig, qty: int,
             liquidity) -> tuple[str | None, int, dict | None]:
    """Keep a buy within a share of average daily volume (spec 045); fail closed without data."""
    pct = config.limits.max_adv_participation_pct
    if pct is None:
        return None, qty, None
    window = config.limits.adv_window_days
    adv = None
    if liquidity is not None:
        try:
            adv = liquidity.adv(intent.ticker, intent.trade_date, window)
        except Exception:
            adv = None
    if not isinstance(adv, (int, float)) or isinstance(adv, bool) or not math.isfinite(adv) or adv <= 0:
        return "liquidity_data_unavailable", qty, None
    qty = min(qty, math.floor(adv * pct / 100))
    detail = {"adv": adv, "pct": pct, "window_days": window}
    return ("adv_limit", qty, detail) if qty <= 0 else (None, qty, detail)


def _earnings_cut(intent: OrderIntent, config: ExecutionConfig, qty: int,
                  earnings) -> tuple[str | None, int, dict | None]:
    """Block or halve a buy near a release (spec 046). Unknown dates never block."""
    policy = config.earnings_blackout
    if policy is None:
        return None, qty, None
    info = None
    if earnings is not None:
        try:
            info = earnings.lookup(intent.ticker, intent.trade_date, policy.days_before)
        except Exception:
            info = None
    detail = assess(info, intent.trade_date, policy)
    if detail["status"] != "inside":
        return None, qty, detail
    if policy.action == "block":
        return "earnings_blackout", qty, detail
    qty = math.floor(qty * policy.fraction)
    return ("earnings_blackout", qty, detail) if qty <= 0 else (None, qty, detail)


def _watch_block_reason(intent: OrderIntent, snapshot: BrokerSnapshot,
                        config: ExecutionConfig, store: ExecutionStore) -> str | None:
    policy = config.watch
    if (intent.side != OrderSide.BUY or policy is None or not policy.enabled
            or not snapshot.account_key):
        return None
    observed_at = snapshot.observed_at
    if observed_at is None:
        observed_at = time.time()
    try:
        session = session_date(observed_at, snapshot.session_timezone)
        conditions = store.active_watch_conditions(snapshot.account_key, snapshot.account_mode,
                                                   session, intent.ticker)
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
             protection_capabilities: ProtectionCapabilities | None = None,
             liquidity=None, earnings=None,
             persist_drawdown_observation: bool = True) -> GateResult:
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
    if intent.origin in {"agent", "shadow_agent"}:
        account_scope = snapshot.account_key
        if not isinstance(account_scope, str) or not account_scope:
            return _reject(intent, "mandate_account_scope_unavailable")
        mandate = store.active_agent_mandate(account_scope, snapshot.account_mode)
        if mandate is None or mandate.mandate_id != intent.mandate_id:
            return _reject(intent, "active_mandate_unavailable")
        if mandate.revision != intent.mandate_revision:
            return _reject(intent, "mandate_revision_changed")
        if not intent.instrument_isin or not intent.exchange_id or (
            intent.instrument_isin, intent.exchange_id
        ) not in {(item.isin, item.exchange_id) for item in mandate.universe}:
            return _reject(intent, "listing_outside_mandate")
        if mandate.tier == "analyze":
            return _reject(intent, "agent_tier_does_not_permit_order_requests")
    if snapshot.account_mode != "paper" and not (live_enabled and config.allow_live):
        return _reject(intent, "live_not_enabled")
    if snapshot.account_mode not in {"paper", "live"} or intent.mode != snapshot.account_mode:
        return _reject(intent, "account_mode_mismatch")
    drawdown_block = _drawdown_block_reason(
        intent, snapshot, config, store,
        persist_observation=persist_drawdown_observation,
    )
    if drawdown_block is not None:
        return _reject(intent, drawdown_block)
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

    group_reason, qty = _group_cut(intent, snapshot, config, qty)
    if group_reason is not None:
        return _reject(intent, group_reason)
    currency_reason, qty = _currency_cut(intent, snapshot, config, qty)
    if currency_reason is not None:
        return _reject(intent, currency_reason)
    adv_reason, qty, liquidity_detail = _adv_cut(intent, config, qty, liquidity)
    if adv_reason is not None:
        return _reject(intent, adv_reason)
    earnings_reason, qty, earnings_detail = _earnings_cut(intent, config, qty, earnings)
    if earnings_reason is not None:
        return _reject(intent, earnings_reason, earnings_detail)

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
    return GateResult(ok=True, intent=intent.model_copy(update={"qty": qty}), liquidity=liquidity_detail,
                      earnings=earnings_detail)
