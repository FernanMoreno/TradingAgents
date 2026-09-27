"""Four independent analysts run at once (spec 009)."""

import threading
import time

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.prebuilt import ToolNode

from tradingagents.graph import setup as graph_setup
from tradingagents.graph.conditional_logic import ConditionalLogic
from tradingagents.graph.timing import NodeTimingCallback

REPORT_KEYS = {"market": "market_report", "social": "sentiment_report",
               "news": "news_report", "fundamentals": "fundamentals_report"}


@tool
def probe(topic: str) -> str:
    """Return data for a topic."""
    return f"data about {topic}"


def _analyst(key, delay, calls, with_tool=False):
    def factory(_llm):
        def node(state):
            calls.append(key)
            time.sleep(delay)
            messages = state["messages"]
            if with_tool and not any(getattr(m, "type", "") == "tool" for m in messages):
                return {"messages": [AIMessage(content="", tool_calls=[
                    {"name": "probe", "args": {"topic": key}, "id": f"call-{key}"}])]}
            seen_tool = [m.content for m in messages if getattr(m, "type", "") == "tool"]
            return {"messages": [AIMessage(content=f"{key} done")],
                    REPORT_KEYS[key]: f"{key} report {seen_tool}"}
        return node
    return factory


def _passthrough(name, calls):
    def factory(*_a, **_k):
        def node(state):
            calls.append(name)
            return {}
        return node
    return factory


@pytest.fixture()
def build(monkeypatch):
    def _build(parallel, delay=0.3, with_tool=False):
        calls = []
        for key, fn in (("market", "create_market_analyst"), ("social", "create_sentiment_analyst"),
                        ("news", "create_news_analyst"), ("fundamentals", "create_fundamentals_analyst")):
            monkeypatch.setattr(graph_setup, fn, _analyst(key, delay, calls, with_tool))
        for name, fn in (("Bull", "create_bull_researcher"), ("Bear", "create_bear_researcher"),
                         ("RM", "create_research_manager"), ("Trader", "create_trader"),
                         ("Aggressive", "create_aggressive_debator"), ("Neutral", "create_neutral_debator"),
                         ("Conservative", "create_conservative_debator"), ("PM", "create_portfolio_manager")):
            monkeypatch.setattr(graph_setup, fn, _passthrough(name, calls))
        tools = {k: ToolNode([probe]) for k in REPORT_KEYS}
        gs = graph_setup.GraphSetup("quick", "deep", tools, ConditionalLogic(),
                                     parallel_analysts=parallel)
        return gs.setup_graph().compile(), calls
    return _build


def _state():
    return {"messages": [HumanMessage(content="AAPL")], "company_of_interest": "AAPL",
            "trade_date": "2026-09-25",
            "investment_debate_state": {"count": 2, "current_response": "", "history": ""},
            "risk_debate_state": {"count": 3, "latest_speaker": "Neutral", "history": ""}}


@pytest.mark.unit
def test_parallel_analysts_are_faster_and_all_report(build):
    graph, calls = build(parallel=True)
    start = time.perf_counter()
    out = graph.invoke(_state())
    assert time.perf_counter() - start < 0.8
    for key in REPORT_KEYS.values():
        assert out[key].endswith("[]")
    assert calls.count("Bull") == 1


@pytest.mark.unit
def test_sequential_mode_is_unchanged(build):
    graph, calls = build(parallel=False, delay=0.05)
    out = graph.invoke(_state())
    assert calls[:4] == ["market", "social", "news", "fundamentals"]
    assert all(out[k] for k in REPORT_KEYS.values())


@pytest.mark.unit
def test_tool_loops_work_inside_each_branch(build):
    graph, calls = build(parallel=True, delay=0.0, with_tool=True)
    out = graph.invoke(_state())
    for key, report in REPORT_KEYS.items():
        assert out[report] == f"{key} report ['data about {key}']"
    assert calls.count("Bull") == 1


@pytest.mark.unit
def test_branch_messages_do_not_leak_into_the_main_state(build):
    graph, _ = build(parallel=True, delay=0.0, with_tool=True)
    out = graph.invoke(_state())
    assert not any(getattr(m, "type", "") == "tool" for m in out["messages"])


@pytest.mark.unit
def test_timing_callbacks_see_branch_nodes(monkeypatch):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    llm_lock = threading.Lock()

    def llm_analyst(key):
        def factory(_llm):
            def node(state):
                with llm_lock:
                    model = GenericFakeChatModel(messages=iter([AIMessage(content="x")]))
                model.invoke("hi")
                return {REPORT_KEYS[key]: "r", "messages": [AIMessage(content="done")]}
            return node
        return factory

    for key, fn in (("market", "create_market_analyst"), ("social", "create_sentiment_analyst"),
                    ("news", "create_news_analyst"), ("fundamentals", "create_fundamentals_analyst")):
        monkeypatch.setattr(graph_setup, fn, llm_analyst(key))
    for name, fn in (("Bull", "create_bull_researcher"), ("Bear", "create_bear_researcher"),
                     ("RM", "create_research_manager"), ("Trader", "create_trader"),
                     ("Aggressive", "create_aggressive_debator"), ("Neutral", "create_neutral_debator"),
                     ("Conservative", "create_conservative_debator"), ("PM", "create_portfolio_manager")):
        monkeypatch.setattr(graph_setup, fn, _passthrough(name, []))
    tools = {k: ToolNode([probe]) for k in REPORT_KEYS}
    gs = graph_setup.GraphSetup("q", "d", tools, ConditionalLogic(), parallel_analysts=True)
    cb = NodeTimingCallback()
    gs.setup_graph().compile().invoke(_state(), config={"callbacks": [cb]})
    assert {"Market Analyst", "Sentiment Analyst", "News Analyst", "Fundamentals Analyst"} <= set(cb.summary())


# --- configuration ----------------------------------------------------------------------------


@pytest.mark.unit
def test_flag_default_and_env(monkeypatch):
    import importlib

    from tradingagents import default_config

    assert default_config.DEFAULT_CONFIG["parallel_analysts"] is False
    monkeypatch.setenv("TRADINGAGENTS_PARALLEL_ANALYSTS", "true")
    try:
        assert importlib.reload(default_config).DEFAULT_CONFIG["parallel_analysts"] is True
    finally:
        monkeypatch.delenv("TRADINGAGENTS_PARALLEL_ANALYSTS")
        importlib.reload(default_config)


@pytest.mark.unit
def test_checkpoint_signature_includes_the_mode():
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    graph = TradingAgentsGraph.__new__(TradingAgentsGraph)
    graph.selected_analysts = ("market",)
    base = {"max_debate_rounds": 1, "max_risk_discuss_rounds": 1}
    graph.config = {**base, "parallel_analysts": False}
    sequential = graph._run_signature("stock")
    graph.config = {**base, "parallel_analysts": True}
    assert graph._run_signature("stock") != sequential


@pytest.mark.unit
def test_exec_run_enables_parallel_analysts_by_default(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import cli.exec_commands as ec
    from tradingagents.execution.broker.fake import FakeBroker

    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    monkeypatch.delenv("TRADINGAGENTS_PARALLEL_ANALYSTS", raising=False)
    (tmp_path / "execution.yaml").write_text(
        "limits: {allocated_capital: 10000, max_position_pct: 10, max_concentration_pct: 25,"
        " max_daily_loss_pct: 2, max_orders_per_day: 5, price_band_pct: 1,"
        " max_consecutive_failures: 3}\nuniverse: [AAPL]\nsizing_mode: table\n"
        "rating_weights: {Buy: 1.0}\nevidence: {enabled: false}\n", encoding="utf-8")
    seen = {}

    class FakeGraph:
        def __init__(self, config=None, **kw):
            seen["parallel"] = config.get("parallel_analysts")
            self.last_llm_timings = None

        def propagate(self, *a, **k):
            return {"final_decision_structured": None}, "Hold"

    monkeypatch.setattr(ec, "_broker", lambda live=False: FakeBroker(cash=1e4, equity=1e4))
    monkeypatch.setattr("tradingagents.graph.trading_graph.TradingAgentsGraph", FakeGraph)
    result = CliRunner().invoke(ec.exec_app, ["run", "--tickers", "AAPL", "--date", "2026-09-25"])
    assert result.exit_code == 0, result.output
    assert seen["parallel"] is True

