"""Post-fill diagnostics retain scope, uncertainty and strict native eligibility."""
from copy import deepcopy

import pytest

from tests.test_protection_evaluation import STAMP, protected_history, report
from tests.test_risk_evidence import evidence, intent


def post_fill_history():
    order = intent(execution_date="2026-01-13", entry_protection_mode="post_fill")
    gate = evidence(order)
    gate["at"] = STAMP
    gate["payload"]["snapshot"]["account_key"] = "paper-account"
    scope = {"version": 1, "account_key": "paper-account", "mode": "paper", "intent_id": order.intent_id,
                 "client_order_id": order.client_order_id, "ticker": order.ticker, "run_id": order.run_id,
                 "execution_date": order.execution_date}
    prepared = {"type": "post_fill_prepared", "intent_id": order.intent_id, "at": STAMP + 1,
                    "payload": dict(scope, qty=5, limit_price=100, policy_pct=5,
                                 pass_interval_seconds=30, tighter_stop=None,
                                 session_close=STAMP + 3600, expires_at=STAMP + 3300,
                                 expiry_offset_minutes=5, prepared_at=STAMP + 1)}
    boundary = {"type": "submitting", "intent_id": order.intent_id, "at": STAMP + 2, "payload": {}}
    observed = {"type": "post_fill_observation", "intent_id": order.intent_id, "at": STAMP + 50,
                    "payload": dict(scope, observed_at=STAMP + 50, filled_qty=5, held_qty=5,
                                 covered_qty=5, uncovered_qty=0, fill_at=STAMP + 3,
                                 activation_at=STAMP + 45, gap_seconds=42,
                                 timing_basis="latest_reported_fill", first_fill_observed_at=STAMP + 4,
                                 coverage_observed_at=STAMP + 50, pass_interval_seconds=30,
                                 interval_breached=True, first_fill_protected=False)}
    return order, [gate, prepared, boundary, observed]


def test_post_fill_broker_gap_is_diagnostic_and_never_native_certificate():
    order, events = post_fill_history()
    events.append(deepcopy(events[-1]))
    m = report(events, [order, order], require_protection=True).metrics
    assert m["post_fill_entries"] == 1
    assert len(m["post_fill_observations"]) == 1
    assert m["post_fill_observations"][0]["duration_seconds"] == 42
    assert m["post_fill_observations"][0]["timing_basis"] == "latest_reported_fill"
    assert m["post_fill_interval_breaches"] == 1
    assert m["post_fill_interval_unknown"] == 0
    assert m["protected_entries_pct"] == 0
    assert m["protection_evidence_complete"] is False


def test_post_fill_marker_refuses_even_forged_native_certificate():
    order, events = protected_history()
    order = order.model_copy(update={"entry_protection_mode": "post_fill"})
    assert report(events, [order]).metrics["protected_entries_pct"] == 0


@pytest.mark.parametrize("field,value", [
    ("version", True), ("account_key", "other"), ("intent_id", "other"),
    ("client_order_id", "other"), ("run_id", "other"), ("ticker", "MSFT"),
    ("mode", "live"), ("filled_qty", float("nan")), ("filled_qty", 6),
    ("uncovered_qty", 1), ("observed_at", STAMP), ("activation_at", STAMP + 60),
    ("gap_seconds", 999), ("pass_interval_seconds", 1), ("interval_breached", False),
    ("first_fill_protected", True), ("timing_basis", "first_fill"),
])
def test_invalid_or_cross_scope_observations_cannot_supply_measurements(field, value):
    order, events = post_fill_history()
    events[-1]["payload"][field] = value
    m = report(events, [order]).metrics
    assert m["post_fill_observations"] == []
    assert m["post_fill_unobserved_entries"] == 1
    assert m["post_fill_interval_unknown"] == 1


def test_missing_timestamps_keep_bounds_and_unknown_breach():
    order, events = post_fill_history()
    p = events[-1]["payload"]
    p.update(fill_at=None, activation_at=None, gap_seconds=None, timing_basis="observation_bounds",
             first_fill_observed_at=STAMP + 40, interval_breached=None)
    m = report(events, [order]).metrics
    observation = m["post_fill_observations"][0]
    assert observation["duration_seconds"] is None
    assert observation["first_fill_observed_at"] == STAMP + 40
    assert observation["coverage_observed_at"] == STAMP + 50
    assert m["post_fill_interval_unknown"] == 1
    assert m["post_fill_interval_breaches"] == 0


@pytest.mark.parametrize("mutation", ["missing", "late", "conflicting", "gate_account"])
def test_preparation_must_be_immutable_before_submission_and_match_gate(mutation):
    order, events = post_fill_history()
    if mutation == "missing":
        del events[1]
    elif mutation == "late":
        events[1]["at"] = STAMP + 3
    elif mutation == "conflicting":
        changed = deepcopy(events[1])
        changed["payload"]["pass_interval_seconds"] = 60
        events.insert(2, changed)
    else:
        events[0]["payload"]["snapshot"]["account_key"] = "other"
    assert report(events, [order]).metrics["post_fill_observations"] == []


@pytest.mark.parametrize("covered,coverage,breached", [(2, None, True), (5, STAMP + 50, True)])
def test_observation_bound_exceeding_interval_reports_breach_without_exact_gap(covered, coverage, breached):
    order, events = post_fill_history()
    events[-1]["payload"].update(fill_at=None, activation_at=None, gap_seconds=None,
        timing_basis="observation_bounds", covered_qty=covered, uncovered_qty=5-covered,
        coverage_observed_at=coverage, interval_breached=breached)
    m = report(events, [order]).metrics
    assert m["post_fill_interval_breaches"] == 1
    assert m["post_fill_observations"][0]["duration_seconds"] is None
    assert m["post_fill_observations"][0]["uncovered_qty"] == 5-covered


def test_authentic_short_gap_is_known_without_claiming_native_protection():
    order, events = post_fill_history()
    events[-1]["payload"].update(activation_at=STAMP + 20, gap_seconds=17,
        coverage_observed_at=STAMP + 25, interval_breached=False)
    m = report(events, [order]).metrics
    assert m["post_fill_interval_breaches"] == 0
    assert m["post_fill_interval_unknown"] == 0
    assert len(m["post_fill_observations"]) == 1
    assert m["protected_entries_pct"] == 0


def test_conflicting_same_time_samples_cannot_choose_favorable_observation():
    order, events = post_fill_history()
    changed = deepcopy(events[-1])
    changed["payload"].update(fill_at=STAMP + 5, gap_seconds=40)
    events.append(changed)
    m = report(events, [order]).metrics
    assert m["post_fill_observations"] == []
    assert m["post_fill_interval_unknown"] == 1


def test_post_fill_cannot_borrow_gap_from_native_certificate_payload():
    order, events = protected_history()
    order = order.model_copy(update={"entry_protection_mode": "post_fill"})
    events[-1]["payload"]["fills"][0]["activation_at"] = STAMP + 3
    assert report(events, [order]).metrics["protection_gaps"][0]["duration_seconds"] is None


def test_real_runner_audit_post_fill_measurements_remain_ineligible_for_native(tmp_path):
    import time

    from tests.test_post_fill_execution import ImmediateFillBroker, run
    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.store import ExecutionStore

    store = ExecutionStore(tmp_path / "state.db")
    broker = ImmediateFillBroker(10000, 10000, next_close=time.time() + 3600)
    outcome = run(store, broker)
    assert outcome.state == "submitted"
    audit = AuditLog(store)
    assert audit.verify()[0]
    m = report(audit.events(), [outcome.intent], require_protection=True).metrics
    assert m["post_fill_entries"] == 1
    assert m["post_fill_unobserved_entries"] == 0
    assert m["post_fill_observations"][-1]["covered_qty"] == 5
    assert m["protected_entries_pct"] == 0
    assert m["protection_evidence_complete"] is False


@pytest.mark.parametrize("field,value", [("policy_pct", None), ("policy_pct", float("nan")),
    ("expires_at", STAMP), ("expiry_offset_minutes", 9), ("tighter_stop", -1)])
def test_incomplete_or_inconsistent_frozen_preparation_cannot_attribute_gap(field, value):
    order, events = post_fill_history()
    events[1]["payload"][field] = value
    assert report(events, [order]).metrics["post_fill_observations"] == []


def test_zero_expiry_offset_retains_valid_post_fill_measurements():
    order, events = post_fill_history()
    events[1]["payload"].update(expiry_offset_minutes=0, expires_at=STAMP + 3600)
    m = report(events, [order]).metrics
    assert m["post_fill_unobserved_entries"] == 0
    assert m["post_fill_observations"][0]["duration_seconds"] == 42


def test_real_runner_zero_expiry_offset_retains_post_fill_measurements(tmp_path):
    import time

    from tests.test_post_fill_execution import ImmediateFillBroker, config, run
    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.store import ExecutionStore

    store = ExecutionStore(tmp_path / "zero-offset.db")
    broker = ImmediateFillBroker(10000, 10000, next_close=time.time() + 3600)
    cfg = config()
    cfg.protection.entry_expiry_minutes_before_close = 0
    outcome = run(store, broker, cfg)
    assert outcome.state == "submitted"
    m = report(AuditLog(store).events(), [outcome.intent]).metrics
    assert m["post_fill_unobserved_entries"] == 0
    assert m["post_fill_observations"][-1]["covered_qty"] == 5
