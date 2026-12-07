"""Audit inputs follow the actual analysis and approved-send boundaries."""

import pytest

from cli import exec_commands as ec
from tests.test_execution_queue import CONFIG, NOW, _pending
from tests.test_paper_evaluation import _config, _Graph
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionDisabled
from tradingagents.execution.models import IntentState
from tradingagents.execution.pending import process_pending
from tradingagents.execution.runner import run_ticker
from tradingagents.execution.store import ExecutionStore


def test_runner_records_paper_snapshot_and_applied_limits(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    run_ticker(_Graph("Buy"), "AAPL", "2026-01-12", _config(evidence={"enabled": False}),
               FakeBroker(cash=10000, equity=10000), store, audit, "run", lambda t: 100)
    [observation] = [e["payload"] for e in audit.events() if e["type"] == "equity"]
    assert observation.get("version") == 1
    assert observation["account_mode"] == "paper" and observation["trade_date"] == "2026-01-12"
    assert observation["snapshot"]["cash"] == 10000
    assert observation["limits"]["allocated_capital"] == 10000
    [gate] = [e for e in audit.events() if e["type"] == "gate_evidence"]
    assert gate["payload"]["intent"]["qty"] == 10
    assert gate["payload"]["orders_sent_before"] == 0
    [submitted] = [e for e in audit.events() if e["type"] == "submitted"]
    assert gate["seq"] < submitted["seq"] and gate["intent_id"] == submitted["intent_id"]


def test_pending_submission_records_fresh_approval_snapshot(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    broker = FakeBroker(cash=10000, equity=10000)
    outcome = _pending((store, audit, broker))
    assert outcome.state == IntentState.PENDING_APPROVAL
    store.decide(outcome.intent.intent_id, "approve", channel="cli", actor="operator")
    broker.cash = 404
    process_pending(store, broker, CONFIG, audit, now=NOW)
    assert store.get_intent(outcome.intent.intent_id).qty == 4
    samples = [e["payload"] for e in audit.events() if e["type"] == "gate_evidence"]
    assert [p["stage"] for p in samples] == ["proposal", "approved"]
    assert samples[-1]["snapshot"]["cash"] == 404
    assert samples[-1]["intent"]["qty"] == 4


def test_cli_refuses_corrupted_audit_before_price_loading(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    audit = AuditLog(ec._store())
    audit.append("equity", {"equity": 10000})
    with audit.store.connect() as connection:
        connection.execute("UPDATE audit SET payload_json = ?", ('{"equity": 20000}',))
    def no_price_call(symbol):
        pytest.fail("corrupted audit must be refused before loading prices")
    monkeypatch.setattr(ec, "_price_series", no_price_call)
    with pytest.raises(ExecutionDisabled, match="audit"):
        ec._evaluation_report(_config(go_live={
            "min_weeks": 0, "min_decisions": 0, "min_hit_rate_20d_pct": 0,
            "max_drawdown_pct": 100, "min_avg_excess_return_pct": -100,
            "max_inconsistency_pct": 100}))


def test_runner_decision_shares_observation_provenance(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    run_ticker(_Graph("Hold"), "AAPL", "2026-01-12", _config(),
               FakeBroker(cash=10000, equity=10000), store, audit, "run-2", lambda t: 100)
    [decision] = [e["payload"] for e in audit.events() if e["type"] == "decision"]
    assert decision.get("run_id") == "run-2"
    assert decision.get("account_mode") == "paper"


def test_daily_cap_counts_sends_across_different_analysis_dates(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    broker = FakeBroker(cash=10000, equity=10000)
    settings = _config(evidence={"enabled": False})
    settings.limits.max_orders_per_day = 1
    first = run_ticker(_Graph("Buy"), "AAPL", "2026-01-12", settings, broker, store, audit,
                       "first", lambda t: 100, now=lambda: 1_800_000_000)
    second = run_ticker(_Graph("Buy"), "MSFT", "2026-01-13", settings, broker, store, audit,
                        "second", lambda t: 100, now=lambda: 1_800_000_000)
    assert first.state == IntentState.SUBMITTED
    assert second.reason == "max_orders_per_day"
    assert len(broker.orders) == 1
    assert first.intent.execution_date == "2027-01-15"


def test_pending_approval_rechecks_actual_sending_day(tmp_path):
    from tradingagents.execution.approval import ApprovalPolicy

    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    broker = FakeBroker(cash=10000, equity=10000)
    settings = _config(evidence={"enabled": False})
    settings.limits.max_orders_per_day = 1
    queued = run_ticker(_Graph("Buy"), "AAPL", "2026-01-12", settings, broker, store, audit,
                        "queued", lambda t: 100, now=lambda: 1_800_000_000,
                        approval=ApprovalPolicy(mode="manual"))
    assert queued.state == IntentState.PENDING_APPROVAL
    sent = run_ticker(_Graph("Buy"), "MSFT", "2026-01-13", settings, broker, store, audit,
                      "sent", lambda t: 100, now=lambda: 1_800_000_000)
    assert sent.state == IntentState.SUBMITTED
    store.decide(queued.intent.intent_id, "approve", channel="cli", actor="operator")
    process_pending(store, broker, settings, audit, now=1_800_000_000)
    assert store.get_intent(queued.intent.intent_id).reason == "max_orders_per_day"
    assert len(broker.orders) == 1
