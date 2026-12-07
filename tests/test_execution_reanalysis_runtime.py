"""Daemon dispatch stays serial, defers safely, and does not own the watch thread."""

import threading
import time

from typer.testing import CliRunner

import cli.exec_commands as ec
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.reanalysis import SerialReanalysisWorker
from tradingagents.execution.store import ExecutionStore


def _config():
    return ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10,
                   "max_concentration_pct": 25, "max_daily_loss_pct": 2,
                   "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL"], "sizing_mode": "table", "rating_weights": {"Buy": 1},
        "vote_runs": 1, "vote_quorum": 1, "evidence": {"enabled": False},
        "budget": {"max_analyses_per_day": 24},
        "watch": {"enabled": True, "interval_seconds": 60,
                  "max_quote_age_seconds": 90, "provider_timeout_seconds": 3,
                  "failure_notification_threshold": 2,
                  "event_reanalysis": {"enabled": True}},
    })


def _queued(store, session):
    return store.enqueue_event_trigger(
        account_key="fake-paper", mode="paper", ticker="AAPL", kind="sec_8k",
        source_id="filing-1", event_at=100, observed_at=101,
        observed_session_date=session, details={"form": "8-K"},
    )


def test_dispatch_leaves_job_queued_while_market_is_closed(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    session = time.strftime("%Y-%m-%d")
    job = _queued(store, session)
    broker = FakeBroker(cash=1000, equity=1000, positions={"AAPL": 1},
                        market_open=False, account_key="fake-paper")

    result = ec._dispatch_event_job(
        _config(), broker, store, audit, policies=None, notifier=None, live=False,
        now=time.time(),
    )

    assert result == "market_closed"
    assert store.get_reanalysis_job(job["job_id"])["state"] == "queued"
    assert not any(event["type"] == "event_reanalysis_started" for event in audit.events())


def test_dispatch_does_not_claim_when_daily_execution_holds_the_shared_lease(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    from tradingagents.execution.budget import new_york_session_date

    session = new_york_session_date(now)
    job = _queued(store, session)
    assert store.acquire_lease(f"exec-session-{session}:daily-test", 3600)
    broker = FakeBroker(cash=1000, equity=1000, positions={"AAPL": 1},
                        next_close=now + 12 * 3600, account_key="fake-paper")

    result = ec._dispatch_event_job(
        _config(), broker, store, audit, policies=None, notifier=None, live=False,
        now=now,
    )

    assert result == "lease_held"
    assert store.get_reanalysis_job(job["job_id"])["state"] == "queued"


def test_dispatch_completes_one_event_through_shared_runner_and_uses_open_session(
        tmp_path, monkeypatch):
    from datetime import date, timedelta

    from tradingagents.execution.budget import new_york_session_date
    from tradingagents.graph import trading_graph

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    session = new_york_session_date(now)
    prior_session = (date.fromisoformat(session) - timedelta(days=1)).isoformat()
    job = _queued(store, prior_session)

    class HoldGraph:
        config = {}

        def propagate(self, ticker, trade_date, portfolio=None):
            return {"final_decision_structured": {"rating": "Hold"},
                    "trader_proposal_structured": None}, "Hold"

    monkeypatch.setattr(trading_graph, "TradingAgentsGraph", lambda **kwargs: HoldGraph())
    monkeypatch.setattr(ec, "_reference_price", lambda _ticker, _trade_date=None: 100.0)
    broker = FakeBroker(cash=1000, equity=1000, positions={"AAPL": 1},
                        next_close=now + 12 * 3600, account_key="fake-paper")

    result = ec._dispatch_event_job(
        _config(), broker, store, audit, policies=None, notifier=None, live=False,
        now=now,
    )

    completed = store.get_reanalysis_job(job["job_id"])
    assert result == "completed"
    assert completed["state"] == "completed"
    assert completed["execution_session_date"] == session
    [started] = [event for event in audit.events()
                 if event["type"] == "event_reanalysis_started"]
    assert started["payload"]["run_id"] == f"exec-{session}"
    assert started["payload"]["trigger_ids"] == [job["trigger_id"]]
    assert any(event["type"] == "analysis_started"
               and event["payload"]["origin"] == "event"
               for event in audit.events())


def test_serial_worker_once_waits_for_one_job_and_shutdown_is_clean():
    entered = threading.Event()
    finish = threading.Event()
    calls = []

    def dispatch():
        calls.append("job")
        entered.set()
        finish.wait(2)
        return True

    worker = SerialReanalysisWorker(dispatch, once=True)
    worker.start()
    worker.wake()
    assert entered.wait(2)
    # The caller remains free to complete its watch/protection work meanwhile.
    watch_passes = ["watch"]
    finish.set()
    worker.join(2)
    worker.shutdown()

    assert calls == ["job"] and watch_passes == ["watch"]
    assert not worker.is_alive


def test_exec_daemon_once_waits_for_its_single_event_job(tmp_path, monkeypatch):
    from tradingagents.execution import reanalysis
    from tradingagents.execution.budget import new_york_session_date
    from tradingagents.execution.models import EquityMarketMark, StockMarketSnapshot
    from tradingagents.graph import trading_graph

    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    config_text = """limits:
  allocated_capital: 10000
  max_position_pct: 10
  max_concentration_pct: 25
  max_daily_loss_pct: 2
  max_orders_per_day: 5
  price_band_pct: 1
  max_consecutive_failures: 3
universe: [AAPL]
sizing_mode: table
rating_weights: {Buy: 1.0}
vote_runs: 1
vote_quorum: 1
evidence: {enabled: false}
budget: {max_analyses_per_day: 24}
watch:
  enabled: true
  interval_seconds: 60
  max_quote_age_seconds: 90
  provider_timeout_seconds: 3
  failure_notification_threshold: 2
  event_reanalysis: {enabled: true}
"""
    (tmp_path / "execution.yaml").write_text(config_text, encoding="utf-8")
    now = time.time()
    broker = FakeBroker(
        cash=10000, equity=10100, positions={"AAPL": 1},
        position_avg_prices={"AAPL": 100}, next_close=now + 12 * 3600,
        account_key="fake-paper",
    )
    mark = EquityMarketMark(symbol="AAPL", bid=100, ask=100, observed_at=now - 1,
                            previous_close=100, source="fake")
    broker.market_snapshot = lambda symbols, timeout: StockMarketSnapshot(
        quotes={"AAPL": mark}
    )
    monkeypatch.setattr(ec, "_broker", lambda live=False: broker)
    monkeypatch.setattr(ec, "_telegram", lambda _source: (None, None))
    monkeypatch.setattr(ec, "_reference_price", lambda _ticker, _trade_date=None: 100.0)
    monkeypatch.setattr(reanalysis, "fetch_recent_8k_filings", lambda *a, **kw: [])

    class HoldGraph:
        config = {}

        def propagate(self, ticker, trade_date, portfolio=None):
            return {"final_decision_structured": {"rating": "Hold"},
                    "trader_proposal_structured": None}, "Hold"

    monkeypatch.setattr(trading_graph, "TradingAgentsGraph", lambda **kwargs: HoldGraph())
    store = ExecutionStore(tmp_path / "state.db")
    session = new_york_session_date(now)
    queued = store.enqueue_event_trigger(
        account_key="fake-paper", mode="paper", ticker="AAPL", kind="sec_8k",
        source_id="prequeued-filing", event_at=now - 30, observed_at=now - 20,
        observed_session_date=session, details={"form": "8-K"},
    )

    result = CliRunner().invoke(ec.exec_app, ["daemon", "--once"])

    assert result.exit_code == 0, result.output
    assert store.get_reanalysis_job(queued["job_id"])["state"] == "completed"
    events = AuditLog(store).events()
    assert sum(event["type"] == "event_reanalysis_started" for event in events) == 1
    assert sum(event["type"] == "event_reanalysis_finished" for event in events) == 1
