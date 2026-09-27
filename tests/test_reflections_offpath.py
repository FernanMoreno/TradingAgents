"""Reflections off the analysis critical path (spec 017)."""

import threading
import time
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from tradingagents.agents.utils.memory import TradingMemoryLog
from tradingagents.dataflows.config import get_config, run_config
from tradingagents.graph.trading_graph import TradingAgentsGraph

DECISION = "Rating: Buy\nBuy it."


def _graph_mock(tmp_path, **config):
    log = TradingMemoryLog({"memory_log_path": str(tmp_path / "mem.md")})
    graph = MagicMock(spec=TradingAgentsGraph)
    graph.config = config
    graph.memory_log = log
    graph._fetch_returns = MagicMock(return_value=(0.05, 0.02, 5, "2026-01-12"))
    graph.propagator = MagicMock()
    graph.reflector = MagicMock()
    return graph, log


@pytest.mark.unit
@pytest.mark.parametrize("flag,expected", [(None, True), (True, True), (False, False)])
def test_create_run_state_respects_the_flag(tmp_path, flag, expected):
    config = {} if flag is None else {"resolve_pending_on_run": flag}
    graph, _ = _graph_mock(tmp_path, **config)
    TradingAgentsGraph.create_run_state(graph, "NVDA", "2026-01-20")
    assert graph._resolve_pending_entries.called is expected


@pytest.mark.unit
def test_env_var_sets_the_flag(monkeypatch):
    import importlib

    from tradingagents import default_config

    assert default_config.DEFAULT_CONFIG["resolve_pending_on_run"] is True
    monkeypatch.setenv("TRADINGAGENTS_RESOLVE_PENDING_ON_RUN", "false")
    try:
        assert importlib.reload(default_config).DEFAULT_CONFIG["resolve_pending_on_run"] is False
    finally:
        monkeypatch.delenv("TRADINGAGENTS_RESOLVE_PENDING_ON_RUN")
        importlib.reload(default_config)


@pytest.mark.unit
def test_pending_entries_are_reflected_concurrently_and_written_once(tmp_path):
    graph, log = _graph_mock(tmp_path)
    for day in ("2026-01-05", "2026-01-06", "2026-01-07"):
        log.store_decision("NVDA", day, DECISION)
    active, peak, lock = [0], [0], threading.Lock()

    def reflect(**kw):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.2)
        with lock:
            active[0] -= 1
        if kw["raw_return"] < 0:
            raise RuntimeError("never")
        return "lesson"

    graph.reflector.reflect_on_final_decision.side_effect = reflect
    writes = []
    real = log.batch_update_with_outcomes
    log.batch_update_with_outcomes = lambda updates: writes.append(updates) or real(updates)
    start = time.perf_counter()
    TradingAgentsGraph._resolve_pending_entries(graph, "NVDA")
    assert time.perf_counter() - start < 0.5
    assert peak[0] > 1
    assert len(writes) == 1 and [u["trade_date"] for u in writes[0]] == ["2026-01-05", "2026-01-06",
                                                                          "2026-01-07"]
    assert log.get_pending_entries() == []


@pytest.mark.unit
def test_a_failed_reflection_stays_pending(tmp_path):
    graph, log = _graph_mock(tmp_path)
    log.store_decision("NVDA", "2026-01-05", DECISION)
    log.store_decision("NVDA", "2026-01-06", DECISION)
    calls = []

    def reflect(**kw):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("provider down")
        return "lesson"

    graph.reflector.reflect_on_final_decision.side_effect = reflect
    TradingAgentsGraph._resolve_pending_entries(graph, "NVDA")
    assert len(log.get_pending_entries()) == 1


@pytest.mark.unit
def test_worker_threads_see_the_run_config(tmp_path):
    graph, log = _graph_mock(tmp_path)
    log.store_decision("NVDA", "2026-01-05", DECISION)
    log.store_decision("NVDA", "2026-01-06", DECISION)
    seen = []
    graph.reflector.reflect_on_final_decision.side_effect = (
        lambda **kw: seen.append(get_config().get("marker")) or "lesson")
    with run_config({"marker": "run-42"}):
        TradingAgentsGraph._resolve_pending_entries(graph, "NVDA")
    assert seen == ["run-42", "run-42"]


# --- exec reflect ---------------------------------------------------------------------------

_YAML = ("limits: {allocated_capital: 10000, max_position_pct: 10, max_concentration_pct: 25,"
         " max_daily_loss_pct: 2, max_orders_per_day: 5, price_band_pct: 1,"
         " max_consecutive_failures: 3}\nuniverse: [AAPL, MSFT]\nsizing_mode: table\n"
         "rating_weights: {Buy: 1.0}\n")


@pytest.mark.unit
def test_exec_reflect_settles_the_universe_and_audits_counts(tmp_path, monkeypatch):
    from cli.exec_commands import exec_app
    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.store import ExecutionStore

    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    (tmp_path / "execution.yaml").write_text(_YAML, encoding="utf-8")
    pending = {"AAPL": [1, 2], "MSFT": [1]}
    settled = []

    class FakeGraph:
        def __init__(self, **kwargs):
            self.memory_log = MagicMock()
            self.memory_log.get_pending_entries.side_effect = lambda: [
                {"ticker": t} for t, entries in pending.items() for _ in entries]

        def settle_pending(self, ticker):
            settled.append(ticker)
            pending[ticker] = pending[ticker][1:]   # one resolved per ticker

    monkeypatch.setattr("tradingagents.graph.trading_graph.TradingAgentsGraph", FakeGraph)
    result = CliRunner().invoke(exec_app, ["reflect"])
    assert result.exit_code == 0, result.output
    assert settled == ["AAPL", "MSFT"]
    assert "2 resolved" in result.output and "1 still pending" in result.output
    [event] = [e for e in AuditLog(ExecutionStore(tmp_path / "state.db")).events()
               if e["type"] == "reflections"]
    assert event["payload"] == {"resolved": 2, "pending": 1, "tickers": 2}
