"""`tradingagents exec` commands: kill switch, audit, and refusal paths of `run`."""

import pytest
from typer.testing import CliRunner

from cli.exec_commands import exec_app
from tradingagents.execution.store import ExecutionStore

runner = CliRunner()


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    monkeypatch.delenv("TRADINGAGENTS_EXEC_MODE", raising=False)
    return tmp_path


@pytest.mark.unit
def test_kill_switch_on_status_off(home):
    assert runner.invoke(exec_app, ["kill", "on", "--reason", "maintenance"]).exit_code == 0
    status = runner.invoke(exec_app, ["kill", "status"])
    assert "ACTIVE" in status.output and "maintenance" in status.output
    assert ExecutionStore(home / "state.db").kill_switch().active
    assert runner.invoke(exec_app, ["kill", "off", "--yes"]).exit_code == 0
    assert "inactive" in runner.invoke(exec_app, ["kill", "status"]).output


@pytest.mark.unit
def test_kill_off_requires_confirmation(home):
    runner.invoke(exec_app, ["kill", "on", "--reason", "x"])
    result = runner.invoke(exec_app, ["kill", "off"], input="n\n")
    assert result.exit_code != 0
    assert ExecutionStore(home / "state.db").kill_switch().active


@pytest.mark.unit
def test_audit_verify_on_empty_ledger(home):
    result = runner.invoke(exec_app, ["audit", "verify"])
    assert result.exit_code == 0 and "intact" in result.output


@pytest.mark.unit
def test_run_without_config_exits_with_code_3(home):
    result = runner.invoke(exec_app, ["run", "--tickers", "AAPL"])
    assert result.exit_code == 3


@pytest.mark.unit
def test_run_refuses_live_mode(home, monkeypatch):
    (home / "execution.yaml").write_text("x: 1\n", encoding="utf-8")
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "live")
    result = runner.invoke(exec_app, ["run", "--tickers", "AAPL"])
    assert result.exit_code == 3 and "paper" in result.output
