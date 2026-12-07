"""Regressions for quota, CLI budgeting and graph cleanup."""

import time

import pytest
from typer.testing import CliRunner

from cli import exec_commands as ec
from tests.test_run_budget import _config
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.models import IntentState
from tradingagents.execution.runner import run_ticker
from tradingagents.execution.store import ExecutionStore


class Graph:
    config = {}

    def __init__(self, rating="Hold", error=None, **kwargs):
        self.rating, self.error = rating, error
        self.calls = 0
        self.closed = False
        self.records = []

    def propagate(self, *args, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return {"final_decision_structured": {"rating": self.rating},
                "final_trade_decision": self.rating}, self.rating

    def close(self):
        self.closed = True

    def record_decision(self, ticker, day, state):
        self.records.append(state)


class OpenCodeGoQuotaError(RuntimeError):
    pass


def config(**extra):
    return _config(universe=["AAPL", "MSFT"], evidence={"enabled": False}, **extra)


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    import yaml

    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "paper")
    broker = FakeBroker(cash=1e5, equity=1e5, next_close=time.time() + 8 * 3600)
    monkeypatch.setattr(ec, "_broker", lambda live=False: broker)
    monkeypatch.setattr(ec, "_telegram", lambda policy: (None, None))
    graphs = []

    def make(**kwargs):
        graph = Graph(**kwargs)
        graphs.append(graph)
        return graph

    monkeypatch.setattr("tradingagents.graph.trading_graph.TradingAgentsGraph", make)

    def write(**extra):
        (tmp_path / "execution.yaml").write_text(yaml.safe_dump(config(**extra).model_dump()))

    write()
    return tmp_path, broker, graphs, write


def test_cli_daily_cap_cannot_admit_a_partial_vote(cli_env):
    home, _, graphs, write = cli_env
    write(budget={"max_analyses_per_day": 1})
    result = CliRunner().invoke(ec.exec_app, ["run", "--universe"])
    assert result.exit_code == 0, result.output
    events = AuditLog(ExecutionStore(home / "state.db")).events()
    assert not [e for e in events if e["type"] == "analysis_started"]
    assert sum(g.calls for g in graphs) == 0


def test_cli_cap_counts_prior_and_current_voting_analyses(cli_env):
    home, _, _, write = cli_env
    write(budget={"max_analyses_per_day": 4})
    audit = AuditLog(ExecutionStore(home / "state.db"))
    audit.append("analysis_started", {"ticker": "OLD"})
    result = CliRunner().invoke(ec.exec_app, ["run", "--universe"])
    assert result.exit_code == 0, result.output
    events = audit.events()
    assert len([e for e in events if e["type"] == "analysis_started"]) == 4
    assert [(e["payload"]["ticker"], e["payload"]["reason"]) for e in events
            if e["type"] == "ticker_skipped"] == [("MSFT", "daily_cap")]


def test_cli_audits_each_no_time_skip(cli_env):
    home, broker, _, _ = cli_env
    broker.next_close = time.time() + 600
    result = CliRunner().invoke(ec.exec_app, ["run", "--universe"])
    assert result.exit_code == 0, result.output
    events = AuditLog(ExecutionStore(home / "state.db")).events()
    assert [e["payload"] for e in events if e["type"] == "ticker_skipped"] == [
        {"ticker": "AAPL", "reason": "no_time"}, {"ticker": "MSFT", "reason": "no_time"}]


def test_quota_error_cannot_submit_other_buy_votes(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    broker = FakeBroker(cash=1e5, equity=1e5)
    extras = [Graph("Buy"), Graph("Buy")]
    factory = iter(extras)
    result = run_ticker(Graph(error=OpenCodeGoQuotaError("quota")), "AAPL", "2026-09-30",
                        config(), broker, store, AuditLog(store), "run", lambda t: 100,
                        make_graph=lambda: next(factory))
    assert result.reason == "quota"
    assert result.state != IntentState.SUBMITTED
    assert broker.orders == {}
    assert all(g.closed for g in extras)


def test_sequential_votes_stop_spending_after_quota(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    graph = Graph(error=OpenCodeGoQuotaError("quota"))
    result = run_ticker(graph, "AAPL", "2026-09-30", config(),
                        FakeBroker(cash=1e5, equity=1e5), store, AuditLog(store), "r", lambda t: 100)
    assert graph.calls == 1
    assert result.reason == "quota"


def test_cli_closes_every_owned_graph(cli_env):
    _, _, graphs, _ = cli_env
    result = CliRunner().invoke(ec.exec_app, ["run", "--universe"])
    assert result.exit_code == 0, result.output
    assert graphs and all(g.closed for g in graphs)


def test_vote_records_one_consensus_decision(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    graph = Graph("Buy")
    result = run_ticker(graph, "AAPL", "2026-09-30", config(),
                        FakeBroker(cash=1e5, equity=1e5), store, AuditLog(store), "r", lambda t: 100)
    assert result.state == IntentState.SUBMITTED
    assert len(graph.records) == 1
    assert graph.records[0]["final_decision_structured"]["rating"] == "Buy"


def test_quota_skips_are_not_counted_as_failed_analyses(tmp_path):
    from tradingagents.execution.budget import usage_by_day

    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    run_ticker(Graph(error=OpenCodeGoQuotaError("quota")), "AAPL", "2026-09-30", config(),
               FakeBroker(cash=1e5, equity=1e5), store, audit, "r", lambda t: 100)
    [usage] = usage_by_day(audit.events())
    assert usage["analyses"] == 1
    assert usage["failures"] == 1


def test_consensus_memory_keeps_actual_rating_with_dissent(tmp_path):
    from tradingagents.agents.utils.memory import TradingMemoryLog

    memory = TradingMemoryLog({"memory_log_path": str(tmp_path / "memory.md")})
    graph = Graph("Buy")
    graph.record_decision = lambda ticker, day, state: memory.store_decision(
        ticker, day, state["final_trade_decision"])
    extras = iter([Graph("Buy"), Graph("Sell")])
    store = ExecutionStore(tmp_path / "s.db")
    run_ticker(graph, "AAPL", "2026-09-30", config(), FakeBroker(cash=1e5, equity=1e5),
               store, AuditLog(store), "r", lambda t: 100, make_graph=lambda: next(extras))
    [entry] = memory.load_entries()
    assert entry["rating"] == "Buy"


def test_runner_reconciles_order_that_becomes_visible_later(tmp_path):
    class DelayedBroker(FakeBroker):
        visible = False

        def find_order(self, client_order_id):
            return super().find_order(client_order_id) if self.visible else None

    broker = DelayedBroker(cash=1e5, equity=1e5, fail_next="unknown")
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)

    def run():
        return run_ticker(Graph("Buy"), "AAPL", "2026-09-30", config(), broker,
                          store, audit, "r", lambda t: 100)

    assert run().state == IntentState.UNKNOWN
    broker.visible = True
    assert run().state == IntentState.SUBMITTED
    assert len(broker.orders) == 1
    assert any(e["type"] == "reconciliation" for e in audit.events())


def test_cli_quota_stops_notifies_once_and_closes_graphs(cli_env, monkeypatch):
    home, _, _, _ = cli_env
    alerts, graphs = [], []

    class Notifier:
        def alert(self, text):
            alerts.append(text)

    monkeypatch.setattr(ec, "_telegram", lambda policy: (None, Notifier()))

    def make(**kwargs):
        graph = Graph(error=OpenCodeGoQuotaError("quota"))
        graphs.append(graph)
        return graph

    monkeypatch.setattr("tradingagents.graph.trading_graph.TradingAgentsGraph", make)
    result = CliRunner().invoke(ec.exec_app, ["run", "--universe"])
    assert result.exit_code == 0, result.output
    assert len(alerts) == 1
    assert all(g.closed for g in graphs)
    events = AuditLog(ExecutionStore(home / "state.db")).events()
    assert len([e for e in events if e["type"] == "quota_stop"]) == 1
    assert any(e["type"] == "ticker_skipped" and e["payload"]["reason"] == "quota" for e in events)


def test_cli_admitted_ticker_cannot_start_analyses_after_other_ticker_quota(cli_env, monkeypatch):
    import threading

    _, _, _, write = cli_env
    write(concurrency=2)
    late_ready, quota_seen = threading.Event(), threading.Event()
    late_calls = []

    class ConcurrentGraph(Graph):
        def settle_pending(self, ticker):
            if ticker == "MSFT":
                late_ready.set()
                assert quota_seen.wait(10)
            else:
                assert late_ready.wait(10)

        def propagate(self, ticker, *args, **kwargs):
            if ticker == "AAPL":
                raise OpenCodeGoQuotaError("quota")
            late_calls.append(ticker)
            return super().propagate(ticker, *args, **kwargs)

    class Notifier:
        def alert(self, text):
            quota_seen.set()

    monkeypatch.setattr(ec, "_telegram", lambda policy: (None, Notifier()))
    monkeypatch.setattr("tradingagents.graph.trading_graph.TradingAgentsGraph", ConcurrentGraph)
    result = CliRunner().invoke(ec.exec_app, ["run", "--universe"])
    assert result.exit_code == 0, result.output
    assert quota_seen.is_set()
    assert late_calls == []


def test_directional_consensus_is_recorded_even_without_executable_quantity(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    graph = Graph("Sell")
    result = run_ticker(graph, "AAPL", "2026-09-30", config(),
                        FakeBroker(cash=1e5, equity=1e5), store, AuditLog(store), "r", lambda t: 100)
    assert result.reason == "no_action"
    assert len(graph.records) == 1


def test_voting_restores_callers_graph_identity_and_persistence_flags(tmp_path):
    class PartitionedGraph(Graph):
        def configure_run_identity(self, identity, *, record_decision=True, resolve_pending=True):
            self._run_identity = identity
            self._record_run_decision = record_decision
            self._resolve_run_pending = resolve_pending

    graph = PartitionedGraph()
    graph.configure_run_identity("original", record_decision=True, resolve_pending=False)
    store = ExecutionStore(tmp_path / "s.db")
    run_ticker(graph, "AAPL", "2026-09-30", config(), FakeBroker(cash=1e5, equity=1e5),
               store, AuditLog(store), "r", lambda t: 100)
    assert graph._run_identity == "original"
    assert graph._record_run_decision is True
    assert graph._resolve_run_pending is False
