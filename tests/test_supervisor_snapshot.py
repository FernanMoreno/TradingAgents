"""Safety and scope contracts for the Hermes supervisor snapshot."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.store import ExecutionStore
from tradingagents.supervisor.snapshot import build_snapshot


def _prepare_store(path, *, accounts=("account-secret",), observed_at=1791321000.0):
    store = ExecutionStore(path)
    audit = AuditLog(store)
    audit.append("synthetic_event", {"private": "TAI_SECRET_SENTINEL"})
    for account in accounts:
        store.record_watch_pass(account, "paper", "2026-10-07", observed_at, 3.0)
        store.set_watch_condition(
            account,
            "paper",
            "market:spy_drop",
            True,
            observed_at,
            reason="untrusted detail that must not leave the store",
        )
    with store.connect() as connection:
        connection.execute(
            "INSERT INTO intents (intent_id, client_order_id, trade_date, state, body) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "private-intent-id",
                "private-client-id",
                "2026-10-07",
                "proposed",
                json.dumps({"mode": "paper", "private": "ORDER_SECRET_SENTINEL"}),
            ),
        )
    return store


def _stable_database_digest(path):
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA journal_mode=DELETE")
    finally:
        connection.close()
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_snapshot_is_read_only_scoped_and_redacts_store_contents(tmp_path):
    database = tmp_path / "state.db"
    _prepare_store(database)
    store_digest = _stable_database_digest(database)

    snapshot = build_snapshot(
        database,
        mode="paper",
        now=datetime.fromtimestamp(1791321010.0, timezone.utc),
        max_age_seconds=60,
    )

    assert snapshot.mode == "paper"
    assert snapshot.account_scope == "bound"
    assert snapshot.account_ref
    assert snapshot.account_ref != "account-secret"
    assert snapshot.audit_integrity == "valid"
    assert snapshot.sources[0].observed_at != snapshot.generated_at
    assert snapshot.watch_summary.active_conditions == {"market_spy_drop": 1}
    assert snapshot.execution_summary is None
    assert _stable_database_digest(database) == store_digest
    serialized = snapshot.model_dump_json()
    for private_value in (
        "TAI_SECRET_SENTINEL",
        "ORDER_SECRET_SENTINEL",
        "private-intent-id",
        "private-client-id",
        "account-secret",
        "untrusted detail",
    ):
        assert private_value not in serialized


def test_snapshot_marks_old_watch_observation_stale(tmp_path):
    database = tmp_path / "state.db"
    _prepare_store(database)

    snapshot = build_snapshot(
        database,
        mode="paper",
        now=datetime.fromtimestamp(1791324600.0, timezone.utc),
        max_age_seconds=60,
    )

    assert snapshot.watch_summary is None
    assert snapshot.sources[0].freshness == "stale"
    assert "stale_watch_state" in snapshot.warnings


def test_snapshot_fails_closed_when_account_scope_is_ambiguous(tmp_path):
    database = tmp_path / "state.db"
    _prepare_store(database, accounts=("account-one", "account-two"))

    snapshot = build_snapshot(
        database,
        mode="paper",
        now=datetime.fromtimestamp(1791321000.0, timezone.utc),
        max_age_seconds=60,
    )

    assert snapshot.account_scope == "ambiguous"
    assert snapshot.account_ref is None
    assert snapshot.watch_summary is None
    assert "ambiguous_account_scope" in snapshot.warnings


def test_snapshot_does_not_fall_back_to_a_different_mode(tmp_path):
    database = tmp_path / "state.db"
    _prepare_store(database)

    snapshot = build_snapshot(
        database,
        mode="live",
        now=datetime.fromtimestamp(1791321000.0, timezone.utc),
        max_age_seconds=60,
    )

    assert snapshot.mode == "live"
    assert snapshot.account_scope == "unknown"
    assert snapshot.watch_summary is None
    assert "account_scope_unavailable" in snapshot.warnings


def test_missing_or_invalid_database_produces_unknown_not_empty_success(tmp_path):
    snapshot = build_snapshot(
        tmp_path / "missing.db",
        mode="paper",
        now=datetime(2026, 10, 7, tzinfo=timezone.utc),
        max_age_seconds=60,
    )

    assert snapshot.audit_integrity == "unknown"
    assert snapshot.execution_summary is None
    assert snapshot.watch_summary is None
    assert "execution_store_unavailable" in snapshot.warnings


def test_invalid_audit_chain_suppresses_operational_summary(tmp_path):
    database = tmp_path / "state.db"
    _prepare_store(database)
    connection = sqlite3.connect(database)
    try:
        connection.execute("UPDATE audit SET payload_json = '{}' WHERE seq = 1")
        connection.commit()
    finally:
        connection.close()

    snapshot = build_snapshot(
        database,
        mode="paper",
        now=datetime.fromtimestamp(1791321000.0, timezone.utc),
        max_age_seconds=60,
    )

    assert snapshot.audit_integrity == "invalid"
    assert snapshot.watch_summary is None
    assert "audit_integrity_invalid" in snapshot.warnings


def test_snapshot_reports_only_allowlisted_project_metadata(tmp_path):
    database = tmp_path / "state.db"
    _prepare_store(database)
    feature = tmp_path / "project" / "specs" / "035-hermes-supervisor"
    feature.mkdir(parents=True)
    (feature / "spec.md").write_text("PRIVATE_PROJECT_SENTINEL", encoding="utf-8")
    (feature / "tasks.md").write_text("- [ ] T001 SECRET_TASK_SENTINEL\n", encoding="utf-8")

    snapshot = build_snapshot(
        database,
        mode="paper",
        now=datetime.fromtimestamp(1791321000.0, timezone.utc),
        max_age_seconds=60,
        project_root=feature.parents[1],
    )

    assert snapshot.project_progress[0].spec_id == "035"
    assert snapshot.project_progress[0].progress_basis == "declaration_only"
    assert snapshot.project_progress[0].open_tasks == 1
    assert snapshot.sources[1].name == "project_specs"
    assert snapshot.sources[1].freshness == "unknown"
    serialized = snapshot.model_dump_json()
    assert "PRIVATE_PROJECT_SENTINEL" not in serialized
    assert "SECRET_TASK_SENTINEL" not in serialized
