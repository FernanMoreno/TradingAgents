"""Simultaneous first round of both debates (spec 010)."""

import time

import pytest
from langchain_core.messages import HumanMessage

from tradingagents.graph import setup as graph_setup
from tradingagents.graph.conditional_logic import ConditionalLogic

ANALYSTS = ("create_market_analyst", "create_sentiment_analyst", "create_news_analyst",
            "create_fundamentals_analyst")


def _debater(name, state_key, delay, calls, fields):
    def factory(_llm):
        def node(state):
            calls.append(name)
            time.sleep(delay(name) if callable(delay) else delay)
            debate = state[state_key]
            argument = f"{name}: arg"
            out = {"history": debate.get("history", "") + "\n" + argument,
                   "current_response": argument, "count": debate["count"] + 1}
            for key in fields:
                out[key] = debate.get(key, "")
            own = {"Bull": "bull_history", "Bear": "bear_history",
                   "Aggressive": "aggressive_history", "Conservative": "conservative_history",
                   "Neutral": "neutral_history"}[name]
            out[own] = debate.get(own, "") + "\n" + argument
            if state_key == "risk_debate_state":
                out["latest_speaker"] = name
                out[f"current_{name.lower()}_response"] = argument
            return {state_key: out}
        return node
    return factory


def _analyst(calls):
    from langchain_core.messages import AIMessage

    def factory(_llm):
        def node(state):
            calls.append("analyst")
            return {"messages": [AIMessage(content="report")]}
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
    def _build(mode, delay=0.3, rounds=1):
        calls = []
        for fn in ANALYSTS:
            monkeypatch.setattr(graph_setup, fn, _analyst(calls))
        inv = ("bull_history", "bear_history")
        risk = ("aggressive_history", "conservative_history", "neutral_history",
                "current_aggressive_response", "current_conservative_response",
                "current_neutral_response")
        monkeypatch.setattr(graph_setup, "create_bull_researcher",
                            _debater("Bull", "investment_debate_state", delay, calls, inv))
        monkeypatch.setattr(graph_setup, "create_bear_researcher",
                            _debater("Bear", "investment_debate_state", delay, calls, inv))
        monkeypatch.setattr(graph_setup, "create_aggressive_debator",
                            _debater("Aggressive", "risk_debate_state", delay, calls, risk))
        monkeypatch.setattr(graph_setup, "create_conservative_debator",
                            _debater("Conservative", "risk_debate_state", delay, calls, risk))
        monkeypatch.setattr(graph_setup, "create_neutral_debator",
                            _debater("Neutral", "risk_debate_state", delay, calls, risk))
        for name, fn in (("RM", "create_research_manager"), ("Trader", "create_trader"),
                         ("PM", "create_portfolio_manager")):
            monkeypatch.setattr(graph_setup, fn, _passthrough(name, calls))
        from langchain_core.tools import tool
        from langgraph.prebuilt import ToolNode

        @tool
        def noop(x: str) -> str:
            """No-op."""
            return x

        tools = {k: ToolNode([noop]) for k in ("market", "social", "news", "fundamentals")}
        gs = graph_setup.GraphSetup("q", "d", tools, ConditionalLogic(rounds, rounds),
                                    parallel_analysts=True, debate_mode=mode)
        return gs.setup_graph(), calls
    return _build


def _state():
    return {"messages": [HumanMessage(content="AAPL")], "company_of_interest": "AAPL",
            "trade_date": "2026-09-25",
            "investment_debate_state": {"count": 0, "history": "", "bull_history": "",
                                        "bear_history": "", "current_response": ""},
            "risk_debate_state": {"count": 0, "history": "", "latest_speaker": "",
                                  "aggressive_history": "", "conservative_history": "",
                                  "neutral_history": "", "current_aggressive_response": "",
                                  "current_conservative_response": "",
                                  "current_neutral_response": ""}}


@pytest.mark.unit
def test_first_round_runs_at_once(build):
    graph, calls = build("parallel_first")
    start = time.perf_counter()
    out = graph.compile().invoke(_state())
    assert time.perf_counter() - start < 0.9   # 2 parallel rounds of 0.3 s, not 5 × 0.3 s
    assert out["investment_debate_state"]["count"] == 2
    assert out["risk_debate_state"]["count"] == 3
    assert calls.count("RM") == 1 and calls.count("PM") == 1


@pytest.mark.unit
def test_histories_keep_a_fixed_order(build):
    # The later speaker finishes first; the record must not depend on timing.
    graph, _ = build("parallel_first", delay=lambda name: {"Bull": 0.3, "Bear": 0.0,
                                                          "Aggressive": 0.3, "Conservative": 0.1,
                                                          "Neutral": 0.0}[name])
    out = graph.compile().invoke(_state())
    inv = out["investment_debate_state"]
    assert inv["history"].strip().splitlines() == ["Bull: arg", "Bear: arg"]
    assert inv["bull_history"].strip() == "Bull: arg" and inv["bear_history"].strip() == "Bear: arg"
    assert inv["current_response"] == "Bear: arg"
    risk = out["risk_debate_state"]
    assert risk["history"].strip().splitlines() == ["Aggressive: arg", "Conservative: arg", "Neutral: arg"]
    assert risk["latest_speaker"] == "Neutral"
    assert risk["current_conservative_response"] == "Conservative: arg"


@pytest.mark.unit
def test_later_rounds_are_sequential(build):
    graph, calls = build("parallel_first", delay=0.0, rounds=2)
    out = graph.compile().invoke(_state())
    assert out["investment_debate_state"]["count"] == 4
    assert out["risk_debate_state"]["count"] == 6
    debaters = [c for c in calls if c in ("Bull", "Bear")]
    assert debaters == ["Bull", "Bear", "Bull", "Bear"] or sorted(debaters[:2]) == ["Bear", "Bull"]
    assert calls.count("RM") == 1 and calls.count("PM") == 1


@pytest.mark.unit
def test_sequential_mode_is_unchanged(build):
    graph, calls = build("sequential", delay=0.0)
    graph.compile().invoke(_state())
    order = [c for c in calls if c not in ("analyst",)]
    assert order == ["Bull", "Bear", "RM", "Trader", "Aggressive", "Conservative", "Neutral", "PM"]


@pytest.mark.unit
def test_timings_keep_each_debater_name(monkeypatch, build):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    from tradingagents.graph.timing import NodeTimingCallback

    def llm_debater(name, key):
        def factory(_llm):
            def node(state):
                GenericFakeChatModel(messages=iter([AIMessage(content="x")])).invoke("hi")
                debate = dict(state[key])
                debate["count"] = debate["count"] + 1
                debate["current_response"] = f"{name}: x"
                if key == "risk_debate_state":
                    debate["latest_speaker"] = name
                return {key: debate}
            return node
        return factory

    graph, _ = build("parallel_first", delay=0.0)
    for name, fn, key in (("Bull", "create_bull_researcher", "investment_debate_state"),
                          ("Bear", "create_bear_researcher", "investment_debate_state"),
                          ("Aggressive", "create_aggressive_debator", "risk_debate_state"),
                          ("Conservative", "create_conservative_debator", "risk_debate_state"),
                          ("Neutral", "create_neutral_debator", "risk_debate_state")):
        monkeypatch.setattr(graph_setup, fn, llm_debater(name, key))
    from langchain_core.tools import tool
    from langgraph.prebuilt import ToolNode

    @tool
    def noop(x: str) -> str:
        """No-op."""
        return x

    tools = {k: ToolNode([noop]) for k in ("market", "social", "news", "fundamentals")}
    gs = graph_setup.GraphSetup("q", "d", tools, ConditionalLogic(), parallel_analysts=True,
                                debate_mode="parallel_first")
    cb = NodeTimingCallback()
    gs.setup_graph().compile().invoke(_state(), config={"callbacks": [cb]})
    assert {"Bull Researcher", "Bear Researcher", "Aggressive Analyst", "Conservative Analyst",
            "Neutral Analyst"} <= set(cb.summary())


# --- configuration --------------------------------------------------------------------------


@pytest.mark.unit
def test_mode_default_env_and_signature(monkeypatch):
    import importlib

    from tradingagents import default_config
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    assert default_config.DEFAULT_CONFIG["debate_mode"] == "sequential"
    monkeypatch.setenv("TRADINGAGENTS_DEBATE_MODE", "parallel_first")
    try:
        assert importlib.reload(default_config).DEFAULT_CONFIG["debate_mode"] == "parallel_first"
    finally:
        monkeypatch.delenv("TRADINGAGENTS_DEBATE_MODE")
        importlib.reload(default_config)
    graph = TradingAgentsGraph.__new__(TradingAgentsGraph)
    graph.selected_analysts = ("market",)
    base = {"max_debate_rounds": 1, "max_risk_discuss_rounds": 1}
    graph.config = {**base, "debate_mode": "sequential"}
    first = graph._run_signature("stock")
    graph.config = {**base, "debate_mode": "parallel_first"}
    assert graph._run_signature("stock") != first


@pytest.mark.unit
def test_unknown_mode_is_rejected():
    with pytest.raises(ValueError):
        graph_setup.GraphSetup("q", "d", {}, ConditionalLogic(), debate_mode="chaos")
