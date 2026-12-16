import json

import pytest

from tradingagents.evaluation import opencode_code_runner as runner_module
from tradingagents.evaluation.opencode_code_runner import OpenCodeRunner, OpenCodeRunnerError


def _event(event_type, **fields):
    return json.dumps({"type": event_type, **fields})


def test_opencode_parser_accepts_only_simulation_mcp_and_summarizes_results():
    parser = runner_module._OpenCodeStreamParser()
    parser.consume(_event("step_start", sessionID="ses-fixture", part={"type": "step-start"}))
    parser.consume(_event("tool_use", sessionID="ses-fixture", part={
        "tool": "tradingagents-traderepublic-simulation_tr_account_snapshot",
        "callID": "call-1",
        "state": {
            "status": "completed",
            "input": {},
            "output": {"account": "secret-marker"},
            "time": {"start": 1000, "end": 1250},
        },
    }))
    parser.consume(_event("text", sessionID="ses-fixture", part={"text": "Hold cash."}))
    parser.consume(_event("step_finish", part={
        "tokens": {"input": 10, "output": 5, "reasoning": 2, "cache": {"read": 3}},
        "cost": 0.01,
    }))

    result = parser.result()
    assert result["response"] == "Hold cash."
    assert result["session_id"] == "ses-fixture"
    assert result["usage"]["input_tokens"] == 10
    assert result["usage"]["cached_input_tokens"] == 3
    assert result["cost_usd"] == 0.01
    assert result["tool_calls"][0]["name"].endswith("__tr_account_snapshot")
    assert "secret-marker" not in json.dumps(result)


@pytest.mark.parametrize("tool", [
    "bash",
    "tradingagents-traderepublic_tr_request_order",
    "tradingagents-traderepublic-simulation_tr_unknown",
])
def test_opencode_parser_rejects_non_simulation_or_unknown_tools(tool):
    parser = runner_module._OpenCodeStreamParser()
    with pytest.raises(OpenCodeRunnerError, match="unexpected tool"):
        parser.consume(_event("tool_use", part={"tool": tool, "state": {"status": "completed"}}))


def test_opencode_runner_creates_isolated_simulation_config_and_parses_stream(tmp_path, monkeypatch):
    events = [
        _event("step_start", sessionID="ses-test", part={"type": "step-start"}),
        _event("tool_use", part={
            "tool": "tradingagents-traderepublic-simulation_tr_record_decision",
            "state": {"status": "completed", "input": {"thesis_summary": "hold"}, "output": {"ok": True}},
        }),
        _event("text", part={"text": "Decision recorded."}),
        _event("step_finish", part={"tokens": {"input": 1, "output": 2, "reasoning": 0, "cache": {}}}),
    ]
    captured = {}

    monkeypatch.setattr(runner_module.shutil, "which", lambda _name: "/usr/bin/opencode")

    def fake_stream(command, *, cwd, env, timeout_seconds, on_line, on_heartbeat):
        captured.update(command=command, cwd=cwd, env=env, timeout=timeout_seconds)
        for event in events:
            on_line(event)
        return type("Outcome", (), {"returncode": 0, "duration_seconds": 1.25})()

    monkeypatch.setattr(runner_module, "stream_jsonl_process", fake_stream)
    result = OpenCodeRunner(timeout_seconds=20).run(
        "Review account",
        scenario_path="scenario.json",
        as_of="2026-01-02T10:00:00Z",
        portfolio_state={"cash": 10},
        order_log_path=tmp_path / "orders.json",
        decision_journal_path=tmp_path / "decisions.json",
        workdir=tmp_path / "run",
        model="openai/test-model",
    )

    assert result["turn_status"] == "completed"
    assert result["response"] == "Decision recorded."
    assert result["tool_calls"][0]["name"].endswith("__tr_record_decision")
    assert captured["command"][:4] == ["/usr/bin/opencode", "run", "--format", "json"]
    assert captured["cwd"] == (tmp_path / "run").resolve()
    assert captured["env"]["HOME"] == str((tmp_path / "run" / ".home").resolve())
    assert captured["env"]["XDG_CONFIG_HOME"] == str((tmp_path / "run" / ".xdg-config").resolve())
    config = json.loads((tmp_path / "run" / "opencode.json").read_text())
    servers = config["mcp"]["servers"]
    assert set(servers) == {"tradingagents-traderepublic-simulation"}
    assert "tradingagents.traderepublic_sim_mcp_server" in servers[
        "tradingagents-traderepublic-simulation"
    ]["command"]
    assert "TRADINGAGENTS_TR_PHONE" not in captured["env"]


def test_opencode_runner_drops_inherited_opencode_overrides_and_live_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_module.shutil, "which", lambda _name: "/usr/bin/opencode")
    monkeypatch.setenv("OPENCODE_CONFIG", "/tmp/operator-config.json")
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"mcp":{"servers":{"live":{}}}}')
    monkeypatch.setenv("TRADINGAGENTS_TR_PASSWORD", "live-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "model-key")
    captured = {}

    def fake_stream(_command, *, cwd, env, timeout_seconds, on_line, on_heartbeat):
        captured.update(env=env)
        on_line(_event("text", part={"text": "Hold."}))
        return type("Outcome", (), {"returncode": 0, "duration_seconds": 1.0})()

    monkeypatch.setattr(runner_module, "stream_jsonl_process", fake_stream)
    OpenCodeRunner().run(
        "Review", scenario_path="scenario.json", as_of="2026-01-02T10:00:00Z",
        portfolio_state={}, order_log_path=tmp_path / "orders",
        decision_journal_path=tmp_path / "journal", workdir=tmp_path / "run",
        model="openai/test-model",
    )

    assert not any(key.startswith("OPENCODE_") for key in captured["env"])
    assert "TRADINGAGENTS_TR_PASSWORD" not in captured["env"]
    assert captured["env"]["OPENAI_API_KEY"] == "model-key"


def test_opencode_runner_rejects_cost_ceiling_it_cannot_enforce(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_module.shutil, "which", lambda _name: "/usr/bin/opencode")
    with pytest.raises(OpenCodeRunnerError, match="does not enforce"):
        OpenCodeRunner().run(
            "prompt", scenario_path="scenario.json", as_of="2026-01-02T10:00:00Z",
            portfolio_state={}, order_log_path=tmp_path / "orders",
            decision_journal_path=tmp_path / "journal", workdir=tmp_path / "run",
            max_budget_usd=1.0,
        )
