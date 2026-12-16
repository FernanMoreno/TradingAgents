"""SQLite execution state and the hash-chained audit log."""

import sqlite3

import pytest

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.models import IntentState, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore


def _intent(**overrides):
    base = {
        "intent_id": "i1", "client_order_id": "ta-abc", "run_id": "r1", "ticker": "AAPL",
        "trade_date": "2026-09-25", "side": OrderSide.BUY, "qty": 3, "limit_price": 101.0,
        "reference_price": 100.0, "rating": "Buy", "sizing_source": "table", "mode": "paper",
    }
    base.update(overrides)
    return OrderIntent(**base)


@pytest.fixture()
def store(tmp_path):
    return ExecutionStore(tmp_path / "state.db")


@pytest.mark.unit
def test_transition_is_atomic_and_single_shot(store):
    store.insert_intent(_intent())
    assert store.transition("i1", IntentState.PROPOSED, IntentState.SUBMITTING)
    # A second actor racing from the same state loses.
    assert not store.transition("i1", IntentState.PROPOSED, IntentState.SUBMITTING)
    assert store.get_intent("i1").state == IntentState.SUBMITTING


@pytest.mark.unit
def test_client_order_id_is_unique(store):
    store.insert_intent(_intent())
    with pytest.raises(sqlite3.IntegrityError):
        store.insert_intent(_intent(intent_id="i2"))


@pytest.mark.unit
def test_kill_switch_persists_across_reopen(tmp_path):
    first = ExecutionStore(tmp_path / "state.db")
    first.activate_kill_switch("test", activated_by="operator")
    reopened = ExecutionStore(tmp_path / "state.db")
    status = reopened.kill_switch()
    assert status.active and status.reason == "test"
    reopened.deactivate_kill_switch()
    assert not ExecutionStore(tmp_path / "state.db").kill_switch().active


@pytest.mark.unit
def test_lease_is_exclusive_until_released(store):
    assert store.acquire_lease("run-a", ttl_seconds=60)
    assert not store.acquire_lease("run-b", ttl_seconds=60)
    store.release_lease("run-a")
    assert store.acquire_lease("run-b", ttl_seconds=60)


@pytest.mark.unit
def test_expired_lease_can_be_taken(store):
    assert store.acquire_lease("run-a", ttl_seconds=-1)
    assert store.acquire_lease("run-b", ttl_seconds=60)


@pytest.mark.unit
def test_review_event_acknowledgement_columns_migrate_existing_database(tmp_path):
    path = tmp_path / "legacy-state.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE review_events (account_key TEXT NOT NULL, mode TEXT NOT NULL, "
        "event_id TEXT NOT NULL, isin TEXT NOT NULL, exchange_id TEXT NOT NULL, "
        "reason TEXT NOT NULL, observed_at REAL NOT NULL, expires_at REAL NOT NULL, "
        "body TEXT NOT NULL, PRIMARY KEY(account_key, mode, event_id))"
    )
    conn.execute(
        "INSERT INTO review_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("acct", "live", "legacy-event", "DE0007164600", "LSX", "review", 10, 100,
         '{"event_id":"legacy-event","account_scope":"acct","isin":"DE0007164600",'
         '"exchange_id":"LSX","reason":"review","observed_at":"1970-01-01T00:00:10Z",'
         '"expires_at":"1970-01-01T00:01:40Z"}'),
    )
    conn.commit()
    conn.close()

    migrated = ExecutionStore(path)

    assert migrated.list_review_events("acct", "live", now=20) == [{
        "event_id": "legacy-event", "account_scope": "acct", "isin": "DE0007164600",
        "exchange_id": "LSX", "reason": "review",
        "observed_at": "1970-01-01T00:00:10Z", "expires_at": "1970-01-01T00:01:40Z",
    }]


@pytest.mark.unit
def test_orders_counted_per_execution_date(store):
    store.insert_intent(_intent(execution_date="2026-09-25"))
    store.transition("i1", IntentState.PROPOSED, IntentState.SUBMITTED)
    store.insert_intent(_intent(intent_id="i2", client_order_id="ta-def"))
    assert store.orders_sent_on("2026-09-25") == 1
    assert store.orders_sent_on("2026-09-26") == 0


@pytest.mark.unit
def test_consecutive_failures_counter(store):
    assert store.consecutive_failures() == 0
    store.record_failure()
    store.record_failure()
    assert store.consecutive_failures() == 2
    store.reset_failures()
    assert store.consecutive_failures() == 0


@pytest.mark.unit
def test_audit_chain_verifies_and_detects_tampering(store):
    audit = AuditLog(store)
    audit.append("decision", {"ticker": "AAPL"}, intent_id="i1")
    audit.append("gate", {"ok": True}, intent_id="i1")
    assert audit.verify() == (True, None)
    with store.connect() as conn:
        conn.execute("UPDATE audit SET payload_json = '{\"ok\": false}' WHERE seq = 2")
    ok, bad_seq = audit.verify()
    assert not ok and bad_seq == 2


@pytest.mark.unit
def test_audit_events_filter_by_intent(store):
    audit = AuditLog(store)
    audit.append("decision", {"a": 1}, intent_id="i1")
    audit.append("decision", {"a": 2}, intent_id="i2")
    assert [e["payload"]["a"] for e in audit.events(intent_id="i2")] == [2]
