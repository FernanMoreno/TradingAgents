"""Event-origin runs preserve the daily runner, gate, and order identity."""

from tradingagents.execution.approval import ApprovalPolicy
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import IntentState
from tradingagents.execution.runner import run_ticker
from tradingagents.execution.store import ExecutionStore

CONFIG = ExecutionConfig.model_validate({
    "limits": {"allocated_capital": 10000, "max_position_pct": 10,
               "max_concentration_pct": 25, "max_daily_loss_pct": 2,
               "max_orders_per_day": 5, "price_band_pct": 1,
               "max_consecutive_failures": 3},
    "universe": ["AAPL"], "sizing_mode": "table",
    "rating_weights": {"Buy": 1}, "vote_runs": 1, "vote_quorum": 1,
    "evidence": {"enabled": False},
})


class Graph:
    config = {}

    def propagate(self, ticker, trade_date, portfolio=None):
        return {"final_decision_structured": {"rating": "Buy"},
                "trader_proposal_structured": None}, "Buy"


def _run(path, origin, job_id=None):
    store = ExecutionStore(path)
    audit = AuditLog(store)
    outcome = run_ticker(
        Graph(), "AAPL", "2026-10-08", CONFIG,
        FakeBroker(cash=10000, equity=10000), store, audit,
        run_id="exec-2026-10-08", reference_price=lambda _ticker: 100,
        origin=origin, job_id=job_id,
    )
    return outcome, audit


def test_event_runner_audits_origin_and_keeps_daily_intent_identity(tmp_path):
    daily, daily_audit = _run(tmp_path / "daily.db", "daily")
    event, event_audit = _run(tmp_path / "event.db", "event", job_id="job-1")

    assert daily.intent is not None and event.intent is not None
    assert daily.intent.intent_id == event.intent.intent_id
    assert daily.intent.client_order_id == event.intent.client_order_id
    [daily_start] = [e for e in daily_audit.events() if e["type"] == "analysis_started"]
    [event_start] = [e for e in event_audit.events() if e["type"] == "analysis_started"]
    assert daily_start["payload"]["origin"] == "daily"
    assert event_start["payload"]["origin"] == "event"
    assert event_start["payload"]["job_id"] == "job-1"
    assert event_start["payload"]["run_id"] == "exec-2026-10-08"
    assert any(e["type"] == "gate" for e in event_audit.events())


def test_event_order_uses_the_ordinary_manual_approval_path(tmp_path):
    store = ExecutionStore(tmp_path / "event.db")
    audit = AuditLog(store)
    outcome = run_ticker(
        Graph(), "AAPL", "2026-10-08", CONFIG,
        FakeBroker(cash=10000, equity=10000), store, audit,
        run_id="exec-2026-10-08", reference_price=lambda _ticker: 100,
        approval=ApprovalPolicy(mode="manual"), origin="event", job_id="job-1",
    )

    assert outcome.state == IntentState.PENDING_APPROVAL
    assert store.get_intent(outcome.intent.intent_id).state == IntentState.PENDING_APPROVAL
    assert any(event["type"] == "gate" and event["payload"]["ok"]
               for event in audit.events())
    assert any(event["type"] == "pending" and event["intent_id"] == outcome.intent.intent_id
               for event in audit.events())


def test_event_vote_without_majority_creates_no_order(tmp_path):
    class MixedGraph:
        config = {}

        def __init__(self):
            self.ratings = iter(("Buy", "Hold", "Sell"))

        def propagate(self, ticker, trade_date, portfolio=None):
            rating = next(self.ratings)
            return {"final_decision_structured": {"rating": rating},
                    "trader_proposal_structured": None}, rating

    config = CONFIG.model_copy(update={"vote_runs": 3, "vote_quorum": 2})
    store = ExecutionStore(tmp_path / "event.db")
    audit = AuditLog(store)
    broker = FakeBroker(cash=10000, equity=10000)
    outcome = run_ticker(
        MixedGraph(), "AAPL", "2026-10-08", config, broker, store, audit,
        run_id="exec-2026-10-08", reference_price=lambda _ticker: 100,
        origin="event", job_id="job-1",
    )

    assert outcome.intent is None and outcome.reason == "no_consensus"
    assert broker.orders == {}
    [vote] = [event["payload"] for event in audit.events() if event["type"] == "vote"]
    assert vote["origin"] == "event" and vote["job_id"] == "job-1"
    assert vote["reason"] == "no_consensus"
