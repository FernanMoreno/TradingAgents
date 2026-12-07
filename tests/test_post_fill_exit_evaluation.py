"""Exit observations remain scoped measurements, never native certificates."""
from copy import deepcopy

import pytest

from tests.test_post_fill_live_evaluation import policy, ready_history
from tests.test_protection_evaluation import STAMP, report
from tests.test_risk_evidence import evidence, intent


def exit_history():
    buy, events = ready_history()
    sell = intent(intent_id="exit", client_order_id="ta-exit", side="sell",
                  execution_date="2026-01-13", exit_protection_mode="serial_ioc")
    gate = evidence(sell)
    gate["at"] = STAMP + 60
    gate["payload"]["snapshot"].update(account_key="paper-account", positions={"AAPL": 5},
                                       position_values={"AAPL": 500})
    scope = {k: getattr(sell, k) for k in ("intent_id", "client_order_id", "mode", "run_id",
                                          "ticker", "execution_date")}
    scope.update(version=1, account_key="paper-account", exit_id="exit-journal")
    def ev(kind, at, **fields):
        return {"type": kind, "intent_id": "exit", "at": at,
                "payload": dict(scope, **fields)}
    events += [gate, ev("post_fill_exit_prepared", STAMP + 61, qty=5, limit_price=100,
        floor=95, policy_pct=5, pass_interval_seconds=30, prepared_at=STAMP + 61,
        session_close=STAMP + 3600, parents=[], stops=[{"id": "stop", "client_order_id": "ta-stop",
        "symbol": "AAPL", "side": "sell", "qty": 5, "filled_qty": 0, "status": "new", "order_type": "stop", "stop_price": 95,
        "order_class": "simple", "time_in_force": "gtc", "protection_active": True}], state="prepared"),
        ev("post_fill_exit_submitting", STAMP + 63, submitted_at=STAMP + 63),
        {"type": "submitting", "intent_id": "exit", "at": STAMP + 63, "payload": {}},
        ev("post_fill_exit_observation", STAMP + 70, observed_at=STAMP + 70,
           held_qty=2, covered_qty=2, uncovered_qty=0, filled_qty=3, floor=95,
           pass_interval_seconds=30, gap_start_at=STAMP + 62, gap_end_at=STAMP + 68,
           gap_seconds=6, observation_start_at=STAMP + 61, observation_end_at=STAMP + 70,
           interval_breached=False, timing_basis="broker", state="complete")]
    return [buy, sell], events


def test_measured_exit_keeps_native_strict_and_preserves_ordinary_readiness():
    orders, events = exit_history()
    result = report(events, orders, protection_policy=policy())
    assert result.metrics["post_fill_exit_entries"] == 1
    assert result.metrics["post_fill_exit_readiness_complete"] is True
    assert result.metrics["post_fill_exit_observations"][0]["duration_seconds"] == 6
    assert result.passed
    assert not report(events, orders, require_protection=True).passed


@pytest.mark.parametrize("field,value", [("account_key", "foreign"), ("mode", "live"),
    ("exit_id", "other"), ("gap_seconds", 7), ("floor", 94), ("held_qty", float("nan")),
    ("interval_breached", True), ("observed_at", STAMP), ("state", "restoring")])
def test_invalid_exit_blocks_readiness(field, value):
    orders, events = exit_history()
    events[-1]["payload"][field] = value
    result = report(events, orders, protection_policy=policy())
    assert not result.passed


@pytest.mark.parametrize("mutation", ["missing", "unknown", "extra", "conflicting", "prep", "gate",
                                     "early", "missing_submission", "breach"])
def test_missing_or_untrusted_exit_history_cannot_qualify(mutation):
    orders, events = exit_history()
    if mutation == "missing":
        events.pop()
    elif mutation == "unknown":
        events[-1]["payload"].update(gap_start_at=None, gap_end_at=None, gap_seconds=None,
                                    timing_basis="unknown", interval_breached=None)
    elif mutation in {"extra", "conflicting"}:
        events.append(deepcopy(events[-1]))
        events[-1]["payload"].update(gap_seconds=7, gap_start_at=STAMP + 61 if mutation == "conflicting" else STAMP + 62)
    elif mutation == "prep":
        events[-4]["payload"]["floor"] = float("nan")
    elif mutation == "gate":
        events[-5]["payload"]["intent"]["exit_protection_mode"] = None
    elif mutation == "early":
        events[-4]["at"] = STAMP - 1
    elif mutation == "missing_submission":
        del events[-3]
    else:
        old = deepcopy(events[-1])
        old["payload"].update(observed_at=STAMP + 110, gap_end_at=STAMP + 105, gap_seconds=43,
                             observation_end_at=STAMP + 110, interval_breached=True)
        old["at"] = STAMP + 110
        events.append(old)
    assert not report(events, orders, protection_policy=policy()).passed


def test_no_exit_does_not_invent_minimum_exit_requirement_and_duplicates_are_idempotent():
    buy, events = ready_history()
    result = report(events, [buy], protection_policy=policy())
    assert result.passed
    assert "post_fill_exit_readiness_complete" not in {c["name"] for c in result.criteria}
    orders, events = exit_history()
    events.append(deepcopy(events[-1]))
    result = report(events, orders, protection_policy=policy())
    assert result.passed
    assert len(result.metrics["post_fill_exit_observations"]) == 1


def test_current_stricter_interval_or_policy_rejects_exit():
    orders, events = exit_history()
    events[-4]["payload"]["policy_pct"] = 6
    assert not report(events, orders, protection_policy=policy()).passed


def test_live_only_exit_history_cannot_supply_or_block_paper_evidence():
    orders, events = exit_history()
    orders[1] = orders[1].model_copy(update={"mode": "live"})
    for event in events[-5:]:
        event["payload"]["mode"] = "live"
    result = report(events, orders, protection_policy=policy())
    assert result.metrics["post_fill_exit_entries"] == 0
    assert result.passed


def test_unknown_sample_can_resolve_but_actual_breach_cannot_be_erased():
    orders, events = exit_history()
    old = deepcopy(events[-1])
    old["at"] = STAMP + 65
    old["payload"].update(observed_at=STAMP + 65, observation_end_at=STAMP + 65,
        gap_end_at=None, gap_seconds=None, timing_basis="observed_bound", interval_breached=None,
        state="unknown", covered_qty=0, uncovered_qty=2)
    events.insert(-1, old)
    assert report(events, orders, protection_policy=policy()).passed
    events[-1]["at"] = STAMP + 110
    events[-1]["payload"].update(observed_at=STAMP + 110, observation_end_at=STAMP + 110,
        gap_end_at=STAMP + 105, gap_seconds=43, interval_breached=True)
    assert not report(events, orders, protection_policy=policy()).passed


def test_inconsistent_submitting_frozen_request_is_rejected():
    orders, events = exit_history()
    events[-3]["payload"]["floor"] = 94
    assert not report(events, orders, protection_policy=policy()).passed


def test_prepared_unsent_exit_requires_restoration_evidence():
    orders, events = exit_history()
    orders[1] = orders[1].model_copy(update={"state": "rejected"})
    del events[-3:-1]
    events[-1]["payload"]["filled_qty"] = 0
    assert report(events, orders, protection_policy=policy()).metrics["post_fill_exit_readiness_complete"]
    events.pop()
    assert not report(events, orders, protection_policy=policy()).passed


def test_exit_preparation_cannot_follow_generic_dispatch_boundary():
    orders, events = exit_history()
    boundary = events.pop(-2)
    events.insert(-3, boundary)
    assert not report(events, orders, protection_policy=policy()).passed


def test_explicit_frozen_gate_position_must_match_full_exit_quantity():
    orders, events = exit_history()
    events[-5]["payload"]["snapshot"]["positions"]["AAPL"] = 6
    assert not report(events, orders, protection_policy=policy()).passed


def test_real_runner_audit_provides_scoped_exit_measurement(tmp_path):
    from tests.test_post_fill_exit_execution import SellGraph, setup_exit
    from tradingagents.execution.runner import run_ticker

    store, broker, cfg, audit, _ = setup_exit(tmp_path)
    outcome = run_ticker(SellGraph(), "AAPL", "2026-10-01", cfg, broker, store, audit,
                         "exit-run", lambda _: 100)
    assert outcome.state == "submitted", outcome.reason
    result = report(audit.events(), [outcome.intent], protection_policy=cfg.protection)
    assert result.metrics["post_fill_exit_entries"] == 1
    assert result.metrics["limit_breaches"] == 0
    assert result.metrics["post_fill_exit_invalid_observations"] == 0
    assert result.metrics["post_fill_exit_unobserved_entries"] == 0
    assert result.metrics["post_fill_exit_observations"][-1]["state"] == "complete"
    assert result.metrics["post_fill_exit_readiness_complete"] is True
    assert result.metrics["protection_evidence_complete"] is False


def test_risk_replay_excludes_only_frozen_exit_stops():
    orders, events = exit_history()
    events[-5]["payload"]["snapshot"]["open_orders"] = deepcopy(events[-4]["payload"]["stops"])
    result = report(events, orders, protection_policy=policy())
    assert result.metrics["limit_breaches"] == 0
    assert result.passed
    foreign = deepcopy(events[-4]["payload"]["stops"][0])
    foreign.update(id="foreign", client_order_id="foreign")
    events[-5]["payload"]["snapshot"]["open_orders"].append(foreign)
    assert not report(events, orders, protection_policy=policy()).passed


@pytest.mark.parametrize("mutation", ["duplicate_id", "duplicate_cid", "day", "missing_qty",
    "inactive", "terminal", "negative_filled", "overfilled", "nan_qty", "empty_id", "empty_cid",
    "parent_bad_type", "parent_day", "parent_duplicate_id", "parent_missing_limit", "missing_filled", "bool_qty"])
def test_frozen_exit_sources_require_complete_active_unique_orders(mutation):
    orders, events = exit_history()
    plan = events[-4]["payload"]
    stop = plan["stops"][0]
    if mutation == "duplicate_id":
        plan["stops"].append(deepcopy(stop))
    elif mutation == "duplicate_cid":
        plan["stops"].append({**stop, "id": "second"})
    elif mutation == "day":
        stop["time_in_force"] = "day"
    elif mutation == "missing_qty":
        stop["qty"] = None
    elif mutation == "missing_filled":
        stop.pop("filled_qty")
    elif mutation == "bool_qty":
        stop["qty"] = True
    elif mutation == "inactive":
        stop["protection_active"] = False
    elif mutation == "terminal":
        stop["status"] = "canceled"
    elif mutation == "negative_filled":
        stop["filled_qty"] = -1
    elif mutation == "overfilled":
        stop["filled_qty"] = 6
    elif mutation == "nan_qty":
        stop["qty"] = float("nan")
    elif mutation == "empty_id":
        stop["id"] = ""
    elif mutation == "empty_cid":
        stop["client_order_id"] = ""
    else:
        parent = {"id": "parent", "client_order_id": "ta-parent", "symbol": "AAPL",
                  "side": "buy", "qty": 5, "filled_qty": 0, "status": "new",
                  "order_type": "limit", "limit_price": 100, "order_class": "simple", "time_in_force": "gtc"}
        plan["parents"] = [parent]
        if mutation == "parent_bad_type":
            parent["order_type"] = "market"
        elif mutation == "parent_day":
            parent["time_in_force"] = "day"
        elif mutation == "parent_duplicate_id":
            parent["id"] = stop["id"]
        else:
            parent["limit_price"] = None
    result = report(events, orders, protection_policy=policy())
    assert result.metrics["post_fill_exit_readiness_complete"] is False
    assert not result.passed
