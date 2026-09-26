"""Unattended daily run (US5): closed-market skip and per-ticker failure isolation."""

import pytest

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.models import IntentState
from tradingagents.execution.runner import RunOutcome
from tradingagents.execution.schedule import run_universe
from tradingagents.execution.store import ExecutionStore


@pytest.fixture()
def audit(tmp_path):
    return AuditLog(ExecutionStore(tmp_path / "s.db"))


@pytest.mark.unit
def test_closed_market_skips_everything_and_audits_once(audit):
    calls = []
    summary = run_universe(["AAPL", "MSFT"], lambda t: calls.append(t), market_open=lambda: False,
                           audit=audit)
    assert calls == [] and summary.skipped_reason == "market_closed"
    assert [e["type"] for e in audit.events()] == ["run_skipped"]


@pytest.mark.unit
def test_every_ticker_runs_and_outcomes_are_collected(audit):
    def run_one(ticker):
        return RunOutcome(None, IntentState.SUBMITTED if ticker == "AAPL" else None,
                          None if ticker == "AAPL" else "no_action")

    summary = run_universe(["AAPL", "MSFT"], run_one, market_open=lambda: True, audit=audit)
    assert [t for t, _ in summary.results] == ["AAPL", "MSFT"]
    assert summary.errors == []


@pytest.mark.unit
def test_one_failing_ticker_does_not_stop_the_rest(audit):
    def run_one(ticker):
        if ticker == "MSFT":
            raise RuntimeError("LLM quota exceeded")
        return RunOutcome(None, None, "no_action")

    summary = run_universe(["AAPL", "MSFT", "NVDA"], run_one, market_open=lambda: True, audit=audit)
    assert [t for t, _ in summary.results] == ["AAPL", "NVDA"]
    assert summary.errors == [("MSFT", "LLM quota exceeded")]
    assert any(e["type"] == "ticker_error" and e["payload"]["ticker"] == "MSFT" for e in audit.events())


@pytest.mark.unit
def test_market_check_can_be_skipped(audit):
    calls = []
    run_universe(["AAPL"], lambda t: calls.append(t) or RunOutcome(None, None, "no_action"),
                 market_open=None, audit=audit)
    assert calls == ["AAPL"]
