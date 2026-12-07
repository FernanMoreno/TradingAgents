"""Pending-approval queue: single decision, nonce, expiry, re-gating before sending."""

from contextlib import contextmanager

import pytest

from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.approval import ApprovalPolicy
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import IntentState
from tradingagents.execution.pending import process_pending
from tradingagents.execution.runner import run_ticker
from tradingagents.execution.store import ExecutionStore

CONFIG = ExecutionConfig.model_validate({
    "limits": {"allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
               "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
               "max_consecutive_failures": 3},
    "universe": ["AAPL"], "sizing_mode": "table",
    "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5},
})
NOW = 1_800_000_000.0


class _Graph:
    def propagate(self, ticker, trade_date, portfolio=None):
        return {"final_decision_structured": {"rating": "Buy"}}, "Buy"


def _weak(ticker, trade_date, side):
    return EvidenceSummary(ticker=ticker, strength="weak")


@pytest.fixture()
def env(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    return store, AuditLog(store), FakeBroker(cash=10000.0, equity=10000.0, mode="paper")


def _pending(env, policy=None, notified=None):
    store, audit, broker = env
    return run_ticker(_Graph(), "AAPL", "2026-09-28", CONFIG, broker, store, audit, run_id="r",
                      reference_price=lambda t: 100.0, evidence_fn=_weak,
                      approval=policy or ApprovalPolicy(mode="manual", expiry_minutes=30),
                      notify=(lambda i, r: notified.append((i, r))) if notified is not None else None,
                      now=lambda: NOW)


@pytest.mark.unit
def test_manual_policy_queues_and_notifies_instead_of_sending(env):
    store, audit, broker = env
    notified = []
    outcome = _pending(env, notified=notified)
    assert outcome.state == IntentState.PENDING_APPROVAL and broker.orders == {}
    assert outcome.intent.qty == 5  # weak evidence already halved it
    assert notified and notified[0][0].intent_id == outcome.intent.intent_id
    assert outcome.intent.expires_at == NOW + 30 * 60 and outcome.intent.nonce


@pytest.mark.unit
def test_rerun_while_pending_does_not_duplicate(env):
    first = _pending(env)
    second = _pending(env)
    assert second.reason == "already_pending" and second.intent.intent_id == first.intent.intent_id


@pytest.mark.unit
def test_approval_then_processing_sends_once_without_a_second_evidence_cut(env):
    store, audit, broker = env
    outcome = _pending(env)
    ok, _ = store.decide(outcome.intent.intent_id, "approve", channel="cli", actor="me")
    assert ok
    process_pending(store, broker, CONFIG, audit, now=NOW)
    sent = store.get_intent(outcome.intent.intent_id)
    assert sent.state == IntentState.SUBMITTED and sent.qty == 5
    process_pending(store, broker, CONFIG, audit, now=NOW)
    assert len(broker.orders) == 1


@pytest.mark.unit
def test_pending_queue_takes_a_fresh_snapshot_after_each_send(tmp_path):
    from tradingagents.execution.models import OrderIntent, OrderSide

    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    broker = FakeBroker(cash=1100, equity=10000)
    config = CONFIG.model_copy(update={"universe": ["AAPL", "MSFT"]})
    for ticker in ("AAPL", "MSFT"):
        store.insert_intent(OrderIntent(
            intent_id=f"intent-{ticker}", client_order_id=f"client-{ticker}", run_id="r",
            ticker=ticker, trade_date="2026-09-28", side=OrderSide.BUY, qty=10,
            limit_price=101, reference_price=100, rating="Buy", sizing_source="table",
            mode="paper", state=IntentState.APPROVED,
        ))

    actions = process_pending(store, broker, config, audit, now=NOW)

    assert actions == ["AAPL: submitted", "MSFT: approved but blocked (insufficient_cash)"]
    [second_gate] = [event for event in audit.events(intent_id="intent-MSFT")
                     if event["type"] == "gate_evidence"]
    assert second_gate["payload"]["reason"] == "insufficient_cash"
    assert [order["client_order_id"] for order in second_gate["payload"]["snapshot"]["open_orders"]] == [
        "client-AAPL",
    ]


@pytest.mark.unit
def test_second_decision_on_the_same_intent_is_refused(env):
    store, audit, broker = env
    outcome = _pending(env)
    assert store.decide(outcome.intent.intent_id, "approve", channel="telegram", actor="1")[0]
    ok, reason = store.decide(outcome.intent.intent_id, "reject", channel="cli", actor="me")
    assert not ok and reason == "not_pending"


@pytest.mark.unit
def test_wrong_nonce_is_refused(env):
    store, audit, broker = env
    outcome = _pending(env)
    ok, reason = store.decide(outcome.intent.intent_id, "approve", channel="telegram", actor="1",
                              nonce="forged")
    assert not ok and reason == "bad_nonce"
    assert store.get_intent(outcome.intent.intent_id).state == IntentState.PENDING_APPROVAL


@pytest.mark.unit
def test_rejected_intent_is_never_sent(env):
    store, audit, broker = env
    outcome = _pending(env)
    store.decide(outcome.intent.intent_id, "reject", channel="cli", actor="me")
    process_pending(store, broker, CONFIG, audit, now=NOW + 10_000)
    assert broker.orders == {} and store.get_intent(outcome.intent.intent_id).state == IntentState.REJECTED


@pytest.mark.unit
def test_expiry_executes_in_paper(env):
    store, audit, broker = env
    outcome = _pending(env)
    process_pending(store, broker, CONFIG, audit, now=NOW + 31 * 60)
    assert store.get_intent(outcome.intent.intent_id).state == IntentState.SUBMITTED
    assert any(e["type"] == "approval" and e["payload"]["channel"] == "expiry"
               for e in audit.events(intent_id=outcome.intent.intent_id))


@pytest.mark.unit
def test_expiry_cancels_in_live(env):
    store, audit, broker = env
    outcome = _pending(env)
    live = outcome.intent.model_copy(update={"mode": "live"})
    store.replace_body(live)
    process_pending(store, broker, CONFIG, audit, now=NOW + 31 * 60)
    assert store.get_intent(outcome.intent.intent_id).state == IntentState.EXPIRED
    assert broker.orders == {}


@pytest.mark.unit
def test_approved_order_waits_while_market_is_closed(env):
    store, audit, broker = env
    outcome = _pending(env)
    store.decide(outcome.intent.intent_id, "approve", channel="cli", actor="me")
    broker.market_open = False
    process_pending(store, broker, CONFIG, audit, now=NOW)
    assert store.get_intent(outcome.intent.intent_id).state == IntentState.APPROVED
    broker.market_open = True
    process_pending(store, broker, CONFIG, audit, now=NOW)
    assert store.get_intent(outcome.intent.intent_id).state == IntentState.SUBMITTED


@pytest.mark.unit
def test_pending_queue_bounds_execution_lock_by_watch_deadline(tmp_path):
    class BusyStore(ExecutionStore):
        def __init__(self, path):
            super().__init__(path)
            self.lock_timeout = None

        @contextmanager
        def execution_lock(self, timeout=None):
            self.lock_timeout = timeout
            raise TimeoutError("execution lock busy")
            yield

    store = BusyStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = FakeBroker(cash=10000, equity=10000)

    result = process_pending(store, broker, CONFIG, audit, now=NOW,
                             deadline=50.0, monotonic=lambda: 49.5)

    assert result == []
    assert store.lock_timeout == pytest.approx(0.5)
    assert any(event["type"] == "queue_pass_skipped" and
               event["payload"]["reason"] == "execution_lock_busy"
               for event in audit.events())


@pytest.mark.unit
def test_kill_switch_after_approval_blocks_sending(env):
    store, audit, broker = env
    outcome = _pending(env)
    store.decide(outcome.intent.intent_id, "approve", channel="cli", actor="me")
    store.activate_kill_switch("stop", activated_by="operator")
    process_pending(store, broker, CONFIG, audit, now=NOW)
    assert broker.orders == {}
    assert store.get_intent(outcome.intent.intent_id).state == IntentState.REJECTED_BY_GATE


@pytest.mark.unit
def test_blocked_after_approval_can_be_requeued_and_approved_again(env):
    store, audit, broker = env
    first = _pending(env)
    store.decide(first.intent.intent_id, "approve", channel="cli", actor="me")
    store.activate_kill_switch("pause", activated_by="operator")
    process_pending(store, broker, CONFIG, audit, now=NOW)
    store.deactivate_kill_switch()
    again = _pending(env)
    assert again.state == IntentState.PENDING_APPROVAL and again.intent.nonce != first.intent.nonce
    assert store.decide(again.intent.intent_id, "approve", channel="cli", actor="me")[0]


@pytest.mark.unit
def test_auto_policy_sends_immediately(env):
    store, audit, broker = env
    outcome = _pending(env, policy=ApprovalPolicy(mode="auto"))
    assert outcome.state == IntentState.SUBMITTED and len(broker.orders) == 1


@pytest.mark.unit
def test_list_pending(env):
    store, audit, broker = env
    outcome = _pending(env)
    assert [i.intent_id for i in store.list_by_state(IntentState.PENDING_APPROVAL)] == [outcome.intent.intent_id]


@pytest.mark.parametrize("state", [IntentState.SUBMITTING, IntentState.UNKNOWN])
def test_pending_pass_reconciles_without_approved_orders(env, state):
    store, audit, broker = env
    outcome = _pending(env)
    broker.submit_limit(outcome.intent)
    store.transition(outcome.intent.intent_id, IntentState.PENDING_APPROVAL, state)
    process_pending(store, broker, CONFIG, audit, now=NOW)
    assert store.get_intent(outcome.intent.intent_id).state == IntentState.SUBMITTED
    assert len(broker.orders) == 1
    assert audit.events(intent_id=outcome.intent.intent_id)[-1]["type"] == "reconciliation"


def test_pending_gate_waits_for_shared_lock_and_reads_latest_stop(env):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    store, audit, broker = env
    outcome = _pending(env)
    assert store.decide(outcome.intent.intent_id, "approve", channel="cli", actor="me")[0]
    sampled = threading.Event()
    started = threading.Event()
    original = broker.snapshot
    def snapshot():
        sampled.set()
        return original()
    broker.snapshot = snapshot
    def process():
        started.set()
        return process_pending(ExecutionStore(store.path), broker, CONFIG, audit, now=NOW)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with store.execution_lock():
            future = pool.submit(process)
            assert started.wait(5)
            assert not sampled.wait(0.2)
            store.activate_kill_switch("operator stopped", "operator")
        future.result(timeout=5)
    assert not broker.orders
    assert store.get_intent(outcome.intent.intent_id).state == IntentState.REJECTED_BY_GATE
