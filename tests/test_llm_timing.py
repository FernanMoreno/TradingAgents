"""Per-node LLM timings and per-node models (spec 011)."""

import contextlib
import uuid
from typing import TypedDict

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langgraph.graph import END, START, StateGraph

from tradingagents.graph.timing import NodeTimingCallback

SECRET = "prompt text that must never be stored"


def _result(inp=10, out=5):
    msg = AIMessage(content="answer", usage_metadata={"input_tokens": inp, "output_tokens": out,
                                                      "total_tokens": inp + out})
    return LLMResult(generations=[[ChatGeneration(message=msg)]])


# --- handler ------------------------------------------------------------------------------


@pytest.mark.unit
def test_handler_records_node_duration_and_tokens_without_content():
    cb = NodeTimingCallback()
    run = uuid.uuid4()
    cb.on_chat_model_start({}, [[SECRET]], run_id=run, metadata={"langgraph_node": "Trader"})
    cb.on_llm_end(_result(12, 7), run_id=run)
    [call] = cb.calls
    assert call["node"] == "Trader" and call["input_tokens"] == 12 and call["output_tokens"] == 7
    assert call["seconds"] >= 0
    assert SECRET not in str(cb.calls) and SECRET not in str(cb.summary())


@pytest.mark.unit
def test_handler_records_errors_by_type_only():
    cb = NodeTimingCallback()
    run = uuid.uuid4()
    cb.on_chat_model_start({}, [[SECRET]], run_id=run, metadata={"langgraph_node": "Bull Researcher"})
    cb.on_llm_error(RuntimeError(SECRET), run_id=run)
    assert cb.calls[0]["error"] == "RuntimeError"
    assert SECRET not in str(cb.calls)


@pytest.mark.unit
def test_summary_groups_by_node():
    cb = NodeTimingCallback()
    for node, inp in [("A", 1), ("A", 2), ("B", 4)]:
        run = uuid.uuid4()
        cb.on_chat_model_start({}, [[]], run_id=run, metadata={"langgraph_node": node})
        cb.on_llm_end(_result(inp, 1), run_id=run)
    summary = cb.summary()
    assert summary["A"]["calls"] == 2 and summary["A"]["input_tokens"] == 3
    assert summary["B"]["calls"] == 1 and summary["B"]["output_tokens"] == 1


@pytest.mark.unit
def test_missing_usage_leaves_tokens_empty():
    cb = NodeTimingCallback()
    run = uuid.uuid4()
    cb.on_llm_start({}, ["x"], run_id=run, metadata={})
    cb.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage(content="a"))]]), run_id=run)
    assert cb.calls[0]["node"] is None and cb.calls[0]["input_tokens"] is None


@pytest.mark.unit
def test_summary_distinguishes_llm_errors_from_successful_missing_usage():
    cb = NodeTimingCallback()
    missing_usage_run = uuid.uuid4()
    cb.on_chat_model_start({}, [[]], run_id=missing_usage_run,
                           metadata={"langgraph_node": "Bear Researcher"})
    cb.on_llm_end(
        LLMResult(generations=[[ChatGeneration(message=AIMessage(content="answer"))]]),
        run_id=missing_usage_run,
    )
    error_run = uuid.uuid4()
    cb.on_chat_model_start({}, [[]], run_id=error_run,
                           metadata={"langgraph_node": "Bear Researcher"})
    cb.on_llm_error(RuntimeError(SECRET), run_id=error_run)

    summary = cb.summary()["Bear Researcher"]
    assert summary["calls"] == 2
    assert summary["error_calls"] == 1
    assert summary["input_usage_calls"] == 0
    assert summary["calls"] - summary["error_calls"] == 1
    assert "RuntimeError" not in str(summary) and SECRET not in str(summary)


@pytest.mark.unit
def test_summary_keeps_known_usage_and_marks_incomplete_coverage():
    cb = NodeTimingCallback()
    for response in (_result(12, 7),
                     LLMResult(generations=[[ChatGeneration(message=AIMessage(content="a"))]])):
        run = uuid.uuid4()
        cb.on_chat_model_start({}, [[]], run_id=run, metadata={"langgraph_node": "Bull"})
        cb.on_llm_end(response, run_id=run)

    [bull] = list(cb.summary().values())
    assert bull["calls"] == 2
    assert bull["input_tokens"] == 12 and bull["output_tokens"] == 7
    assert bull["input_usage_calls"] == 1 and bull["output_usage_calls"] == 1
    assert bull["input_usage_complete"] is False and bull["output_usage_complete"] is False


@pytest.mark.unit
@pytest.mark.parametrize(
    ("partial_usage", "expected_input", "expected_output"),
    [({"input_tokens": 17}, 17, None), ({"output_tokens": 9}, None, 9)],
)
def test_partial_provider_usage_preserves_known_counts(
    partial_usage, expected_input, expected_output
):
    message = AIMessage(
        content="answer",
        response_metadata={"opencode_go_usage": partial_usage},
    )
    response = LLMResult(generations=[[ChatGeneration(message=message)]])
    cb = NodeTimingCallback()
    run = uuid.uuid4()
    cb.on_chat_model_start({}, [[]], run_id=run, metadata={"langgraph_node": "Bull"})
    cb.on_llm_end(response, run_id=run)

    [bull] = list(cb.summary().values())
    assert cb.calls[0]["input_tokens"] == expected_input
    assert cb.calls[0]["output_tokens"] == expected_output
    assert bull["input_tokens"] == (expected_input or 0)
    assert bull["output_tokens"] == (expected_output or 0)
    assert bull["input_usage_calls"] == (expected_input is not None)
    assert bull["output_usage_calls"] == (expected_output is not None)
    assert bull["input_usage_complete"] is (expected_input is not None)
    assert bull["output_usage_complete"] is (expected_output is not None)


# --- through a LangGraph graph --------------------------------------------------------------


class _S(TypedDict):
    text: str


@pytest.mark.unit
def test_graph_config_callbacks_attribute_calls_to_nodes():
    llm = GenericFakeChatModel(messages=iter([AIMessage(content="one"), AIMessage(content="two"),
                                              AIMessage(content="three")]))
    graph = StateGraph(_S)
    graph.add_node("First", lambda s: {"text": llm.invoke("a").content})
    graph.add_node("Second", lambda s: {"text": llm.invoke("b").content + llm.invoke("c").content})
    graph.add_edge(START, "First")
    graph.add_edge("First", "Second")
    graph.add_edge("Second", END)
    cb = NodeTimingCallback()
    graph.compile().invoke({"text": ""}, config={"callbacks": [cb]})
    summary = cb.summary()
    assert summary["First"]["calls"] == 1 and summary["Second"]["calls"] == 2


# --- runner audit ---------------------------------------------------------------------------


@pytest.mark.unit
def test_runner_audits_node_timings_with_numbers_only(tmp_path):
    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.broker.fake import FakeBroker
    from tradingagents.execution.config import ExecutionConfig
    from tradingagents.execution.runner import run_ticker
    from tradingagents.execution.store import ExecutionStore

    cb = NodeTimingCallback()
    run = uuid.uuid4()
    cb.on_chat_model_start({}, [[SECRET]], run_id=run, metadata={"langgraph_node": "Trader"})
    cb.on_llm_end(_result(), run_id=run)

    class Graph:
        last_llm_timings = cb

        def propagate(self, ticker, trade_date, portfolio=None):
            return {"final_decision_structured": None}, "Hold"

    config = ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 1e4, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL"], "sizing_mode": "table", "rating_weights": {"Buy": 1.0},
        "vote_runs": 1, "vote_quorum": 1})
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    run_ticker(Graph(), "AAPL", "2026-09-28", config, FakeBroker(cash=1e4, equity=1e4), store, audit,
               run_id="r", reference_price=lambda t: 100.0)
    [event] = [e for e in audit.events() if e["type"] == "llm_timings"]
    assert event["payload"]["ticker"] == "AAPL"
    assert event["payload"]["by_node"]["Trader"]["calls"] == 1
    assert SECRET not in str(event)


# --- per-node models ------------------------------------------------------------------------


@pytest.mark.unit
def test_setup_hands_node_models_to_the_managers(monkeypatch):
    from tradingagents.graph import setup as setup_module

    seen = {}
    monkeypatch.setattr(setup_module, "create_research_manager",
                        lambda llm: seen.setdefault("research", llm) and (lambda s: {}))
    monkeypatch.setattr(setup_module, "create_portfolio_manager",
                        lambda llm: seen.setdefault("portfolio", llm) and (lambda s: {}))
    gs = setup_module.GraphSetup("quick", "deep", {}, None, node_llms={"research_manager": "rm-llm"})
    with contextlib.suppress(Exception):
        gs.setup_graph(selected_analysts=("market",))   # no tool nodes: may stop after the managers
    assert seen == {"research": "rm-llm", "portfolio": "deep"}


@pytest.mark.unit
def test_graph_builds_clients_only_for_configured_node_models(monkeypatch):
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.graph import trading_graph

    requested, captured = [], {}

    class Client:
        def __init__(self, model):
            self.model = model

        def get_llm(self):
            return f"llm:{self.model}"

    def fake_client(provider, model, base_url=None, **kw):
        requested.append(model)
        return Client(model)

    class StopSetup(Exception):
        pass

    def fake_setup(quick, deep, tools, logic, node_llms=None, **_kwargs):
        captured.update(node_llms or {})
        raise StopSetup

    monkeypatch.setattr(trading_graph, "create_llm_client", fake_client)
    monkeypatch.setattr(trading_graph, "GraphSetup", fake_setup)
    config = {**DEFAULT_CONFIG, "llm_provider": "openai", "deep_think_llm": "deep",
              "quick_think_llm": "quick", "research_manager_llm": "fast-rm",
              "portfolio_manager_llm": None}
    with pytest.raises(StopSetup):
        trading_graph.TradingAgentsGraph(config=config)
    assert requested.count("fast-rm") == 1
    assert captured == {"research_manager": "llm:fast-rm"}


@pytest.mark.unit
def test_node_model_env_vars(monkeypatch):
    import importlib

    from tradingagents import default_config

    monkeypatch.setenv("TRADINGAGENTS_RESEARCH_MANAGER_LLM", "glm-5.3-flash")
    try:
        cfg = importlib.reload(default_config).DEFAULT_CONFIG
        assert cfg["research_manager_llm"] == "glm-5.3-flash" and cfg["portfolio_manager_llm"] is None
    finally:
        monkeypatch.delenv("TRADINGAGENTS_RESEARCH_MANAGER_LLM")
        importlib.reload(default_config)
