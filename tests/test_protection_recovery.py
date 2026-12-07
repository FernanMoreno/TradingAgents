"""Restart and cross-process safety at the broker/SQLite commit boundary."""

import sqlite3
from concurrent.futures import ProcessPoolExecutor

import pytest

from tests.test_execution_protection import PositionBroker, policy, run
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.models import BrokerOrder
from tradingagents.execution.store import ExecutionStore

pytestmark = pytest.mark.unit


def test_lost_reply_recovers_same_identity_after_restart(tmp_path):
    broker = PositionBroker()
    broker.failure = "unknown"
    result, store, _, _ = run(tmp_path, broker)
    assert result.blocked and broker.submissions == 1
    operation = store.list_protection_operations("account-a", "paper")[0]
    assert operation["state"] == "unknown"
    recovered, store, audit, _ = run(tmp_path, broker)
    assert not recovered.blocked and broker.submissions == 1
    assert store.list_protection_operations("account-a", "paper") == []
    assert any(e["type"] == "protection_recovered" for e in audit.events())


def test_unknown_absence_never_blindly_resubmits_even_with_no_positions(tmp_path):
    broker = PositionBroker()
    broker.failure = "unknown"
    run(tmp_path, broker)
    broker.orders = {}
    broker.positions = {}
    assert run(tmp_path, broker)[0].blocked
    broker.positions = {"AAPL": 3}
    assert run(tmp_path, broker)[0].blocked
    assert broker.submissions == 1


def test_definite_rejection_retries_new_generation_on_later_pass(tmp_path):
    broker = PositionBroker()
    broker.failure = "error"
    result, store, audit, _ = run(tmp_path, broker)
    assert result.blocked and broker.submissions == 1
    assert any(e["type"] == "protection_rejected" for e in audit.events())
    assert not run(tmp_path, broker)[0].blocked
    assert broker.submissions == 2
    assert len(store.list_protections("account-a", "paper")) == 2


def test_terminal_fill_refreshes_holdings_before_stop_decision(tmp_path):
    broker = PositionBroker()
    run(tmp_path, broker)
    order = next(iter(broker.orders.values()))
    order.status = "filled"
    order.filled_qty = 3
    snapshots = 0
    original = broker.snapshot

    def racing_snapshot():
        nonlocal snapshots
        snapshots += 1
        snap = original()
        if snapshots > 1:
            snap.positions = {}
            snap.position_values = {}
        return snap

    broker.snapshot = racing_snapshot
    result, store, audit, _ = run(tmp_path, broker)
    assert not result.blocked and broker.submissions == 1 and snapshots >= 2
    assert any(e["type"] == "protection_triggered" for e in audit.events())
    assert store.list_protections("account-a", "paper")[0]["state"] == "terminal"


def test_foreign_account_operation_cannot_supply_coverage(tmp_path):
    broker = PositionBroker()
    run(tmp_path, broker)
    broker.account = "account-b"
    broker.orders = {}
    result, store, _, _ = run(tmp_path, broker)
    assert not result.blocked and broker.submissions == 2
    assert len(store.list_protections("account-a", "paper")) == 1
    assert len(store.list_protections("account-b", "paper")) == 1


class SharedBroker(PositionBroker):
    def __init__(self, path):
        super().__init__()
        self.path = path

    def refresh_orders(self):
        with sqlite3.connect(self.path) as conn:
            self.orders = {
                row[0]: BrokerOrder.model_validate_json(row[1])
                for row in conn.execute("SELECT cid,body FROM test_venue")
            }

    def snapshot(self):
        self.refresh_orders()
        return super().snapshot()

    def find_order(self, cid):
        self.refresh_orders()
        return super().find_order(cid)

    def submit_stop(self, spec):
        order = super().submit_stop(spec)
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "INSERT INTO test_venue VALUES (?,?)",
                (spec.client_order_id, order.model_dump_json()),
            )
        return order


def worker(path):
    from tradingagents.execution.protection import protection_pass

    store = ExecutionStore(path)
    broker = SharedBroker(path)
    return protection_pass(store, broker, policy(), AuditLog(store)).blocked


def test_two_real_workers_make_one_broker_stop(tmp_path):
    path = str(tmp_path / "state.db")
    ExecutionStore(path)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE test_venue(cid TEXT PRIMARY KEY,body TEXT)")
    with ProcessPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(worker, [path, path])) == [False, False]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM test_venue").fetchone()[0] == 1


def test_residual_after_stop_cancel_keeps_position_epoch(tmp_path):
    broker = PositionBroker()
    _, store, _, _ = run(tmp_path, broker)
    first = store.list_protections("account-a", "paper")[0]
    next(iter(broker.orders.values())).status = "canceled"
    broker.positions = {"AAPL": 2}
    result, store, _, _ = run(tmp_path, broker)
    assert not result.blocked
    second = store.list_protections("account-a", "paper")[-1]
    assert second["position_epoch"] == first["position_epoch"]
    assert second["qty"] == 2


def test_live_scope_comes_from_verified_account_without_config_mode(tmp_path):
    broker = PositionBroker()
    original = broker.snapshot

    def live_snapshot():
        snap = original()
        snap.account_mode = "live"
        return snap

    broker.snapshot = live_snapshot
    config = policy()
    del config.mode
    result, store, _, _ = run(tmp_path, broker, config)
    assert not result.blocked
    assert len(store.list_protections("account-a", "live")) == 1
    assert store.list_protections("account-a", "paper") == []


def test_terminal_broker_fill_retains_actual_basis_and_trigger_evidence(tmp_path):
    import time

    broker = PositionBroker()
    run(tmp_path, broker)
    order = next(iter(broker.orders.values()))
    order.status = "filled"
    order.filled_qty = 3
    order.filled_avg_price = 94
    order.filled_at = time.time()
    broker.positions = {}
    result, _, audit, _ = run(tmp_path, broker)
    assert not result.blocked
    payload = [e["payload"] for e in audit.events() if e["type"] == "protection_triggered"][0]
    assert payload["entry_cost"] == 100.01
    assert payload["trigger_price"] == 95.01
    assert payload["fill_price"] == 94
    assert payload["complete"] is True
    assert payload["source"] == "broker"
    assert payload["fill_id"].startswith("terminal:")


def test_restart_after_terminal_lookup_before_fresh_snapshot_recovers(tmp_path):
    broker = PositionBroker()
    _, store, _, _ = run(tmp_path, broker)
    record = store.list_protections("account-a", "paper")[0]
    assert store.save_protection(record | {"state": "terminal_pending"}, record["revision"])
    order = next(iter(broker.orders.values()))
    order.status = "filled"
    order.filled_qty = 3
    broker.positions = {}
    assert not run(tmp_path, broker)[0].blocked


def test_restart_between_record_and_operation_prepare_can_recover(tmp_path):
    from tradingagents.execution.protection import protection_pass

    store = ExecutionStore(tmp_path / "execution.db")
    broker = PositionBroker()

    def crash(_):
        raise RuntimeError("crash before operation prepared")

    store.prepare_protection_operation = crash
    assert protection_pass(store, broker, policy(), AuditLog(store)).blocked
    assert broker.submissions == 0
    result, _, _, _ = run(tmp_path, broker)
    assert not result.blocked
    assert broker.submissions == 1


def test_managed_stop_missing_from_open_list_never_causes_duplicate(tmp_path):
    broker = PositionBroker()
    run(tmp_path, broker)
    original = broker.snapshot

    def inconsistent():
        snap = original()
        snap.open_orders = []
        return snap

    broker.snapshot = inconsistent
    result, _, _, _ = run(tmp_path, broker)
    assert result.blocked
    assert broker.submissions == 1
