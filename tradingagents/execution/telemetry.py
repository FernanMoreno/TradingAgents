"""Versioned inputs for sampled account risk and order-gate verification."""

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import GateResult
from tradingagents.execution.models import BrokerSnapshot, OrderIntent
from tradingagents.execution.store import ExecutionStore


def record_gate_evidence(audit: AuditLog, intent: OrderIntent, snapshot: BrokerSnapshot,
                         config: ExecutionConfig, store: ExecutionStore,
                         result: GateResult, stage: str) -> None:
    """Record the actual clipped order and historical inputs before any send."""
    audit.append("gate_evidence", {
        "version": 1, "stage": stage, "snapshot": snapshot.model_dump(mode="json"),
        "limits": config.limits.model_dump(mode="json"),
        "intent": result.intent.model_dump(mode="json"),
        "orders_sent_before": store.orders_sent_on(intent.execution_date or intent.trade_date),
        "consecutive_failures_before": store.consecutive_failures(),
        "ok": result.ok, "reason": result.reason,
    }, intent_id=intent.intent_id)
