import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from tradingagents.evaluation.claude_code_runner import ClaudeCodeRunner
from tradingagents.evaluation.traderepublic_agent_evaluator import (
    read_agent_evaluation,
    run_agent_evaluation,
)
from tradingagents.simulated_traderepublic_service import SimulatedTradeRepublicService
from tradingagents.simulation import SimulationError

_ISIN = "ZZ0000000008"


def _patch_runner_stream(monkeypatch, module, fake_run):
    from tradingagents.evaluation.process_stream import JsonlProcessOutcome

    def stream(command, *, on_line, timeout_seconds, **kwargs):
        completed = fake_run(
            command, text=True, capture_output=True, timeout=timeout_seconds, check=False, **kwargs
        )
        for line in completed.stdout.splitlines(keepends=True):
            on_line(line)
        return JsonlProcessOutcome(completed.returncode, 0.01)

    monkeypatch.setattr(module, "stream_jsonl_process", stream)


def _scenario(tmp_path: Path):
    (tmp_path / "candles.csv").write_text(
        "timestamp,open,high,low,close,volume\n"
        "2026-01-06,10,10.5,9.5,10,1000\n"
        "2026-01-07,11,11.5,10.5,11,1000\n"
        "2026-01-08,12,12.5,11.5,12,1000\n"
        "2026-01-09,13,13.5,12.5,13,1000\n",
        encoding="utf-8",
    )
    scenario = {
        "schema_version": 1,
        "name": "agent-eval-test",
        "currency": "EUR",
        "initial_cash": 1000,
        "instruments": {
            "DEMO": {
                "candles": "candles.csv", "currency": "EUR", "favorite": True,
                "isin": _ISIN, "exchange_id": "LSX", "ticker": "DEMO",
                "name": "Demo Instrument", "asset_type": "stock", "data_symbol": "DEMO",
            }
        },
        "strategy": {"type": "sma_crossover", "fast_window": 1, "slow_window": 2, "quantity": 1},
        "fill_model": {
            "version": 1, "commission_fixed": 1, "commission_bps": 10,
            "spread_bps": 20, "slippage_bps": 5,
            "max_participation_pct": 1, "max_wait_bars": 3,
        },
    }
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario), encoding="utf-8")
    return path


class OneBuyRunner:
    def __init__(self):
        self.calls = []

    def run(self, prompt, **kwargs):
        self.calls.append(kwargs["as_of"])
        service = SimulatedTradeRepublicService(
            kwargs["scenario_path"], blind=True, as_of=kwargs["as_of"],
            portfolio_state=kwargs["portfolio_state"], defer_fills=True,
            order_log_path=kwargs["order_log_path"],
        )
        account = service.account_snapshot()
        if len(self.calls) == 1:
            assert account["positions"] == []
            order = service.request_order(
                isin=_ISIN, exchange_id="LSX", side="buy", quantity=10,
                order_type="market",
            )
            assert order["state"] == "open"
            tool_calls = [{"name": "mcp__tradingagents-traderepublic-simulation__tr_request_order", "input": {}}]
        else:
            assert account["positions"][0]["quantity"] == "10"
            assert float(account["available_cash"]["amount"]) < 900
            tool_calls = []
        return {
            "response": "Tesis con evidencia a favor y en contra; comprar solo dentro del riesgo.",
            "cost_usd": 0.1,
            "cost_reported": True,
            "duration_seconds": 1.0,
            "tool_calls": tool_calls,
            "provider_model_id": "claude-sonnet-4-5-20250929",
        }


class HoldRunner:
    def __init__(self):
        self.calls = []

    def run(self, _prompt, **kwargs):
        self.calls.append(kwargs["as_of"])
        return {"response": "Mantener efectivo.", "cost_usd": 0.01, "cost_reported": True}


def test_agent_evaluation_advances_time_carries_portfolio_and_fills_next_candle(tmp_path):
    runner = OneBuyRunner()
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="agent-test", max_steps=4, every_n_bars=1, warmup_bars=0,
        max_budget_usd=1.0,
    )
    report = read_agent_evaluation(run_dir)
    fills = list(csv_rows(run_dir / "fills.csv"))
    trace = json.loads((run_dir / "decision_trace.json").read_text(encoding="utf-8"))

    assert len(runner.calls) == 4
    assert fills[0]["timestamp"].startswith("2026-01-07")
    assert runner.calls[0].startswith("2026-01-06")
    assert report["metrics"]["ending_positions"] == {"DEMO": 10}
    assert report["metrics"]["total_fees"] > 0
    assert report["metrics"]["model_cost_usd"] == 0.4
    assert report["metrics"]["model_cost_complete"] is True
    assert report["baselines"]["cash"]["total_return_pct"] == 0
    assert report["baselines"]["equal_weight_buy_and_hold"]["status"] == "available"
    assert "simulation" not in trace[0]["response"].lower()
    assert report["execution_boundary"]["live_broker_used"] is False
    assert report["model"]["exact_revision_available"] is True
    assert report["model"]["exact_revision"] == "claude-sonnet-4-5-20250929"
    assert report["model"]["operator_instructions_sha256"]
    assert report["price_adjustment_basis"][0]["basis"].startswith("local OHLCV")
    assert report["cost_model"]["spread"]["modeled"] is True
    assert report["cost_model"]["market_impact"]["modeled"] is False
    assert report["cost_model"]["dividends_corporate_actions"]["modeled"] is False
    assert report["cost_model"]["currency_conversion"]["modeled"] is False
    assert report["cost_model"]["taxes"]["modeled"] is False


def test_evaluator_emits_ordered_safe_progress_and_staged_research_prompt(tmp_path):
    events = []
    prompts = []

    class PromptRunner:
        def run(self, prompt, *, progress_callback=None, **_kwargs):
            prompts.append(prompt)
            progress_callback({
                "type": "tool_completed", "tool": "mcp__tradingagents-traderepublic-simulation__tr_quote",
                "status": "completed", "tool_count": 1, "duration_seconds": 0.2,
                "result": "PRIVATE RESULT",
            })
            progress_callback({
                "type": "tool_completed", "tool": "unexpected", "status": "completed",
                "tool_count": 2, "result": "PRIVATE RESULT",
            })
            return {"response": "Mantener.", "cost_usd": 0.01, "cost_reported": True}

    run_agent_evaluation(
        _scenario(tmp_path), runner=PromptRunner(), output_root=tmp_path / "runs",
        run_id="progress-events", max_steps=2, every_n_bars=1, warmup_bars=0,
        max_budget_usd=1.0, progress_callback=events.append,
    )

    assert [event["type"] for event in events] == [
        "review_started", "tool_completed", "review_completed",
        "review_started", "tool_completed", "review_completed",
    ]
    assert [event["review_index"] for event in events] == [1, 1, 1, 2, 2, 2]
    assert all("response" not in event and "tool_result" not in event for event in events)
    assert all("result" not in event for event in events)
    assert "PRIVATE RESULT" not in repr(events)
    assert len(prompts) == 2
    assert all("include_history=false" in prompt for prompt in prompts)
    assert all("include_portfolio_context=false" in prompt for prompt in prompts)
    assert all("hasta cinco" in prompt.casefold() for prompt in prompts)


def test_claude_runner_only_configures_the_blind_mcp_and_no_builtin_tools(tmp_path, monkeypatch):
    import tradingagents.evaluation.claude_code_runner as claude_runner

    calls = {}

    def fake_run(command, **kwargs):
        calls["command"] = command
        calls["env"] = kwargs["env"]
        config_index = command.index("--mcp-config") + 1
        calls["config"] = json.loads(Path(command[config_index]).read_text(encoding="utf-8"))
        stream = [
            json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-4-5-20250929"}),
            json.dumps({"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": "tool-1",
                "name": "mcp__tradingagents-traderepublic-simulation__tr_quote", "input": {"isin": _ISIN},
            }]}}),
            json.dumps({"type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": "tool-1",
                "content": "PRIVATE TOOL RESULT",
            }]}}),
            json.dumps({"type": "result", "result": "Hold with reasoned evidence.",
                        "total_cost_usd": 0.1}),
        ]
        return CompletedProcess(command, 0, "\n".join(stream), "")

    monkeypatch.setattr(claude_runner.shutil, "which", lambda _name: "/usr/bin/claude")
    _patch_runner_stream(monkeypatch, claude_runner, fake_run)
    monkeypatch.setenv("TRADINGAGENTS_TR_SESSION_FILE", "/secret/session.json")
    progress = []
    result = ClaudeCodeRunner().run(
        "Review the account.", scenario_path=tmp_path / "scenario.json",
        as_of="2026-01-07T00:00:00Z", portfolio_state={"cash": "1000"},
        order_log_path=tmp_path / "orders.json",
        decision_journal_path=tmp_path / "decision-journal.json", workdir=tmp_path / "step",
        model="sonnet", effort="medium", max_budget_usd=1.0,
        progress_callback=progress.append,
    )

    command = calls["command"]
    assert "--strict-mcp-config" in command
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--model") + 1] == "sonnet"
    assert command[command.index("--effort") + 1] == "medium"
    mcp_args = calls["config"]["mcpServers"]["tradingagents-traderepublic-simulation"]["args"]
    assert str(tmp_path / "decision-journal.json") in mcp_args
    allowed_tools = command[command.index("--allowedTools") + 1:command.index("--strict-mcp-config")]
    assert "mcp__tradingagents-traderepublic-simulation__tr_decision_context" in allowed_tools
    assert "mcp__tradingagents-traderepublic-simulation__tr_record_decision" in allowed_tools
    assert "mcp__tradingagents-traderepublic-simulation__tr_research_bundle" in allowed_tools
    assert "--no-session-persistence" in command
    assert set(calls["config"]["mcpServers"]) == {"tradingagents-traderepublic-simulation"}
    assert "TRADINGAGENTS_TR_SESSION_FILE" not in calls["env"]
    assert calls["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert result["cost_usd"] == 0.1
    assert result["tool_calls"][0]["name"] == "mcp__tradingagents-traderepublic-simulation__tr_quote"
    assert result["tool_calls"][0]["status"] == "completed"
    assert result["tool_calls"][0]["duration_seconds"] >= 0
    assert result["provider_model_id"] == "claude-sonnet-4-5-20250929"
    assert [item["type"] for item in progress] == ["tool_started", "tool_completed"]
    assert "PRIVATE TOOL RESULT" not in repr(progress)


def test_claude_runner_fails_closed_on_malformed_jsonl_without_echoing_content():
    import tradingagents.evaluation.claude_code_runner as claude_runner

    with pytest.raises(claude_runner.ClaudeRunnerError, match="invalid JSONL") as exc_info:
        claude_runner._summarize_stream('{"type":"private event"}\nPRIVATE MALFORMED CONTENT\n')

    assert "PRIVATE MALFORMED CONTENT" not in str(exc_info.value)


def test_claude_runner_returns_structured_budget_exhaustion_cost_without_stderr(
    tmp_path, monkeypatch
):
    import tradingagents.evaluation.claude_code_runner as claude_runner

    def fake_run(command, **_kwargs):
        events = [
            {
                "type": "assistant",
                "message": {"content": [{
                    "type": "tool_use", "id": "tool-1",
                    "name": "mcp__tradingagents-traderepublic-simulation__tr_quote", "input": {"isin": _ISIN},
                }]},
            },
            {
                "type": "user",
                "message": {"content": [{
                    "type": "tool_result", "tool_use_id": "tool-1", "content": "quote data",
                }]},
            },
            {
                "type": "result",
                "subtype": "error_max_budget_usd",
                "is_error": True,
                "result": "private provider diagnostic",
                "total_cost_usd": 0.0070888,
            },
        ]
        return CompletedProcess(
            command, 1, "\n".join(json.dumps(item) for item in events),
            "private auth diagnostic",
        )

    monkeypatch.setattr(claude_runner.shutil, "which", lambda _name: "/usr/bin/claude")
    _patch_runner_stream(monkeypatch, claude_runner, fake_run)

    result = ClaudeCodeRunner().run(
        "Review the account.", scenario_path=tmp_path / "scenario.json",
        as_of="2026-01-07T00:00:00Z", portfolio_state={"cash": "1000"},
        order_log_path=tmp_path / "orders.json",
        decision_journal_path=tmp_path / "decision-journal.json", workdir=tmp_path / "step",
        model="sonnet", effort="medium", max_budget_usd=0.01,
    )

    assert result["turn_status"] == "budget_exhausted"
    assert result["cost_usd"] == 0.0070888
    assert result["cost_reported"] is True
    assert result["response"] == ""
    assert result["tool_calls"][0]["name"] == "mcp__tradingagents-traderepublic-simulation__tr_quote"
    assert "private" not in repr(result)


def test_agent_evaluation_preserves_budget_limited_order_and_reported_cost(tmp_path):
    class BudgetStopAfterOrderRunner:
        def __init__(self):
            self.calls = []

        def run(self, _prompt, **kwargs):
            self.calls.append(kwargs["as_of"])
            if len(self.calls) == 1:
                return {
                    "response": "Mantener efectivo con los datos disponibles.",
                    "cost_usd": 0.1,
                    "cost_reported": True,
                    "duration_seconds": 1.0,
                }
            service = SimulatedTradeRepublicService(
                kwargs["scenario_path"], blind=True, as_of=kwargs["as_of"],
                portfolio_state=kwargs["portfolio_state"], defer_fills=True,
                order_log_path=kwargs["order_log_path"],
            )
            order = service.request_order(
                isin=_ISIN, exchange_id="LSX", side="buy", quantity=10,
                order_type="market",
            )
            assert order["state"] == "open"
            return {
                "response": "",
                "turn_status": "budget_exhausted",
                "cost_usd": 1.15,
                "cost_reported": True,
                "duration_seconds": 1.0,
                "tool_calls": [{"name": "mcp__tradingagents-traderepublic-simulation__tr_request_order", "input": {}}],
            }

    runner = BudgetStopAfterOrderRunner()
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="budget-exhausted-agent", max_steps=4, every_n_bars=1, warmup_bars=0,
        max_budget_usd=1.2,
    )
    report = read_agent_evaluation(run_dir)
    trace = json.loads((run_dir / "decision_trace.json").read_text(encoding="utf-8"))

    assert len(runner.calls) == 2
    assert report["agent_execution"] == {
        "status": "stopped",
        "stop_reason": "budget_exhausted",
        "planned_reviews": 4,
        "completed_reviews": 1,
        "replay_completed": True,
    }
    assert report["metrics"]["decisions"] == 1
    assert report["metrics"]["orders_submitted"] == 1
    assert report["metrics"]["fill_count"] == 1
    assert report["metrics"]["model_cost_usd"] == 1.25
    assert report["metrics"]["model_cost_complete"] is True
    assert [item["status"] for item in trace] == ["completed", "budget_exhausted"]
    assert trace[1]["cost_usd"] == 1.15


def test_agent_evaluation_skips_a_turn_below_the_minimum_budget_reserve(tmp_path):
    runner = HoldRunner()
    runner.run = lambda _prompt, **kwargs: (
        runner.calls.append(kwargs["as_of"])
        or {"response": "Mantener efectivo.", "cost_usd": 0.8, "cost_reported": True}
    )
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="budget-reserve-stop", max_steps=4, every_n_bars=1, warmup_bars=0,
        max_budget_usd=1.0,
    )
    report = read_agent_evaluation(run_dir)

    assert len(runner.calls) == 1
    assert report["agent_execution"]["status"] == "stopped"
    assert report["agent_execution"]["stop_reason"] == "budget_reserve"
    assert report["agent_execution"]["completed_reviews"] == 1
    assert report["metrics"]["model_cost_usd"] == 0.8
    assert report["metrics"]["decisions"] == 1


def test_codex_evaluation_runs_all_scheduled_reviews_without_a_usd_ceiling(tmp_path):
    class TokenOnlyRunner:
        def __init__(self):
            self.calls = []

        def run(self, _prompt, **kwargs):
            self.calls.append(kwargs["as_of"])
            return {
                "response": "Hold with dated evidence and a clear invalidation condition.",
                "cost_usd": None,
                "cost_reported": False,
                "usage": {
                    "input_tokens": 100, "cached_input_tokens": 40,
                    "cache_write_input_tokens": 0, "output_tokens": 20,
                    "reasoning_output_tokens": 10,
                },
            }

    runner = TokenOnlyRunner()
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="codex-no-cost-ceiling", model="gpt-6-luna", effort="high",
        max_steps=4, every_n_bars=1, warmup_bars=0,
        max_budget_usd=None, min_turn_budget_usd=0.0,
    )
    report = read_agent_evaluation(run_dir)
    trace = json.loads((run_dir / "decision_trace.json").read_text(encoding="utf-8"))

    assert len(runner.calls) == 4
    assert report["agent_execution"]["status"] == "completed"
    assert report["agent_execution"]["completed_reviews"] == 4
    assert report["metrics"]["model_cost_usd"] is None
    assert report["metrics"]["model_cost_complete"] is False
    assert report["metrics"]["model_cost_reported_partial_usd"] == 0
    assert report["metrics"]["model_budget_usd"] is None
    assert report["metrics"]["model_budget_remaining_usd"] is None
    assert report["metrics"]["model_budget_overrun_usd"] is None
    assert report["metrics"]["model_token_usage"] == {
        "input_tokens": 400, "cached_input_tokens": 160,
        "cache_write_input_tokens": 0, "output_tokens": 80,
        "reasoning_output_tokens": 40,
    }
    assert all(item["cost_usd"] is None for item in trace)
    assert all(item["usage"]["input_tokens"] == 100 for item in trace)


def test_opencode_evaluation_uses_provider_model_and_records_client(tmp_path):
    runner = HoldRunner()
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="opencode-client", model="openai/gpt-6.1", client="opencode",
        max_steps=2, every_n_bars=1, warmup_bars=0,
        max_budget_usd=None, min_turn_budget_usd=0.0,
    )
    report = read_agent_evaluation(run_dir)

    assert len(runner.calls) == 2
    assert report["model"]["name"] == "openai/gpt-6.1"
    assert report["model"]["client"] == "opencode"
    assert report["execution_boundary"]["opencode_external_mcp_enabled"] is True


def test_opencode_evaluation_requires_provider_model_and_no_cost_ceiling(tmp_path):
    with pytest.raises(SimulationError, match="provider/model"):
        run_agent_evaluation(
            _scenario(tmp_path), model="sonnet", client="opencode", max_budget_usd=None,
        )
    with pytest.raises(SimulationError, match="max_budget_usd=None"):
        run_agent_evaluation(
            _scenario(tmp_path), model="openai/gpt-6.1", client="opencode", max_budget_usd=1.0,
        )


def test_claude_evaluation_still_requires_a_finite_usd_ceiling(tmp_path):
    with pytest.raises(SimulationError, match="finite USD cost ceiling"):
        run_agent_evaluation(
            _scenario(tmp_path), runner=HoldRunner(), output_root=tmp_path / "runs",
            run_id="claude-no-cost-ceiling", model="sonnet", effort="medium",
            max_steps=1, every_n_bars=1, warmup_bars=0,
            max_budget_usd=None, min_turn_budget_usd=0.0,
        )


def test_codex_sanitized_failure_reason_reaches_evaluator_error(tmp_path):
    from tradingagents.evaluation.codex_code_runner import CodexRunnerError

    class FailedCodexRunner:
        def run(self, _prompt, **_kwargs):
            raise CodexRunnerError("Codex MCP call tradingagents-traderepublic-simulation.tr_research_bundle did not complete (status=failed)")

    with pytest.raises(SimulationError, match="tr_research_bundle.*status=failed"):
        run_agent_evaluation(
            _scenario(tmp_path), runner=FailedCodexRunner(), output_root=tmp_path / "runs",
            run_id="codex-sanitized-error", model="gpt-6-luna", effort="high",
            max_steps=1, every_n_bars=1, warmup_bars=0,
            max_budget_usd=None, min_turn_budget_usd=0.0,
        )


def test_evaluate_agent_cli_exposes_and_reports_minimum_turn_budget(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import cli.simulation_commands as commands

    calls = {}
    report = {
        "agent_execution": {
            "status": "stopped", "stop_reason": "budget_reserve",
            "planned_reviews": 4, "completed_reviews": 1, "replay_completed": True,
        },
        "metrics": {
            "initial_equity": 1000.0, "final_equity": 1000.0, "net_profit": 0.0,
            "total_return_pct": 0.0, "total_fees": 0.0, "max_drawdown_pct": 0.0,
            "model_cost_usd": 0.8, "decisions": 1,
        },
        "baselines": {"equal_weight_buy_and_hold": {"status": "unavailable"}},
    }

    def fake_evaluation(scenario, **kwargs):
        calls["scenario"] = scenario
        calls.update(kwargs)
        return tmp_path

    monkeypatch.setattr(commands, "run_agent_evaluation", fake_evaluation)
    monkeypatch.setattr(commands, "read_agent_evaluation", lambda _run_dir: report)
    result = CliRunner().invoke(
        commands.sim_app,
        ["evaluate-agent", str(_scenario(tmp_path)), "--min-turn-budget-usd", "0.4"],
    )

    assert result.exit_code == 0, result.output
    assert calls["min_turn_budget_usd"] == 0.4
    assert "budget_reserve" in result.output
    assert "1/4" in result.output


def test_cli_progress_reports_review_and_tool_completion(monkeypatch):
    import cli.simulation_commands as commands

    output = []
    monkeypatch.setattr(commands.typer, "echo", lambda message, **_kwargs: output.append(message))

    commands._evaluation_progress({
        "type": "review_started", "review_index": 2, "review_count": 8,
        "as_of": "2026-01-08T00:00:00Z",
    })
    commands._evaluation_progress({
        "type": "tool_completed", "tool": "mcp__tradingagents-traderepublic-simulation__tr_research_bundle",
        "status": "completed", "duration_seconds": 1.25, "tool_count": 5,
    })
    commands._evaluation_progress({
        "type": "review_completed", "review_index": 2, "review_count": 8,
        "duration_seconds": 20.5, "tool_count": 3,
    })

    assert "Revisión 2/8 iniciada" in output[0]
    assert "5 herramientas; tr_research_bundle: completed en 1.2s" in output[1]
    assert "finalizada en 20.5s (3 herramientas)" in output[2]


def test_evaluate_agent_cli_accepts_codex_no_cost_limit_and_formats_unknown_cost(
    tmp_path, monkeypatch
):
    from typer.testing import CliRunner

    import cli.simulation_commands as commands

    calls = {}
    report = {
        "agent_execution": {
            "status": "completed", "stop_reason": None,
            "planned_reviews": 1, "completed_reviews": 1, "replay_completed": True,
        },
        "metrics": {
            "initial_equity": 1000.0, "final_equity": 1000.0, "net_profit": 0.0,
            "total_return_pct": 0.0, "total_fees": 0.0, "max_drawdown_pct": 0.0,
            "model_cost_usd": None, "model_cost_complete": False,
            "model_budget_usd": None, "decisions": 1,
        },
        "baselines": {"equal_weight_buy_and_hold": {"status": "unavailable"}},
    }

    def fake_evaluation(scenario, **kwargs):
        calls["scenario"] = scenario
        calls.update(kwargs)
        return tmp_path

    monkeypatch.setattr(commands, "run_agent_evaluation", fake_evaluation)
    monkeypatch.setattr(commands, "read_agent_evaluation", lambda _run_dir: report)
    result = CliRunner().invoke(
        commands.sim_app,
        ["evaluate-agent", str(_scenario(tmp_path)), "--model", "gpt-6-luna",
         "--effort", "high", "--no-cost-limit"],
    )

    assert result.exit_code == 0, result.output
    assert calls["model"] == "gpt-6-luna"
    assert calls["effort"] == "high"
    assert calls["max_budget_usd"] is None
    assert "model cost: unknown" in result.output
    assert "$0.0000" not in result.output


def test_evaluate_agent_cli_routes_opencode_with_explicit_uncapped_model(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import cli.simulation_commands as commands

    calls = {}
    report = {
        "agent_execution": {
            "status": "completed", "stop_reason": None,
            "planned_reviews": 1, "completed_reviews": 1, "replay_completed": True,
        },
        "metrics": {
            "initial_equity": 1000.0, "final_equity": 1000.0, "net_profit": 0.0,
            "total_return_pct": 0.0, "total_fees": 0.0, "max_drawdown_pct": 0.0,
            "model_cost_usd": None, "model_cost_complete": False,
            "model_budget_usd": None, "decisions": 1,
        },
        "baselines": {"equal_weight_buy_and_hold": {"status": "unavailable"}},
    }

    def fake_evaluation(scenario, **kwargs):
        calls["scenario"] = scenario
        calls.update(kwargs)
        return tmp_path

    monkeypatch.setattr(commands, "run_agent_evaluation", fake_evaluation)
    monkeypatch.setattr(commands, "read_agent_evaluation", lambda _run_dir: report)
    result = CliRunner().invoke(
        commands.sim_app,
        ["evaluate-agent", str(_scenario(tmp_path)), "--client", "opencode",
         "--model", "openai/gpt-6.1", "--no-cost-limit"],
    )

    assert result.exit_code == 0, result.output
    assert calls["client"] == "opencode"
    assert calls["model"] == "openai/gpt-6.1"
    assert calls["max_budget_usd"] is None


@pytest.mark.parametrize(
    ("model", "flags"),
    [("sonnet", ["--no-cost-limit"]), ("gpt-6-luna", [])],
)
def test_evaluate_agent_cli_requires_explicit_codex_no_cost_limit_pairing(tmp_path, model, flags):
    from typer.testing import CliRunner

    import cli.simulation_commands as commands

    result = CliRunner().invoke(
        commands.sim_app,
        ["evaluate-agent", str(_scenario(tmp_path)), "--model", model, *flags],
    )

    assert result.exit_code != 0
    assert "gpt-6-luna" in result.output.lower() or "no-cost-limit" in result.output.lower()


def test_evaluator_waits_for_the_configured_warmup_history(tmp_path):
    runner = HoldRunner()
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="warmup-test", max_steps=1, every_n_bars=1, warmup_bars=2,
        max_budget_usd=0.1, min_turn_budget_usd=0.0,
    )

    assert runner.calls == ["2026-01-08T00:00:00Z"]
    model = read_agent_evaluation(run_dir)["model"]
    assert model["provider_model_ids"] == []
    assert model["exact_revision_available"] is False
    assert model["exact_revision"] is None


def test_agent_evaluation_does_not_feed_freeform_prior_responses_to_later_prompts(tmp_path):
    class MemoryRunner:
        def __init__(self):
            self.prompts = []

        def run(self, prompt, **_kwargs):
            self.prompts.append(prompt)
            response = (
                "PRIVATE_RAW_RESPONSE_MARKER: SAP invalidation below 95 EUR."
                if len(self.prompts) == 1
                else "Re-evaluated the previous SAP invalidation against current candles."
            )
            return {"response": response, "cost_usd": 0.01, "cost_reported": True}

    runner = MemoryRunner()
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="decision-memory", max_steps=2, every_n_bars=1, warmup_bars=0,
        max_budget_usd=0.1, min_turn_budget_usd=0.0,
    )

    assert "PRIVATE_RAW_RESPONSE_MARKER" not in runner.prompts[1]
    assert "tr_decision_context" in runner.prompts[1]
    assert "tr_record_decision" in runner.prompts[1]
    assert "4.000 caracteres" in runner.prompts[0]
    assert "cantidades enteras" in runner.prompts[0]
    assert "no añadas campos" in runner.prompts[0]
    assert "thesis_summary2" in runner.prompts[0]
    assert "no vacía" in runner.prompts[0]
    assert "huellas no vacías" in runner.prompts[0]
    assert "No uses búsqueda web ni accedas a fuentes externas" in runner.prompts[0]
    trace = json.loads((run_dir / "decision_trace.json").read_text(encoding="utf-8"))
    assert len(trace[0]["evaluation_prompt_sha256"]) == 64


def test_agent_evaluation_keeps_structured_memory_bounded_over_100_steps(tmp_path):
    scenario_path = _scenario(tmp_path)
    candle_lines = ["timestamp,open,high,low,close,volume"]
    for offset in range(105):
        stamp = (datetime(2026, 1, 6, tzinfo=timezone.utc) + timedelta(days=offset)).date()
        close = 10 + offset / 100
        candle_lines.append(f"{stamp.isoformat()},{close},{close + 0.1},{close - 0.1},{close},1000")
    (tmp_path / "candles.csv").write_text("\n".join(candle_lines) + "\n", encoding="utf-8")
    raw_scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    raw_scenario["decision_context"] = {
        "max_records": 4, "max_serialized_bytes": 1600, "stale_after_days": 3650,
    }
    scenario_path.write_text(json.dumps(raw_scenario), encoding="utf-8")

    class JournalRunner:
        def __init__(self):
            self.prompt_lengths = []
            self.context_counts = []
            self.context_budgets = []

        def run(self, prompt, **kwargs):
            self.prompt_lengths.append(len(prompt))
            service = SimulatedTradeRepublicService(
                kwargs["scenario_path"],
                blind=True,
                as_of=kwargs["as_of"],
                portfolio_state=kwargs["portfolio_state"],
                decision_journal_path=kwargs["decision_journal_path"],
            )
            context = service.decision_context([_ISIN])
            self.context_counts.append(len(context["prior_records"]))
            self.context_budgets.append(context["context_budget"]["serialized_bytes"])
            assert all(item["as_of"] <= kwargs["as_of"] for item in context["prior_records"])
            sequence = len(self.prompt_lengths)
            service.record_decision({
                "decision_id": f"decision-{sequence:03d}",
                "instruments": [{"isin": _ISIN, "exchange_id": "LSX"}],
                "action": "hold",
                "thesis_summary": "Hold while the dated evidence and invalidation condition remain unchanged.",
                "invalidation_conditions": ["Close below the observed support level."],
                "evidence_refs": [],
            })
            return {
                "response": f"PRIVATE_RESPONSE_{sequence}",
                "cost_usd": 0.001,
                "cost_reported": True,
            }

    runner = JournalRunner()
    run_agent_evaluation(
        scenario_path,
        runner=runner,
        output_root=tmp_path / "runs",
        run_id="one-hundred-decisions",
        max_steps=100,
        every_n_bars=1,
        warmup_bars=0,
        max_budget_usd=1.0,
    )

    assert len(runner.prompt_lengths) == 100
    assert 0 < runner.context_counts[-1] <= 4
    assert max(runner.context_budgets) <= 1600
    assert max(runner.prompt_lengths) - min(runner.prompt_lengths) <= 4


@pytest.mark.parametrize(
    ("interval", "expected_periods"),
    [("1d", 252.0), ("5m", 252.0 * 78), ("1wk", 52.0)],
)
def test_agent_evaluation_annualizes_risk_metrics_from_data_provenance(
    tmp_path, interval, expected_periods
):
    scenario_path = _scenario(tmp_path)
    scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    scenario["initial_positions"] = {"DEMO": 1}
    scenario["initial_prices"] = {"DEMO": 10}
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
    candle_path = tmp_path / "candles.csv"
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = ["timestamp,open,high,low,close,volume"]
    for index in range(24):
        timestamp = first + timedelta(days=index)
        close = 10 + index + (index % 3)
        rows.append(f"{timestamp.date().isoformat()},{close},{close + 1},{close - 1},{close},1000")
    candle_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    candle_hash = hashlib.sha256(candle_path.read_bytes()).hexdigest()
    candle_path.with_suffix(".metadata.json").write_text(
        json.dumps({"provider": "fixture", "interval": interval, "currency": "EUR",
                    "sha256": candle_hash}),
        encoding="utf-8",
    )
    runner = HoldRunner()

    run_dir = run_agent_evaluation(
        scenario_path, runner=runner, output_root=tmp_path / "runs",
        run_id=f"interval-aware-{interval}", max_steps=1, every_n_bars=1, warmup_bars=0,
        max_budget_usd=0.1, min_turn_budget_usd=0.0,
    )
    report = read_agent_evaluation(run_dir)

    assert report["metrics"]["annualized_volatility_pct"] is not None
    assert report["metrics"]["sharpe_ratio"] is not None
    assert report["metrics"]["periods_per_year"] == expected_periods
    assert f"{interval} equity bars" in report["metrics"]["annualization_convention"]


def test_agent_evaluation_withholds_annualization_for_missing_metadata_and_short_history(tmp_path):
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=HoldRunner(), output_root=tmp_path / "runs",
        run_id="unknown-frequency", max_steps=1, every_n_bars=1, warmup_bars=0,
        max_budget_usd=0.1, min_turn_budget_usd=0.0,
    )
    metrics = read_agent_evaluation(run_dir)["metrics"]

    assert metrics["periods_per_year"] is None
    assert metrics["annualized_volatility_pct"] is None
    assert "missing interval metadata" in metrics["risk_metrics_note"]
    assert "fewer than 20" in metrics["risk_metrics_note"]


def test_agent_evaluation_withholds_annualization_for_mixed_intervals(tmp_path):
    scenario_path = _scenario(tmp_path)
    config = json.loads(scenario_path.read_text(encoding="utf-8"))
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = ["timestamp,open,high,low,close,volume"]
    for index in range(24):
        timestamp = first + timedelta(days=index)
        close = 10 + index + (index % 3)
        rows.append(f"{timestamp.date().isoformat()},{close},{close + 1},{close - 1},{close},1000")
    csv_contents = "\n".join(rows) + "\n"
    for filename, interval in (("candles.csv", "5m"), ("other.csv", "1d")):
        candle_path = tmp_path / filename
        candle_path.write_text(csv_contents, encoding="utf-8")
        candle_hash = hashlib.sha256(candle_path.read_bytes()).hexdigest()
        candle_path.with_suffix(".metadata.json").write_text(
            json.dumps({"provider": "fixture", "interval": interval, "currency": "EUR",
                        "sha256": candle_hash}),
            encoding="utf-8",
        )
    config["instruments"]["OTHER"] = {
        **config["instruments"]["DEMO"], "candles": "other.csv", "favorite": False,
        "isin": "ZZ0000000009", "ticker": "OTHER", "name": "Other Instrument",
        "data_symbol": "OTHER",
    }
    config["initial_positions"] = {"DEMO": 1}
    config["initial_prices"] = {"DEMO": 10}
    scenario_path.write_text(json.dumps(config), encoding="utf-8")

    run_dir = run_agent_evaluation(
        scenario_path, runner=HoldRunner(), output_root=tmp_path / "runs",
        run_id="mixed-frequency", max_steps=1, every_n_bars=1, warmup_bars=0,
        max_budget_usd=0.1, min_turn_budget_usd=0.0,
    )
    metrics = read_agent_evaluation(run_dir)["metrics"]

    assert metrics["periods_per_year"] is None
    assert metrics["annualized_volatility_pct"] is None
    assert "mixed intervals" in metrics["risk_metrics_note"]


def csv_rows(path: Path):
    import csv

    with path.open(encoding="utf-8", newline="") as handle:
        yield from csv.DictReader(handle)
