"""Legacy sends retain authenticated UTC boundaries or reserve every day."""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from tests.test_execution_risk import _config, _intent, _snapshot
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.gate import evaluate
from tradingagents.execution.models import IntentState
from tradingagents.execution.store import ExecutionStore


def _epoch(iso):
    return datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp()


def _boundary(audit, event_type="submitted", at=None, intent_id="i", **payload):
    with patch("tradingagents.execution.audit.time.time", return_value=at or _epoch("2026-09-25T12:00:00")):
        audit.append(event_type, payload, intent_id=intent_id)


@pytest.fixture
def env(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    store.insert_intent(_intent(state=IntentState.SUBMITTED, trade_date="2020-01-01"))
    with store.connect() as conn:
        conn.execute("UPDATE intents SET body=json_remove(body,'$.execution_date')")
    return store, AuditLog(store)


def test_authenticated_legacy_send_blocks_current_day_gate(env):
    store, audit = env
    _boundary(audit, client_order_id="c")
    config = _config()
    config.limits.max_orders_per_day = 1
    fresh = _intent(ticker="MSFT", execution_date="2026-09-25")
    assert audit.verify() == (True, None)
    assert store.orders_sent_on("2026-09-25") == 1
    assert evaluate(fresh, _snapshot(), config, store).reason == "max_orders_per_day"
    assert store.get_intent("i").trade_date == "2020-01-01"


@pytest.mark.parametrize("event_type", ["submitted", "unknown_result"])
@pytest.mark.parametrize("timestamp,day", [("2026-09-24T23:59:59", "2026-09-24"),
                                            ("2026-09-25T00:00:00", "2026-09-25")])
def test_legacy_boundary_uses_utc_midnight(env, event_type, timestamp, day):
    store, audit = env
    _boundary(audit, event_type, _epoch(timestamp))
    assert store.orders_sent_on(day) == 1
    assert store.orders_sent_on("2026-09-26") == 0


def test_first_ledger_boundary_wins_not_min_timestamp_or_reconciliation(env):
    store, audit = env
    _boundary(audit, "reconciliation", _epoch("2026-09-23T12:00:00"), status="found")
    _boundary(audit, "unknown_result", _epoch("2026-09-25T12:00:00"), error="timeout")
    _boundary(audit, "submitted", _epoch("2026-09-24T12:00:00"), client_order_id="c")
    _boundary(audit, "submitted", _epoch("2026-09-26T12:00:00"), client_order_id="c")
    assert store.orders_sent_on("2026-09-25") == 1
    assert store.orders_sent_on("2026-09-24") == 0
    assert store.orders_sent_on("2026-09-26") == 0


def test_explicit_date_wins_even_without_legacy_evidence(env):
    store, audit = env
    intent = store.get_intent("i").model_copy(update={"execution_date": "2026-09-24"})
    store.replace_body(intent)
    _boundary(audit, client_order_id="c")
    assert store.orders_sent_on("2026-09-24") == 1
    assert store.orders_sent_on("2026-09-25") == 0


@pytest.mark.parametrize("evidence", ["absent", "wrong_intent", "wrong_client", "wrong_type",
                                       "bad_timestamp", "future_timestamp", "corrupt_hash", "bad_payload"])
def test_uncertain_legacy_send_reserves_every_queried_day(env, evidence):
    store, audit = env
    if evidence == "wrong_intent":
        _boundary(audit, intent_id="foreign")
    elif evidence == "wrong_client":
        _boundary(audit, client_order_id="foreign")
    elif evidence == "wrong_type":
        _boundary(audit, "pending")
    elif evidence == "bad_timestamp":
        _boundary(audit, at="invalid")
    elif evidence == "future_timestamp":
        _boundary(audit, at=_epoch("2099-01-01T00:00:00"))
    elif evidence in {"corrupt_hash", "bad_payload"}:
        _boundary(audit, client_order_id="c")
        with store.connect() as conn:
            if evidence == "corrupt_hash":
                conn.execute("UPDATE audit SET hash='corrupt'")
            else:
                conn.execute("UPDATE audit SET payload_json='not JSON'")
    for day in ("2020-01-01", "2026-09-25", "2026-09-26"):
        assert store.orders_sent_on(day) == 1


def test_invalid_first_boundary_cannot_be_repaired_by_later_duplicate(env):
    store, audit = env
    _boundary(audit, client_order_id="foreign")
    _boundary(audit, "submitted", _epoch("2026-09-26T12:00:00"), client_order_id="c")
    assert store.orders_sent_on("2026-09-25") == 1
    assert store.orders_sent_on("2026-09-27") == 1


@pytest.mark.parametrize("value", ["invalid", "2026-02-30", "20260925", "", "2026-W39-5"])
def test_invalid_explicit_date_is_uncertain_even_with_a_valid_boundary(env, value):
    store, audit = env
    store.replace_body(store.get_intent("i").model_copy(update={"execution_date": value}))
    _boundary(audit, client_order_id="c")
    assert store.orders_sent_on("2026-09-26") == 1


def test_non_sent_states_do_not_gain_reservations(env):
    store, audit = env
    _boundary(audit, client_order_id="c")
    store.transition("i", IntentState.SUBMITTED, IntentState.FAILED)
    assert store.orders_sent_on("2026-09-25") == 0


def test_authenticated_boundary_with_non_object_payload_stays_uncertain(env):
    store, audit = env
    with patch("tradingagents.execution.audit.time.time", return_value=_epoch("2026-09-25T12:00:00")):
        audit.append("submitted", ["not a provenance object"], intent_id="i")
    assert audit.verify() == (True, None)
    assert store.orders_sent_on("2026-09-26") == 1


def test_non_json_sqlite_payload_type_cannot_release_legacy_reservation(env):
    store, audit = env
    _boundary(audit, client_order_id="c")
    with store.connect() as conn:
        conn.execute("UPDATE audit SET payload_json=?", (b"invalid SQLite blob",))
    assert store.orders_sent_on("2026-09-26") == 1
