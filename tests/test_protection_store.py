"""Protection persistence contracts against disposable real SQLite databases."""

from concurrent.futures import ProcessPoolExecutor

import pytest

from tradingagents.execution.store import ExecutionStore

pytestmark = pytest.mark.unit


def protection(**changes):
    record = {"protection_id": "p1", "account_key": "a1", "mode": "paper", "ticker": "AAPL",
              "position_epoch": "epoch1", "generation": 0, "state": "planned", "qty": 3}
    return record | changes


def operation(**changes):
    record = {"operation_id": "op1", "protection_id": "p1", "account_key": "a1", "mode": "paper",
              "client_order_id": "stop1", "state": "prepared", "generation": 0,
              "request": {"qty": 3}, "kind": "create"}
    return record | changes


def cas_writer(args):
    path, qty = args
    store = ExecutionStore(path)
    return store.save_protection(protection(qty=qty, state="active"), expected_revision=0)


def test_revision_cas_and_restart(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.save_protection(protection())
    assert not store.save_protection(protection(qty=9))
    assert store.get_protection("p1")["revision"] == 0
    assert store.save_protection(protection(state="active", qty=2), expected_revision=0)
    assert not store.save_protection(protection(qty=7), expected_revision=0)
    reopened = ExecutionStore(store.path)
    assert reopened.get_protection("p1")["qty"] == 2
    assert reopened.get_protection("p1")["revision"] == 1
    assert reopened.get_protection("missing") is None


def test_generation_unique_and_scope_isolated(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.save_protection(protection())
    assert not store.save_protection(protection(protection_id="duplicate"))
    assert store.save_protection(protection(protection_id="next", generation=1))
    assert store.save_protection(protection(protection_id="account", account_key="a2"))
    assert store.save_protection(protection(protection_id="live", mode="live"))
    assert [p["protection_id"] for p in store.list_protections("a1", "paper")] == ["p1", "next"]
    assert len(store.list_protections("a2", "paper")) == 1
    assert len(store.list_protections("a1", "live")) == 1


def test_operation_identity_and_confirm_cas(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.prepare_protection_operation(operation())
    assert not store.prepare_protection_operation(operation(request={"qty": 99}))
    assert not store.prepare_protection_operation(operation(operation_id="other"))
    assert store.get_protection_operation("op1")["request"] == {"qty": 3}
    assert store.update_protection_operation("op1", "prepared", "unknown", {"broker_result": None})
    assert not store.update_protection_operation("op1", "prepared", "confirmed")
    assert ExecutionStore(store.path).list_protection_operations("a1", "paper")[0]["state"] == "unknown"
    assert store.list_protection_operations("a1", "live") == []
    assert store.update_protection_operation("op1", "unknown", "confirmed", {"broker_result": {"id": "b1"}})
    assert store.list_protection_operations("a1", "paper") == []
    assert store.list_protection_operations("a1", "paper", False)[0]["broker_result"] == {"id": "b1"}
    assert store.get_protection_operation("absent") is None


def test_uncertainty_and_explicit_blocks_persist_by_scope(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert not store.protection_blocked("a1", "paper")
    assert store.save_protection(protection())
    assert store.protection_blocked("a1", "paper")
    assert not store.protection_blocked("a1", "live")
    assert store.save_protection(protection(state="active"), 0)
    assert not store.protection_blocked("a1", "paper")
    assert store.prepare_protection_operation(operation())
    assert store.protection_blocked("a1", "paper")
    assert store.update_protection_operation("op1", "prepared", "confirmed")
    store.set_protection_block("a1", "paper", "snapshot incomplete")
    assert ExecutionStore(store.path).protection_blocked("a1", "paper")
    assert not store.protection_blocked("a2", "paper")
    store.set_protection_block("a1", "paper", None)
    assert not store.protection_blocked("a1", "paper")
    assert store.save_protection(protection(state="terminal"), 1)
    assert not store.protection_blocked("a1", "paper")


def test_real_processes_have_one_cas_winner(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.save_protection(protection())
    with ProcessPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(cas_writer, [(store.path, 1), (store.path, 2)]))
    assert sorted(results) == [False, True]
    assert store.get_protection("p1")["revision"] == 1


@pytest.mark.parametrize("corrupt", ["not json", "[]", '{"state":"confirmed"}'])
def test_corrupt_operation_cannot_be_completed_or_hidden(tmp_path, corrupt):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.prepare_protection_operation(operation())
    with store.connect() as conn:
        conn.execute("UPDATE protection_operations SET body = ?", (corrupt,))
    with pytest.raises(ValueError):
        store.update_protection_operation("op1", "prepared", "confirmed")
    with store.connect() as conn:
        assert conn.execute("SELECT state FROM protection_operations").fetchone()[0] == "prepared"
    assert store.protection_blocked("a1", "paper")
    with pytest.raises(ValueError):
        store.list_protection_operations("a1", "paper")


def test_identity_updates_and_nonfinite_json_rejected(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.prepare_protection_operation(operation())
    with pytest.raises(ValueError):
        store.update_protection_operation("op1", "prepared", "confirmed", {"client_order_id": "new"})
    with pytest.raises(ValueError):
        store.save_protection(protection(qty=float("nan")))
    assert store.get_protection("p1") is None
    assert store.save_protection(protection())
    with pytest.raises(ValueError):
        store.save_protection(protection(account_key="a2"), 0)
    assert store.get_protection("p1")["account_key"] == "a1"


@pytest.mark.parametrize("state", ["cancelled", "triggered", "failed", "unknown"])
def test_broker_stop_terminal_state_does_not_certify_position_closed(tmp_path, state):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.save_protection(protection(state=state, qty=3))
    assert store.protection_blocked("a1", "paper")


@pytest.mark.parametrize("block_mode", ["paper", "unknown", "*"])
def test_global_uncertainty_blocks_matching_accounts_until_verified_clear(tmp_path, block_mode):
    store = ExecutionStore(tmp_path / "state.db")
    store.set_protection_block("*", block_mode, "observation failed")
    assert ExecutionStore(store.path).protection_blocked("a1", "paper")
    assert store.protection_blocked("a2", "paper")
    assert store.protection_blocked("a1", "live") is (block_mode != "paper")
    assert store.clear_protection_block_if_complete("a1", "paper")
    assert not store.protection_blocked("a1", "paper")


def test_verified_clear_preserves_other_scope_and_pending_work(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    store.set_protection_block("*", "paper", "observation failed")
    store.set_protection_block("a1", "paper", "uncovered")
    store.set_protection_block("a2", "paper", "other uncovered")
    store.set_protection_block("*", "live", "live unknown")
    assert store.save_protection(protection())
    assert not store.clear_protection_block_if_complete("a1", "paper")
    assert store.protection_blocked("a3", "paper")
    assert store.save_protection(protection(state="active"), 0)
    assert store.prepare_protection_operation(operation())
    assert not store.clear_protection_block_if_complete("a1", "paper")
    assert store.update_protection_operation("op1", "prepared", "confirmed")
    assert store.clear_protection_block_if_complete("a1", "paper")
    assert not store.protection_blocked("a1", "paper")
    assert not store.protection_blocked("a3", "paper")
    assert store.protection_blocked("a2", "paper")
    assert store.protection_blocked("a1", "live")


def test_verified_clear_cannot_clear_corrupted_journal(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    store.set_protection_block("*", "unknown", "unknown account")
    assert store.prepare_protection_operation(operation(state="confirmed"))
    with store.connect() as conn:
        conn.execute("UPDATE protection_operations SET body = '[]'")
    assert not store.clear_protection_block_if_complete("a1", "paper")
    assert store.protection_blocked("a2", "live")
