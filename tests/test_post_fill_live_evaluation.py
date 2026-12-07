"""Measured readiness permits explicit post-fill policy without native claims."""
from copy import deepcopy

import pytest

from tests.test_post_fill_evaluation import post_fill_history
from tests.test_protection_evaluation import STAMP, report
from tests.test_risk_evidence import history
from tradingagents.execution.config import ProtectionPolicy


def policy(**changes):
    return ProtectionPolicy(enabled=True, entry_protection_mode="post_fill",
        **{"max_loss_per_position_pct": 5, "pass_interval_seconds": 30,
           "confirmation_timeout_seconds": 2, "entry_expiry_minutes_before_close": 5, **changes})


def ready_history():
    order, events = post_fill_history()
    events[-1]["payload"].update(activation_at=STAMP + 20, gap_seconds=17,
        coverage_observed_at=STAMP + 25, interval_breached=False)
    return order, history() + events


def test_measured_readiness_passes_without_native_certification():
    order, events = ready_history()
    result = report(events, [order], protection_policy=policy())
    assert result.passed
    assert result.metrics["post_fill_readiness_complete"] is True
    assert result.metrics["protected_entries_pct"] == 0
    assert result.metrics["protection_evidence_complete"] is False
    assert not report(events, [order], require_protection=True).passed


@pytest.mark.parametrize("mutation", ["unknown", "breach", "unfilled", "closed", "uncovered",
    "malformed_extra", "conflicting_extra", "live", "missing", "gate_mode", "gate_request"])
def test_incomplete_or_unsafe_history_fails_closed(mutation):
    order, events = ready_history()
    p = events[-1]["payload"]
    if mutation == "unknown":
        p.update(fill_at=None, activation_at=None, gap_seconds=None,
                 timing_basis="observation_bounds", interval_breached=None)
    elif mutation == "breach":
        p.update(activation_at=STAMP + 45, gap_seconds=42, coverage_observed_at=STAMP + 50,
                 interval_breached=True)
    elif mutation == "unfilled":
        p["filled_qty"] = 0
    elif mutation == "closed":
        p.update(held_qty=0, covered_qty=0)
    elif mutation == "uncovered":
        p.update(covered_qty=1, uncovered_qty=4, coverage_observed_at=None, activation_at=None,
                 gap_seconds=None, timing_basis="observation_bounds", interval_breached=True)
    elif mutation in ("malformed_extra", "conflicting_extra"):
        events.append(deepcopy(events[-1]))
        events[-1]["payload"].update(gap_seconds=999 if mutation == "malformed_extra" else 16)
        if mutation == "conflicting_extra":
            events[-1]["payload"]["fill_at"] = STAMP + 4
    elif mutation == "live":
        p["mode"] = "live"
    elif mutation == "missing":
        events.pop()
    elif mutation == "gate_mode":
        events[-4]["payload"]["intent"]["entry_protection_mode"] = "native_first_fill"
    else:
        events[-4]["payload"]["intent"]["qty"] = 4
    assert not report(events, [order], protection_policy=policy()).passed


@pytest.mark.parametrize("changes", [{"pass_interval_seconds": 20},
    {"max_loss_per_position_pct": 4}, {"entry_expiry_minutes_before_close": 10}])
def test_current_stricter_policy_cannot_grandfather_weaker_history(changes):
    order, events = ready_history()
    assert not report(events, [order], protection_policy=policy(**changes)).passed


def test_policy_and_mode_are_bound_to_fingerprint_and_ordinary_criteria_remain():
    order, events = ready_history()
    first = report(events, [order], protection_policy=policy())
    second = report(events, [order], protection_policy=policy(confirmation_timeout_seconds=3))
    assert first.fingerprint != second.fingerprint
    assert first.metrics["protection_policy"]["entry_protection_mode"] == "post_fill"
    assert not report(events[4:], [order], protection_policy=policy()).passed


def test_historical_breach_cannot_be_repaired_by_latest_good_sample():
    order, events = ready_history()
    old = deepcopy(events[-1])
    old["payload"].update(observed_at=STAMP + 49, activation_at=STAMP + 44,
                         gap_seconds=41, coverage_observed_at=STAMP + 48, interval_breached=True)
    events.insert(-1, old)
    assert not report(events, [order], protection_policy=policy()).passed


def test_exact_duplicates_are_idempotent_and_unobserved_other_entry_blocks():
    order, events = ready_history()
    events.append(deepcopy(events[-1]))
    assert report(events, [order, order], protection_policy=policy()).passed
    another = order.model_copy(update={"intent_id": "another", "client_order_id": "ta-another"})
    assert not report(events, [order, another], protection_policy=policy()).passed


@pytest.mark.parametrize("mutation", ["early_audit", "before_boundary", "different_stop"])
def test_duplicate_timestamp_and_frozen_stop_must_match_request(mutation):
    order, events = ready_history()
    if mutation == "different_stop":
        events[-3]["payload"]["tighter_stop"] = 99
    else:
        duplicate = deepcopy(events[-1])
        if mutation == "early_audit":
            duplicate["at"] = STAMP
            events.append(duplicate)
        else:
            events.insert(0, duplicate)
    assert not report(events, [order], protection_policy=policy()).passed
