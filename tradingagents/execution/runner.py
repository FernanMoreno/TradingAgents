"""One execution pass for one ticker: analyze against the broker book, gate, submit, audit."""

from __future__ import annotations

import contextvars
import logging
import secrets
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from tradingagents.dataflows.stockstats_utils import ohlcv_scope
from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.approval import ApprovalPolicy, needs_approval
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerError, BrokerPort, BrokerUnknownResult
from tradingagents.execution.budget import QUOTA_ERROR
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.entry_lifecycle import configure_timeout
from tradingagents.execution.evaluation import config_tag
from tradingagents.execution.gate import GateResult, evaluate
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import (
    BrokerSnapshot,
    IntentState,
    OrderIntent,
    OrderSide,
)
from tradingagents.execution.reconcile import reconcile_uncertain
from tradingagents.execution.risk import execution_snapshot
from tradingagents.execution.store import ExecutionStore
from tradingagents.execution.telemetry import record_gate_evidence
from tradingagents.execution.voting import summary, tally
from tradingagents.portfolio import PortfolioContext, Position

logger = logging.getLogger(__name__)

LEASE_TTL_SECONDS = 3600
# The store's cross-process mutex protects fresh snapshot, gate and submission.
# Slow analysis remains outside; a separate renewable lease owns the universe run.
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
        cash=snapshot.cash, currency=snapshot.currency,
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
               observer: Callable[[str | None], None] | None = None,
               analysis_stop: Callable[[], bool] | None = None,
               origin: str = "daily", job_id: str | None = None) -> RunOutcome:
    """``approval`` None sends gated intents directly (library use); the CLI
    always passes the operator's policy, which defaults to manual.

    ``hold_lease=False`` is for callers that already hold the lease for a whole
    universe run; the function then neither takes nor releases it.

    With ``config.vote_runs > 1`` the ticker is analyzed that many times and an
    order needs a majority (spec 026). ``make_graph`` builds one graph per extra
    run so the runs go in parallel; without it they run one after another.
    """
    if origin not in {"daily", "event"}:
        raise ValueError("analysis origin must be daily or event")
    if origin == "event" and (not isinstance(job_id, str) or not job_id.strip()):
        raise ValueError("event analysis requires a reanalysis job identity")
    if origin == "daily" and job_id is not None:
        raise ValueError("daily analysis cannot carry an event job identity")
    configure_timeout(broker, config)
    lease = store.run_lease(run_id, LEASE_TTL_SECONDS) if hold_lease else nullcontext(True)
    with lease as acquired:
        if not acquired:
            return RunOutcome(None, None, "lease_held")
        # One price load per symbol for the analysis, reference price and evidence.
        with ohlcv_scope():
            outcome = _analyze_and_send(
                graph, ticker, trade_date, config, broker, store, audit,
                run_id, reference_price, evidence_fn, approval, notify, now,
                live_enabled, make_graph, observer, analysis_stop, origin, job_id,
            )
        if origin == "event":
            audit.append("ticker_run_finished", {
                "ticker": ticker, "trade_date": trade_date, "run_id": run_id,
                "origin": origin, "job_id": job_id,
                "result": outcome.reason or (outcome.state.value if outcome.state else "no_action"),
            }, intent_id=outcome.intent.intent_id if outcome.intent else None)
        return outcome


def _audit_fallbacks(graph, ticker, audit) -> None:
    fallbacks = getattr(graph, "last_structured_fallbacks", None)
    if fallbacks:
        audit.append("structured_fallbacks", {"ticker": ticker, "by_agent": dict(fallbacks)})


def _audit_run(graph, ticker, trade_date, run_id, execution_run_id, tag, elapsed_seconds, audit) -> None:
    timing = getattr(graph, "last_llm_timings", None)
    if timing is not None:
        # Node names and numbers only; never prompt or response text.
        audit.append("llm_timings", {
            "ticker": ticker, "trade_date": trade_date, "run_id": run_id,
            "execution_run_id": execution_run_id, "config_tag": tag,
            "elapsed_seconds": round(max(0.0, elapsed_seconds), 3),
            "analysis_runs": 1, "timing_runs": 1,
            "by_node": timing.summary(),
        })
    _audit_fallbacks(graph, ticker, audit)


def _audit_vote_timings(ticker, trade_date, run_id, tag, elapsed_seconds, results, audit) -> None:
    summaries = [result["timing_summary"] for result in results
                 if isinstance(result.get("timing_summary"), dict)]
    if not summaries:
        return
    by_node = {}
    for node_summary in summaries:
        for name, metrics in node_summary.items():
            entry = by_node.setdefault(name, {"calls": 0, "seconds": 0.0,
                                              "input_tokens": 0, "output_tokens": 0,
                                              "input_usage_calls": 0, "output_usage_calls": 0,
                                              "error_calls": 0,
                                              "input_usage_complete": True,
                                              "output_usage_complete": True})
            for field in ("calls", "input_usage_calls", "output_usage_calls", "error_calls"):
                entry[field] += metrics.get(field, 0)
            for field in ("seconds", "input_tokens", "output_tokens"):
                entry[field] += metrics.get(field, 0)
            entry["input_usage_complete"] &= metrics.get("input_usage_complete") is True
            entry["output_usage_complete"] &= metrics.get("output_usage_complete") is True
    all_timing_runs_present = len(summaries) == len(results)
    for entry in by_node.values():
        entry["input_usage_complete"] = (all_timing_runs_present and entry["calls"] > 0
                                          and entry["input_usage_calls"] == entry["calls"]
                                          and entry["input_usage_complete"])
        entry["output_usage_complete"] = (all_timing_runs_present and entry["calls"] > 0
                                           and entry["output_usage_calls"] == entry["calls"]
                                           and entry["output_usage_complete"])
    audit.append("llm_timings", {
        "ticker": ticker, "trade_date": trade_date, "run_id": run_id,
        "execution_run_id": run_id, "config_tag": tag,
        "elapsed_seconds": round(max(0.0, elapsed_seconds), 3),
        "analysis_runs": len(results), "timing_runs": len(summaries), "by_node": by_node,
    })


def _close_graph(graph) -> None:
    close = getattr(graph, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            logger.exception("could not close an analysis graph")


@contextmanager
def _vote_scope(graph, identity: str):
    configure = getattr(graph, "configure_run_identity", None)
    if not callable(configure):
        yield
        return
    previous = (getattr(graph, "_run_identity", None),
                getattr(graph, "_record_run_decision", True),
                getattr(graph, "_resolve_run_pending", True))
    configure(identity, record_decision=False, resolve_pending=False)
    try:
        yield
    finally:
        configure(previous[0], record_decision=previous[1], resolve_pending=previous[2])


def _record_consensus(graph, ticker, trade_date, state, vote) -> None:
    record = getattr(graph, "record_decision", None)
    if callable(record):
        state = dict(state)
        rating = state["final_decision_structured"]["rating"]
        state["final_trade_decision"] = (
            f"Vote: {summary(vote)}\n" + str(state.get("final_trade_decision") or "")
            + f"\nRating: {rating}")
        record(ticker, trade_date, state)


def _run_analyses(graph, make_graph, runs, ticker, trade_date, portfolio, audit,
                  observer=None, run_id="", analysis_stop=None,
                  origin="daily", job_id=None, tag="") -> list[dict]:
    """Independent analyses with terminal quota handling and separate persistence."""
    stopped = threading.Event()

    def one(g, index):
        if stopped.is_set() or (analysis_stop is not None and analysis_stop()):
            return {"state": None, "seconds": 0.0, "error": QUOTA_ERROR, "skipped": True}
        with _vote_scope(g, f"{run_id}-vote-{index}"):
            audit.append("analysis_started", {
                "ticker": ticker, "vote": index, "run_id": run_id,
                "origin": origin, "job_id": job_id,
            })
            started = time.perf_counter()
            try:
                state, _signal = g.propagate(ticker, trade_date, portfolio=portfolio)
                result = {"state": state, "seconds": round(time.perf_counter() - started, 1), "error": None}
            except Exception as exc:
                error = type(exc).__name__
                if error == QUOTA_ERROR:
                    stopped.set()
                logger.warning("analysis run failed for %s: %s", ticker, exc)
                result = {"state": None, "seconds": round(time.perf_counter() - started, 1), "error": error}
            finally:
                timing = getattr(g, "last_llm_timings", None)
                result["timing_summary"] = timing.summary() if timing is not None else None
                _audit_fallbacks(g, ticker, audit)
            if observer is not None:
                observer(result["error"])
            return result

    # Settle once, before parallel votes; individual votes must not rewrite shared memory.
    settle = getattr(graph, "settle_pending", None)
    if (callable(settle) and getattr(graph, "config", {}).get("resolve_pending_on_run", True)
            and getattr(graph, "_resolve_run_pending", True)):
        settle(ticker)
    started = time.perf_counter()
    if make_graph is None:
        results = [one(graph, index) for index in range(runs)]
    else:
        graphs = [graph]
        try:
            for _ in range(runs - 1):
                graphs.append(make_graph())
            contexts = [contextvars.copy_context() for _ in graphs]
            with ThreadPoolExecutor(max_workers=runs, thread_name_prefix="vote") as pool:
                futures = [pool.submit(ctx.run, one, g, index)
                           for index, (ctx, g) in enumerate(zip(contexts, graphs, strict=True))]
                results = [future.result() for future in futures]
        finally:
            for extra in graphs[1:]:
                _close_graph(extra)
    _audit_vote_timings(ticker, trade_date, run_id, tag, time.perf_counter() - started, results, audit)
    return results


def _analyze_and_send(graph, ticker, trade_date, config, broker, store, audit, run_id,
                      reference_price, evidence_fn, approval, notify, now, live_enabled,
                      make_graph=None, observer=None, analysis_stop=None,
                      origin="daily", job_id=None) -> RunOutcome:
    # Protection maintenance continues even while discretionary execution is stopped.
    _maintain_protection(store, broker, config, audit, now=now(), notify=notify)
    if store.kill_switch().active:
        return RunOutcome(None, None, "kill_switch")
    with store.execution_lock():
        reconcile_uncertain(store, broker, audit)
        before = execution_snapshot(broker, store)
    portfolio = portfolio_from_snapshot(before)
    audit.append("equity", {
        "version": 1, "ticker": ticker, "trade_date": trade_date, "run_id": run_id,
        "origin": origin, "job_id": job_id,
        "account_mode": before.account_mode, "equity": before.equity, "cash": before.cash,
        "day_pl": before.day_pl, "snapshot": before.model_dump(mode="json"),
        "limits": config.limits.model_dump(mode="json"),
    })
    tag = config_tag(getattr(graph, "config", None), votes=config.vote_runs)
    provenance = {"run_id": run_id, "account_mode": before.account_mode,
                  "origin": origin, "job_id": job_id}

    if config.vote_runs == 1:
        if analysis_stop is not None and analysis_stop():
            return RunOutcome(None, None, "quota")
        audit.append("analysis_started", {
            "ticker": ticker, "run_id": run_id, "origin": origin, "job_id": job_id,
        })
        analysis_started = time.perf_counter()
        try:
            final_state, _signal = graph.propagate(ticker, trade_date, portfolio=portfolio)
        except Exception as exc:
            if observer is not None:
                observer(type(exc).__name__)
            raise
        finally:
            _audit_run(graph, ticker, trade_date, run_id, run_id, tag,
                       time.perf_counter() - analysis_started, audit)
        if observer is not None:
            observer(None)
        decision = final_state.get("final_decision_structured")
        if not decision:
            audit.append("decision", {**provenance, "ticker": ticker, "trade_date": trade_date, "config_tag": tag,
                                      "result": "no_structured_decision"})
            return RunOutcome(None, None, "no_structured_decision")
        # Re-read the book: the analysis can take minutes.
        snapshot = broker.snapshot()
        intent = build_intent(decision, final_state.get("trader_proposal_structured"), ticker,
                              trade_date, run_id, config, snapshot, reference_price(ticker))
        if intent is None:
            audit.append("decision", {**provenance, "ticker": ticker, "trade_date": trade_date, "config_tag": tag,
                                      "rating": decision.get("rating"), "result": "no_action"})
            return RunOutcome(None, None, "no_action")
    else:
        results = _run_analyses(graph, make_graph, config.vote_runs, ticker, trade_date,
                                portfolio, audit, observer, run_id, analysis_stop,
                                origin, job_id, tag=tag)
        decisions = [(r["state"] or {}).get("final_decision_structured") for r in results]
        vote = tally([d.get("rating") if d else None for d in decisions], config.vote_quorum)
        if any(r["error"] == QUOTA_ERROR for r in results):
            vote.result, vote.reason = None, "quota"
        audit.append("vote", {
            **provenance,
            "ticker": ticker, "trade_date": trade_date, "config_tag": tag, "result": vote.result,
            "reason": vote.reason, "agreeing": vote.agreeing, "summary": summary(vote),
            "runs": [{"rating": d.get("rating") if d else None, "direction": direction,
                      "seconds": r["seconds"], "error": r["error"], "skipped": r.get("skipped", False)}
                     for d, direction, r in zip(decisions, vote.directions, results, strict=True)],
        })
        if vote.result is None:
            return RunOutcome(None, None, vote.reason)
        if vote.result == "neutral":
            selected = next(r["state"] for r, direction in zip(results, vote.directions, strict=True)
                            if direction == "neutral")
            _record_consensus(graph, ticker, trade_date, selected, vote)
            audit.append("decision", {**provenance, "ticker": ticker, "trade_date": trade_date, "config_tag": tag,
                                      "rating": "Hold", "result": "no_action", "vote": summary(vote)})
            return RunOutcome(None, None, "no_action")
        # Re-read the book: the analyses can take minutes.
        snapshot = broker.snapshot()
        price = reference_price(ticker)
        candidates = [
            (build_intent(d, (r["state"] or {}).get("trader_proposal_structured"), ticker,
                          trade_date, run_id, config, snapshot, price), r["state"])
            for d, direction, r in zip(decisions, vote.directions, results, strict=True)
            if direction == vote.result
        ]
        candidates = [(c, state) for c, state in candidates if c is not None]
        if not candidates:
            selected = next(r["state"] for r, direction in zip(results, vote.directions, strict=True)
                            if direction == vote.result)
            _record_consensus(graph, ticker, trade_date, selected, vote)
            audit.append("decision", {**provenance, "ticker": ticker, "trade_date": trade_date, "config_tag": tag,
                                      "result": "no_action", "vote": summary(vote)})
            return RunOutcome(None, None, "no_action")
        # The most conservative agreeing run sets the size (FR-004).
        selected_intent, selected_state = min(candidates, key=lambda c: c[0].qty)
        _record_consensus(graph, ticker, trade_date, selected_state, vote)
        intent = selected_intent.model_copy(
            update={"vote_summary": summary(vote), "vote_agreement": vote.agreement})

    existing = store.find_by_client_order_id(intent.client_order_id)
    if existing is not None and existing.state in _ALREADY_SENT:
        return RunOutcome(existing, existing.state, "already_submitted")
    if existing is not None and existing.state in _AWAITING:
        return RunOutcome(existing, existing.state, "already_pending")

    audit.append("decision", {**provenance, "ticker": ticker, "trade_date": trade_date, "config_tag": tag,
                              "rating": intent.rating, "qty": intent.qty,
                              "sizing_source": intent.sizing_source,
                              "vote": intent.vote_summary}, intent_id=intent.intent_id)
    evidence = _assess(evidence_fn, intent) if config.evidence.enabled else None
    if evidence is not None:
        audit.append("evidence", evidence.model_dump(), intent_id=intent.intent_id)
    with store.execution_lock():
        return _gate_and_send(intent, evidence, config, broker, store, audit, approval, notify,
                              now, live_enabled)


def _gate_and_send(intent: OrderIntent, evidence: EvidenceSummary | None, config: ExecutionConfig,
                   broker: BrokerPort, store: ExecutionStore, audit: AuditLog,
                   approval: ApprovalPolicy | None, notify, now: Callable[[], float],
                   live_enabled: bool, live_authorization=None) -> RunOutcome:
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
    result = evaluate(intent, snapshot, config, store, evidence=evidence,
                      live_enabled=live_enabled,
                      protection_capabilities=_protection_capabilities(broker))
    if protection_result is not None and protection_result.blocked:
        result = GateResult(False, intent, "protection_blocked")
    record_gate_evidence(audit, intent, snapshot, config, store, result, "proposal")
    audit.append("gate", {"ok": result.ok, "reason": result.reason, "qty": result.intent.qty},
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
            return _queue(gated, why, approval, existing, store, audit, notify, now())

    if existing is None:
        store.insert_intent(gated)
    elif not store.reopen(gated, expected=existing.state):
        # Another run moved it meanwhile; never send from a stale read.
        current = store.get_intent(intent.intent_id)
        return RunOutcome(current, current.state if current else None, "already_submitted")
    return _submit(
        gated, broker, store, audit, config=config, live_enabled=live_enabled,
        approval=approval, live_authorization=live_authorization,
    )


def submit_prepared_intent(intent: OrderIntent, config: ExecutionConfig, broker: BrokerPort,
                           store: ExecutionStore, audit: AuditLog,
                           approval: ApprovalPolicy | None = None, notify=None,
                           now: Callable[[], float] = time.time,
                           live_enabled: bool = False, live_authorization=None) -> RunOutcome:
    """Gate an already-built deterministic intent while the caller owns the lock.

    This reuses the ordinary final snapshot, audit, approval, and submit path. It
    deliberately does not create an analysis graph or acquire a nested lock.
    """
    configure_timeout(broker, config)
    return _gate_and_send(intent, None, config, broker, store, audit, approval, notify,
                          now, live_enabled, live_authorization)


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
            approval: ApprovalPolicy | None = None, live_authorization=None) -> RunOutcome:
    policy = getattr(config, "protection", None)
    hook = getattr(broker, "confirmation_deadline", None)
    budget = (hook(policy.confirmation_timeout_seconds)
              if policy is not None and policy.enabled and callable(hook) else nullcontext())
    with budget:
        return _submit_with_budget(
            intent, broker, store, audit, config, live_enabled=live_enabled,
            approval=approval, live_authorization=live_authorization,
        )


def _submit_with_budget(
    intent, broker, store, audit, config, *, live_enabled=False, approval=None, live_authorization=None
):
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
