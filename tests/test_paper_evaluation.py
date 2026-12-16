"""Paper evaluation report and go-live gate (spec 027)."""

import json
from datetime import date

import pandas as pd
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

import cli.exec_commands as ec
from tests.prepared_execution import submit_rating
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig, GoLiveCriteria
from tradingagents.execution.evaluation import (
    build_report,
    collect_decisions,
    config_tag,
    outcome,
    project_daily_decisions,
)
from tradingagents.execution.models import IntentState, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore

CRITERIA = {"min_weeks": 0.0, "min_decisions": 2, "min_hit_rate_20d_pct": 55,
            "max_drawdown_pct": 10, "min_avg_excess_return_pct": 0, "max_inconsistency_pct": 100}
DAYS = pd.bdate_range("2026-01-01", periods=120)
HISTORICAL_CONFIG = {"debate_mode": "sequential", "parallel_analysts": True}


def _config(**extra):
    return ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3, "max_drawdown_pct": 10},
        "universe": ["AAPL", "MSFT", "NVDA"], "sizing_mode": "table",
        "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5},
        **extra})


def _closes(symbol):
    slope = {"AAPL": 1.0, "MSFT": -1.0, "NVDA": 0.0, "SPY": 0.2}[symbol]
    return pd.Series([100 + slope * i for i in range(len(DAYS))], index=DAYS)


@pytest.fixture()
def ledger(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = FakeBroker(cash=1e5, equity=1e5, positions={"MSFT": 8})

    def decide(ticker, date, rating, config=None):
        return submit_rating(rating, ticker, date, config or _config(), broker, store, audit,
                             run_id=f"exec-{date}", reference_price=lambda t: 100.0,
                             tag="external_client")
    decide("AAPL", "2026-01-12", "Buy")     # sent, rises: a hit
    decide("MSFT", "2026-01-12", "Sell")    # sent, falls: a hit
    decide("NVDA", "2026-01-12", "Hold")    # neutral
    return store, audit, decide


@pytest.fixture()
def strong_ledger(ledger):
    """The base ledger plus 30 correct AAPL calls; no vote evidence keeps the gate closed."""
    _, _, decide = ledger
    for day in pd.bdate_range("2026-01-13", periods=30):
        decide("AAPL", str(day.date()), "Buy")
    return ledger


# --- ledger ---------------------------------------------------------------------------------


@pytest.mark.unit
def test_external_decisions_audit_equity_dates_and_config_tag(ledger):
    _, audit, _ = ledger
    events = audit.events()
    assert [e["payload"]["equity"] for e in events if e["type"] == "equity"] == [1e5] * 3
    decisions = [e["payload"] for e in events if e["type"] == "decision"]
    assert all(d["trade_date"] == "2026-01-12" and d["config_tag"] == "external_client"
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
@pytest.mark.parametrize(("rating", "direction"), [
    ("Buy", "buy"), ("Overweight", "buy"), ("Hold", "neutral"),
    ("Underweight", "sell"), ("Sell", "sell"), ("Review", None),
])
def test_historical_rating_mapping_is_read_only(rating, direction):
    events = [{"type": "decision", "payload": {
        "ticker": "AAPL", "trade_date": "2026-01-12", "rating": rating,
        "run_id": "legacy", "config_tag": "legacy_graph",
    }}]
    [record] = collect_decisions(events, [])
    assert record.direction == direction
    assert record.config_tag == "legacy_graph"


@pytest.mark.unit
def test_intraday_journal_retains_each_run_and_daily_projection_is_idempotent():
    events = [
        {"seq": 1, "at": 100, "type": "decision", "payload": {
            "ticker": "SAP", "trade_date": "2026-01-12", "run_id": "run-1",
            "account_key": "paper-a", "account_mode": "paper", "isin": "DE0007164600",
            "exchange_id": "XETR", "currency": "EUR", "benchmark": "SPY", "rating": "Buy",
        }},
        {"seq": 2, "at": 110, "type": "decision", "payload": {
            "ticker": "SAP", "trade_date": "2026-01-12", "run_id": "run-2",
            "account_key": "paper-a", "account_mode": "paper", "isin": "DE0007164600",
            "exchange_id": "XETR", "currency": "EUR", "benchmark": "SPY", "rating": "Sell",
        }},
    ]

    journal = collect_decisions(events, [], available_as_of=120)
    first = project_daily_decisions(
        journal, decision_cutoff=date(2026, 1, 12), available_as_of=120,
    )
    repeated = project_daily_decisions(
        list(reversed(journal)), decision_cutoff=date(2026, 1, 12), available_as_of=120,
    )

    assert [record.run_id for record in journal] == ["run-1", "run-2"]
    assert [record.run_id for record in first["records"]] == ["run-2"]
    assert first["excluded"] == [{"decision_id": "audit:1", "reason": "superseded_by_daily_projection"}]
    assert [(r.decision_id, r.run_id) for r in repeated["records"]] == [
        (r.decision_id, r.run_id) for r in first["records"]
    ]
    assert repeated["excluded"] == first["excluded"]


@pytest.mark.unit
def test_daily_projection_breaks_exact_ties_by_stable_ids():
    tied = [
        DecisionRecord("SAP", "2026-01-12", "buy", "Buy", False, "tag",
                       run_id="run-b", decision_id="decision-b", audit_seq=7, observed_at=10),
        DecisionRecord("SAP", "2026-01-12", "sell", "Sell", False, "tag",
                       run_id="run-a", decision_id="decision-a", audit_seq=7, observed_at=10),
    ]

    projection = project_daily_decisions(tied)
    reversed_projection = project_daily_decisions(list(reversed(tied)))

    assert projection["records"][0].run_id == "run-b"
    assert reversed_projection["records"][0].run_id == "run-b"


@pytest.mark.unit
def test_daily_projection_excludes_listing_collisions_with_reason():
    records = [
        DecisionRecord("SAP", "2026-01-12", "buy", "Buy", False, "tag",
                       decision_id="xetr", instrument_isin="DE0007164600", exchange_id="XETR",
                       instrument_currency="EUR"),
        DecisionRecord("SAP", "2026-01-12", "sell", "Sell", False, "tag",
                       decision_id="lse", instrument_isin="GB00B03MLX29", exchange_id="XLON",
                       instrument_currency="GBP"),
    ]

    projection = project_daily_decisions(records)

    assert projection["records"] == []
    assert {row["reason"] for row in projection["excluded"]} == {"listing_collision"}


@pytest.mark.unit
def test_decision_availability_uses_audit_timestamp_not_client_claim():
    events = [{"seq": 1, "at": 200, "type": "decision", "payload": {
        "ticker": "SAP", "trade_date": "2026-01-12", "run_id": "run-1",
        "as_of": "1970-01-01T00:00:00Z", "rating": "Buy",
    }}]

    assert collect_decisions(events, [], available_as_of=100) == []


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
    kw.setdefault("open_of", _closes)
    return build_report(audit.events(), store.all_intents(), limits, _closes,
                        GoLiveCriteria(**(criteria or CRITERIA)), today=DAYS[-1].date(), **kw)


@pytest.mark.unit
def test_metrics_preserve_thresholds_and_missing_vote_evidence_fails_closed(strong_ledger):
    report = _report(strong_ledger)
    m = report.metrics
    assert m["decisions"] == 33 and m["hit_rate_20d_pct"] == 100.0
    assert m["avg_excess_return_20d_pct"] > 0
    assert m["limit_breaches"] == 0 and m["max_drawdown_pct"] == 0
    assert m["inconsistency_pct"] is None
    assert not report.passed
    assert all(c["ok"] for c in report.criteria if c["name"] != "max_inconsistency_pct")
    assert report.fingerprint == _report(strong_ledger).fingerprint


@pytest.mark.unit
def test_two_perfect_calls_are_not_enough_evidence(ledger):
    report = _report(ledger)
    assert report.metrics["hit_rate_20d_pct"] == 100.0       # the point estimate looks perfect
    assert report.metrics["hit_rate_20d_ci_low_pct"] is None  # but two decisions support no interval
    assert report.metrics["evidence_sufficient"] is False and not report.passed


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
        decide(ticker, day, "Sell", _config())   # AAPL rises: misses
    report = _report(ledger, {**CRITERIA, "min_hit_rate_20d_pct": 90})
    assert report.metrics["hit_rate_20d_pct"] == 50.0 and not report.passed


@pytest.mark.unit
def test_inconsistency_must_be_measured(tmp_path):
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    submit_rating("Buy", "AAPL", "2026-01-12", _config(), FakeBroker(cash=1e5, equity=1e5), store,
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
    store, audit, _ = ledger
    submit_rating("Buy", "AAPL", "2026-01-13", _config(), FakeBroker(cash=1e5, equity=1e5),
                  store, audit, run_id="exec-2026-01-13", reference_price=lambda t: 100.0,
                  tag="external_client_alternate")
    report = _report(ledger)
    assert len(report.by_tag) == 2 and "external_client_alternate" in report.by_tag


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
    tag = config_tag(HISTORICAL_CONFIG, votes=3)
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
    tag = config_tag(HISTORICAL_CONFIG, votes=3)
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
def test_report_exports_without_secrets(strong_ledger):
    report = _report(strong_ledger)
    data = json.loads(report.to_json())
    assert data["passed"] is report.passed and data["fingerprint"] == report.fingerprint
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
         " max_consecutive_failures: 3, max_drawdown_pct: 10}\nuniverse: [AAPL]\nsizing_mode: table\n"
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


# --- spec 039: evidence settings ---------------------------------------------------------------


@pytest.mark.unit
def test_go_live_evidence_settings_default_to_the_strict_choice():
    criteria = GoLiveCriteria(**CRITERIA)
    assert criteria.confidence_level == 0.90
    assert criteria.min_evaluated_20d is None
    assert criteria.entry_basis == "next_open"
    assert _config().evaluation_costs is None


@pytest.mark.unit
@pytest.mark.parametrize("field,value", [("confidence_level", 0.4), ("confidence_level", 1.0),
                                          ("min_evaluated_20d", -1), ("entry_basis", "vwap")])
def test_invalid_go_live_evidence_settings_are_refused(field, value):
    with pytest.raises(ValidationError):
        GoLiveCriteria(**{**CRITERIA, field: value})


@pytest.mark.unit
@pytest.mark.parametrize("bps", [-1, float("nan"), float("inf"), 10001])
def test_invalid_evaluation_costs_are_refused(bps):
    with pytest.raises(ValidationError):
        _config(evaluation_costs={"round_trip_bps": bps})


@pytest.mark.unit
def test_evaluation_costs_accept_a_round_trip_in_basis_points():
    assert _config(evaluation_costs={"round_trip_bps": 20}).evaluation_costs.round_trip_bps == 20


# --- spec 039: interval criteria, entry basis, benchmarks, costs ---------------------------------

from tradingagents.execution.evaluation import (  # noqa: E402
    DecisionRecord,
    _evidence_criteria,
    _metrics,
    outcome_detail,
)


def _flat_then(level, jump_at=20):
    values = [100.0] * len(DAYS)
    for i in range(jump_at, len(DAYS)):
        values[i] = level
    return pd.Series(values, index=DAYS)


def _synthetic(hits, n, direction="buy", gross=0.02):
    """n one-ticker decisions on DAYS[0]; ``hits`` of them move +gross in the call's favor."""
    records, series = [], {"SPY": _flat_then(100.0)}
    for k in range(n):
        ticker = f"T{k}"
        move = gross + 0.0005 * k if k < hits else -(gross + 0.0005 * k)
        sign = 1 if direction == "buy" else -1
        series[ticker] = _flat_then(100.0 * (1 + sign * move))
        records.append(DecisionRecord(ticker, str(DAYS[0].date()), direction, "Buy", True, "tag"))
    return records, series


def _run(records, series, **kw):
    kw.setdefault("entry_basis", "next_open")
    return _metrics(records, lambda s: series.get(s), lambda s: series.get(s), **kw)


@pytest.mark.unit
def test_forty_decisions_at_55_percent_fail_the_hit_rate_lower_bound():
    records, series = _synthetic(22, 40)
    metrics = _run(records, series)
    assert metrics["hit_rate_20d_pct"] == pytest.approx(55.0)
    rows = {r["name"]: r for r in _evidence_criteria(metrics, GoLiveCriteria(**CRITERIA, min_evaluated_20d=40))}
    assert rows["min_hit_rate_20d_pct"]["ok"] is False
    assert rows["min_hit_rate_20d_pct"]["value"] == pytest.approx(metrics["hit_rate_20d_ci_low_pct"])
    assert rows["min_evaluated_20d"]["ok"] is True


@pytest.mark.unit
def test_four_hundred_decisions_at_60_percent_pass():
    records, series = _synthetic(240, 400)
    metrics = _run(records, series)
    rows = {r["name"]: r for r in _evidence_criteria(metrics, GoLiveCriteria(**CRITERIA, min_evaluated_20d=40))}
    assert rows["min_hit_rate_20d_pct"]["ok"] is True
    assert metrics["avg_excess_return_20d_ci_low_pct"] is not None


@pytest.mark.unit
def test_tiny_samples_report_insufficient_evidence_and_never_pass():
    records, series = _synthetic(5, 5, gross=0.03)
    metrics = _run(records, series)
    rows = {r["name"]: r for r in _evidence_criteria(
        metrics, GoLiveCriteria(**{**CRITERIA, "min_decisions": 5}))}
    assert metrics["hit_rate_20d_pct"] == 100.0
    assert rows["min_hit_rate_20d_pct"]["ok"] is True  # n=5 is the smallest interval; 5/5 clears 55%

    records, series = _synthetic(4, 4, gross=0.03)
    metrics = _run(records, series)
    assert metrics["hit_rate_20d_ci_low_pct"] is None and "fewer than 5" in metrics["interval_reason_20d"]
    rows = {r["name"]: r for r in _evidence_criteria(metrics, GoLiveCriteria(**CRITERIA))}
    assert not rows["min_hit_rate_20d_pct"]["ok"] and not rows["min_avg_excess_return_pct"]["ok"]


@pytest.mark.unit
def test_min_evaluated_20d_defaults_to_min_decisions():
    records, series = _synthetic(4, 4)
    metrics = _run(records, series)
    rows = {r["name"]: r for r in _evidence_criteria(metrics, GoLiveCriteria(**{**CRITERIA, "min_decisions": 10}))}
    assert rows["min_evaluated_20d"]["threshold"] == 10 and rows["min_evaluated_20d"]["ok"] is False


@pytest.mark.unit
def test_next_open_differs_from_decision_close_on_an_overnight_gap():
    close = pd.Series(100.0, index=DAYS)
    close.iloc[20:] = 110.0
    open_ = close.copy()
    open_.iloc[1] = 104.0            # the first session after the decision opens 4% higher
    nxt, why = outcome_detail(close, open_, str(DAYS[0].date()), 20, "next_open")
    dec, _ = outcome_detail(close, open_, str(DAYS[0].date()), 20, "decision_close")
    assert why is None and dec == pytest.approx(0.10)
    assert nxt == pytest.approx(110 / 104 - 1) and nxt < dec


@pytest.mark.unit
def test_non_evaluable_reasons_are_reported_not_scored_as_hits():
    close = pd.Series(100.0, index=DAYS)
    assert outcome_detail(None, None, "2026-01-12", 20, "next_open") == (None, "no_price_series")
    assert outcome_detail(close, None, str(DAYS[0].date()), 20, "next_open") == (None, "no_open_series")
    assert outcome_detail(close, close, str(DAYS[-1].date()), 20, "next_open") == (None, "no_next_session")
    assert outcome_detail(close, close, str(DAYS[-10].date()), 20, "next_open") == (None, "horizon_not_reached")
    assert outcome_detail(close, close, "2025-06-01", 20, "next_open") == (None, "no_price_history")
    records, series = _synthetic(0, 3)
    metrics = _metrics(records, lambda s: None, None, entry_basis="next_open")
    assert metrics["evaluated_20d"] == 0 and metrics["non_evaluable_20d"] == {"no_price_series": 3}


@pytest.mark.unit
def test_each_ticker_uses_its_market_benchmark():
    records = [DecisionRecord("VOD.L", str(DAYS[0].date()), "buy", "Buy", True, "t"),
               DecisionRecord("AAPL", str(DAYS[0].date()), "buy", "Buy", True, "t")]
    series = {"VOD.L": _flat_then(110.0), "AAPL": _flat_then(110.0),
              "^FTSE": _flat_then(105.0), "SPY": _flat_then(100.0)}
    from tradingagents.dataflows.symbol_utils import resolve_benchmark
    mapping = {".L": "^FTSE", "": "SPY"}
    metrics = _metrics(records, lambda s: series.get(s), lambda s: series.get(s), entry_basis="next_open",
                       benchmark_of=lambda t: resolve_benchmark(t, None, mapping))
    assert metrics["benchmarks"] == {"VOD.L": "^FTSE", "AAPL": "SPY"}
    assert metrics["avg_excess_return_20d_pct"] == pytest.approx((5.0 + 10.0) / 2)


@pytest.mark.unit
def test_costs_flip_a_marginal_hit_to_a_miss_and_are_flagged():
    records, series = _synthetic(1, 1, gross=0.003)
    free = _run(records, series)
    costly = _run(records, series, cost=50 / 10000)
    assert free["hit_rate_20d_pct"] == 100.0
    assert costly["hit_rate_20d_pct"] == 0.0
    sell, series = _synthetic(1, 1, direction="sell", gross=0.003)
    assert _run(sell, series, cost=50 / 10000)["hit_rate_20d_pct"] == 0.0


@pytest.mark.unit
def test_report_states_basis_costs_benchmarks_and_confidence(ledger):
    report = _report(ledger, open_of=_closes)
    m = report.metrics
    assert m["entry_basis"] == "next_open" and m["confidence_level"] == 0.90
    assert m["costs_modeled"] is False and m["round_trip_bps"] == 0
    assert m["benchmarks"] == {"AAPL": "SPY", "MSFT": "SPY"}
    assert m["evidence_sufficient"] is False and not report.passed
    markdown = report.to_markdown()
    assert "lower confidence bound" in markdown and "costs not modeled" in markdown


@pytest.mark.unit
def test_decision_close_basis_is_labelled_optimistic(ledger):
    report = _report(ledger, {**CRITERIA, "entry_basis": "decision_close"})
    assert report.metrics["entry_basis"] == "decision_close"
    assert "optimistic" in report.metrics["entry_basis_note"]
