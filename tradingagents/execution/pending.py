"""Work the approval queue: expire, then send approved intents after re-gating."""

from __future__ import annotations

import logging
from contextlib import ExitStack

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerPort
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.earnings import earnings_source
from tradingagents.execution.entry_lifecycle import configure_timeout
from tradingagents.execution.gate import GateResult, evaluate
from tradingagents.execution.liquidity import liquidity_source
from tradingagents.execution.models import IntentState, OrderSide
from tradingagents.execution.reconcile import reconcile_uncertain
from tradingagents.execution.risk import execution_snapshot
from tradingagents.execution.runner import _maintain_protection, _protection_capabilities, _submit
from tradingagents.execution.session_clock import session_date
from tradingagents.execution.store import ExecutionStore
from tradingagents.execution.telemetry import record_gate_evidence

logger = logging.getLogger(__name__)

# Temporary conditions: an approved order waits for them to clear.
_RETRY_LATER = {"market_closed"}


def process_pending(store: ExecutionStore, broker: BrokerPort, config: ExecutionConfig,
                    audit: AuditLog, now: float, live_enabled: bool = False,
                    maintain: bool = True, deadline=None, monotonic=None,
                    include_shadow: bool = False, shadow_account_key: str | None = None) -> list[str]:
    """One pass over the queue; returns a line per action for logs."""
    configure_timeout(broker, config)
    actions = []

    def selected(intent):
        is_shadow = intent.origin == "shadow_agent"
        if is_shadow != include_shadow:
            return False
        if not is_shadow or shadow_account_key is None:
            return True
        mandate = store.get_agent_mandate(intent.mandate_id) if intent.mandate_id else None
        return mandate is not None and mandate.account_scope == shadow_account_key

    for intent in filter(selected, store.list_by_state(IntentState.PENDING_APPROVAL)):
        if deadline is not None and monotonic is not None and monotonic() >= deadline:
            break
        if intent.expires_at is None or intent.expires_at > now:
            continue
        if intent.mode == "paper" and intent.origin != "shadow_agent":
            ok, _ = store.decide(intent.intent_id, "approve", channel="expiry", actor="system")
            if ok:
                audit.append("approval", {"decision": "approve", "channel": "expiry", "actor": "system"},
                             intent_id=intent.intent_id)
                actions.append(f"{intent.ticker}: expired, auto-approved (paper)")
        elif store.transition(intent.intent_id, IntentState.PENDING_APPROVAL, IntentState.EXPIRED,
                              "approval expired"):
            audit.append("expired", {"mode": intent.mode}, intent_id=intent.intent_id)
            actions.append(f"{intent.ticker}: expired, cancelled (live)")

    lock_stack = ExitStack()
    lock_timeout = None
    if deadline is not None and monotonic is not None:
        lock_timeout = max(0.0, deadline - monotonic())
        if lock_timeout <= 0:
            audit.append("queue_pass_skipped", {
                "reason": "execution_deadline_reached", "observed_at": now,
            })
            return actions
    try:
        if lock_timeout is None:
            lock_stack.enter_context(store.execution_lock())
        else:
            lock_stack.enter_context(store.execution_lock(timeout=lock_timeout))
    except TimeoutError:
        audit.append("queue_pass_skipped", {
            "reason": "execution_lock_busy", "observed_at": now,
            "lock_timeout_seconds": lock_timeout,
        })
        return actions

    with lock_stack:
        protection_result = None
        if maintain:
            protection_result = _maintain_protection(store, broker, config, audit, now=now, locked=True)
        reconcile_uncertain(store, broker, audit)
        approved = list(filter(selected, store.list_by_state(IntentState.APPROVED)))
        if not approved:
            return actions
        for candidate in approved:
            if deadline is not None and monotonic is not None and monotonic() >= deadline:
                break
            intent = store.get_intent(candidate.intent_id)
            if intent is None or intent.state != IntentState.APPROVED:
                continue
            if intent.side == OrderSide.BUY:
                fresh_protection = _maintain_protection(store, broker, config, audit, now=now, locked=True)
                if protection_result is None or not protection_result.blocked:
                    protection_result = fresh_protection
            snapshot = execution_snapshot(broker, store)
            intent = intent.model_copy(update={
                "execution_date": session_date(now, snapshot.session_timezone),
            })
            market_open_for = getattr(broker, "market_open_for", None)
            if callable(market_open_for):
                try:
                    snapshot = snapshot.model_copy(
                        update={"market_open": bool(market_open_for(intent))},
                    )
                except Exception:
                    snapshot = snapshot.model_copy(update={"market_open": False})
            result = evaluate(intent, snapshot, config, store, apply_evidence=False,
                              live_enabled=live_enabled,
                              protection_capabilities=_protection_capabilities(broker),
                              liquidity=liquidity_source(config),
                              earnings=earnings_source(config))
            if intent.side == OrderSide.BUY and protection_result is not None and protection_result.blocked:
                result = GateResult(False, intent, "protection_blocked")
            if (config.protection is not None and config.protection.enabled
                    and config.protection.entry_protection_mode == "post_fill"):
                # A fresh approved gate must not overwrite the proposal's account
                # and order scope before checking what the human actually approved.
                from tradingagents.execution.post_fill import validate_post_fill_approval_scope
                try:
                    validate_post_fill_approval_scope(candidate, snapshot, audit)
                except ValueError as exc:
                    result = GateResult(False, intent, str(exc))
                if result.ok and result.intent.qty != intent.qty:
                    result = GateResult(False, intent, "post_fill_authorized_quantity_changed")
            record_gate_evidence(audit, intent, snapshot, config, store, result, "approved")
            if not result.ok:
                if result.reason in _RETRY_LATER:
                    continue
                store.transition(intent.intent_id, IntentState.APPROVED, IntentState.REJECTED_BY_GATE,
                                 result.reason)
                audit.append("gate", {"ok": False, "reason": result.reason, "stage": "after_approval"},
                             intent_id=intent.intent_id)
                actions.append(f"{intent.ticker}: approved but blocked ({result.reason})")
                continue
            if not store.reopen(result.intent, expected=IntentState.APPROVED):
                continue  # another process took it
            outcome = _submit(result.intent, broker, store, audit, config=config, live_enabled=live_enabled)
            actions.append(f"{intent.ticker}: {outcome.state.value if outcome.state else outcome.reason}")
        return actions
