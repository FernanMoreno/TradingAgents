"""Paper evaluation report and go-live gate (spec 027)."""

import json

import pandas as pd
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

import cli.exec_commands as ec
from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig, GoLiveCriteria
from tradingagents.execution.evaluation import build_report, collect_decisions, config_tag, outcome
from tradingagents.execution.models import IntentState, OrderIntent, OrderSide
from tradingagents.execution.runner import run_ticker
from tradingagents.execution.store import ExecutionStore

CRITERIA = {"min_weeks": 0.0, "min_decisions": 2, "min_hit_rate_20d_pct": 55,
            "max_drawdown_pct": 10, "min_avg_excess_return_pct": 0, "max_inconsistency_pct": 100}
DAYS = pd.bdate_range("2026-01-01", periods=120)


def _config(**extra):
    return ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL", "MSFT", "NVDA"], "sizing_mode": "table",
        "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5},
        "vote_runs": 1, "vote_quorum": 1, **extra})


def _closes(symbol):
    slope = {"AAPL": 1.0, "MSFT": -1.0, "NVDA": 0.0, "SPY": 0.2}[symbol]
    return pd.Series([100 + slope * i for i in range(len(DAYS))], index=DAYS)


class _Graph:
    config = {"debate_mode": "sequential", "parallel_analysts": True, "max_tokens": None}

    def __init__(self, rating):
        self.rating = rating

    def propagate(self, ticker, trade_date, portfolio=None):
        return {"final_decision_structured": {"rating": self.rating},
                "trader_proposal_structured": None}, self.rating


@pytest.fixture()
def ledger(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = FakeBroker(cash=1e5, equity=1e5, positions={"MSFT": 8})

    def decide(ticker, date, rating, config=None):
        return run_ticker(_Graph(rating), ticker, date, config or _config(), broker, store, audit,
                          run_id=f"exec-{date}", reference_price=lambda t: 100.0,
                          evidence_fn=lambda *a: EvidenceSummary(ticker=ticker, strength="strong"))
    voting = _config(vote_runs=3, vote_quorum=2)
    decide("AAPL", "2026-01-12", "Buy", voting)     # sent, rises: a hit
    decide("MSFT", "2026-01-12", "Sell", voting)    # sent, falls: a hit
    decide("NVDA", "2026-01-12", "Hold", voting)    # neutral
    return store, audit, decide


# --- ledger ---------------------------------------------------------------------------------


@pytest.mark.unit
def test_runner_audits_equity_dates_and_config_tag(ledger):
    _, audit, _ = ledger
    events = audit.events()
    assert [e["payload"]["equity"] for e in events if e["type"] == "equity"] == [1e5] * 3
    decisions = [e["payload"] for e in events if e["type"] == "decision"]
    assert all(d["trade_date"] == "2026-01-12" and "debate=sequential" in d["config_tag"]
               for d in decisions)


@pytest.mark.unit
def test_collect_decisions_marks_sent_and_neutral(ledger):
    store, audit, _ = ledger
    intents = store.all_intents()
    records = {r.ticker: r for r in collect_decisions(audit.events(), intents)}
    assert records["AAPL"].direction == "buy" and records["AAPL"].sent
    assert records["MSFT"].direction == "sell" and records["MSFT"].sent
    assert records["NVDA"].direction == "neutral" and not records["NVDA"].sent


@pytest.mark.unit
def test_voted_decisions_use_the_vote_event(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    ratings = iter(["Buy", "Hold", "Sell"])

    class Voter(_Graph):
        def propagate(self, ticker, trade_date, portfolio=None):
            self.rating = next(ratings)
            return super().propagate(ticker, trade_date, portfolio)

    run_ticker(Voter("Buy"), "AAPL", "2026-01-12", _config(vote_runs=3, vote_quorum=2),
               FakeBroker(cash=1e5, equity=1e5), store, audit, run_id="exec-2026-01-12",
               reference_price=lambda t: 100.0)
    [record] = collect_decisions(audit.events(), store.all_intents())
    assert record.direction is None and record.agreement == 0.0 and "Buy" in record.rating


# --- outcomes -----------------------------------------------------------------------------------


@pytest.mark.unit
def test_outcome_uses_trading_days_and_excludes_open_horizons():
    series = _closes("AAPL")
    start = series.index.get_loc(pd.Timestamp("2026-01-12"))
    assert outcome(series, "2026-01-12", 5) == pytest.approx(series.iloc[start + 5] / series.iloc[start] - 1)
    assert outcome(series, str(DAYS[-3].date()), 5) is None      # horizon not reached
    assert outcome(series, "2025-06-01", 5) is None               # before the data
    assert outcome(None, "2026-01-12", 5) is None


# --- report --------------------------------------------------------------------------------------


def _report(ledger, criteria=None, **kw):
    store, audit, _ = ledger
    limits = _config().limits
    return build_report(audit.events(), store.all_intents(), limits, _closes,
                        GoLiveCriteria(**(criteria or CRITERIA)), today=DAYS[-1].date(), **kw)


@pytest.mark.unit
def test_metrics_and_criteria(ledger):
    report = _report(ledger)
    m = report.metrics
    assert m["decisions"] == 3 and m["hit_rate_20d_pct"] == 100.0
    assert m["avg_excess_return_20d_pct"] > 0
    assert m["limit_breaches"] == 0 and m["max_drawdown_pct"] == 0
    assert report.passed and all(c["ok"] for c in report.criteria)
    assert report.fingerprint == _report(ledger).fingerprint


@pytest.mark.unit
def test_each_criterion_can_fail(ledger):
    for key, value in (("min_decisions", 99), ("min_weeks", 52),
                       ("min_avg_excess_return_pct", 500), ("max_inconsistency_pct", -1)):
        report = _report(ledger, {**CRITERIA, key: value})
        assert not report.passed, key


@pytest.mark.unit
def test_a_poor_hit_rate_fails(ledger):
    _, _, decide = ledger
    for ticker, day in (("AAPL", "2026-01-13"), ("AAPL", "2026-01-14")):
        decide(ticker, day, "Sell", _config(vote_runs=3, vote_quorum=2))   # AAPL rises: misses
    report = _report(ledger, {**CRITERIA, "min_hit_rate_20d_pct": 90})
    assert report.metrics["hit_rate_20d_pct"] == 50.0 and not report.passed


@pytest.mark.unit
def test_inconsistency_must_be_measured(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    run_ticker(_Graph("Buy"), "AAPL", "2026-01-12", _config(), FakeBroker(cash=1e5, equity=1e5), store,
               audit, run_id="exec-2026-01-12", reference_price=lambda t: 100.0)
    report = build_report(audit.events(), store.all_intents(), _config().limits, _closes,
                          GoLiveCriteria(**CRITERIA), today=DAYS[-1].date())
    assert report.metrics["inconsistency_pct"] is None and not report.passed


@pytest.mark.unit
def test_a_limit_breach_always_fails(ledger):
    store, _, _ = ledger
    store.insert_intent(OrderIntent(
        intent_id="x", client_order_id="ta-x", run_id="r", ticker="AAPL", trade_date="2026-01-13",
        side=OrderSide.BUY, qty=500, limit_price=100.0, reference_price=100.0, rating="Buy",
        sizing_source="table", mode="paper", state=IntentState.SUBMITTED))
    report = _report(ledger)
    assert report.metrics["limit_breaches"] == 1 and not report.passed
    assert next(c for c in report.criteria if c["name"] == "limit_breaches")["ok"] is False


@pytest.mark.unit
def test_unavailable_prices_are_excluded_not_counted_as_losses(ledger):
    store, audit, _ = ledger
    report = build_report(audit.events(), store.all_intents(), _config().limits, lambda s: None,
                          GoLiveCriteria(**CRITERIA), today=DAYS[-1].date())
    assert report.metrics["hit_rate_20d_pct"] is None and not report.passed


@pytest.mark.unit
def test_breakdown_by_config_tag(ledger):
    _, _, decide = ledger

    class Other(_Graph):
        config = {"debate_mode": "parallel_first", "parallel_analysts": True, "max_tokens": None}

    store, audit, _ = ledger
    run_ticker(Other("Buy"), "AAPL", "2026-01-13", _config(), FakeBroker(cash=1e5, equity=1e5),
               store, audit, run_id="exec-2026-01-13", reference_price=lambda t: 100.0,
               evidence_fn=lambda *a: EvidenceSummary(ticker="AAPL", strength="strong"))
    report = _report(ledger)
    assert len(report.by_tag) == 2 and any("parallel_first" in tag for tag in report.by_tag)


@pytest.mark.unit
def test_config_tag_is_stable_and_readable():
    tag = config_tag({"debate_mode": "parallel_first", "parallel_analysts": True, "max_tokens": 4000,
                      "research_manager_llm": "glm-5.3-flash"}, votes=3)
    assert tag == ("debate=parallel_first|analysts=parallel|votes=3|max_tokens=4000|digest=false|concise=false|"
                   "rm=glm-5.3-flash|pm=-")


@pytest.mark.unit
def test_config_tag_distinguishes_digest_and_concise_modes():
    base = {"debate_mode": "sequential", "parallel_analysts": True}
    control = config_tag(base)
    candidate = config_tag({**base, "digest_reports": True, "concise_reports": True})
    assert "digest=false|concise=false" in control
    assert "digest=true|concise=true" in candidate
    assert control != candidate


@pytest.mark.unit
def test_tagged_report_exposes_input_tokens_coverage_and_real_elapsed(ledger):
    store, audit, _ = ledger
    tag = config_tag(_Graph.config, votes=3)
    events = audit.events() + [
        {"type": "llm_timings", "payload": {
            "ticker": "AAPL", "trade_date": "2026-01-12", "run_id": "timing-1",
            "config_tag": tag, "elapsed_seconds": 12.5,
            "by_node": {
                "Report Digest": {"calls": 1, "seconds": 2.0, "input_tokens": 100,
                                  "output_tokens": 20, "input_usage_calls": 1,
                                  "output_usage_calls": 1},
                "Bull Researcher": {"calls": 2, "seconds": 8.0, "input_tokens": 300,
                                    "output_tokens": 30, "input_usage_calls": 1,
                                    "output_usage_calls": 1},
            },
        }},
        # Old timing records without identity cannot be attributed to a config.
        {"type": "llm_timings", "payload": {"by_node": {"Old": {"calls": 1,
                                                                       "input_tokens": 999}}}},
    ]
    report = build_report(events, store.all_intents(), _config().limits, _closes,
                          GoLiveCriteria(**CRITERIA), today=DAYS[-1].date())

    metrics = report.by_tag[tag]
    assert metrics["timing_runs"] == 1
    assert metrics["known_input_tokens"] == 400
    assert metrics["input_tokens_per_analysis"] is None
    assert metrics["input_usage_coverage_pct"] == pytest.approx(66.7)
    assert metrics["input_tokens_by_node"]["Report Digest"]["known_tokens"] == 100
    assert metrics["input_tokens_by_node"]["Bull Researcher"]["usage_complete"] is False
    assert metrics["avg_elapsed_seconds"] == 12.5
    assert "Old" not in metrics["input_tokens_by_node"]
    markdown = report.to_markdown()
    assert "input tokens / analysis" in markdown
    assert "debate=sequential&#124;analysts=parallel" in markdown


@pytest.mark.unit
def test_tagged_report_reports_complete_usage_per_analysis(ledger):
    store, audit, _ = ledger
    tag = config_tag(_Graph.config, votes=3)
    events = audit.events() + [{"type": "llm_timings", "payload": {
        "ticker": "AAPL", "trade_date": "2026-01-12", "run_id": "timing-complete",
        "config_tag": tag, "elapsed_seconds": 12.25, "analysis_runs": 3, "timing_runs": 3,
        "by_node": {"Bull Researcher": {"calls": 3, "seconds": 8.0,
                                         "input_tokens": 450, "output_tokens": 90,
                                         "input_usage_calls": 3, "output_usage_calls": 3,
                                         "input_usage_complete": True,
                                         "output_usage_complete": True}},
    }}]
    report = build_report(events, store.all_intents(), _config().limits, _closes,
                          GoLiveCriteria(**CRITERIA), today=DAYS[-1].date())

    metrics = report.by_tag[tag]
    assert metrics["input_usage_complete"] is True
    assert metrics["input_usage_coverage_pct"] == 100.0
    assert metrics["input_tokens_per_analysis"] == 450
    assert metrics["avg_elapsed_seconds"] == 12.25


@pytest.mark.unit
def test_report_exports_without_secrets(ledger):
    report = _report(ledger)
    data = json.loads(report.to_json())
    assert data["passed"] is True and data["fingerprint"] == report.fingerprint
    assert "| criterion |" in report.to_markdown()
    assert "api_key" not in report.to_json().lower() and "secret" not in report.to_json().lower()


# --- configuration -------------------------------------------------------------------------------


@pytest.mark.unit
def test_go_live_is_absent_by_default_and_validated():
    assert _config().go_live is None
    assert _config(go_live=CRITERIA).go_live.min_decisions == 2
    with pytest.raises(ValidationError):
        _config(go_live={**CRITERIA, "min_hit_rate_20d_pct": 120})


# --- CLI ---------------------------------------------------------------------------------------


_YAML = ("limits: {allocated_capital: 10000, max_position_pct: 10, max_concentration_pct: 25,"
         " max_daily_loss_pct: 2, max_orders_per_day: 5, price_band_pct: 1,"
         " max_consecutive_failures: 3}\nuniverse: [AAPL]\nsizing_mode: table\n"
         "rating_weights: {Buy: 1.0}\nallow_live: true\n"
         "protection: {enabled: true, entry_protection_mode: post_fill,"
         " max_loss_per_position_pct: 5, pass_interval_seconds: 15,"
         " confirmation_timeout_seconds: 5, entry_expiry_minutes_before_close: 45}\n")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker
    from tradingagents.execution.models import ProtectionCapabilities

    # These consumer tests isolate the report gate; actual Trade Republic refusal is
    # exercised separately by the protection integration tests.
    monkeypatch.setattr(TradeRepublicBroker, "capabilities", staticmethod(
        lambda: ProtectionCapabilities(position_stops=True)
    ))
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "live")
    monkeypatch.setenv("TRADINGAGENTS_LIVE_CONFIRM", ec.LIVE_PHRASE)
    return tmp_path


class _Passing:
    passed, fingerprint = True, "abc123abc123"
    criteria = []


class _Failing:
    passed, fingerprint = False, "def456def456"
    criteria = [{"name": "min_decisions", "ok": False, "value": 3, "threshold": 40}]


@pytest.mark.unit
def test_live_is_refused_without_go_live_criteria(home):
    (home / "execution.yaml").write_text(_YAML, encoding="utf-8")
    result = CliRunner().invoke(ec.exec_app, ["run", "--tickers", "AAPL"])
    assert result.exit_code == 3 and "go_live" in result.output


@pytest.mark.unit
def test_live_is_refused_while_the_report_fails(home, monkeypatch):
    (home / "execution.yaml").write_text(_YAML + "go_live: " + json.dumps(CRITERIA) + "\n", encoding="utf-8")
    monkeypatch.setattr(ec, "_evaluation_report", lambda config: _Failing())
    result = CliRunner().invoke(ec.exec_app, ["run", "--tickers", "AAPL"])
    assert result.exit_code == 3 and "min_decisions" in result.output


@pytest.mark.unit
def test_live_is_allowed_when_the_report_passes_and_audits_the_fingerprint(home, monkeypatch):
    (home / "execution.yaml").write_text(_YAML + "go_live: " + json.dumps(CRITERIA) + "\n", encoding="utf-8")
    monkeypatch.setattr(ec, "_evaluation_report", lambda config: _Passing())
    config = ec.load_execution_config(home / "execution.yaml")
    assert ec._live_mode(config) is True
    [event] = [e for e in AuditLog(ExecutionStore(home / "state.db")).events() if e["type"] == "live_gate"]
    assert event["payload"]["fingerprint"] == "abc123abc123"


@pytest.mark.unit
def test_evaluate_command_prints_and_exports(home, monkeypatch, tmp_path):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "paper")
    (home / "execution.yaml").write_text(_YAML.replace("allow_live: true\n", "")
                                         + "go_live: " + json.dumps(CRITERIA) + "\n", encoding="utf-8")
    monkeypatch.setattr(ec, "_price_series", lambda symbol: _closes(symbol))
    out = tmp_path / "out"
    result = CliRunner().invoke(ec.exec_app, ["evaluate", "--export", str(out)])
    assert result.exit_code == 0, result.output
    assert (out / "evaluation.md").exists() and json.loads((out / "evaluation.json").read_text())
