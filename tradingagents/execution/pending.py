"""Work the approval queue: expire, then send approved intents after re-gating."""

from __future__ import annotations

import logging

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerPort
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.models import IntentState
from tradingagents.execution.runner import _submit
from tradingagents.execution.store import ExecutionStore

logger = logging.getLogger(__name__)

# Temporary conditions: an approved order waits for them to clear.
_RETRY_LATER = {"market_closed"}


def process_pending(store: ExecutionStore, broker: BrokerPort, config: ExecutionConfig,
                    audit: AuditLog, now: float, live_enabled: bool = False) -> list[str]:
    """One pass over the queue; returns a line per action for logs."""
    actions = []
    for intent in store.list_by_state(IntentState.PENDING_APPROVAL):
        if intent.expires_at is None or intent.expires_at > now:
            continue
        if intent.mode == "paper":
            ok, _ = store.decide(intent.intent_id, "approve", channel="expiry", actor="system")
            if ok:
                audit.append("approval", {"decision": "approve", "channel": "expiry", "actor": "system"},
                             intent_id=intent.intent_id)
                actions.append(f"{intent.ticker}: expired, auto-approved (paper)")
        elif store.transition(intent.intent_id, IntentState.PENDING_APPROVAL, IntentState.EXPIRED,
                              "approval expired"):
            audit.append("expired", {"mode": intent.mode}, intent_id=intent.intent_id)
            actions.append(f"{intent.ticker}: expired, cancelled (live)")

    approved = store.list_by_state(IntentState.APPROVED)
    if not approved:
        return actions
    snapshot = broker.snapshot()
    for intent in approved:
        result = evaluate(intent, snapshot, config, store, apply_evidence=False,
                          live_enabled=live_enabled)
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
        outcome = _submit(result.intent, broker, store, audit)
        actions.append(f"{intent.ticker}: {outcome.state.value if outcome.state else outcome.reason}")
        snapshot = broker.snapshot()
    return actions
