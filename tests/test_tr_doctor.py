"""The operator doctor checks configuration without revealing session material."""

import json

import pytest

from cli.tr_doctor import inspect_clients, run_doctor
from scripts.render_tr_operator_profiles import render


@pytest.fixture
def project_root(tmp_path):
    render(tmp_path, "stage")
    return tmp_path


def _no_globals():
    return {"claude_code": None, "codex": None, "opencode": None}


def test_doctor_accepts_all_rendered_clients_and_reports_only_session_presence(project_root):
    results = inspect_clients(
        project_root, global_configs=_no_globals(), session_probe=lambda: True,
    )

    assert [item["client"] for item in results] == ["claude_code", "codex", "opencode"]
    assert all(item["status"] == "ok" and item["session_present"] is True for item in results)


def test_doctor_rejects_simulation_entry_point_and_bad_client_tier(project_root):
    registration_path = project_root / ".mcp.json"
    config = json.loads(registration_path.read_text(encoding="utf-8"))
    entry = config["mcpServers"]["tradingagents-traderepublic"]
    entry["args"][-1] = "tradingagents.traderepublic_sim_mcp_server"
    entry["env"]["TRADINGAGENTS_MCP_TIER"] = "admin"
    registration_path.write_text(json.dumps(config), encoding="utf-8")

    result = next(item for item in inspect_clients(
        project_root, global_configs=_no_globals(), session_probe=lambda: True,
    ) if item["client"] == "claude_code")

    assert result["status"] == "mismatch"
    assert any("tier" in error for error in result["mismatches"])
    assert any("live server" in error for error in result["mismatches"])


def test_doctor_rejects_permissions_outside_manifest(project_root):
    profile = project_root / ".opencode" / "agents" / "traderepublic_operator.md"
    profile.write_text(
        profile.read_text(encoding="utf-8").replace(
            "action: tradingagents-traderepublic_tr_account_snapshot",
            "action: bash",
        ),
        encoding="utf-8",
    )

    result = next(item for item in inspect_clients(
        project_root, global_configs=_no_globals(), session_probe=lambda: True,
    ) if item["client"] == "opencode")

    assert result["status"] == "mismatch"
    assert any("permissions" in error for error in result["mismatches"])


def test_doctor_fails_missing_session_without_leaking_environment_values(
    project_root, monkeypatch, capsys,
):
    secret = "TR-SESSION-DO-NOT-PRINT"
    monkeypatch.setenv("TRADINGAGENTS_TR_PHONE", secret)
    result = run_doctor(
        project_root, global_configs=_no_globals(), session_probe=lambda: False,
    )
    output = capsys.readouterr().out
    assert result == 1
    assert secret not in output
    assert "session_present=false" in output


def test_doctor_detects_global_alias_and_global_binary_override(project_root, tmp_path):
    global_file = tmp_path / "claude.json"
    global_file.write_text(json.dumps({
        "mcpServers": {
            "trade_republic": {"command": "uv", "args": []},
            "tradingagents-traderepublic": {
                "command": "/usr/local/bin/traderepublic-mcp", "args": [],
            },
        },
    }), encoding="utf-8")
    configs = {**_no_globals(), "claude_code": global_file}

    result = next(item for item in inspect_clients(
        project_root, global_configs=configs, session_probe=lambda: True,
    ) if item["client"] == "claude_code")

    assert result["status"] == "mismatch"
    assert any("global config" in error for error in result["mismatches"])


def test_doctor_names_missing_client_registration_without_showing_raw_error(project_root):
    (project_root / "opencode.json").unlink()

    result = next(item for item in inspect_clients(
        project_root, global_configs=_no_globals(), session_probe=lambda: True,
    ) if item["client"] == "opencode")

    assert result["status"] == "mismatch"
    assert any("opencode.json" in error for error in result["mismatches"])
