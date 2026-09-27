# TradingAgents/graph/setup.py

import contextvars
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from langchain_core.runnables import RunnableLambda
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from tradingagents.agents import (
    create_aggressive_debator,
    create_bear_researcher,
    create_bull_researcher,
    create_conservative_debator,
    create_fundamentals_analyst,
    create_market_analyst,
    create_msg_delete,
    create_neutral_debator,
    create_news_analyst,
    create_portfolio_manager,
    create_research_manager,
    create_sentiment_analyst,
    create_trader,
)
from tradingagents.agents.utils.agent_states import AgentState

from .analyst_execution import build_analyst_execution_plan
from .conditional_logic import ConditionalLogic

# Every target a shared conditional router can return. Each edge driven by the
# router maps all of them, so a fall-through return (e.g. under prompt/i18n/
# refactor drift in the speaker labels) can never hit a missing path_map entry
# and crash LangGraph mid-run (#1088).
DEBATE_PATH_MAP = {
    "Bull Researcher": "Bull Researcher",
    "Bear Researcher": "Bear Researcher",
    "Research Manager": "Research Manager",
}
DEBATE_MODES = ("sequential", "parallel_first")

INVESTMENT_DEBATERS = (("Bull Researcher", "bull_history"), ("Bear Researcher", "bear_history"))
RISK_DEBATERS = (
    ("Aggressive Analyst", "aggressive", "Aggressive"),
    ("Conservative Analyst", "conservative", "Conservative"),
    ("Neutral Analyst", "neutral", "Neutral"),
)


def _run_at_once(named_nodes, state, config):
    """Run debater nodes on the same state at once; results in the given order.

    Each call runs in a context copied here (run config, caches, callbacks) and
    under its own node name, so per-node timings still name each debater.
    """
    contexts = [contextvars.copy_context() for _ in named_nodes]

    def call(ctx, name, node):
        runnable = RunnableLambda(node, name=name)
        metadata = {**(config or {}).get("metadata", {}), "langgraph_node": name}
        return ctx.run(runnable.invoke, state, {**(config or {}), "metadata": metadata,
                                                "run_name": name})

    with ThreadPoolExecutor(max_workers=len(named_nodes), thread_name_prefix="debate") as pool:
        futures = [pool.submit(call, ctx, name, node)
                   for ctx, (name, node) in zip(contexts, named_nodes, strict=True)]
        return [f.result() for f in futures]


def investment_debate_round(bull_node, bear_node):
    """First investment round with Bull and Bear speaking at once (spec 010).

    Both answer the same state, so neither anchors on the other; the record keeps
    a fixed Bull-then-Bear order whatever finishes first.
    """
    def node(state, config=None):
        before = state["investment_debate_state"]
        bull, bear = (r["investment_debate_state"] for r in _run_at_once(
            [(INVESTMENT_DEBATERS[0][0], bull_node), (INVESTMENT_DEBATERS[1][0], bear_node)],
            state, config))
        merged = dict(before)
        merged.update({
            "history": before.get("history", "") + "\n" + bull["current_response"]
                       + "\n" + bear["current_response"],
            "bull_history": bull["bull_history"],
            "bear_history": bear["bear_history"],
            "current_response": bear["current_response"],
            "count": before["count"] + 2,
        })
        return {"investment_debate_state": merged}
    return node


def risk_debate_round(nodes):
    """First risk round with the three analysts speaking at once (spec 010)."""
    def node(state, config=None):
        before = state["risk_debate_state"]
        results = [r["risk_debate_state"] for r in _run_at_once(
            [(name, nodes[name]) for name, _, _ in RISK_DEBATERS], state, config)]
        merged = dict(before)
        history = before.get("history", "")
        for (_name, key, _label), out in zip(RISK_DEBATERS, results, strict=True):
            argument = out[f"current_{key}_response"]
            history += "\n" + argument
            merged[f"{key}_history"] = out[f"{key}_history"]
            merged[f"current_{key}_response"] = argument
        merged.update({"history": history, "latest_speaker": RISK_DEBATERS[-1][2],
                       "count": before["count"] + len(RISK_DEBATERS)})
        return {"risk_debate_state": merged}
    return node


RISK_ANALYSIS_PATH_MAP = {
    "Aggressive Analyst": "Aggressive Analyst",
    "Conservative Analyst": "Conservative Analyst",
    "Neutral Analyst": "Neutral Analyst",
    "Portfolio Manager": "Portfolio Manager",
}


class GraphSetup:
    """Handles the setup and configuration of the agent graph."""

    def __init__(
        self,
        quick_thinking_llm: Any,
        deep_thinking_llm: Any,
        tool_nodes: dict[str, ToolNode],
        conditional_logic: ConditionalLogic,
        node_llms: dict[str, Any] | None = None,
        parallel_analysts: bool = False,
        debate_mode: str = "sequential",
    ):
        """Initialize with required components.

        ``node_llms`` overrides the model of single nodes (``research_manager``,
        ``portfolio_manager``); any node not listed uses its usual model.
        """
        self.quick_thinking_llm = quick_thinking_llm
        self.deep_thinking_llm = deep_thinking_llm
        self.node_llms = node_llms or {}
        self.parallel_analysts = parallel_analysts
        if debate_mode not in DEBATE_MODES:
            raise ValueError(f"debate_mode must be one of {DEBATE_MODES}, got {debate_mode!r}")
        self.debate_mode = debate_mode
        self.tool_nodes = tool_nodes
        self.conditional_logic = conditional_logic

    def _analyst_branch(self, spec, analyst_factories):
        """One analyst's tool loop as a node that returns only its report.

        The loop runs in its own subgraph, so its messages stay private and
        parallel branches never write the same state channel.
        """
        sub = StateGraph(AgentState)
        sub.add_node(spec.agent_node, analyst_factories[spec.key]())
        sub.add_node(spec.tool_node, self.tool_nodes[spec.key])
        sub.add_edge(START, spec.agent_node)
        sub.add_conditional_edges(
            spec.agent_node,
            getattr(self.conditional_logic, f"should_continue_{spec.key}"),
            {spec.tool_node: spec.tool_node, spec.clear_node: END},
        )
        sub.add_edge(spec.tool_node, spec.agent_node)
        compiled = sub.compile()
        report_key = spec.report_key

        def run_branch(state, config):
            out = compiled.invoke(state, config)
            return {report_key: out.get(report_key, "")}

        return run_branch

    def setup_graph(
        self, selected_analysts=("market", "social", "news", "fundamentals")
    ):
        """Set up and compile the agent workflow graph.

        Args:
            selected_analysts (list): List of analyst types to include. Options are:
                - "market": Market analyst
                - "social": Social media analyst
                - "news": News analyst
                - "fundamentals": Fundamentals analyst
        """
        plan = build_analyst_execution_plan(selected_analysts)

        analyst_factories = {
            "market": lambda: create_market_analyst(self.quick_thinking_llm),
            "social": lambda: create_sentiment_analyst(self.quick_thinking_llm),
            "news": lambda: create_news_analyst(self.quick_thinking_llm),
            "fundamentals": lambda: create_fundamentals_analyst(self.quick_thinking_llm),
        }

        # Create researcher and manager nodes
        bull_researcher_node = create_bull_researcher(self.quick_thinking_llm)
        bear_researcher_node = create_bear_researcher(self.quick_thinking_llm)
        research_manager_node = create_research_manager(
            self.node_llms.get("research_manager", self.deep_thinking_llm))
        trader_node = create_trader(self.quick_thinking_llm)

        # Create risk analysis nodes
        aggressive_analyst = create_aggressive_debator(self.quick_thinking_llm)
        neutral_analyst = create_neutral_debator(self.quick_thinking_llm)
        conservative_analyst = create_conservative_debator(self.quick_thinking_llm)
        portfolio_manager_node = create_portfolio_manager(
            self.node_llms.get("portfolio_manager", self.deep_thinking_llm))

        # Create workflow
        workflow = StateGraph(AgentState)

        if self.parallel_analysts:
            # The analysts do not read each other: run them at once, each in an
            # isolated subgraph, and join before the debate.
            for spec in plan.specs:
                workflow.add_node(spec.agent_node, self._analyst_branch(spec, analyst_factories))

        # Add analyst nodes to the graph
        for spec in plan.specs if not self.parallel_analysts else ():
            workflow.add_node(spec.agent_node, analyst_factories[spec.key]())
            workflow.add_node(spec.clear_node, create_msg_delete())
            workflow.add_node(spec.tool_node, self.tool_nodes[spec.key])

        # Add other nodes
        workflow.add_node("Bull Researcher", bull_researcher_node)
        workflow.add_node("Bear Researcher", bear_researcher_node)
        workflow.add_node("Research Manager", research_manager_node)
        workflow.add_node("Trader", trader_node)
        workflow.add_node("Aggressive Analyst", aggressive_analyst)
        workflow.add_node("Neutral Analyst", neutral_analyst)
        workflow.add_node("Conservative Analyst", conservative_analyst)
        workflow.add_node("Portfolio Manager", portfolio_manager_node)
        parallel_debate = self.debate_mode == "parallel_first"
        if parallel_debate:
            workflow.add_node("Investment Debate",
                              investment_debate_round(bull_researcher_node, bear_researcher_node))
            workflow.add_node("Risk Debate", risk_debate_round({
                "Aggressive Analyst": aggressive_analyst,
                "Conservative Analyst": conservative_analyst,
                "Neutral Analyst": neutral_analyst,
            }))
        debate_entry = "Investment Debate" if parallel_debate else "Bull Researcher"

        # Define edges
        # Start with the first analyst
        if self.parallel_analysts:
            for spec in plan.specs:
                workflow.add_edge(START, spec.agent_node)
            # The debate waits for every analyst branch.
            workflow.add_edge([spec.agent_node for spec in plan.specs], debate_entry)
        else:
            workflow.add_edge(START, plan.specs[0].agent_node)

        # Connect analysts in sequence
        for i, spec in enumerate(plan.specs if not self.parallel_analysts else ()):
            current_analyst = spec.agent_node
            current_tools = spec.tool_node
            current_clear = spec.clear_node

            # Add conditional edges for current analyst
            workflow.add_conditional_edges(
                current_analyst,
                getattr(self.conditional_logic, f"should_continue_{spec.key}"),
                [current_tools, current_clear],
            )
            workflow.add_edge(current_tools, current_analyst)

            # Connect to next analyst or to Bull Researcher if this is the last analyst
            if i < len(plan.specs) - 1:
                workflow.add_edge(current_clear, plan.specs[i + 1].agent_node)
            else:
                workflow.add_edge(current_clear, debate_entry)

        # Both research-debate edges share the complete DEBATE_PATH_MAP (#1088).
        for debate_node in ("Bull Researcher", "Bear Researcher") + (
                ("Investment Debate",) if parallel_debate else ()):
            workflow.add_conditional_edges(
                debate_node,
                self.conditional_logic.should_continue_debate,
                DEBATE_PATH_MAP,
            )
        workflow.add_edge("Research Manager", "Trader")
        workflow.add_edge("Trader", "Risk Debate" if parallel_debate else "Aggressive Analyst")
        # All three risk edges share the complete RISK_ANALYSIS_PATH_MAP (#1088).
        for risk_node in ("Aggressive Analyst", "Conservative Analyst", "Neutral Analyst") + (
                ("Risk Debate",) if parallel_debate else ()):
            workflow.add_conditional_edges(
                risk_node,
                self.conditional_logic.should_continue_risk_analysis,
                RISK_ANALYSIS_PATH_MAP,
            )

        workflow.add_edge("Portfolio Manager", END)

        return workflow
