"""Audit integrity stays ahead of external data loading."""

import pytest

from cli import exec_commands as ec
from tests.test_paper_evaluation import _config
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.config import ExecutionDisabled


def test_cli_refuses_corrupted_audit_before_price_loading(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    audit = AuditLog(ec._store())
    audit.append("equity", {"equity": 10000})
    with audit.store.connect() as connection:
        connection.execute("UPDATE audit SET payload_json = ?", ('{"equity": 20000}',))

    def no_price_call(symbol):
        pytest.fail("corrupted audit must be refused before loading prices")

    monkeypatch.setattr(ec, "_price_series", no_price_call)
    with pytest.raises(ExecutionDisabled, match="audit"):
        ec._evaluation_report(_config(go_live={
            "min_weeks": 0, "min_decisions": 0, "min_hit_rate_20d_pct": 0,
            "max_drawdown_pct": 100, "min_avg_excess_return_pct": -100,
            "max_inconsistency_pct": 100,
        }))
