"""End-to-end execution run with a fake graph and FakeBroker, plus structured decisions."""

import pytest

from tradingagents.agents.schemas import PortfolioDecision, PortfolioRating
from tradingagents.agents.utils.structured import invoke_structured_with_result
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import IntentState
from tradingagents.execution.runner import run_ticker
from tradingagents.execution.store import ExecutionStore

CONFIG = ExecutionConfig.model_validate({
    "limits": {
        "allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
        "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
        "max_consecutive_failures": 3,
    },
    "universe": ["AAPL"],
    "sizing_mode": "table",
    "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5},
})


class FakeGraph:
    def __init__(self, rating="Buy", structured=True):
        self.rating = rating
        self.structured = structured
        self.portfolios = []

    def propagate(self, ticker, trade_date, portfolio=None):
        self.portfolios.append(portfolio)
        decision = {"rating": self.rating} if self.structured else None
        return {"final_decision_structured": decision, "trader_proposal_structured": None,
                "final_trade_decision": f"**Rating**: {self.rating}"}, self.rating


@pytest.fixture()
def env(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    return store, AuditLog(store), FakeBroker(cash=10000.0, equity=10000.0, mode="paper")


def _run(env, graph, **kw):
    store, audit, broker = env
    return run_ticker(graph, "AAPL", "2026-09-25", CONFIG, broker, store, audit,
                      run_id="run-1", reference_price=lambda t: 100.0, **kw)


@pytest.mark.unit
def test_buy_decision_reaches_the_paper_broker_and_is_audited(env):
    store, audit, broker = env
    outcome = _run(env, FakeGraph("Buy"))
    assert outcome.state == IntentState.SUBMITTED
    assert broker.find_order(outcome.intent.client_order_id) is not None
    types = [e["type"] for e in audit.events(intent_id=outcome.intent.intent_id)]
    assert types == ["decision", "gate", "submitted"]
    assert audit.verify() == (True, None)


@pytest.mark.unit
def test_agents_see_the_broker_book_not_their_memory(env):
    store, audit, broker = env
    broker.positions["AAPL"] = 3
    graph = FakeGraph("Hold")
    _run(env, graph)
    assert graph.portfolios[0].position_in("AAPL").quantity == 3


@pytest.mark.unit
def test_missing_structured_decision_sends_nothing(env):
    store, audit, broker = env
    outcome = _run(env, FakeGraph("Buy", structured=False))
    assert outcome.intent is None and outcome.reason == "no_structured_decision"
    assert broker.orders == {}


@pytest.mark.unit
def test_rerun_does_not_duplicate_the_order(env):
    store, audit, broker = env
    first = _run(env, FakeGraph("Buy"))
    second = _run(env, FakeGraph("Buy"))
    assert second.reason == "already_submitted"
    assert len(broker.orders) == 1 and first.intent.client_order_id in broker.orders


@pytest.mark.unit
def test_rejected_intent_is_retried_on_a_later_run(env):
    store, audit, broker = env
    broker.market_open = False
    first = _run(env, FakeGraph("Buy"))
    assert first.reason == "market_closed" and broker.orders == {}
    broker.market_open = True
    second = _run(env, FakeGraph("Buy"))
    assert second.state == IntentState.SUBMITTED
    assert len(broker.orders) == 1
    assert store.get_intent(second.intent.intent_id).qty == 10


@pytest.mark.unit
def test_failed_intent_is_retried_without_duplicating(env):
    store, audit, broker = env
    broker.fail_next = "error"
    assert _run(env, FakeGraph("Buy")).state == IntentState.FAILED
    assert _run(env, FakeGraph("Buy")).state == IntentState.SUBMITTED
    assert len(broker.orders) == 1


@pytest.mark.unit
def test_unknown_broker_result_is_reconciled_without_resubmitting(env):
    store, audit, broker = env
    broker.fail_next = "unknown"
    outcome = _run(env, FakeGraph("Buy"))
    assert outcome.state == IntentState.SUBMITTED
    assert len(broker.orders) == 1


@pytest.mark.unit
def test_broker_error_counts_a_failure(env):
    store, audit, broker = env
    broker.fail_next = "error"
    outcome = _run(env, FakeGraph("Buy"))
    assert outcome.state == IntentState.FAILED
    assert store.consecutive_failures() == 1


@pytest.mark.unit
def test_concurrent_run_is_refused(env):
    store, audit, broker = env
    store.acquire_lease("someone-else", ttl_seconds=600)
    outcome = _run(env, FakeGraph("Buy"))
    assert outcome.reason == "lease_held"
    assert broker.orders == {}


@pytest.mark.unit
def test_kill_switch_blocks_before_contacting_the_broker(env):
    store, audit, broker = env
    store.activate_kill_switch("stop", activated_by="operator")
    outcome = _run(env, FakeGraph("Buy"))
    assert outcome.reason == "kill_switch" and broker.orders == {}


# --- structured decision helper (T021b) ------------------------------------------


class _LLM:
    def __init__(self, result=None, text="free text", exc=None):
        self.result, self.text, self.exc = result, text, exc

    def invoke(self, prompt):
        if self.exc:
            raise self.exc
        return self.result if self.result is not None else type("R", (), {"content": self.text})()


@pytest.mark.unit
def test_structured_helper_returns_the_model():
    decision = PortfolioDecision(rating=PortfolioRating.BUY, executive_summary="s",
                                 investment_thesis="t")
    text, model = invoke_structured_with_result(_LLM(result=decision), _LLM(), "p",
                                                lambda d: f"R {d.rating.value}", "PM")
    assert text == "R Buy" and model is decision


@pytest.mark.unit
def test_structured_helper_returns_none_on_free_text_fallback():
    text, model = invoke_structured_with_result(_LLM(exc=ValueError("bad json")), _LLM(text="fb"),
                                                "p", str, "PM")
    assert text == "fb" and model is None
