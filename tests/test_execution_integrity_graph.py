"""Independent votes preserve checkpoints, outputs, and reflection ownership."""
from types import SimpleNamespace
from unittest.mock import Mock

from tradingagents.graph.trading_graph import TradingAgentsGraph


def bare_graph():
    graph = object.__new__(TradingAgentsGraph)
    graph.config = {"max_debate_rounds": 1, "max_risk_discuss_rounds": 1}
    graph.selected_analysts = ("market",)
    return graph


def test_vote_identity_partitions_checkpoint_signature():
    first, second = bare_graph(), bare_graph()
    legacy = first._run_signature("stock")
    first.configure_run_identity("run-42-vote-0", record_decision=False, resolve_pending=False)
    second.configure_run_identity("run-42-vote-1", record_decision=False, resolve_pending=False)
    assert first._run_signature("stock") != second._run_signature("stock")
    assert first._run_signature("stock") != legacy
    first.configure_run_identity(None)
    assert first._run_signature("stock") == legacy


def test_votes_do_not_settle_pending_decisions():
    graph = bare_graph()
    graph.configure_run_identity("vote-0", resolve_pending=False)
    graph._resolve_pending_entries = Mock()
    graph.memory_log = Mock()
    graph.propagator = Mock()
    graph._memory_as_of = Mock(return_value=None)
    graph.resolve_instrument_context = Mock(return_value="")
    graph.create_run_state("AAPL", "2026-09-01")
    graph._resolve_pending_entries.assert_not_called()
    graph.memory_log.get_past_context.assert_called_once()


def test_vote_execution_does_not_log_individual_decision():
    graph = bare_graph()
    graph.configure_run_identity("vote-0", record_decision=False)
    graph.debug = False
    graph._resuming = False
    graph.create_run_state = Mock(return_value={})
    graph.propagator = Mock()
    graph.propagator.get_graph_args.return_value = {}
    graph.graph = Mock()
    graph.graph.invoke.return_value = {"final_trade_decision": "Hold"}
    graph._log_state = Mock()
    graph.record_decision = Mock()
    graph.clear_checkpoint_on_success = Mock()
    graph.process_signal = Mock(return_value="Hold")
    graph._run_graph("AAPL", "2026-09-01")
    graph.record_decision.assert_not_called()


def test_close_includes_unique_node_models_and_attempts_all():
    graph = bare_graph()
    graph.end_checkpoint = Mock()
    shared = SimpleNamespace(close=Mock())
    node = SimpleNamespace(close=Mock())
    graph.quick_thinking_llm = graph.deep_thinking_llm = shared
    graph.node_llms = {"research_manager": shared, "portfolio_manager": node}
    graph.close()
    graph.close()
    shared.close.assert_called_once()
    node.close.assert_called_once()


def test_vote_logs_preserve_each_independent_output(tmp_path):
    import json

    state = dict.fromkeys(("company_of_interest", "trade_date", "market_report", "sentiment_report", "news_report", "fundamentals_report", "trader_investment_plan", "investment_plan"), "")
    state["investment_debate_state"] = dict.fromkeys(("bull_history", "bear_history", "history", "current_response", "judge_decision"), "")
    state["risk_debate_state"] = dict.fromkeys(("aggressive_history", "conservative_history", "neutral_history", "history", "judge_decision"), "")
    for index, decision in enumerate(("Buy", "Sell")):
        graph = bare_graph()
        graph.config["results_dir"] = str(tmp_path)
        graph.ticker = "AAPL"
        graph.log_states_dict = {}
        graph.configure_run_identity(f"run-42-vote-{index}")
        graph._log_state("2026-09-01", {**state, "final_trade_decision": decision})
    paths = sorted(tmp_path.rglob("*.json"))
    assert len(paths) == 2
    assert [json.loads(path.read_text())["final_trade_decision"] for path in paths] == ["Buy", "Sell"]


def test_long_or_pathlike_run_identity_is_bounded_and_distinct():
    graph = bare_graph()
    identities = ("12345678-1234-1234-1234-123456789abc-vote-0", "../run/with spaces-vote-0")
    signatures = []
    for identity in identities:
        graph.configure_run_identity(identity)
        assert len(graph._run_identity) <= 32
        assert "/" not in graph._run_identity
        signatures.append(graph._run_signature("stock"))
    assert len(set(signatures)) == len(identities)
    graph.configure_run_identity(identities[0])
    assert graph._run_signature("stock") == signatures[0]
