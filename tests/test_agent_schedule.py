from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.mandate import AgentMandate
from tradingagents.execution.schedule import (
    OperatorQuotaExhausted,
    run_scheduled_operator_wake,
)
from tradingagents.execution.store import ExecutionStore


def _mandate(now):
    return AgentMandate.model_validate({
        "mandate_id": "mandate-schedule-test",
        "environment": "live",
        "account_scope": "account-schedule-test",
        "universe": [{
            "isin": "DE0007164600", "exchange_id": "LSX", "currency": "EUR",
        }],
        "tier": "stage",
        "max_orders_per_session": 5,
        "max_notional_per_session": 1000,
        "valid_from": now - timedelta(minutes=1),
        "valid_until": now + timedelta(hours=1),
        "max_wait_seconds": 20,
        "max_session_minutes": 10,
    })


def _run(store, mandate, now, invoke, *, market_open=True, **kwargs):
    return run_scheduled_operator_wake(
        store=store,
        audit=AuditLog(store),
        mandate=mandate,
        holder="codex-schedule-test",
        market_clock=lambda _exchange: {"is_open": market_open},
        invoke=invoke,
        now=lambda: now.timestamp(),
        monotonic=lambda: 100.0,
        **kwargs,
    )


def test_closed_market_and_missed_wake_skip_before_client_start(tmp_path):
    now = datetime.now(timezone.utc)
    mandate = _mandate(now)
    store = ExecutionStore(tmp_path / "state.db")
    calls = []

    closed = _run(store, mandate, now, lambda **_kwargs: calls.append("closed"), market_open=False)
    missed = _run(
        store, mandate, now, lambda **_kwargs: calls.append("missed"),
        scheduled_at=(now - timedelta(minutes=5)).timestamp(), max_lateness_seconds=30,
    )
    mismatch = _run(
        store, mandate, now, lambda **_kwargs: calls.append("mismatch"),
        account_scope_check=lambda: False,
    )
    unauthorized = _run(
        store, mandate, now, lambda **_kwargs: calls.append("unauthorized"),
        authorization_check=lambda: False,
    )

    assert closed["status"] == "market_closed"
    assert missed["status"] == "missed_wake"
    assert mismatch["status"] == "account_scope_mismatch"
    assert unauthorized["status"] == "live_authorization_unavailable"
    assert calls == []
    with store.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM operator_leases").fetchone()[0] == 0


def test_wake_lease_blocks_overlap_and_summary_is_sanitized(tmp_path):
    now = datetime.now(timezone.utc)
    mandate = _mandate(now)
    store = ExecutionStore(tmp_path / "state.db")
    nested = []

    def invoke(**context):
        assert context["lease_check"]() is True
        nested.append(_run(store, mandate, now, lambda **_kwargs: None))
        return {
            "iterations": 3, "triggers": 2, "staged_intents": 1,
            "refusals": 1, "stop_reason": "session_complete", "response": "private",
        }

    result = _run(store, mandate, now, invoke)

    assert result["status"] == "completed"
    assert nested[0]["status"] == "lease_held"
    assert result["summary"] == {
        "iterations": 3, "triggers": 2, "staged_intents": 1,
        "refusals": 1, "stop_reason": "session_complete",
    }
    with store.read() as conn:
        row = conn.execute("SELECT summary_json FROM operator_wake_runs").fetchone()
    assert "private" not in row["summary_json"]


def test_quota_exhaustion_pauses_until_owner_resume(tmp_path):
    now = datetime.now(timezone.utc)
    mandate = _mandate(now)
    store = ExecutionStore(tmp_path / "state.db")
    calls = []

    result = _run(
        store, mandate, now,
        lambda **_kwargs: (calls.append("call"), (_ for _ in ()).throw(OperatorQuotaExhausted()))[-1],
    )
    paused = _run(store, mandate, now, lambda **_kwargs: calls.append("again"))

    assert result["status"] == "schedule_paused"
    assert result["reason"] == "provider_quota_exhausted"
    assert paused["reason"] == "provider_quota_exhausted"
    assert calls == ["call"]
    with pytest.raises(PermissionError, match="owner confirmation"):
        store.resume_operator_schedule(result["scope_id"], owner_confirmed=False)
    resumed = store.resume_operator_schedule(result["scope_id"], owner_confirmed=True)
    assert resumed["paused"] is False


def test_repeated_failures_pause_and_provider_quota_is_shared_across_threads(tmp_path):
    now = datetime.now(timezone.utc)
    mandate = _mandate(now)
    store = ExecutionStore(tmp_path / "state.db")

    def failing(**_kwargs):
        raise RuntimeError("private failure")

    first = _run(store, mandate, now, failing, pause_after_failures=2)
    second = _run(store, mandate, now, failing, pause_after_failures=2)

    assert first["status"] == "failed"
    assert second["status"] == "schedule_paused"
    assert second["reason"] == "repeated_tool_failures"
    assert "private failure" not in str(second)

    def consume(_index):
        return store.consume_provider_quota("openai", "2026-12-15T10", 1, 5)["allowed"]

    with ThreadPoolExecutor(max_workers=10) as pool:
        allowed = list(pool.map(consume, range(10)))
    assert sum(allowed) == 5
