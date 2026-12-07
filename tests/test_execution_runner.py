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
    # Single-run semantics; voting has its own tests (test_execution_voting.py).
    "vote_runs": 1, "vote_quorum": 1,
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


def _strong(ticker, trade_date, side):
    from tradingagents.evidence.models import EvidenceSummary
    return EvidenceSummary(ticker=ticker, strength="strong")


def _run(env, graph, **kw):
    store, audit, broker = env
    kw.setdefault("evidence_fn", _strong)
    return run_ticker(graph, "AAPL", "2026-09-25", CONFIG, broker, store, audit,
                      run_id="run-1", reference_price=lambda t: 100.0, **kw)


@pytest.mark.unit
def test_evidence_is_assessed_and_audited_for_buys(env):
    store, audit, broker = env
    calls = []

    def weak(ticker, trade_date, side):
        from tradingagents.evidence.models import EvidenceSummary
        calls.append(side)
        return EvidenceSummary(ticker=ticker, strength="weak")

    outcome = _run(env, FakeGraph("Buy"), evidence_fn=weak)
    assert calls == ["buy"]
    assert outcome.intent.qty == 5  # default policy halves a weakly supported buy
    types = [e["type"] for e in audit.events(intent_id=outcome.intent.intent_id)]
    assert types == ["decision", "evidence", "gate_evidence", "gate", "submitted"]


@pytest.mark.unit
def test_evidence_is_not_assessed_for_sells(env):
    store, audit, broker = env
    broker.positions["AAPL"] = 4
    calls = []
    outcome = _run(env, FakeGraph("Sell"), evidence_fn=lambda *a: calls.append(a))
    assert calls == [] and outcome.state == IntentState.SUBMITTED


@pytest.mark.unit
def test_evidence_failure_counts_as_none_and_never_crashes_the_run(env):
    store, audit, broker = env

    def boom(*a):
        raise RuntimeError("news vendor down")

    outcome = _run(env, FakeGraph("Buy"), evidence_fn=boom)
    assert outcome.state == IntentState.SUBMITTED and outcome.intent.qty == 5


@pytest.mark.unit
def test_buy_decision_reaches_the_paper_broker_and_is_audited(env):
    store, audit, broker = env
    outcome = _run(env, FakeGraph("Buy"))
    assert outcome.state == IntentState.SUBMITTED
    assert broker.find_order(outcome.intent.client_order_id) is not None
    types = [e["type"] for e in audit.events(intent_id=outcome.intent.intent_id)]
    assert types == ["decision", "evidence", "gate_evidence", "gate", "submitted"]
    assert audit.verify() == (True, None)


@pytest.mark.unit
def test_agents_see_the_broker_book_not_their_memory(env):
    store, audit, broker = env
    broker.positions["AAPL"] = 3
    graph = FakeGraph("Hold")
    _run(env, graph)
    assert graph.portfolios[0].position_in("AAPL").quantity == 3


@pytest.mark.unit
def test_llm_timing_audit_has_run_config_identity_and_no_prompt_text(env):
    store, audit, broker = env
    secret = "private prompt body"

    class Timings:
        def summary(self):
            return {"Trader": {"calls": 2, "seconds": 0.01, "input_tokens": 10,
                                "output_tokens": 4, "input_usage_calls": 1,
                                "output_usage_calls": 1, "error_calls": 1}}

    class TimedGraph(FakeGraph):
        config = {"debate_mode": "parallel_first", "parallel_analysts": True,
                  "digest_reports": True, "concise_reports": False}
        last_llm_timings = Timings()

    _run(env, TimedGraph("Hold"))
    [event] = [e for e in audit.events() if e["type"] == "llm_timings"]
    payload = event["payload"]
    assert payload["ticker"] == "AAPL" and payload["trade_date"] == "2026-09-25"
    assert payload["run_id"] == "run-1" and payload["execution_run_id"] == "run-1"
    assert "digest=true|concise=false" in payload["config_tag"]
    assert payload["elapsed_seconds"] >= 0
    assert payload["by_node"]["Trader"]["error_calls"] == 1
    assert secret not in str(event) and "prompt" not in str(event).lower()


@pytest.mark.unit
def test_vote_timings_are_aggregated_under_the_execution_run(env):
    store, audit, broker = env

    class Timings:
        def summary(self):
            return {"Bull": {"calls": 2, "seconds": 0.2, "input_tokens": 10,
                              "output_tokens": 5, "input_usage_calls": 1,
                              "error_calls": 1,
                              "output_usage_calls": 1, "input_usage_complete": False,
                              "output_usage_complete": False}}

    class TimedGraph(FakeGraph):
        config = {"debate_mode": "sequential", "parallel_analysts": False}
        last_llm_timings = Timings()

    config = CONFIG.model_copy(update={"vote_runs": 2, "vote_quorum": 2})
    run_ticker(TimedGraph("Hold"), "AAPL", "2026-09-25", config, broker, store, audit,
               run_id="vote-run", reference_price=lambda t: 100.0,
               make_graph=lambda: TimedGraph("Hold"))

    [event] = [e for e in audit.events() if e["type"] == "llm_timings"]
    payload = event["payload"]
    assert payload["run_id"] == "vote-run" and payload["execution_run_id"] == "vote-run"
    assert payload["analysis_runs"] == 2 and payload["timing_runs"] == 2
    assert payload["by_node"]["Bull"]["calls"] == 4
    assert payload["by_node"]["Bull"]["error_calls"] == 2
    assert payload["by_node"]["Bull"]["input_tokens"] == 20
    assert payload["elapsed_seconds"] >= 0


@pytest.mark.unit
def test_gate_uses_a_fresh_broker_snapshot_after_analysis(env):
    store, audit, broker = env
    stages = {"analysis_done": False, "reference_done": False}
    snapshots = []
    original_snapshot = broker.snapshot

    def snapshot():
        if not stages["analysis_done"]:
            stage = "before_analysis"
        elif not stages["reference_done"]:
            stage = "after_analysis"
        else:
            stage = "before_gate"
        snapshots.append((stage, broker.cash))
        return original_snapshot()

    broker.snapshot = snapshot

    class LateBuyGraph(FakeGraph):
        def propagate(self, ticker, trade_date, portfolio=None):
            stages["analysis_done"] = True
            return super().propagate(ticker, trade_date, portfolio)

    def reference_price(_ticker):
        stages["reference_done"] = True
        broker.cash = 100.0  # account changed after analysis and intent sizing
        return 100.0

    config = CONFIG.model_copy(update={
        "evidence": CONFIG.evidence.model_copy(update={"enabled": False}),
    })
    outcome = run_ticker(
        LateBuyGraph(), "AAPL", "2026-09-25", config, broker, store, audit,
        run_id="fresh-gate", reference_price=reference_price,
    )

    assert snapshots == [
        ("before_analysis", 10000.0),
        ("after_analysis", 10000.0),
        ("before_gate", 100.0),
    ]
    [gate] = [event["payload"] for event in audit.events() if event["type"] == "gate_evidence"]
    assert gate["snapshot"]["cash"] == 100.0
    assert outcome.reason == "insufficient_cash"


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
