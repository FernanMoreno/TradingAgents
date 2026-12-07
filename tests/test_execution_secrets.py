"""Secrets never reach the audit ledger, CLI output or notifications."""

import pytest
from typer.testing import CliRunner

from cli.exec_commands import exec_app
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.store import ExecutionStore

SECRETS = {
    "TRADINGAGENTS_TR_PHONE": "+491234567890",
    "TRADINGAGENTS_TR_PIN": "PIN-LEAK-CHECK-9087",
    "TRADINGAGENTS_TR_OTP": "OTP-LEAK-CHECK-128934",
    "TRADINGAGENTS_TR_SESSION_COOKIE": "SESSION-LEAK-CHECK-0123456789",
    "TELEGRAM_BOT_TOKEN": "999999:LEAK-CHECK-TOKEN",
}


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    return tmp_path


@pytest.mark.unit
def test_cli_commands_never_print_or_audit_secrets(home):
    runner = CliRunner()
    outputs = [
        runner.invoke(exec_app, ["kill", "on", "--reason", "leak check"]).output,
        runner.invoke(exec_app, ["kill", "off", "--yes"]).output,
        runner.invoke(exec_app, ["policy", "set", "mode=rules"]).output,
        runner.invoke(exec_app, ["policy", "show"]).output,
        runner.invoke(exec_app, ["queue", "list"]).output,
        runner.invoke(exec_app, ["audit", "show"]).output,
    ]
    ledger = str(AuditLog(ExecutionStore(home / "state.db")).events())
    for secret in SECRETS.values():
        assert all(secret not in out for out in outputs)
        assert secret not in ledger
        assert secret not in (home / "approval_policy.yaml").read_text(encoding="utf-8")
