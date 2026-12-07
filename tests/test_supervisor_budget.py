"""Atomic admission and fail-closed usage accounting for supervisor work."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from tradingagents.supervisor.budget import BudgetPolicy, parse_usage_report
from tradingagents.supervisor.store import BudgetAdmissionError, SupervisorStore

_FIXTURE = Path(__file__).parent / "fixtures" / "supervisor_usage" / "complete.json"


def _policy(**overrides):
    values = {
        "provider": "test-provider",
        "model": "test-model",
        "max_calls_per_day": 6,
        "max_task_calls": 3,
        "daily_cost_limit_usd": 0.20,
        "max_task_cost_usd": 0.05,
        "max_task_duration_seconds": 60,
        "provider_hard_cap_confirmed": True,
    }
    values.update(overrides)
    return BudgetPolicy.model_validate(values)


def test_provider_hard_cap_is_required_before_reserving(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")

    with pytest.raises(BudgetAdmissionError, match="provider_hard_cap_required"):
        store.reserve("daily-review", _policy(provider_hard_cap_confirmed=False))

    assert store.summary(datetime(2026, 10, 7, tzinfo=timezone.utc))["calls_reserved"] == 0


def test_concurrent_reservations_cannot_exceed_daily_call_limit(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    policy = _policy(
        max_calls_per_day=2, max_task_calls=1, daily_cost_limit_usd=0.20, max_task_cost_usd=0.05
    )

    def reserve(index):
        try:
            return store.reserve(f"task-{index}", policy)
        except BudgetAdmissionError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        reservations = list(pool.map(reserve, range(8)))

    assert sum(reservation is not None for reservation in reservations) == 2
    summary = store.summary(datetime.now(timezone.utc))
    assert summary["calls_reserved"] == 2
    assert summary["accounting_status"] == "known"


def test_unknown_usage_keeps_reservation_and_blocks_the_next_run(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    policy = _policy()
    reservation = store.reserve("daily-review", policy)

    store.settle(reservation.run_id, None, duration_seconds=12.0)

    summary = store.summary(datetime.now(timezone.utc))
    assert summary["accounting_status"] == "unknown"
    assert summary["calls_reserved"] == policy.max_task_calls
    with pytest.raises(BudgetAdmissionError, match="usage_accounting_unknown"):
        store.reserve("next-review", policy)


def test_complete_usage_settles_calls_tokens_and_cost_separately(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    policy = _policy()
    reservation = store.reserve("daily-review", policy)
    report = parse_usage_report(json.loads(_FIXTURE.read_text(encoding="utf-8")))

    store.settle(reservation.run_id, report, duration_seconds=12.0)

    summary = store.summary(datetime.now(timezone.utc))
    assert summary["accounting_status"] == "known"
    assert summary["calls_reserved"] == 0
    assert summary["calls_spent"] == 3
    assert summary["cost_spent_usd"] == Decimal("0.025")
    assert summary["tokens"]["input_tokens"] == 110
    assert summary["tokens"]["output_tokens"] == 35
    assert summary["tokens"]["total_tokens"] == 145


def test_actual_usage_above_reserved_limits_blocks_future_runs(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    policy = _policy(max_task_calls=2, max_task_cost_usd=0.02)
    reservation = store.reserve("daily-review", policy)
    payload = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    report = parse_usage_report(payload)

    store.settle(reservation.run_id, report, duration_seconds=12.0)

    summary = store.summary(datetime.now(timezone.utc))
    assert summary["accounting_status"] == "unknown"
    assert summary["calls_spent"] == 3
    assert summary["cost_spent_usd"] == Decimal("0.025")
    with pytest.raises(BudgetAdmissionError, match="usage_accounting_unknown"):
        store.reserve("next-review", policy)


def test_policy_drift_and_utc_day_boundaries_are_explicit(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    first = _policy()
    instant = datetime(2026, 10, 7, 23, 30, tzinfo=timezone.utc)
    store.reserve("daily-review", first, now=instant)

    with pytest.raises(BudgetAdmissionError, match="budget_policy_changed"):
        store.reserve("next-review", _policy(model="different-model"), now=instant)

    next_day = datetime(2026, 10, 8, 0, 30, tzinfo=timezone.utc)
    summary = store.summary(next_day)
    assert summary["utc_day"] == "2026-10-08"
    assert summary["calls_reserved"] == 0


def test_unknown_run_can_be_reconciled_with_operator_provider_record(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    policy = _policy()
    reservation = store.reserve("daily-review", policy)
    store.settle(reservation.run_id, None, duration_seconds=12.0)

    store.reconcile_unknown(
        reservation.run_id,
        provider_calls=2,
        provider_cost_usd=0.01,
        source_reference="invoice-2026-10-07",
    )

    summary = store.summary(datetime.now(timezone.utc))
    assert summary["accounting_status"] == "known"
    assert summary["calls_reserved"] == 0
    assert summary["calls_spent"] == 2
    assert summary["cost_spent_usd"] == Decimal("0.01")
