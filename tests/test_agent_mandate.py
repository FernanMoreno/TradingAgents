"""Cross-process safety regressions for agent request admission."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

from tradingagents.execution import runner, store as store_module
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.mandate import AgentMandate
from tradingagents.execution.models import OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore


def _intent():
    return OrderIntent(
        intent_id="intent-1", client_order_id="client-1", run_id="run-1",
        ticker="SAP", trade_date="2026-12-15", side=OrderSide.BUY, qty=1,
        limit_price=100, reference_price=100, rating="Buy", sizing_source="agent",
        mode="paper",
    )


def test_read_only_intent_lookup_works_while_another_writer_is_active(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)
    store.insert_intent(_intent())
    writer = sqlite3.connect(path, timeout=0.1, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    connect = sqlite3.connect

    def short_timeout(*args, **kwargs):
        kwargs["timeout"] = 0.05
        return connect(*args, **kwargs)

    monkeypatch.setattr(store_module.sqlite3, "connect", short_timeout)
    try:
        assert store.get_intent("intent-1").client_order_id == "client-1"
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_write_connection_preserves_begin_error_when_writer_is_active(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)
    writer = sqlite3.connect(path, timeout=0.1, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    connect = sqlite3.connect

    def short_timeout(*args, **kwargs):
        kwargs["timeout"] = 0.05
        return connect(*args, **kwargs)

    monkeypatch.setattr(store_module.sqlite3, "connect", short_timeout)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"), store.connect():
            pass
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_public_prepared_intent_entry_owns_final_execution_lock(tmp_path, monkeypatch):
    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(cash=1000, equity=1000)
    depth = 0
    original_lock = store.execution_lock

    @contextmanager
    def tracked_lock(timeout=None):
        nonlocal depth
        with original_lock(timeout=timeout):
            depth += 1
            try:
                yield True
            finally:
                depth -= 1

    store.execution_lock = tracked_lock
    monkeypatch.setattr(runner, "configure_timeout", lambda *_args: None)

    def assert_locked(*_args, **_kwargs):
        assert depth == 1
        return runner.RunOutcome(_intent(), None, "locked")

    monkeypatch.setattr(runner, "_gate_and_send", assert_locked)

    outcome = runner.submit_prepared_intent(_intent(), None, broker, store, audit=None)

    assert outcome.reason == "locked"
    assert depth == 0


def _mandate(**changes):
    values = {
        "mandate_id": "mandate-session-1",
        "environment": "live",
        "account_scope": "account-a",
        "universe": [{"isin": "US0378331005", "exchange_id": "XNAS", "currency": "USD"}],
        "tier": "stage",
        "max_orders_per_session": 4,
        "max_notional_per_session": 100.0,
        "valid_from": datetime(2026, 12, 1, tzinfo=timezone.utc),
        "valid_until": datetime(2027, 1, 1, tzinfo=timezone.utc),
        "max_wait_seconds": 20,
        "max_session_minutes": 60,
    }
    values.update(changes)
    return AgentMandate.model_validate(values)


def _decision_record():
    timestamp = "2026-12-14T10:00:00Z"
    return {
        "decision_id": "decision-1", "as_of": timestamp, "created_at": timestamp,
        "instruments": [{"isin": "US0378331005", "exchange_id": "XNAS"}],
        "action": "buy", "thesis_summary": "Buy while evidence remains valid.",
        "evidence_refs": [], "order_refs": [], "outcome": "pending",
        "source_fingerprint": "fixture-context",
    }


def _reserve(store, request_id, *, quantity=1, notional=60.0):
    return store.reserve_mandate_request(
        environment="live", account_scope="account-a", mandate_id="mandate-session-1",
        operation="order", client_request_id=request_id,
        payload={
            "decision_id": "decision-1", "isin": "US0378331005", "exchange_id": "XNAS",
            "side": "buy", "quantity": quantity, "order_type": "limit", "limit_price": 60,
        },
        notional=notional, now=datetime(2026, 12, 15, tzinfo=timezone.utc).timestamp(),
    )


def _store_with_mandate(path, mandate=None):
    store = ExecutionStore(path)
    store.save_agent_mandate(mandate or _mandate())
    store.append_decision_record("account", "account-a", "live", _decision_record())
    return store


def test_mandate_request_is_idempotent_and_rejects_reused_terms(tmp_path):
    store = _store_with_mandate(tmp_path / "state.db")
    first = _reserve(store, "request-1")
    replay = _reserve(store, "request-1")

    assert first["created"] is True
    assert replay["created"] is False
    assert replay["request_key"] == first["request_key"]
    assert store.update_mandate_request(first["request_key"], state="pending_approval") is True
    assert store.update_mandate_request(first["request_key"], state="submitted") is True
    with pytest.raises(ValueError, match="state transition is invalid"):
        store.update_mandate_request(first["request_key"], state="reserved")
    with pytest.raises(ValueError, match="reused with different order terms"):
        _reserve(store, "request-1", quantity=2)


def test_concurrent_mandate_reservations_cannot_exceed_notional_budget(tmp_path):
    store = _store_with_mandate(
        tmp_path / "state.db", _mandate(max_notional_per_session=100.0),
    )

    def reserve(request_id):
        try:
            return _reserve(store, request_id)
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, ["request-a", "request-b"]))

    assert sum(isinstance(item, dict) and item["created"] for item in results) == 1
    assert sum(item == "mandate_notional_budget_exhausted" for item in results) == 1


def test_expired_operator_lease_fences_old_holder(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    old = store.acquire_operator_lease(
        scope_type="mandate", scope_id="mandate-session-1", holder="daemon-a",
        ttl_seconds=5, now=100,
    )
    blocked = store.acquire_operator_lease(
        scope_type="mandate", scope_id="mandate-session-1", holder="daemon-b",
        ttl_seconds=5, now=104,
    )
    new = store.acquire_operator_lease(
        scope_type="mandate", scope_id="mandate-session-1", holder="daemon-b",
        ttl_seconds=5, now=106,
    )

    assert old["acquired"] is True and blocked["acquired"] is False
    assert new["acquired"] is True
    assert new["fencing_token"] > old["fencing_token"]
    assert store.renew_operator_lease(old, ttl_seconds=5, now=107) is False
    assert store.release_operator_lease(old) is False
    assert store.release_operator_lease(new) is True


def test_mandate_revisions_are_append_only_and_revocation_masks_old_revision(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    first = _mandate()
    store.save_agent_mandate(first)
    second = first.model_copy(update={
        "revision": 2, "max_notional_per_session": 200.0,
    })
    store.save_agent_mandate(second)
    assert store.get_agent_mandate(first.mandate_id).revision == 2
    assert len(store.list_agent_mandates("account-a")) == 1

    assert store.revoke_agent_mandate(first.mandate_id, account_scope="account-a") is True
    latest = store.get_agent_mandate(first.mandate_id)
    assert latest.state == "revoked" and latest.revision == 3
    assert store.active_agent_mandate("account-a", "live") is None
    with sqlite3.connect(tmp_path / "state.db") as connection:
        versions = connection.execute(
            "SELECT revision, state FROM agent_mandates WHERE mandate_id=? ORDER BY revision",
            (first.mandate_id,),
        ).fetchall()
    assert versions == [(1, "active"), (2, "active"), (3, "revoked")]


def test_existing_single_revision_mandate_table_migrates_without_losing_record(tmp_path):
    path = tmp_path / "legacy-state.db"
    mandate = _mandate()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE agent_mandates (mandate_id TEXT PRIMARY KEY, account_scope TEXT NOT NULL, "
            "environment TEXT NOT NULL, state TEXT NOT NULL, revision INTEGER NOT NULL, "
            "valid_from REAL NOT NULL, valid_until REAL NOT NULL, fingerprint TEXT NOT NULL, body TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE INDEX agent_mandates_active_idx ON agent_mandates "
            "(account_scope, environment, state, valid_from, valid_until)"
        )
        connection.execute(
            "INSERT INTO agent_mandates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mandate.mandate_id, mandate.account_scope, mandate.environment, mandate.state,
             mandate.revision, mandate.valid_from.timestamp(), mandate.valid_until.timestamp(),
             mandate.fingerprint(), mandate.model_dump_json()),
        )

    store = ExecutionStore(path)

    assert store.get_agent_mandate(mandate.mandate_id) == mandate
    updated = mandate.model_copy(update={"revision": 2, "max_notional_per_session": 200.0})
    assert store.save_agent_mandate(updated) is True
