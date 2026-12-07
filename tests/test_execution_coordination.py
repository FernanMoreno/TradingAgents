"""Real SQLite coordination across independent owners and processes."""
import multiprocessing
import time

import pytest

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.broker.port import BrokerUnknownResult
from tradingagents.execution.models import IntentState, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore


def _intent(state):
    return OrderIntent(intent_id="i", client_order_id="c", run_id="r", ticker="AAPL",
                       trade_date="2026-09-25", side=OrderSide.BUY, qty=1, limit_price=100,
                       reference_price=100, rating="Buy", sizing_source="table", mode="paper",
                       state=state)


def _take_lock(path, ready, entered):
    store = ExecutionStore(path)
    ready.set()
    with store.execution_lock():
        entered.set()


def test_same_display_holder_cannot_reacquire_active_lease(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.acquire_lease("same", 60)
    assert not store.acquire_lease("same", 60)


def test_run_lease_renews_and_releases_on_error(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    with pytest.raises(RuntimeError), store.run_lease("display", ttl_seconds=0.15) as acquired:
        assert acquired
        time.sleep(0.4)
        assert not ExecutionStore(store.path).acquire_lease("other", 60)
        raise RuntimeError("worker failed")
    assert store.acquire_lease("other", 60)


def test_run_lease_same_display_owner_cannot_release_winner(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    with store.run_lease("same") as acquired:
        assert acquired
        with ExecutionStore(store.path).run_lease("same") as loser:
            assert not loser
        assert not store.acquire_lease("third", 60)
    assert store.acquire_lease("third", 60)


def test_execution_lock_cross_process_and_store_writes(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    context = multiprocessing.get_context("spawn")
    ready, entered = context.Event(), context.Event()
    with store.execution_lock():
        worker = context.Process(target=_take_lock, args=(store.path, ready, entered))
        worker.start()
        try:
            assert ready.wait(20)
            assert not entered.wait(0.3)
            # The broker critical section must leave kill-switch writes available.
            ExecutionStore(store.path).activate_kill_switch("stop", "operator")
            assert store.kill_switch().active
        except BaseException:
            worker.terminate()
            worker.join()
            raise
    try:
        assert entered.wait(5)
        worker.join(5)
        assert worker.exitcode == 0
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join()


@pytest.mark.parametrize("state", [IntentState.SUBMITTING, IntentState.UNKNOWN])
@pytest.mark.parametrize("lookup", ["found", "absent", "error"])
def test_uncertain_intents_reconcile_without_resubmission(tmp_path, state, lookup):
    from tradingagents.execution.reconcile import reconcile_uncertain

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    intent = _intent(state)
    store.insert_intent(intent)
    broker = FakeBroker(1000, 1000)
    if lookup == "found":
        broker.submit_limit(intent)
    elif lookup == "error":
        def failed_lookup(client_order_id):
            raise BrokerUnknownResult("venue unavailable")
        broker.find_order = failed_lookup
    reconcile_uncertain(store, broker, audit)
    assert store.get_intent("i").state == (IntentState.SUBMITTED if lookup == "found" else state)
    assert len(broker.orders) == (1 if lookup == "found" else 0)
    assert audit.events(intent_id="i")[-1]["type"] == "reconciliation"
    assert audit.verify() == (True, None)
