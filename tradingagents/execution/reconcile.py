"""Recover uncertain submissions without ever issuing a second submission."""
from __future__ import annotations

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerPort
from tradingagents.execution.models import IntentState
from tradingagents.execution.store import ExecutionStore


def reconcile_uncertain(store: ExecutionStore, broker: BrokerPort, audit: AuditLog) -> int:
    """Look up SUBMITTING/UNKNOWN intents; absence does not prove non-submission.

    Call under execution_lock when coordinating with a sender. CAS transitions
    ensure concurrent recovery passes cannot duplicate a successful transition.
    """
    reconciled = 0
    for state in (IntentState.SUBMITTING, IntentState.UNKNOWN):
        for intent in store.list_by_state(state):
            try:
                order = broker.find_order(intent.client_order_id)
            except Exception as exc:
                audit.append("reconciliation", {"status": "error", "error": str(exc)},
                             intent_id=intent.intent_id)
                continue
            if order is None:
                audit.append("reconciliation", {"status": "absent", "state": state.value},
                             intent_id=intent.intent_id)
                continue
            if store.transition(intent.intent_id, state, IntentState.SUBMITTED):
                audit.append("reconciliation", {"status": "found", "order_id": order.id,
                                                 "from_state": state.value},
                             intent_id=intent.intent_id)
                reconciled += 1
    return reconciled
