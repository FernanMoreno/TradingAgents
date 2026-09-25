"""One execution pass for one ticker: analyze against the broker book, gate, submit, audit."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerError, BrokerPort, BrokerUnknownResult
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import BrokerSnapshot, IntentState, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore
from tradingagents.portfolio import PortfolioContext, Position

logger = logging.getLogger(__name__)

LEASE_TTL_SECONDS = 3600
_ALREADY_SENT = {IntentState.SUBMITTING, IntentState.SUBMITTED, IntentState.UNKNOWN}


@dataclass
class RunOutcome:
    intent: OrderIntent | None
    state: IntentState | None
    reason: str | None = None


def portfolio_from_snapshot(snapshot: BrokerSnapshot) -> PortfolioContext:
    """The book the agents reason about, taken from the broker, never from memory."""
    return PortfolioContext(
        cash=snapshot.cash, currency="USD",
        positions=[Position(ticker=t, quantity=q) for t, q in snapshot.positions.items() if q],
    )


def _assess(evidence_fn, intent: OrderIntent) -> EvidenceSummary | None:
    """Evidence only matters for new exposure; a failing assessment counts as none."""
    if evidence_fn is None or intent.side != OrderSide.BUY:
        return None
    try:
        return evidence_fn(intent.ticker, intent.trade_date, intent.side.value)
    except Exception as exc:  # a news vendor outage must not stop the run
        logger.warning("evidence assessment failed for %s: %s", intent.ticker, exc)
        return EvidenceSummary(ticker=intent.ticker, strength="none", reason=f"assessment_error: {exc}")


def run_ticker(graph, ticker: str, trade_date: str, config: ExecutionConfig, broker: BrokerPort,
               store: ExecutionStore, audit: AuditLog, run_id: str,
               reference_price: Callable[[str], float],
               evidence_fn: Callable[[str, str, str], EvidenceSummary] | None = None) -> RunOutcome:
    if not store.acquire_lease(run_id, LEASE_TTL_SECONDS):
        return RunOutcome(None, None, "lease_held")
    try:
        # Stop before spending an analysis when nothing may be sent.
        if store.kill_switch().active:
            return RunOutcome(None, None, "kill_switch")
        before = broker.snapshot()
        final_state, _signal = graph.propagate(ticker, trade_date, portfolio=portfolio_from_snapshot(before))
        decision = final_state.get("final_decision_structured")
        if not decision:
            audit.append("decision", {"ticker": ticker, "trade_date": trade_date,
                                      "result": "no_structured_decision"})
            return RunOutcome(None, None, "no_structured_decision")

        # Re-read the book: the analysis can take minutes.
        snapshot = broker.snapshot()
        intent = build_intent(decision, final_state.get("trader_proposal_structured"), ticker,
                              trade_date, run_id, config, snapshot, reference_price(ticker))
        if intent is None:
            audit.append("decision", {"ticker": ticker, "rating": decision.get("rating"),
                                      "result": "no_action"})
            return RunOutcome(None, None, "no_action")

        existing = store.find_by_client_order_id(intent.client_order_id)
        if existing is not None and existing.state in _ALREADY_SENT:
            return RunOutcome(existing, existing.state, "already_submitted")

        audit.append("decision", {"ticker": ticker, "rating": intent.rating, "qty": intent.qty,
                                  "sizing_source": intent.sizing_source}, intent_id=intent.intent_id)
        evidence = _assess(evidence_fn, intent) if config.evidence.enabled else None
        if evidence is not None:
            audit.append("evidence", evidence.model_dump(), intent_id=intent.intent_id)
        result = evaluate(intent, snapshot, config, store, evidence=evidence)
        audit.append("gate", {"ok": result.ok, "reason": result.reason, "qty": result.intent.qty},
                     intent_id=intent.intent_id)
        if not result.ok:
            rejected = result.intent.model_copy(update={"state": IntentState.REJECTED_BY_GATE,
                                                        "reason": result.reason})
            if existing is None:
                store.insert_intent(rejected)
            return RunOutcome(rejected, IntentState.REJECTED_BY_GATE, result.reason)

        if existing is None:
            store.insert_intent(result.intent)
        elif not store.reopen(result.intent, expected=existing.state):
            # Another run moved it meanwhile; never send from a stale read.
            current = store.get_intent(intent.intent_id)
            return RunOutcome(current, current.state if current else None, "already_submitted")
        return _submit(result.intent, broker, store, audit)
    finally:
        store.release_lease(run_id)


def _submit(intent: OrderIntent, broker: BrokerPort, store: ExecutionStore, audit: AuditLog) -> RunOutcome:
    if not store.transition(intent.intent_id, IntentState.PROPOSED, IntentState.SUBMITTING):
        current = store.get_intent(intent.intent_id)
        return RunOutcome(current, current.state if current else None, "already_submitted")
    try:
        order = broker.find_order(intent.client_order_id) or broker.submit_limit(intent)
    except BrokerUnknownResult as exc:
        store.transition(intent.intent_id, IntentState.SUBMITTING, IntentState.UNKNOWN, str(exc))
        audit.append("unknown_result", {"error": str(exc)}, intent_id=intent.intent_id)
        order = broker.find_order(intent.client_order_id)
        if order is None:
            return RunOutcome(intent, IntentState.UNKNOWN, "unknown_result")
        store.transition(intent.intent_id, IntentState.UNKNOWN, IntentState.SUBMITTED)
    except (BrokerError, ValueError) as exc:
        store.transition(intent.intent_id, IntentState.SUBMITTING, IntentState.FAILED, str(exc))
        store.record_failure()
        audit.append("failed", {"error": str(exc)}, intent_id=intent.intent_id)
        return RunOutcome(intent, IntentState.FAILED, "broker_error")
    else:
        store.transition(intent.intent_id, IntentState.SUBMITTING, IntentState.SUBMITTED)
    store.reset_failures()
    audit.append("submitted", {"order_id": order.id, "client_order_id": order.client_order_id,
                               "status": order.status}, intent_id=intent.intent_id)
    return RunOutcome(store.get_intent(intent.intent_id), IntentState.SUBMITTED)
