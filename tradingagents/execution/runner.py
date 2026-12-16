"""Deterministic execution, approval, protection, and submission paths."""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.approval import ApprovalPolicy, needs_approval
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerError, BrokerPort, BrokerUnknownResult
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.earnings import earnings_source
from tradingagents.execution.entry_lifecycle import configure_timeout
from tradingagents.execution.gate import GateResult, evaluate
from tradingagents.execution.liquidity import liquidity_source
from tradingagents.execution.models import (
    BrokerSnapshot,
    IntentState,
    OrderIntent,
    OrderSide,
)
from tradingagents.execution.risk import execution_snapshot
from tradingagents.execution.store import ExecutionStore
from tradingagents.execution.telemetry import record_gate_evidence
from tradingagents.portfolio import PortfolioContext, Position

logger = logging.getLogger(__name__)

_ALREADY_SENT = {IntentState.SUBMITTING, IntentState.SUBMITTED, IntentState.UNKNOWN}
_AWAITING = {
    IntentState.PENDING_APPROVAL,
    IntentState.APPROVED,
    IntentState.REJECTED,
    IntentState.EXPIRED,
}


@dataclass
class RunOutcome:
    intent: OrderIntent | None
    state: IntentState | None
    reason: str | None = None


def portfolio_from_snapshot(snapshot: BrokerSnapshot) -> PortfolioContext:
    """Build a portfolio context from the broker's current snapshot."""
    return PortfolioContext(
        cash=snapshot.cash,
        currency=snapshot.currency,
        positions=[Position(ticker=t, quantity=q) for t, q in snapshot.positions.items() if q],
    )


def _protection_capabilities(broker):
    capabilities = getattr(broker, "capabilities", None)
    return capabilities() if callable(capabilities) else None


def _maintain_protection(store, broker, config, audit, now=None, notify=None, locked=False):
    if config.protection is None or not config.protection.enabled:
        return None
    from tradingagents.execution.protection import protection_pass

    alert = getattr(notify, "alert", notify) if notify is not None else None
    return protection_pass(store, broker, config, audit, now=now, notify=alert, locked=locked)


def _gate_and_send(intent: OrderIntent, evidence: EvidenceSummary | None, config: ExecutionConfig,
                   broker: BrokerPort, store: ExecutionStore, audit: AuditLog,
                   approval: ApprovalPolicy | None, notify, now: Callable[[], float],
                   live_enabled: bool, live_authorization=None,
                   authorization_check: Callable[[], None] | None = None) -> RunOutcome:
    """Gate against a fresh book and send or queue; callers hold ``store.execution_lock()``."""
    # Another worker may have handled the same intent since the first check.
    existing = store.find_by_client_order_id(intent.client_order_id)
    if existing is not None and existing.state in _ALREADY_SENT:
        return RunOutcome(existing, existing.state, "already_submitted")
    if existing is not None and existing.state in _AWAITING:
        return RunOutcome(existing, existing.state, "already_pending")
    intent = intent.model_copy(update={
        "execution_date": datetime.fromtimestamp(
            now(), ZoneInfo(getattr(broker, "session_timezone", "America/New_York"))
        ).date().isoformat(),
    })
    protection_result = None
    if intent.side == OrderSide.BUY:
        protection_result = _maintain_protection(store, broker, config, audit, now=now(), notify=notify, locked=True)
    snapshot = execution_snapshot(broker, store)
    market_open_for = getattr(broker, "market_open_for", None)
    if callable(market_open_for):
        try:
            snapshot = snapshot.model_copy(update={"market_open": bool(market_open_for(intent))})
        except Exception:
            snapshot = snapshot.model_copy(update={"market_open": False})
    result = evaluate(intent, snapshot, config, store, evidence=evidence,
                      live_enabled=live_enabled,
                      protection_capabilities=_protection_capabilities(broker),
                      liquidity=liquidity_source(config),
                      earnings=earnings_source(config))
    if protection_result is not None and protection_result.blocked:
        result = GateResult(False, intent, "protection_blocked")
    record_gate_evidence(audit, intent, snapshot, config, store, result, "proposal")
    audit.append("gate", {"ok": result.ok, "reason": result.reason, "qty": result.intent.qty,
                          **({"liquidity": result.liquidity} if result.liquidity else {}),
                          **({"earnings": result.earnings} if result.earnings else {})},
                 intent_id=intent.intent_id)
    if not result.ok:
        if result.reason == "protection_exit_capability_unsupported" and approval is not None:
            required, why = needs_approval(result.intent, None, approval, config.limits)
            if required:
                # This preflight is not executable gate approval. Preserve every stop;
                # the worker must pass a fresh final gate after the human decides.
                audit.append("protection_exit_preflight", {"executable": False,
                    "reason": result.reason}, intent_id=intent.intent_id)
                return _queue(result.intent, why, approval, existing, store, audit, notify, now())
        rejected = result.intent.model_copy(update={"state": IntentState.REJECTED_BY_GATE,
                                                    "reason": result.reason})
        if existing is None:
            store.insert_intent(rejected)
        return RunOutcome(rejected, IntentState.REJECTED_BY_GATE, result.reason)

    gated = result.intent.model_copy(
        update={"evidence_strength": evidence.strength if evidence else None})
    if gated.mode == "live" and approval is None:
        approval = ApprovalPolicy()
    if approval is not None:
        required, why = needs_approval(gated, gated.evidence_strength, approval, config.limits)
        if required:
            if authorization_check is not None:
                authorization_check()
            return _queue(gated, why, approval, existing, store, audit, notify, now())

    if authorization_check is not None:
        authorization_check()
    if existing is None:
        store.insert_intent(gated)
    elif not store.reopen(gated, expected=existing.state):
        # Another run moved it meanwhile; never send from a stale read.
        current = store.get_intent(intent.intent_id)
        return RunOutcome(current, current.state if current else None, "already_submitted")
    return _submit(
        gated, broker, store, audit, config=config, live_enabled=live_enabled,
        approval=approval, live_authorization=live_authorization,
        authorization_check=authorization_check,
    )


def submit_prepared_intent(intent: OrderIntent, config: ExecutionConfig, broker: BrokerPort,
                           store: ExecutionStore, audit: AuditLog,
                           approval: ApprovalPolicy | None = None, notify=None,
                           now: Callable[[], float] = time.time,
                           live_enabled: bool = False, live_authorization=None,
                           authorization_check: Callable[[], None] | None = None,
                           lock_wait_callback: Callable[[float], None] | None = None) -> RunOutcome:
    """Acquire the shared lock and gate an already-built deterministic intent.

    This public entry protects callers that do not already own the execution
    lock. Existing lock owners must use ``_submit_prepared_intent_locked``.
    """
    configure_timeout(broker, config)
    lock = (
        store.execution_lock(on_wait=lock_wait_callback)
        if lock_wait_callback is not None else store.execution_lock()
    )
    with lock:
        return _submit_prepared_intent_locked(
            intent, config, broker, store, audit, approval, notify, now,
            live_enabled, live_authorization, configure=False,
            authorization_check=authorization_check,
        )


def _submit_prepared_intent_locked(
    intent: OrderIntent, config: ExecutionConfig, broker: BrokerPort,
    store: ExecutionStore, audit: AuditLog,
    approval: ApprovalPolicy | None = None, notify=None,
    now: Callable[[], float] = time.time,
    live_enabled: bool = False, live_authorization=None, *, configure: bool = True,
    authorization_check: Callable[[], None] | None = None,
) -> RunOutcome:
    """Use the final gate when the caller already owns ``execution_lock``."""
    if configure:
        configure_timeout(broker, config)
    return _gate_and_send(
        intent, None, config, broker, store, audit, approval, notify,
        now, live_enabled, live_authorization, authorization_check,
    )


def _queue(intent: OrderIntent, why: str, approval: ApprovalPolicy, existing: OrderIntent | None,
           store: ExecutionStore, audit: AuditLog, notify, now: float) -> RunOutcome:
    """Park a gated intent for a human decision, with its expiry and button nonce."""
    pending = intent.model_copy(update={
        "state": IntentState.PENDING_APPROVAL, "expires_at": now + approval.expiry_minutes * 60,
        "nonce": secrets.token_hex(4), "policy_hash": approval.hash(), "approval_reason": why,
    })
    if existing is None:
        store.insert_intent(pending)
    else:
        # A retried rejected/failed intent: rewrite its body, then move it to pending.
        store.replace_body(pending)
        if not store.transition(pending.intent_id, existing.state, IntentState.PENDING_APPROVAL):
            current = store.get_intent(pending.intent_id)
            return RunOutcome(current, current.state if current else None, "already_pending")
    audit.append("pending", {"reason": why, "expires_at": pending.expires_at, "qty": pending.qty,
                             "policy_hash": pending.policy_hash}, intent_id=pending.intent_id)
    if notify is not None:
        try:
            notify(pending, why)
        except Exception as exc:  # a failed notification never loses the pending order
            logger.warning("approval notification failed for %s: %s", pending.intent_id, exc)
    return RunOutcome(pending, IntentState.PENDING_APPROVAL, "pending_approval")


def _submit(intent: OrderIntent, broker: BrokerPort, store: ExecutionStore, audit: AuditLog,
            config: ExecutionConfig | None = None, *, live_enabled: bool = False,
            approval: ApprovalPolicy | None = None, live_authorization=None,
            authorization_check: Callable[[], None] | None = None) -> RunOutcome:
    policy = getattr(config, "protection", None)
    hook = getattr(broker, "confirmation_deadline", None)
    budget = (hook(policy.confirmation_timeout_seconds)
              if policy is not None and policy.enabled and callable(hook) else nullcontext())
    with budget:
        return _submit_with_budget(
            intent, broker, store, audit, config, live_enabled=live_enabled,
            approval=approval, live_authorization=live_authorization,
            authorization_check=authorization_check,
        )


def _submit_with_budget(
    intent, broker, store, audit, config, *, live_enabled=False, approval=None,
    live_authorization=None, authorization_check=None,
):
    if authorization_check is not None:
        authorization_check()
    policy = getattr(config, "protection", None)
    reason = None
    if intent.mode == "live":
        if config is None or not (live_enabled and config.allow_live):
            reason = "live_not_enabled"
        elif policy is None or not policy.enabled:
            reason = "protection_policy_required"
        elif not store.has_manual_approval(intent) and not (
            approval is not None
            and approval.allow_live_auto
            and approval.mode in {"auto", "rules"}
            and live_authorization is not None
            and live_authorization.policy_hash == approval.hash()
            and live_authorization.evaluation_fingerprint
        ):
            reason = "post_fill_live_approval_required"
    if (getattr(intent, "entry_protection_mode", None) == "post_fill"
            and (policy is None or not policy.enabled
                 or getattr(policy, "entry_protection_mode", "native_first_fill") != "post_fill")):
        reason = "post_fill_policy_changed"
    if (intent.exit_protection_mode in {"serial_ioc", "serial_cancel"}
            and (policy is None or not policy.enabled or policy.entry_protection_mode != "post_fill")):
        reason = "post_fill_exit_policy_changed"
    if reason is not None:
        store.transition(intent.intent_id, IntentState.PROPOSED, IntentState.REJECTED_BY_GATE, reason)
        audit.append("gate", {"ok": False, "reason": reason, "stage": "before_submission"},
                     intent_id=intent.intent_id)
        current = store.get_intent(intent.intent_id)
        return RunOutcome(current, current.state if current else None, reason)
    if (intent.side == OrderSide.SELL and policy is not None and policy.enabled
            and policy.entry_protection_mode == "post_fill"):
        from tradingagents.execution.post_fill_exit import submit_post_fill_exit
        result = submit_post_fill_exit(intent, broker, store, config, audit, live_enabled=live_enabled)
        # Cancellation, rejection and unknown acceptance all need immediate
        # observation/repair. Journal reservations keep uncertain shares occupied.
        try:
            _maintain_protection(store, broker, config, audit, locked=True)
        except Exception as exc:
            snapshot_key = getattr(broker, "account_key", None) or "*"
            store.set_protection_block(snapshot_key, intent.mode, "post_fill_exit_maintenance_failed")
            audit.append("protection_maintenance_failed", {"error": str(exc)}, intent_id=intent.intent_id)
        return RunOutcome(store.get_intent(intent.intent_id), result.state, result.reason)
    protected_buy = (config is not None and config.protection is not None
                     and config.protection.enabled and intent.side == OrderSide.BUY)
    post_fill = protected_buy and getattr(config.protection, "entry_protection_mode", "native_first_fill") == "post_fill"
    if protected_buy:
        caps = _protection_capabilities(broker)
        reason = None
        if post_fill:
            try:
                from tradingagents.execution.post_fill import prepare_post_fill
                intent = prepare_post_fill(intent, broker, store, config, audit, live_enabled=live_enabled)
                store.replace_body(intent)
            except (BrokerError, ValueError) as exc:
                reason = str(exc)
        else:
            reason = ("protection_capability_unsupported" if caps is None or not caps.first_fill_protected
                      else "protection_entry_lifecycle_unsupported")
        if reason is not None:
            if not store.transition(intent.intent_id, IntentState.PROPOSED, IntentState.REJECTED_BY_GATE, reason):
                current = store.get_intent(intent.intent_id)
                return RunOutcome(current, current.state if current else None, "already_submitted")
            audit.append("gate", {"ok": False, "reason": reason, "stage": "before_submission"},
                         intent_id=intent.intent_id)
            return RunOutcome(store.get_intent(intent.intent_id), IntentState.REJECTED_BY_GATE, reason)
    if authorization_check is not None:
        authorization_check()
    if not store.transition(intent.intent_id, IntentState.PROPOSED, IntentState.SUBMITTING):
        current = store.get_intent(intent.intent_id)
        return RunOutcome(current, current.state if current else None, "already_submitted")
    if post_fill:
        audit.append("submitting", {"version": 1, "client_order_id": intent.client_order_id,
                                   "entry_protection_mode": "post_fill"}, intent_id=intent.intent_id)
    try:
        # Preparation refuses any existing parent journal. A query outage must
        # not be mistaken for a definite submission refusal.
        try:
            order = broker.find_order(intent.client_order_id)
        except BrokerError as exc:
            if post_fill:
                raise BrokerUnknownResult(str(exc)) from exc
            raise
        if order is None:
            if getattr(intent, "order_type", "limit") == "market":
                submit_market = getattr(broker, "submit_market", None)
                if not callable(submit_market):
                    raise BrokerError("market_order_unsupported")
                order = submit_market(intent)
            else:
                order = broker.submit_limit(intent)
    except BrokerUnknownResult as exc:
        store.transition(intent.intent_id, IntentState.SUBMITTING, IntentState.UNKNOWN, str(exc))
        audit.append("unknown_result", {"error": str(exc)}, intent_id=intent.intent_id)
        try:
            order = broker.find_order(intent.client_order_id)
        except BrokerError:
            order = None
        if order is None:
            return RunOutcome(intent, IntentState.UNKNOWN, "unknown_result")
        store.transition(intent.intent_id, IntentState.UNKNOWN, IntentState.SUBMITTED)
    except (BrokerError, ValueError) as exc:
        if post_fill:
            from tradingagents.execution.post_fill import fail_post_fill
            fail_post_fill(store, intent, audit, str(exc))
        store.transition(intent.intent_id, IntentState.SUBMITTING, IntentState.FAILED, str(exc))
        store.record_failure()
        audit.append("failed", {"error": str(exc)}, intent_id=intent.intent_id)
        return RunOutcome(intent, IntentState.FAILED, "broker_error")
    else:
        store.transition(intent.intent_id, IntentState.SUBMITTING, IntentState.SUBMITTED)
    store.reset_failures()
    audit.append("submitted", {"order_id": order.id, "client_order_id": order.client_order_id,
                               "status": order.status}, intent_id=intent.intent_id)
    if post_fill:
        try:
            _maintain_protection(store, broker, config, audit, locked=True)
        except Exception as exc:
            # Acceptance is already durable; a repair failure cannot undo it.
            snapshot_key = getattr(broker, "account_key", None) or "*"
            store.set_protection_block(snapshot_key, intent.mode, "post_fill_maintenance_failed")
            audit.append("protection_maintenance_failed", {"error": str(exc)}, intent_id=intent.intent_id)
    return RunOutcome(store.get_intent(intent.intent_id), IntentState.SUBMITTED)
