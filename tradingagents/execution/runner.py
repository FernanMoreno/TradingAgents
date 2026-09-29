"""One execution pass for one ticker: analyze against the broker book, gate, submit, audit."""

from __future__ import annotations

import contextvars
import logging
import secrets
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from tradingagents.dataflows.stockstats_utils import ohlcv_scope
from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.approval import ApprovalPolicy, needs_approval
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerError, BrokerPort, BrokerUnknownResult
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.evaluation import config_tag
from tradingagents.execution.gate import evaluate
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import BrokerSnapshot, IntentState, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore
from tradingagents.execution.voting import summary, tally
from tradingagents.portfolio import PortfolioContext, Position

logger = logging.getLogger(__name__)

LEASE_TTL_SECONDS = 3600
# Concurrent tickers in one process: the fresh snapshot, the gate and the
# submit/queue step run one at a time, so daily and exposure limits always see
# every order already sent. The slow analysis stays outside. Across processes
# the lease does the same job.
_EXECUTION_LOCK = threading.Lock()
_ALREADY_SENT = {IntentState.SUBMITTING, IntentState.SUBMITTED, IntentState.UNKNOWN}
# Decided by a human or expiry: a rerun must not re-ask or override it.
_AWAITING = {IntentState.PENDING_APPROVAL, IntentState.APPROVED, IntentState.REJECTED,
             IntentState.EXPIRED}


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
               evidence_fn: Callable[[str, str, str], EvidenceSummary] | None = None,
               approval: ApprovalPolicy | None = None,
               notify: Callable[[OrderIntent, str], None] | None = None,
               now: Callable[[], float] = time.time, live_enabled: bool = False,
               hold_lease: bool = True, make_graph: Callable[[], object] | None = None,
               observer: Callable[[str | None], None] | None = None) -> RunOutcome:
    """``approval`` None sends gated intents directly (library use); the CLI
    always passes the operator's policy, which defaults to manual.

    ``hold_lease=False`` is for callers that already hold the lease for a whole
    universe run; the function then neither takes nor releases it.

    With ``config.vote_runs > 1`` the ticker is analyzed that many times and an
    order needs a majority (spec 026). ``make_graph`` builds one graph per extra
    run so the runs go in parallel; without it they run one after another.
    """
    if hold_lease and not store.acquire_lease(run_id, LEASE_TTL_SECONDS):
        return RunOutcome(None, None, "lease_held")
    try:
        # One price load per symbol for the analysis, reference price and evidence.
        with ohlcv_scope():
            return _analyze_and_send(graph, ticker, trade_date, config, broker, store, audit,
                                     run_id, reference_price, evidence_fn, approval, notify, now,
                                     live_enabled, make_graph, observer)
    finally:
        if hold_lease:
            store.release_lease(run_id)


def _audit_run(graph, ticker, audit) -> None:
    timing = getattr(graph, "last_llm_timings", None)
    if timing is not None:
        # Node names and numbers only; never prompt or response text.
        audit.append("llm_timings", {"ticker": ticker, "by_node": timing.summary()})
    fallbacks = getattr(graph, "last_structured_fallbacks", None)
    if fallbacks:
        audit.append("structured_fallbacks", {"ticker": ticker, "by_agent": dict(fallbacks)})


def _run_analyses(graph, make_graph, runs, ticker, trade_date, portfolio, audit,
                  observer=None) -> list[dict]:
    """``runs`` independent analyses: ``{"state", "seconds", "error"}`` each, in run order.

    With a factory every extra run gets its own graph (graphs keep per-run
    state) and all run at once, each in a context copied here so the run caches
    and config apply; the LLM limiter bounds the real load.
    """
    def one(g):
        started = time.perf_counter()
        audit.append("analysis_started", {"ticker": ticker})
        try:
            state, _signal = g.propagate(ticker, trade_date, portfolio=portfolio)
            result = {"state": state, "seconds": round(time.perf_counter() - started, 1), "error": None}
        except Exception as exc:  # a failed run is a missing vote, not a failed ticker
            logger.warning("analysis run failed for %s: %s", ticker, exc)
            result = {"state": None, "seconds": round(time.perf_counter() - started, 1),
                      "error": type(exc).__name__}
        finally:
            _audit_run(g, ticker, audit)
        if observer is not None:
            observer(result["error"])
        return result

    if make_graph is None:
        return [one(graph) for _ in range(runs)]
    graphs = [graph] + [make_graph() for _ in range(runs - 1)]
    contexts = [contextvars.copy_context() for _ in graphs]
    with ThreadPoolExecutor(max_workers=runs, thread_name_prefix="vote") as pool:
        futures = [pool.submit(ctx.run, one, g) for ctx, g in zip(contexts, graphs, strict=True)]
        return [f.result() for f in futures]


def _analyze_and_send(graph, ticker, trade_date, config, broker, store, audit, run_id,
                      reference_price, evidence_fn, approval, notify, now, live_enabled,
                      make_graph=None, observer=None) -> RunOutcome:
    # Stop before spending an analysis when nothing may be sent.
    if store.kill_switch().active:
        return RunOutcome(None, None, "kill_switch")
    before = broker.snapshot()
    portfolio = portfolio_from_snapshot(before)
    audit.append("equity", {"ticker": ticker, "equity": before.equity, "cash": before.cash,
                            "day_pl": before.day_pl})
    tag = config_tag(getattr(graph, "config", None), votes=config.vote_runs)

    if config.vote_runs == 1:
        audit.append("analysis_started", {"ticker": ticker})
        try:
            final_state, _signal = graph.propagate(ticker, trade_date, portfolio=portfolio)
        except Exception as exc:
            if observer is not None:
                observer(type(exc).__name__)
            raise
        finally:
            _audit_run(graph, ticker, audit)
        if observer is not None:
            observer(None)
        decision = final_state.get("final_decision_structured")
        if not decision:
            audit.append("decision", {"ticker": ticker, "trade_date": trade_date, "config_tag": tag,
                                      "result": "no_structured_decision"})
            return RunOutcome(None, None, "no_structured_decision")
        # Re-read the book: the analysis can take minutes.
        snapshot = broker.snapshot()
        intent = build_intent(decision, final_state.get("trader_proposal_structured"), ticker,
                              trade_date, run_id, config, snapshot, reference_price(ticker))
        if intent is None:
            audit.append("decision", {"ticker": ticker, "trade_date": trade_date, "config_tag": tag,
                                      "rating": decision.get("rating"), "result": "no_action"})
            return RunOutcome(None, None, "no_action")
    else:
        results = _run_analyses(graph, make_graph, config.vote_runs, ticker, trade_date,
                                portfolio, audit, observer)
        decisions = [(r["state"] or {}).get("final_decision_structured") for r in results]
        vote = tally([d.get("rating") if d else None for d in decisions], config.vote_quorum)
        audit.append("vote", {
            "ticker": ticker, "trade_date": trade_date, "config_tag": tag, "result": vote.result,
            "reason": vote.reason, "agreeing": vote.agreeing, "summary": summary(vote),
            "runs": [{"rating": d.get("rating") if d else None, "direction": direction,
                      "seconds": r["seconds"], "error": r["error"]}
                     for d, direction, r in zip(decisions, vote.directions, results, strict=True)],
        })
        if vote.result is None:
            return RunOutcome(None, None, vote.reason)
        if vote.result == "neutral":
            audit.append("decision", {"ticker": ticker, "trade_date": trade_date, "config_tag": tag,
                                      "rating": "Hold", "result": "no_action", "vote": summary(vote)})
            return RunOutcome(None, None, "no_action")
        # Re-read the book: the analyses can take minutes.
        snapshot = broker.snapshot()
        price = reference_price(ticker)
        candidates = [
            build_intent(d, (r["state"] or {}).get("trader_proposal_structured"), ticker,
                         trade_date, run_id, config, snapshot, price)
            for d, direction, r in zip(decisions, vote.directions, results, strict=True)
            if direction == vote.result
        ]
        candidates = [c for c in candidates if c is not None]
        if not candidates:
            audit.append("decision", {"ticker": ticker, "trade_date": trade_date, "config_tag": tag,
                                      "result": "no_action", "vote": summary(vote)})
            return RunOutcome(None, None, "no_action")
        # The most conservative agreeing run sets the size (FR-004).
        intent = min(candidates, key=lambda c: c.qty).model_copy(
            update={"vote_summary": summary(vote), "vote_agreement": vote.agreement})

    existing = store.find_by_client_order_id(intent.client_order_id)
    if existing is not None and existing.state in _ALREADY_SENT:
        return RunOutcome(existing, existing.state, "already_submitted")
    if existing is not None and existing.state in _AWAITING:
        return RunOutcome(existing, existing.state, "already_pending")

    audit.append("decision", {"ticker": ticker, "trade_date": trade_date, "config_tag": tag,
                              "rating": intent.rating, "qty": intent.qty,
                              "sizing_source": intent.sizing_source,
                              "vote": intent.vote_summary}, intent_id=intent.intent_id)
    evidence = _assess(evidence_fn, intent) if config.evidence.enabled else None
    if evidence is not None:
        audit.append("evidence", evidence.model_dump(), intent_id=intent.intent_id)
    with _EXECUTION_LOCK:
        return _gate_and_send(intent, evidence, config, broker, store, audit, approval, notify,
                              now, live_enabled)


def _gate_and_send(intent: OrderIntent, evidence: EvidenceSummary | None, config: ExecutionConfig,
                   broker: BrokerPort, store: ExecutionStore, audit: AuditLog,
                   approval: ApprovalPolicy | None, notify, now: Callable[[], float],
                   live_enabled: bool) -> RunOutcome:
    """Gate against a fresh book and send or queue; callers hold ``_EXECUTION_LOCK``."""
    # Another worker may have handled the same intent since the first check.
    existing = store.find_by_client_order_id(intent.client_order_id)
    if existing is not None and existing.state in _ALREADY_SENT:
        return RunOutcome(existing, existing.state, "already_submitted")
    if existing is not None and existing.state in _AWAITING:
        return RunOutcome(existing, existing.state, "already_pending")
    snapshot = broker.snapshot()
    result = evaluate(intent, snapshot, config, store, evidence=evidence,
                      live_enabled=live_enabled)
    audit.append("gate", {"ok": result.ok, "reason": result.reason, "qty": result.intent.qty},
                 intent_id=intent.intent_id)
    if not result.ok:
        rejected = result.intent.model_copy(update={"state": IntentState.REJECTED_BY_GATE,
                                                    "reason": result.reason})
        if existing is None:
            store.insert_intent(rejected)
        return RunOutcome(rejected, IntentState.REJECTED_BY_GATE, result.reason)

    gated = result.intent.model_copy(
        update={"evidence_strength": evidence.strength if evidence else None})
    if approval is not None:
        required, why = needs_approval(gated, gated.evidence_strength, approval, config.limits)
        if required:
            return _queue(gated, why, approval, existing, store, audit, notify, now())

    if existing is None:
        store.insert_intent(gated)
    elif not store.reopen(gated, expected=existing.state):
        # Another run moved it meanwhile; never send from a stale read.
        current = store.get_intent(intent.intent_id)
        return RunOutcome(current, current.state if current else None, "already_submitted")
    return _submit(gated, broker, store, audit)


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
