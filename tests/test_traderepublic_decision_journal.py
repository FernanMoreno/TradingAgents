"""Decision journals isolate account/run scope and append outcomes without rewriting."""

from __future__ import annotations

import json
import sqlite3

import pytest

from tradingagents.execution.broker.traderepublic.service import TradeRepublicService
from tradingagents.execution.config import ExecutionConfig, HardLimits
from tradingagents.execution.store import ExecutionStore
from tradingagents.simulated_traderepublic_service import SimulatedTradeRepublicService

_ISIN = "US0378331005"


def _record(decision_id="decision-1", *, as_of="2026-01-06T00:00:00Z"):
    return {
        "decision_id": decision_id,
        "as_of": as_of,
        "created_at": as_of,
        "instruments": [{"isin": _ISIN, "exchange_id": "XNAS"}],
        "action": "buy",
        "thesis_summary": "Enter only while dated evidence and invalidation remain unchanged.",
        "evidence_refs": [{
            "provider": "fixture", "fingerprint": "sha256:evidence-1",
            "published_at": as_of, "observed_at": as_of,
        }],
        "order_refs": [{"order_id": "order-1", "status": "open", "observed_at": as_of}],
        "outcome": "pending",
        "source_fingerprint": "fixture-context",
    }


def _decision_input(decision_id="decision-1"):
    return {
        "decision_id": decision_id,
        "instruments": [{"isin": _ISIN, "exchange_id": "XNAS"}],
        "action": "buy",
        "thesis_summary": "Enter only while dated evidence and invalidation remain unchanged.",
        "evidence_refs": [],
    }


def test_execution_journal_isolated_by_account_mode_and_as_of(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    store.append_decision_record("account", "account-a", "live", _record())
    store.append_decision_record("account", "account-b", "live", _record())
    store.append_decision_record("account", "account-a", "paper", _record())
    store.append_decision_record("run", "run-a", "blind", _record())

    assert store.list_decision_records(
        "account", "account-a", "live", as_of="2026-01-05T00:00:00Z"
    ) == []
    assert len(store.list_decision_records(
        "account", "account-a", "live", as_of="2026-01-06T00:00:00Z"
    )) == 1
    assert store.list_decision_records(
        "account", "account-b", "live", as_of="2026-01-06T00:00:00Z"
    )[0]["decision_id"] == "decision-1"
    assert store.list_decision_records(
        "account", "account-a", "paper", as_of="2026-01-06T00:00:00Z"
    )[0]["decision_id"] == "decision-1"
    assert store.list_decision_records(
        "run", "run-a", "blind", as_of="2026-01-06T00:00:00Z"
    )[0]["decision_id"] == "decision-1"


def test_execution_journal_appends_outcome_observations(tmp_path):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)
    store.append_decision_record("account", "account-a", "live", _record())
    store.append_decision_outcome(
        "account", "account-a", "live", "decision-1", "filled", "2026-01-07T10:00:00Z"
    )

    before_outcome = store.list_decision_records(
        "account", "account-a", "live", as_of="2026-01-07T09:00:00Z"
    )
    after_outcome = store.list_decision_records(
        "account", "account-a", "live", as_of="2026-01-07T11:00:00Z"
    )
    with sqlite3.connect(path) as connection:
        count = connection.execute("SELECT COUNT(*) FROM decision_journal_events").fetchone()[0]

    assert before_outcome[0]["outcome"] == "pending"
    assert after_outcome[0]["outcome"] == "filled"
    assert count == 2


def test_execution_journal_rejects_outcome_observed_before_decision(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    store.append_decision_record("account", "account-a", "live", _record())

    with pytest.raises(ValueError, match="before its decision"):
        store.append_decision_outcome(
            "account", "account-a", "live", "decision-1", "filled", "2026-01-05T00:00:00Z"
        )


def test_stored_execution_results_are_scoped_available_and_idempotent(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    store.append_decision_record("account", "account-a", "live", _record())
    result = {
        "schema_version": 1,
        "decision_id": "decision-1",
        "available_as_of": "2026-01-07T10:00:00Z",
        "environment": "live",
        "execution_status": "partially_filled",
        "source_fingerprint": "a" * 64,
    }

    assert store.save_decision_evaluation_result("account", "account-a", "live", "decision-1", result)
    replay = {**result, "available_as_of": "2026-01-08T10:00:00Z"}
    assert not store.save_decision_evaluation_result("account", "account-a", "live", "decision-1", replay)
    assert store.list_decision_evaluation_results(
        "account", "account-a", "live", as_of="2026-01-07T09:00:00Z",
    ) == []
    [stored] = store.list_decision_evaluation_results(
        "account", "account-a", "live", as_of="2026-01-08T11:00:00Z",
    )
    assert stored["available_as_of"] == "2026-01-07T10:00:00Z"
    assert store.list_decision_evaluation_results(
        "account", "account-b", "live", as_of="2026-01-08T11:00:00Z",
    ) == []

    with pytest.raises(ValueError, match="conflicts"):
        store.save_decision_evaluation_result(
            "account", "account-a", "live", "decision-1",
            {**result, "execution_status": "filled"},
        )


def test_simulated_journal_is_run_local_and_agent_cannot_write_future_time(tmp_path):
    scenario = _scenario(tmp_path)
    first_path = tmp_path / "run-a" / "decision-journal.json"
    second_path = tmp_path / "run-b" / "decision-journal.json"
    first = SimulatedTradeRepublicService(
        scenario, blind=True, as_of="2026-01-07T00:00:00Z", decision_journal_path=first_path
    )
    second = SimulatedTradeRepublicService(
        scenario, blind=True, as_of="2026-01-07T00:00:00Z", decision_journal_path=second_path
    )
    with pytest.raises(ValueError, match="invalid decision record"):
        first.record_decision(_record(as_of="2026-01-09T00:00:00Z"))
    first.record_decision(_decision_input())

    context = first.decision_context()
    other_context = second.decision_context()
    saved = json.loads(first_path.read_text(encoding="utf-8"))[0]["record"]

    assert context["prior_records"][0]["as_of"] == "2026-01-07T00:00:00Z"
    assert context["prior_records"][0]["decision_id"] == "decision-1"
    assert saved["source_fingerprint"] == first.scenario.fingerprint
    assert other_context["prior_records"] == []


def test_simulated_journal_rejects_outcome_for_unknown_decision(tmp_path):
    service = SimulatedTradeRepublicService(
        _scenario(tmp_path), blind=True, as_of="2026-01-07T00:00:00Z",
        decision_journal_path=tmp_path / "journal.json",
    )

    with pytest.raises(ValueError, match="no decision record"):
        service.record_decision_outcome("missing", "filled")


def test_live_journal_uses_hashed_account_scope_and_keeps_mandate_authoritative(tmp_path):
    account_key = "a" * 32

    class LiveService(TradeRepublicService):
        def account_snapshot(self):
            return {
                "account_key": account_key,
                "source": "trade_republic",
                "available_cash": {"amount": "125.00", "currency": "EUR"},
                "total_cash": {"amount": "125.00", "currency": "EUR"},
                "equity": {"amount": "125.00", "currency": "EUR"},
                "positions": [],
                "orders": [],
                "observed_at": "2026-01-08T12:00:00Z",
            }

        def instrument(self, isin, exchange_id=None):
            return {"isin": isin, "exchange_id": exchange_id or "XNAS", "ticker": "AAPL"}

    config = ExecutionConfig(
        limits=HardLimits(
            allocated_capital=1000, max_position_pct=20, max_concentration_pct=30,
            max_daily_loss_pct=5, max_orders_per_day=5, price_band_pct=5,
            max_consecutive_failures=3,
        ),
        universe=["AAPL"],
        sizing_mode="table",
        rating_weights={"Buy": 1, "Overweight": 0.7, "Underweight": 0.2},
    )
    store = ExecutionStore(tmp_path / "live.db")
    service = LiveService(config=config, store=store)
    raw_record = _decision_input("decision-live")

    saved = service.record_decision(raw_record)
    context = service.decision_context(candidate_isins=[_ISIN])

    assert saved["recorded"] is True
    assert "account_key" not in context["account_snapshot"]
    assert context["risk_mandate"]["limits"]["max_position_pct"] == 20
    assert context["candidate_briefs"][0]["instrument"]["isin"] == _ISIN
    assert context["prior_records"][0]["as_of"] != "2027-01-01T00:00:00Z"
    assert store.list_decision_records(
        "account", account_key, "live", as_of="2099-01-01T00:00:00Z"
    )[0]["decision_id"] == raw_record["decision_id"]


def _scenario(tmp_path):
    from tests.test_traderepublic_sim_mcp import _scenario as write_scenario

    return write_scenario(tmp_path)
