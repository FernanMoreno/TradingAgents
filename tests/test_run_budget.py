"""Time and quota budget for one execution run (spec 031)."""

import threading
import time

import pytest
from typer.testing import CliRunner

import cli.exec_commands as ec
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.budget import (
    RunGovernor,
    estimate_ticker_seconds,
    plan_run,
    project,
    usage_by_day,
)
from tradingagents.execution.config import ExecutionConfig, RunBudget
from tradingagents.execution.models import MarketClock
from tradingagents.execution.runner import RunOutcome, run_ticker
from tradingagents.execution.schedule import run_universe, run_universe_parallel
from tradingagents.execution.store import ExecutionStore

HOUR = 3600.0


def _config(**extra):
    return ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL", "MSFT", "NVDA"], "sizing_mode": "table",
        "rating_weights": {"Buy": 1.0}, **extra})


@pytest.fixture()
def audit(tmp_path):
    return AuditLog(ExecutionStore(tmp_path / "s.db"))


# --- plan ------------------------------------------------------------------------------------


@pytest.mark.unit
def test_held_tickers_come_first():
    plan = plan_run(["AAPL", "MSFT", "NVDA"], held={"NVDA"}, now=0, deadline=10 * HOUR,
                    per_ticker_seconds=1800, workers=1)
    assert plan.order == ["NVDA", "AAPL", "MSFT"] and plan.skipped == []


@pytest.mark.unit
def test_tickers_that_cannot_finish_are_skipped_with_a_reason():
    plan = plan_run(["A", "B", "C", "D"], held={"D"}, now=0, deadline=2 * HOUR,
                    per_ticker_seconds=1800, workers=2)
    assert plan.order == ["D", "A", "B", "C"] and plan.skipped == []          # 2 batches fit in 2 h
    tight = plan_run(["A", "B", "C", "D"], held={"D"}, now=0, deadline=0.9 * HOUR,
                     per_ticker_seconds=1800, workers=2)
    assert tight.order == ["D", "A"] and tight.skipped == [("B", "no_time"), ("C", "no_time")]


@pytest.mark.unit
def test_estimate_uses_the_slowest_run_of_past_votes():
    events = [{"type": "vote", "payload": {"runs": [{"seconds": 600}, {"seconds": 1200}]}},
              {"type": "vote", "payload": {"runs": [{"seconds": 2400}, {"seconds": 900}]}},
              {"type": "vote", "payload": {"runs": [{"seconds": 1800}]}}]
    assert estimate_ticker_seconds(events, default=999) == 1800     # median of 1200, 2400, 1800
    assert estimate_ticker_seconds([], default=999) == 999


# --- governor ----------------------------------------------------------------------------------


def _gov(clock, **kw):
    return RunGovernor(deadline=kw.pop("deadline", 1000.0), workers=kw.pop("workers", 3),
                       budget=kw.pop("budget", RunBudget()), analyses_today=kw.pop("analyses_today", 0),
                       clock=clock)


@pytest.mark.unit
def test_no_ticker_enters_after_the_deadline():
    now = [0.0]
    gov = _gov(lambda: now[0])
    assert gov.enter("A", 3) is None
    gov.leave()
    now[0] = 1000.0
    assert gov.enter("B", 3) == "deadline"


@pytest.mark.unit
def test_failure_rate_lowers_the_limit_and_recovers():
    now = [0.0]
    gov = _gov(lambda: now[0])
    gov.observe(None)
    gov.observe("OpenAITimeoutError")
    assert gov.limit() == 3                  # fewer than 3 samples: no change
    gov.observe("OpenAIConnectionError")
    assert gov.limit() == 2                  # 2 of 3 failed
    now[0] = 2 * HOUR                        # the window forgets old results
    assert gov.limit() == 3


@pytest.mark.unit
def test_quota_error_stops_new_tickers():
    gov = _gov(lambda: 0.0)
    gov.observe("OpenCodeGoQuotaError")
    assert gov.enter("A", 3) == "quota"


@pytest.mark.unit
def test_daily_analysis_cap():
    gov = _gov(lambda: 0.0, budget=RunBudget(max_analyses_per_day=27), analyses_today=25)
    assert gov.enter("A", 3) == "daily_cap"
    gov = _gov(lambda: 0.0, budget=RunBudget(max_analyses_per_day=27), analyses_today=24)
    assert gov.enter("A", 3) is None and gov.analyses_today == 27


@pytest.mark.unit
def test_active_tickers_never_exceed_the_current_limit():
    gov = _gov(lambda: 0.0, workers=3, deadline=1e9)
    gov.observe("E1")
    gov.observe("E2")
    gov.observe("E3")                        # limit is now 2
    active, peak, lock = [0], [0], threading.Lock()

    def work(name):
        assert gov.enter(name, 1) is None
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        gov.leave()

    threads = [threading.Thread(target=work, args=(f"T{i}",)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 2


# --- schedule --------------------------------------------------------------------------------


@pytest.mark.unit
def test_sequential_run_skips_after_the_deadline_and_audits(audit):
    now = [0.0]
    gov = _gov(lambda: now[0], workers=1)

    def run_one(ticker):
        now[0] = 2000.0                      # the first ticker uses all the time
        return RunOutcome(None, None, "no_action")

    summary = run_universe(["A", "B"], run_one, market_open=None, audit=audit, governor=gov)
    assert [t for t, _ in summary.results] == ["A"] and summary.skipped == [("B", "deadline")]
    [event] = [e for e in audit.events() if e["type"] == "ticker_skipped"]
    assert event["payload"] == {"ticker": "B", "reason": "deadline"}


@pytest.mark.unit
def test_parallel_run_skips_and_reports(audit):
    now = [0.0]
    gov = _gov(lambda: now[0], workers=1)

    def make():
        def run_one(ticker):
            now[0] = 2000.0
            return RunOutcome(None, None, "no_action")
        return run_one

    summary = run_universe_parallel(["A", "B", "C"], make, 1, None, audit, governor=gov)
    assert len(summary.results) == 1 and {t for t, _ in summary.skipped} == {"B", "C"} - {
        t for t, _ in summary.results}


# --- runner ----------------------------------------------------------------------------------


class _Graph:
    config = {}

    def __init__(self, fail=False):
        self.fail = fail

    def propagate(self, ticker, trade_date, portfolio=None):
        if self.fail:
            raise TimeoutError("stalled")
        return {"final_decision_structured": {"rating": "Hold"}, "trader_proposal_structured": None}, "Hold"


@pytest.mark.unit
def test_runner_reports_every_analysis_and_audits_starts(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    seen = []
    graphs = iter([_Graph(), _Graph(fail=True)])
    run_ticker(_Graph(), "AAPL", "2026-09-30", _config(vote_runs=3, vote_quorum=2),
               FakeBroker(cash=1e5, equity=1e5), store, audit, run_id="r",
               reference_price=lambda t: 100.0, make_graph=lambda: next(graphs), observer=seen.append)
    assert sorted(seen, key=str) == [None, None, "TimeoutError"]
    assert len([e for e in audit.events() if e["type"] == "analysis_started"]) == 3


# --- clock, usage and projection ---------------------------------------------------------------


@pytest.mark.unit
def test_clock_carries_the_next_close():
    assert MarketClock(is_open=True).next_close is None
    assert FakeBroker(cash=1, equity=1, next_close=123.0).clock().next_close == 123.0


@pytest.mark.unit
def test_usage_by_day_and_projection():
    events = [
        {"type": "analysis_started", "at": 1_790_000_000, "payload": {"ticker": "A"}},
        {"type": "analysis_started", "at": 1_790_000_100, "payload": {"ticker": "A"}},
        {"type": "llm_timings", "at": 1_790_000_200,
         "payload": {"by_node": {"X": {"seconds": 600.0, "input_tokens": 100, "output_tokens": 50}}}},
        {"type": "ticker_error", "at": 1_790_000_300, "payload": {"ticker": "A", "error": "boom"}},
        {"type": "vote", "at": 1_790_000_400, "payload": {"runs": [{"error": "TimeoutError"}, {"error": None}]}},
    ]
    [day] = usage_by_day(events)
    assert day["analyses"] == 2 and day["minutes"] == 10.0 and day["tokens"] == 150
    assert day["failures"] == 2
    projection = project(_config(vote_runs=3), per_ticker_seconds=1800, workers=1)
    assert projection == {"tickers": 3, "analyses": 9, "minutes": 90.0}


# --- CLI -------------------------------------------------------------------------------------------

_YAML = ("limits: {allocated_capital: 10000, max_position_pct: 10, max_concentration_pct: 25,"
         " max_daily_loss_pct: 2, max_orders_per_day: 5, price_band_pct: 1,"
         " max_consecutive_failures: 3}\nuniverse: [AAPL, MSFT]\nsizing_mode: table\n"
         "rating_weights: {Buy: 1.0}\nevidence: {enabled: false}\n")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    monkeypatch.delenv("TRADINGAGENTS_EXEC_MODE", raising=False)
    (tmp_path / "execution.yaml").write_text(_YAML, encoding="utf-8")
    return tmp_path


@pytest.mark.unit
def test_exec_run_skips_everything_when_the_close_is_too_near(home, monkeypatch):
    broker = FakeBroker(cash=1e5, equity=1e5, next_close=time.time() + 600)   # 10 min to the close
    monkeypatch.setattr(ec, "_broker", lambda live=False: broker)
    monkeypatch.setattr("tradingagents.graph.trading_graph.TradingAgentsGraph", lambda **k: object())
    result = CliRunner().invoke(ec.exec_app, ["run", "--universe"])
    assert result.exit_code == 0, result.output
    assert "skipped" in result.output.lower() and "no_time" in result.output
    events = AuditLog(ExecutionStore(home / "state.db")).events()
    [plan] = [e for e in events if e["type"] == "run_plan"]
    assert plan["payload"]["order"] == [] and len(plan["payload"]["skipped"]) == 2


@pytest.mark.unit
def test_exec_budget_prints_usage_and_projection(home):
    result = CliRunner().invoke(ec.exec_app, ["budget"])
    assert result.exit_code == 0, result.output
    assert "Projection" in result.output and "analyses" in result.output
