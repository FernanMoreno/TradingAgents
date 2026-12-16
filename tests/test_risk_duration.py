"""Readiness uses attributed audit observation time and unrounded thresholds."""

import time
from datetime import date

import pandas as pd
import pytest

from tests.test_paper_evaluation import CRITERIA, _closes, _config
from tests.test_risk_evidence import criterion, history, observation, vote
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.config import GoLiveCriteria
from tradingagents.execution.evaluation import build_report
from tradingagents.execution.store import ExecutionStore

BASE = 1_700_000_000.0
WEEK = 604_800


def evaluate(events, close_of=_closes, neutral=True, **criteria):
    from contextlib import nullcontext

    from tests.test_protection_evaluation import statistics_neutral

    # Duration tests judge time provenance, not decision statistics (spec 039).
    with statistics_neutral() if neutral else nullcontext():
        return build_report(events, [], _config().limits, close_of,
                            GoLiveCriteria(**{**CRITERIA, **criteria}), today=date(2026, 12, 31),
                            open_of=close_of)


def timed_history(span=0):
    events = history()
    for index, event in enumerate(events):
        event["at"] = BASE + (span if index >= 2 else 0)
    return events


def ledger_events(tmp_path, monkeypatch, days, span):
    """Real SQLite and hash chain; only the audit clock is controlled."""
    audit = AuditLog(ExecutionStore(tmp_path / "duration.db"))
    with monkeypatch.context() as clock:
        for index, day in enumerate(days):
            clock.setattr("tradingagents.execution.audit.time.time", lambda index=index: BASE + index * span)
            for event in (observation(day), vote(day)):
                audit.append(event["type"], event["payload"])
    assert audit.verify() == (True, None)
    return audit.events()


def test_backdated_analysis_cannot_manufacture_weeks(tmp_path, monkeypatch):
    events = ledger_events(tmp_path, monkeypatch, ["2026-01-12", "2026-02-16"], 0)
    result = evaluate(events, min_weeks=4)
    assert not criterion(result, "min_weeks")["ok"]
    assert result.metrics["weeks"] == 0
    assert result.period["first"] == "2026-01-12"
    assert result.period["last"] == "2026-02-16"


@pytest.mark.parametrize("span, minimum, passed", [(4 * WEEK, 4, True),
                                                   (4 * WEEK - 1, 4, False), (0, 0, True)])
def test_authentic_elapsed_weeks_use_exact_boundary(tmp_path, monkeypatch, span, minimum, passed):
    events = ledger_events(tmp_path, monkeypatch, ["2026-01-12", "2026-01-13"], span)
    result = evaluate(events, min_weeks=minimum)
    assert criterion(result, "min_weeks")["ok"] is passed
    assert result.metrics["weeks"] == span / WEEK
    assert criterion(result, "duration_evidence_complete")["ok"]
    assert result.period["observation_first"] == "2023-11-14T22:13:20+00:00"
    assert result.period["observation_last"] is not None


@pytest.mark.parametrize("stamp", [None, True, "1700000000", float("nan"), float("inf"),
                                   -1, 1e30, "missing", "future"])
def test_invalid_timestamp_blocks_readiness_even_with_zero_minimum(stamp):
    events = timed_history()
    if stamp == "missing":
        events[2].pop("at")
    else:
        events[2]["at"] = time.time() + WEEK if stamp == "future" else stamp
    result = evaluate(events)
    assert not result.passed
    assert not criterion(result, "duration_evidence_complete")["ok"]


@pytest.mark.parametrize("change", ["unattributed", "live", "invalid", "after_decision",
                                     "latest_invalid", "later_run"])
def test_duration_requires_latest_prior_valid_observation_for_selected_decision(change):
    events = timed_history(4 * WEEK)
    if change == "unattributed":
        events[2]["payload"].pop("run_id")
    elif change == "live":
        events[2]["payload"]["account_mode"] = "live"
    elif change == "invalid":
        events[2]["payload"]["snapshot"]["position_values"] = None
    elif change == "after_decision":
        events[2], events[3] = events[3], events[2]
    elif change == "latest_invalid":
        invalid = observation("2026-01-13")
        invalid["at"] = None
        events.insert(3, invalid)
    else:
        latest = vote("2026-01-13")
        latest["payload"]["run_id"] = "another-run"
        events.append(latest)
    result = evaluate(events, min_weeks=4)
    assert not criterion(result, "duration_evidence_complete")["ok"]
    assert not result.passed


def test_unrelated_and_postdecision_observations_cannot_extend_duration():
    events = timed_history()
    orphan = observation("2026-01-14", run_id="orphan")
    orphan["at"] = BASE - 4 * WEEK
    late = observation("2026-01-13")
    late["at"] = BASE + 4 * WEEK
    result = evaluate([orphan, *events, late], min_weeks=4)
    assert result.metrics["weeks"] == 0
    assert criterion(result, "duration_evidence_complete")["ok"]
    assert not criterion(result, "min_weeks")["ok"]


def test_drawdown_just_over_limit_cannot_round_to_pass():
    events = timed_history()
    events[2]["payload"]["snapshot"]["equity"] = 8999.6
    result = evaluate(events, max_drawdown_pct=10)
    assert not criterion(result, "max_drawdown_pct")["ok"]
    assert criterion(result, "max_drawdown_pct")["value"] > 10


def test_fractional_hit_rate_and_inconsistency_cannot_round_to_pass():
    events = timed_history()
    third = [observation("2026-01-14"), vote("2026-01-14")]
    for event in third:
        event["at"] = BASE
    third[1]["payload"].update(result="sell", agreeing=2)
    result = evaluate(events + third, neutral=False, min_hit_rate_20d_pct=66.7,
                      max_inconsistency_pct=33.3)
    assert result.metrics["hit_rate_20d_pct"] < 66.7           # 2 of 3 must not round up to pass
    assert not criterion(result, "min_hit_rate_20d_pct")["ok"]
    assert not criterion(result, "max_inconsistency_pct")["ok"]


def test_negative_excess_cannot_round_to_zero_and_pass():
    days = pd.bdate_range("2026-01-12", periods=30)

    def close_of(symbol):
        return pd.Series([100] * 2 + [100 if symbol == "SPY" else 99.996] * 28, index=days)

    result = evaluate(timed_history(), close_of=close_of, neutral=False, min_avg_excess_return_pct=0)
    assert not criterion(result, "min_avg_excess_return_pct")["ok"]
    assert result.metrics["avg_excess_return_20d_pct"] < 0
