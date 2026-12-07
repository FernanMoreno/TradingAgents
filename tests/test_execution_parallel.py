"""Concurrent universe runs (spec 008): faster, but the risk guarantees still hold."""

import threading
import time

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import IntentState
from tradingagents.execution.runner import RunOutcome, run_ticker
from tradingagents.execution.schedule import run_universe_parallel
from tradingagents.execution.store import ExecutionStore

TICKERS = ["AAPL", "MSFT", "NVDA", "AMZN"]


def _config(**overrides):
    data = {
        "limits": {"allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": TICKERS, "sizing_mode": "table", "rating_weights": {"Buy": 1.0},
    }
    data["limits"].update(overrides.pop("limits", {}))
    data.update(overrides)
    return ExecutionConfig.model_validate(data)


@pytest.fixture()
def audit(tmp_path):
    return AuditLog(ExecutionStore(tmp_path / "s.db"))


# --- run_universe_parallel -------------------------------------------------------


@pytest.mark.unit
def test_parallel_is_faster_and_keeps_universe_order(audit):
    def make():
        return lambda t: time.sleep(0.2) or RunOutcome(None, None, t)

    start = time.perf_counter()
    summary = run_universe_parallel(TICKERS, make, workers=4, market_open=None, audit=audit)
    assert time.perf_counter() - start < 0.5
    assert [t for t, _ in summary.results] == TICKERS


@pytest.mark.unit
def test_one_failure_is_audited_and_the_rest_finish(audit):
    def make():
        def run_one(ticker):
            if ticker == "MSFT":
                raise RuntimeError("quota")
            return RunOutcome(None, None, "no_action")
        return run_one

    summary = run_universe_parallel(TICKERS, make, workers=4, market_open=None, audit=audit)
    assert [t for t, _ in summary.results] == ["AAPL", "NVDA", "AMZN"]
    assert summary.errors == [("MSFT", "quota")]
    assert any(e["type"] == "ticker_error" for e in audit.events())


@pytest.mark.unit
def test_each_worker_thread_builds_its_own_run_one(audit):
    built = []

    def make():
        built.append(threading.get_ident())

        def run_one(ticker):
            time.sleep(0.05)
            return RunOutcome(None, None, str(threading.get_ident()))
        return run_one

    summary = run_universe_parallel(TICKERS * 2, make, workers=3, market_open=None, audit=audit)
    assert len(built) == len(set(built)) <= 3
    assert {int(o.reason) for _, o in summary.results} <= set(built)


@pytest.mark.unit
def test_closed_market_skips_everything(audit):
    calls = []
    summary = run_universe_parallel(TICKERS, lambda: calls.append, workers=2,
                                    market_open=lambda: False, audit=audit)
    assert calls == [] and summary.skipped_reason == "market_closed"


# --- run_ticker under concurrency --------------------------------------------------


class _Graph:
    def propagate(self, ticker, trade_date, portfolio=None):
        return {"final_decision_structured": {"rating": "Buy"}, "trader_proposal_structured": None,
                "final_trade_decision": "**Rating**: Buy"}, "Buy"


class _SlowBroker(FakeBroker):
    """Widens the window between the gate and the order so races show up."""

    def submit_limit(self, intent):
        time.sleep(0.05)
        return super().submit_limit(intent)


def _strong(ticker, trade_date, side):
    return EvidenceSummary(ticker=ticker, strength="strong")


def _parallel_run(tmp_path, config, tickers, run_id="exec-2026-09-28"):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _SlowBroker(cash=100000.0, equity=100000.0)

    def make():
        graph = _Graph()
        return lambda t: run_ticker(graph, t, "2026-09-28", config, broker, store, audit,
                                    run_id=run_id, reference_price=lambda _t: 100.0,
                                    evidence_fn=_strong, hold_lease=False, now=lambda: 1_800_000_000)

    summary = run_universe_parallel(tickers, make, workers=4, market_open=None, audit=audit)
    return summary, store, audit, broker


@pytest.mark.unit
def test_daily_order_limit_holds_under_concurrency(tmp_path):
    config = _config(limits={"max_orders_per_day": 2})
    summary, store, _, broker = _parallel_run(tmp_path, config, TICKERS)
    states = [o.state for _, o in summary.results]
    assert states.count(IntentState.SUBMITTED) == 2
    assert len(broker.orders) == 2
    assert store.orders_sent_on("2027-01-15") == 2
    assert store.orders_sent_on("2026-09-28") == 0


@pytest.mark.unit
def test_same_ticker_twice_in_parallel_is_sent_once(tmp_path):
    summary, _, _, broker = _parallel_run(tmp_path, _config(), ["AAPL"] * 4)
    assert len(broker.orders) == 1
    # Duplicates report the already-sent intent instead of sending again.
    reasons = sorted(o.reason or "sent" for _, o in summary.results)
    assert reasons == ["already_submitted"] * 3 + ["sent"]


@pytest.mark.unit
def test_audit_chain_is_intact_after_a_parallel_run(tmp_path):
    _, _, audit, _ = _parallel_run(tmp_path, _config(), TICKERS)
    assert audit.verify() == (True, None)


@pytest.mark.unit
def test_hold_lease_false_leaves_the_lease_alone(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    assert store.acquire_lease("universe", 60)
    outcome = run_ticker(_Graph(), "AAPL", "2026-09-28", _config(), FakeBroker(cash=1e5, equity=1e5),
                         store, AuditLog(store), run_id="universe", reference_price=lambda t: 100.0,
                         evidence_fn=_strong, hold_lease=False)
    assert outcome.state == IntentState.SUBMITTED
    assert not store.acquire_lease("someone-else", 60)  # still held by "universe"


# --- configuration -------------------------------------------------------------------


@pytest.mark.unit
def test_concurrency_defaults_to_one_and_is_bounded():
    assert _config().concurrency == 1
    assert _config(concurrency=4).concurrency == 4
    for bad in (0, 9):
        with pytest.raises(ValidationError):
            _config(concurrency=bad)


# --- CLI -------------------------------------------------------------------------------

_YAML = ("limits: {allocated_capital: 10000, max_position_pct: 10, max_concentration_pct: 25,"
         " max_daily_loss_pct: 2, max_orders_per_day: 5, price_band_pct: 1,"
         " max_consecutive_failures: 3}\nuniverse: [AAPL, MSFT]\nsizing_mode: table\n"
         "rating_weights: {Buy: 1.0}\nconcurrency: 2\n")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    monkeypatch.delenv("TRADINGAGENTS_EXEC_MODE", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    (tmp_path / "execution.yaml").write_text(_YAML, encoding="utf-8")
    return tmp_path


def _patch_cli(monkeypatch, seen):
    import cli.exec_commands as ec
    from tradingagents.execution import schedule

    monkeypatch.setattr(ec, "_broker", lambda live=False: FakeBroker(cash=1e5, equity=1e5))
    monkeypatch.setattr("tradingagents.graph.trading_graph.TradingAgentsGraph", lambda **k: object())
    monkeypatch.setattr(ec, "_evidence_fn", lambda graph, config: None)

    def fake_parallel(tickers, make_run_one, workers, market_open, audit, governor=None):
        store = ExecutionStore(ec._home() / "state.db")
        seen["workers"] = workers
        seen["lease_free"] = store.acquire_lease("intruder", 60)
        return schedule.RunSummary()

    monkeypatch.setattr(schedule, "run_universe_parallel", fake_parallel)


@pytest.mark.unit
def test_cli_uses_the_parallel_path_and_holds_the_lease(home, monkeypatch):
    from cli.exec_commands import exec_app

    seen = {}
    _patch_cli(monkeypatch, seen)
    result = CliRunner().invoke(exec_app, ["run", "--universe"])
    assert result.exit_code == 0, result.output
    assert seen == {"workers": 2, "lease_free": False}
    assert ExecutionStore(home / "state.db").acquire_lease("after", 60)  # released at the end


@pytest.mark.unit
def test_cli_refuses_when_another_run_holds_the_lease(home, monkeypatch):
    from cli.exec_commands import exec_app

    seen = {}
    _patch_cli(monkeypatch, seen)
    assert ExecutionStore(home / "state.db").acquire_lease("other-run", 600)
    result = CliRunner().invoke(exec_app, ["run", "--universe"])
    assert result.exit_code == 3 and seen == {}
