"""The operational CLI exposes graph-free commands and clear retired routes."""

import re
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from cli.exec_commands import exec_app
from cli.operator_main import app


@pytest.mark.unit
def test_root_help_lists_operational_command_groups():
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    assert all(name in result.output for name in ("exec", "sim", "traderepublic", "doctor"))


@pytest.mark.unit
def test_exec_help_has_deterministic_routes_and_no_graph_routes():
    result = CliRunner().invoke(app, ["exec", "--help"])
    assert result.exit_code == 0, result.output
    assert all(name in result.output for name in (
        "mandate", "schedule", "daemon", "evaluate", "shadow-ledger",
    ))
    route_names = {
        *(command.name for command in exec_app.registered_commands),
        *(group.name for group in exec_app.registered_groups),
    }
    assert not {"run", "reflect", "backtest"} & route_names


@pytest.mark.unit
def test_cli_module_help_works_in_a_fresh_process():
    result = subprocess.run(
        [sys.executable, "-m", "cli.main", "--help"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert "traderepublic" in plain and "sim" in plain
