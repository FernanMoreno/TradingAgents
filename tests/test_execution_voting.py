"""Majority voting across independent analyses (spec 026)."""

import threading
import time

import pytest
from pydantic import ValidationError

from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.approval import ApprovalPolicy, needs_approval
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import BrokerSnapshot, IntentState
from tradingagents.execution.runner import run_ticker
from tradingagents.execution.store import ExecutionStore
from tradingagents.execution.voting import summary, tally


def _config(**extra):
    return ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL"], "sizing_mode": "table",
        "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5}, **extra})


# --- tally ------------------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("ratings,result,agreeing,reason", [
    (["Buy", "Overweight", "Buy"], "buy", 3, None),
    (["Sell", "Overweight", "Sell"], "sell", 2, None),
    (["Hold", "Hold", "Buy"], "neutral", 2, None),
    (["Buy", "Hold", "Sell"], None, 0, "no_consensus"),
    (["Buy", None, None], None, 0, "no_quorum"),
    (["Buy", "Sell", None], None, 0, "no_consensus"),
    (["Underweight", "Sell", None], "sell", 2, None),
])
def test_tally(ratings, result, agreeing, reason):
    vote = tally(ratings, quorum=2)
    assert vote.result == result and vote.agreeing == agreeing and vote.reason == reason


@pytest.mark.unit
def test_summary_is_readable():
    assert summary(tally(["Sell", "Sell", "Overweight"], quorum=2)) == "2/3 agree (Sell, Sell, Overweight)"


@pytest.mark.unit
def test_config_defaults_and_bounds():
    config = _config()
    assert config.vote_runs == 3 and config.vote_quorum == 2
    with pytest.raises(ValidationError):
        _config(vote_runs=8)
    with pytest.raises(ValidationError):
        _config(vote_runs=2, vote_quorum=3)


# --- runner -------------------------------------------------------------------------------------


class _Graph:
    """Returns the ratings of a script, one per propagate call, thread-safely."""

    def __init__(self, script, delay=0.0, trader=None):
        self.script, self.delay, self.trader = script, delay, trader
        self.lock = threading.Lock()
        self.calls = 0

    def propagate(self, ticker, trade_date, portfolio=None):
        with self.lock:
            rating = self.script[self.calls % len(self.script)]
            self.calls += 1
        time.sleep(self.delay)
        if rating is None:
            return {"final_decision_structured": None}, "REVIEW"
        return {"final_decision_structured": {"rating": rating},
                "trader_proposal_structured": self.trader}, rating


def _run(tmp_path, graph, config=None, make_graph=None, broker=None, approval=None):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = broker or FakeBroker(cash=1e4, equity=1e4)
    outcome = run_ticker(graph, "AAPL", "2026-09-28", config or _config(), broker, store, audit,
                         run_id="exec-2026-09-28", reference_price=lambda t: 100.0,
                         evidence_fn=lambda *a: EvidenceSummary(ticker="AAPL", strength="strong"),
                         make_graph=make_graph, approval=approval)
    return outcome, audit, broker


def _vote_event(audit):
    return [e for e in audit.events() if e["type"] == "vote"][0]["payload"]


@pytest.mark.unit
def test_majority_buy_is_sent_with_the_most_conservative_size(tmp_path):
    outcome, audit, broker = _run(tmp_path, _Graph(["Buy", "Overweight", "Buy"]))
    assert outcome.state == IntentState.SUBMITTED
    assert outcome.intent.qty == 5            # Overweight weight 0.5 of the 10-share cap
    assert outcome.intent.vote_summary == "3/3 agree (Buy, Overweight, Buy)"
    assert len(broker.orders) == 1
    assert _vote_event(audit)["result"] == "buy"


@pytest.mark.unit
def test_no_consensus_sends_nothing_and_is_audited(tmp_path):
    outcome, audit, broker = _run(tmp_path, _Graph(["Buy", "Hold", "Sell"]))
    assert outcome.intent is None and outcome.reason == "no_consensus"
    assert broker.orders == {}
    vote = _vote_event(audit)
    assert vote["result"] is None and vote["reason"] == "no_consensus"
    assert [r["rating"] for r in vote["runs"]] == ["Buy", "Hold", "Sell"]


@pytest.mark.unit
def test_no_quorum_when_runs_fail(tmp_path):
    outcome, _, broker = _run(tmp_path, _Graph(["Buy", None, None]))
    assert outcome.reason == "no_quorum" and broker.orders == {}


@pytest.mark.unit
def test_neutral_majority_is_no_action(tmp_path):
    outcome, _, broker = _run(tmp_path, _Graph(["Hold", "Hold", "Buy"]))
    assert outcome.reason == "no_action" and broker.orders == {}


@pytest.mark.unit
def test_single_run_keeps_todays_behaviour(tmp_path):
    graph = _Graph(["Overweight"])
    outcome, audit, _ = _run(tmp_path, graph, config=_config(vote_runs=1, vote_quorum=1))
    assert graph.calls == 1 and outcome.state == IntentState.SUBMITTED
    assert outcome.intent.vote_summary is None
    assert not [e for e in audit.events() if e["type"] == "vote"]


@pytest.mark.unit
def test_runs_are_parallel_with_one_graph_each(tmp_path):
    shared = _Graph(["Buy"], delay=0.3)
    built = []

    def make_graph():
        graph = _Graph(["Buy"], delay=0.3)
        built.append(graph)
        return graph

    start = time.perf_counter()
    outcome, _, _ = _run(tmp_path, shared, make_graph=make_graph)
    assert time.perf_counter() - start < 0.8
    assert outcome.state == IntentState.SUBMITTED
    assert shared.calls == 1 and len(built) == 2 and all(g.calls == 1 for g in built)


# --- idempotency ----------------------------------------------------------------------------


@pytest.mark.unit
def test_same_ticker_day_and_side_share_the_order_id():
    snap = BrokerSnapshot(cash=1e4, equity=1e4, market_open=True, account_mode="paper")
    buy = build_intent({"rating": "Buy"}, None, "AAPL", "2026-09-28", "r", _config(), snap, 100.0)
    overweight = build_intent({"rating": "Overweight"}, None, "AAPL", "2026-09-28", "r", _config(),
                              snap, 100.0)
    assert buy.client_order_id == overweight.client_order_id


@pytest.mark.unit
def test_a_rerun_with_another_buy_rating_does_not_send_twice(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit, broker = AuditLog(store), FakeBroker(cash=1e5, equity=1e5)
    for script in (["Buy"] * 3, ["Overweight"] * 3):
        run_ticker(_Graph(script), "AAPL", "2026-09-28", _config(), broker, store, audit,
                   run_id="exec-2026-09-28", reference_price=lambda t: 100.0,
                   evidence_fn=lambda *a: EvidenceSummary(ticker="AAPL", strength="strong"))
    assert len(broker.orders) == 1


# --- approval -------------------------------------------------------------------------------


@pytest.mark.unit
def test_weak_consensus_is_not_auto_approved():
    snap = BrokerSnapshot(cash=1e4, equity=1e4, market_open=True, account_mode="paper")
    intent = build_intent({"rating": "Buy"}, None, "AAPL", "2026-09-28", "r", _config(), snap, 100.0)
    policy = ApprovalPolicy(mode="rules", max_auto_notional=1e6, max_auto_pct=100)
    weak = intent.model_copy(update={"vote_agreement": 2 / 3, "vote_summary": "2/3 agree"})
    assert needs_approval(weak, "strong", policy, _config().limits) == (True, "weak_consensus")
    strong = intent.model_copy(update={"vote_agreement": 1.0})
    assert needs_approval(strong, "strong", policy, _config().limits) == (False, "within_rules")
    assert needs_approval(intent, "strong", policy, _config().limits) == (False, "within_rules")


@pytest.mark.unit
def test_pending_message_shows_the_vote():
    from tradingagents.execution.telegram import pending_message

    snap = BrokerSnapshot(cash=1e4, equity=1e4, market_open=True, account_mode="paper")
    intent = build_intent({"rating": "Buy"}, None, "AAPL", "2026-09-28", "r", _config(), snap, 100.0)
    intent = intent.model_copy(update={"vote_summary": "2/3 agree (Buy, Buy, Hold)", "nonce": "n",
                                       "expires_at": 0.0})
    assert "2/3 agree (Buy, Buy, Hold)" in pending_message(intent, "weak_consensus")[0]
