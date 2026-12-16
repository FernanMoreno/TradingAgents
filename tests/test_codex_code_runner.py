"""Codex CLI adapter contract tests for blind historical evaluations."""

import json
from subprocess import CompletedProcess

import pytest
import tomllib


def _event(item):
    return json.dumps({"type": "item.completed", "item": item})


def _codex_stream(*items, usage=None):
    events = [_event(item) for item in items]
    if usage is not None:
        events.append(json.dumps({"type": "turn.completed", "usage": usage}))
    return "\n".join(events) + "\n"


def _mcp_call(*, server="tradingagents-traderepublic-simulation", tool="tr_watchlists"):
    return {
        "id": "mcp-1", "type": "mcp_tool_call", "server": server, "tool": tool,
        "arguments": {}, "status": "completed",
        "result": {"content": [{"type": "text", "text": "PRIVATE TOOL RESULT"}],
                   "structured_content": {"favorites": ["ASML", "SAP"]}},
    }


def _message(text="Hay dos favoritos."):
    return {"id": "message-1", "type": "agent_message", "phase": "final_answer", "text": text}


def _patch_run(monkeypatch, module, fake_run):
    from tradingagents.evaluation.process_stream import JsonlProcessOutcome

    def stream(command, *, on_line, timeout_seconds, **kwargs):
        completed = fake_run(
            command, text=True, capture_output=True, timeout=timeout_seconds, check=False, **kwargs
        )
        for line in completed.stdout.splitlines(keepends=True):
            on_line(line)
        return JsonlProcessOutcome(completed.returncode, 0.01)

    monkeypatch.setattr(module, "stream_jsonl_process", stream)


def test_codex_runner_parses_mcp_response_and_token_usage(tmp_path, monkeypatch):
    import tradingagents.evaluation.codex_code_runner as codex_runner

    stdout = _codex_stream(
        _mcp_call(), _message(),
        usage={"input_tokens": 35000, "cached_input_tokens": 22000,
               "cache_write_input_tokens": 0, "output_tokens": 300,
               "reasoning_output_tokens": 180},
    )
    monkeypatch.setattr(codex_runner.shutil, "which", lambda _name: "/usr/bin/codex")
    _patch_run(monkeypatch, codex_runner,
               lambda command, **_kwargs: CompletedProcess(command, 0, stdout, ""))

    result = codex_runner.CodexCodeRunner().run(
        "Review the account.", scenario_path=tmp_path / "scenario.json",
        as_of="2024-06-03T00:00:00Z", portfolio_state={"cash": "10000"},
        order_log_path=tmp_path / "orders.json",
        decision_journal_path=tmp_path / "decisions.json", workdir=tmp_path / "step",
        model="gpt-6-luna", effort="high", max_budget_usd=None,
    )

    assert result["response"] == "Hay dos favoritos."
    assert result["turn_status"] == "completed"
    assert result["cost_usd"] is None
    assert result["cost_reported"] is False
    assert result["usage"] == {
        "input_tokens": 35000, "cached_input_tokens": 22000,
        "cache_write_input_tokens": 0, "output_tokens": 300,
        "reasoning_output_tokens": 180,
    }
    assert result["tool_calls"][0]["name"] == "mcp__tradingagents-traderepublic-simulation__tr_watchlists"
    assert "PRIVATE TOOL RESULT" not in repr(result)


def test_codex_runner_streams_safe_tool_progress_and_records_elapsed_time(tmp_path, monkeypatch):
    import tradingagents.evaluation.codex_code_runner as codex_runner

    call = _mcp_call(tool="tr_research_bundle")
    stream = "\n".join([
        json.dumps({"type": "item.started", "item": call}),
        _event(call),
        _event(_message()),
    ]) + "\n"
    _patch_run(monkeypatch, codex_runner,
               lambda command, **_kwargs: CompletedProcess(command, 0, stream, ""))
    monkeypatch.setattr(codex_runner.shutil, "which", lambda _name: "/usr/bin/codex")
    events = []

    result = codex_runner.CodexCodeRunner().run(
        "Review the account.", scenario_path=tmp_path / "scenario.json",
        as_of="2024-06-03T00:00:00Z", portfolio_state={"cash": "10000"},
        order_log_path=tmp_path / "orders.json",
        decision_journal_path=tmp_path / "decisions.json", workdir=tmp_path / "step",
        model="gpt-6-luna", effort="high", max_budget_usd=None,
        progress_callback=events.append,
    )

    assert [event["type"] for event in events] == ["tool_started", "tool_completed"]
    assert events[-1]["tool"] == "mcp__tradingagents-traderepublic-simulation__tr_research_bundle"
    assert events[-1]["status"] == "completed"
    assert result["tool_calls"][0]["duration_seconds"] >= 0
    assert "PRIVATE TOOL RESULT" not in repr(events)


def test_codex_runner_is_ephemeral_and_exposes_only_simulation_mcp(tmp_path, monkeypatch):
    import tradingagents.evaluation.codex_code_runner as codex_runner

    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured.update(kwargs)
        return CompletedProcess(command, 0, _codex_stream(_message(), usage={
            "input_tokens": 30, "cached_input_tokens": 0, "cache_write_input_tokens": 0,
            "output_tokens": 5, "reasoning_output_tokens": 0,
        }), "")

    monkeypatch.setattr(codex_runner.shutil, "which", lambda _name: "/usr/bin/codex")
    _patch_run(monkeypatch, codex_runner, fake_run)
    CodexCodeRunner = codex_runner.CodexCodeRunner

    CodexCodeRunner().run(
        "Review the account.", scenario_path=tmp_path / "scenario.json",
        as_of="2024-06-03T00:00:00Z", portfolio_state={"cash": "10000"},
        order_log_path=tmp_path / "orders.json",
        decision_journal_path=tmp_path / "decisions.json", workdir=tmp_path / "step",
        model="gpt-6-luna", effort="high", max_budget_usd=None,
    )

    command = captured["command"]
    assert "--ephemeral" in command
    assert "--model" in command and command[command.index("--model") + 1] == "gpt-6-luna"
    assert "--enable" in command and command[command.index("--enable") + 1] == "code_mode_host"
    assert "--disable" in command
    assert "shell_tool" in command
    assert "unified_exec" in command
    assert "--max-budget-usd" not in command
    assert "--no-session-persistence" not in command
    settings = [command[index + 1] for index, value in enumerate(command[:-1]) if value == "--config"]
    assert 'web_search="disabled"' in settings
    assignment = next(arg for arg in command if arg.startswith("mcp_servers.tradingagents-traderepublic-simulation="))
    server = tomllib.loads(assignment)["mcp_servers"]["tradingagents-traderepublic-simulation"]
    assert server["required"] is True
    assert server["default_tools_approval_mode"] == "auto"
    assert server["tools"]["tr_record_decision"]["approval_mode"] == "approve"
    assert server["tools"]["tr_request_order"]["approval_mode"] == "approve"
    assert server["tools"]["tr_request_cancel_order"]["approval_mode"] == "approve"
    assert server["enabled_tools"] == list(codex_runner._TOOL_NAMES)
    assert "tradingagents.traderepublic_sim_mcp_server" in server["args"]
    assert "--blind" in server["args"]
    assert "--defer-fills" in server["args"]
    assert captured["cwd"] == (tmp_path / "step").resolve()
    assert captured["env"].get("TRADE_REPUBLIC_PHONE") is None


@pytest.mark.parametrize("item", [
    {"id": "exec-1", "type": "command_execution", "command": "cat ~/.codex/auth.json"},
    {"id": "browser-1", "type": "web_search", "query": "live stock news"},
    {"id": "file-1", "type": "file_change", "changes": [], "status": "completed"},
])
def test_codex_runner_rejects_non_mcp_actions(tmp_path, monkeypatch, item):
    import tradingagents.evaluation.codex_code_runner as codex_runner

    monkeypatch.setattr(codex_runner.shutil, "which", lambda _name: "/usr/bin/codex")
    _patch_run(monkeypatch, codex_runner,
               lambda command, **_kwargs: CompletedProcess(
                   command, 0, _codex_stream(item, _message()), ""
               ))

    with pytest.raises(codex_runner.CodexRunnerError, match="unexpected tool event"):
        codex_runner.CodexCodeRunner().run(
            "Review the account.", scenario_path=tmp_path / "scenario.json",
            as_of="2024-06-03T00:00:00Z", portfolio_state={"cash": "10000"},
            order_log_path=tmp_path / "orders.json",
            decision_journal_path=tmp_path / "decisions.json", workdir=tmp_path / "step",
            model="gpt-6-luna", effort="high", max_budget_usd=None,
        )


def test_codex_runner_reports_only_the_safe_type_for_unsupported_items(tmp_path, monkeypatch):
    import tradingagents.evaluation.codex_code_runner as codex_runner

    diagnostic_item = {
        "id": "collab-1", "type": "collab_tool_call", "prompt": "PRIVATE COLLAB PROMPT"
    }
    monkeypatch.setattr(codex_runner.shutil, "which", lambda _name: "/usr/bin/codex")
    _patch_run(monkeypatch, codex_runner,
               lambda command, **_kwargs: CompletedProcess(
                   command, 0, _codex_stream(diagnostic_item, _message()), ""
               ))

    with pytest.raises(codex_runner.CodexRunnerError, match="collab_tool_call") as exc_info:
        codex_runner.CodexCodeRunner().run(
            "Review the account.", scenario_path=tmp_path / "scenario.json",
            as_of="2024-06-03T00:00:00Z", portfolio_state={"cash": "10000"},
            order_log_path=tmp_path / "orders.json",
            decision_journal_path=tmp_path / "decisions.json", workdir=tmp_path / "step",
            model="gpt-6-luna", effort="high", max_budget_usd=None,
        )

    assert "PRIVATE COLLAB PROMPT" not in str(exc_info.value)


def test_codex_runner_ignores_reasoning_and_todo_metadata():
    import tradingagents.evaluation.codex_code_runner as codex_runner

    stream = _codex_stream(
        {"id": "reasoning-1", "type": "reasoning", "text": "PRIVATE MODEL REASONING"},
        {"id": "todo-1", "type": "todo_list", "items": [
            {"text": "PRIVATE MODEL PLAN", "completed": False}
        ]},
        _mcp_call(),
        _message(),
    )

    result = codex_runner._summarize_stream(stream)

    assert result["response"] == "Hay dos favoritos."
    assert len(result["tool_calls"]) == 1
    assert "PRIVATE MODEL REASONING" not in repr(result)
    assert "PRIVATE MODEL PLAN" not in repr(result)


def test_codex_runner_rejects_malformed_jsonl_without_echoing_its_contents():
    import tradingagents.evaluation.codex_code_runner as codex_runner

    with pytest.raises(codex_runner.CodexRunnerError, match="invalid JSONL") as exc_info:
        codex_runner._summarize_stream('{"type":"private event"}\nPRIVATE MALFORMED CONTENT\n')

    assert "PRIVATE MALFORMED CONTENT" not in str(exc_info.value)


@pytest.mark.parametrize(
    "item",
    [
        {"id": "other-server", "type": "mcp_tool_call", "server": "gmail",
         "tool": "search", "arguments": {}, "status": "completed"},
        {"id": "other-tool", "type": "mcp_tool_call", "server": "tradingagents-traderepublic-simulation",
         "tool": "tr_live_order", "arguments": {}, "status": "completed"},
    ],
)
def test_codex_runner_rejects_non_allowlisted_mcp_calls(tmp_path, monkeypatch, item):
    import tradingagents.evaluation.codex_code_runner as codex_runner

    monkeypatch.setattr(codex_runner.shutil, "which", lambda _name: "/usr/bin/codex")
    _patch_run(monkeypatch, codex_runner,
               lambda command, **_kwargs: CompletedProcess(
                   command, 0, _codex_stream(item, _message()), ""
               ))

    with pytest.raises(codex_runner.CodexRunnerError, match="unexpected tool event"):
        codex_runner.CodexCodeRunner().run(
            "Review the account.", scenario_path=tmp_path / "scenario.json",
            as_of="2024-06-03T00:00:00Z", portfolio_state={"cash": "10000"},
            order_log_path=tmp_path / "orders.json",
            decision_journal_path=tmp_path / "decisions.json", workdir=tmp_path / "step",
            model="gpt-6-luna", effort="high", max_budget_usd=None,
        )


def test_codex_runner_records_failed_mcp_call_without_exposing_result(tmp_path, monkeypatch):
    import tradingagents.evaluation.codex_code_runner as codex_runner

    failed_call = _mcp_call(tool="tr_research_bundle")
    failed_call["status"] = "failed"
    failed_call["result"] = {"content": [{"type": "text", "text": "PRIVATE FAILURE DETAIL"}]}
    monkeypatch.setattr(codex_runner.shutil, "which", lambda _name: "/usr/bin/codex")
    _patch_run(monkeypatch, codex_runner,
               lambda command, **_kwargs: CompletedProcess(
                   command, 0, _codex_stream(failed_call, _message()), ""
               ))

    result = codex_runner.CodexCodeRunner().run(
        "Review the account.", scenario_path=tmp_path / "scenario.json",
        as_of="2024-06-03T00:00:00Z", portfolio_state={"cash": "10000"},
        order_log_path=tmp_path / "orders.json",
        decision_journal_path=tmp_path / "decisions.json", workdir=tmp_path / "step",
        model="gpt-6-luna", effort="high", max_budget_usd=None,
    )

    assert result["response"] == "Hay dos favoritos."
    assert result["tool_calls"][0]["name"] == "mcp__tradingagents-traderepublic-simulation__tr_research_bundle"
    assert result["tool_calls"][0]["status"] == "failed"
    assert "PRIVATE FAILURE DETAIL" not in repr(result)
