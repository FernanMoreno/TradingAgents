"""`tradingagents exec` commands: kill switch, audit, and refusal paths of `run`."""

import time
from datetime import datetime, timezone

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
def test_policy_show_defaults_to_manual(home):
    result = runner.invoke(exec_app, ["policy", "show"])
    assert result.exit_code == 0 and "mode: manual" in result.output


@pytest.mark.unit
def test_policy_set_validates_and_persists(home):
    assert runner.invoke(exec_app, ["policy", "set", "mode=rules", "max_auto_notional=750"]).exit_code == 0
    shown = runner.invoke(exec_app, ["policy", "show"]).output
    assert "mode: rules" in shown and "max_auto_notional: 750" in shown
    assert runner.invoke(exec_app, ["policy", "set", "telegram.allowed_chat_ids=[42]"]).exit_code == 0
    assert "- 42" in runner.invoke(exec_app, ["policy", "show"]).output


@pytest.mark.unit
def test_policy_set_rejects_invalid_values(home):
    result = runner.invoke(exec_app, ["policy", "set", "mode=yolo"])
    assert result.exit_code == 2
    assert "mode: manual" in runner.invoke(exec_app, ["policy", "show"]).output


@pytest.mark.unit
def test_mandate_requires_owner_confirmation_and_supports_revoke(home, tmp_path):
    import json

    mandate_file = tmp_path / "mandate.json"
    mandate_file.write_text(json.dumps({
        "mandate_id": "mandate-cli-1", "environment": "paper", "account_scope": "paper-a",
        "universe": [{"isin": "US0378331005", "exchange_id": "XNAS", "currency": "USD"}],
        "tier": "stage", "max_orders_per_session": 2, "max_notional_per_session": 500,
        "valid_from": "2026-12-01T00:00:00Z", "valid_until": "2027-01-01T00:00:00Z",
        "max_wait_seconds": 20, "max_session_minutes": 60,
    }), encoding="utf-8")

    refused = runner.invoke(exec_app, ["mandate", "set", str(mandate_file)])
    assert refused.exit_code == 2
    armed = runner.invoke(
        exec_app, ["mandate", "set", str(mandate_file), "--confirm-owner"],
    )
    assert armed.exit_code == 0, armed.output
    shown = runner.invoke(exec_app, ["mandate", "show", "mandate-cli-1"])
    assert shown.exit_code == 0 and '"state": "active"' in shown.output
    assert runner.invoke(
        exec_app, ["mandate", "revoke", "mandate-cli-1", "--confirm-owner"],
    ).exit_code == 0
    revoked = runner.invoke(exec_app, ["mandate", "show", "mandate-cli-1"])
    assert '"state": "revoked"' in revoked.output


@pytest.mark.unit
def test_shadow_ledger_command_labels_simulated_fills(home):
    from tradingagents.execution.broker.traderepublic.shadow import ShadowTradeRepublicBroker
    from tradingagents.execution.models import MarketClock, OrderIntent, OrderSide

    class MarketData:
        def clock(self, exchange_id):
            return MarketClock(is_open=True)

    store = ExecutionStore(home / "state.db")
    broker = ShadowTradeRepublicBroker(
        store=store, account_key="shadow:cli",
        initial_cash=1000, currency="EUR", market_data=MarketData(),
    )
    broker.on_quote(
        isin="US0378331005", exchange_id="LSX", currency="EUR",
        bid=99, ask=100, last=100, observed_at=time.time(),
        market_open=True,
    )
    intent = OrderIntent(
        intent_id="intent-ledger", client_order_id="client-ledger", run_id="run-ledger",
        ticker="AAPL", instrument_isin="US0378331005", exchange_id="LSX",
        instrument_currency="EUR", trade_date="2026-12-15", side=OrderSide.BUY,
        qty=1, order_type="market", limit_price=120, reference_price=100,
        rating="Buy", sizing_source="table", mode="paper", decision_id="decision-ledger",
    )
    as_of = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    store.append_decision_record("account", broker.account_key, "paper", {
        "decision_id": "decision-ledger", "as_of": as_of, "created_at": as_of,
        "instruments": [{"isin": "US0378331005", "exchange_id": "LSX"}],
        "action": "buy", "thesis_summary": "Buy while the evidence remains current.",
        "evidence_refs": [], "source_fingerprint": "fixture-context",
    })
    broker.submit_market(intent)

    result = runner.invoke(exec_app, ["shadow-ledger", "--account", "shadow:cli"])

    assert result.exit_code == 0, result.output
    assert '"environment": "shadow"' in result.output
    assert '"evidence_class": "simulated_execution"' in result.output
    stored = runner.invoke(exec_app, ["shadow-results", "--account", "shadow:cli"])
    assert stored.exit_code == 0, stored.output
    assert '"execution_status": "filled"' in stored.output


def _queue_one(home):
    from tradingagents.execution.models import IntentState, OrderIntent, OrderSide
    store = ExecutionStore(home / "state.db")
    store.insert_intent(OrderIntent(
        intent_id="abc", client_order_id="ta-abc", run_id="r", ticker="AAPL", trade_date="2026-09-28",
        side=OrderSide.BUY, qty=5, limit_price=101.0, reference_price=100.0, rating="Buy",
        sizing_source="table", mode="paper", state=IntentState.PENDING_APPROVAL, nonce="n",
        expires_at=2e9))
    return store


@pytest.mark.unit
def test_queue_list_approve_reject(home):
    from tradingagents.execution.models import IntentState
    store = _queue_one(home)
    listed = runner.invoke(exec_app, ["queue", "list"]).output
    assert "abc" in listed and "AAPL" in listed
    assert runner.invoke(exec_app, ["queue", "approve", "abc"]).exit_code == 0
    assert store.get_intent("abc").state == IntentState.APPROVED
    assert runner.invoke(exec_app, ["queue", "reject", "abc"]).exit_code == 1  # already decided


@pytest.mark.unit
def test_daemon_once_processes_the_queue_without_telegram(home, monkeypatch):
    import cli.exec_commands as ec
    from tradingagents.execution.broker.fake import FakeBroker
    from tradingagents.execution.models import IntentState

    (home / "execution.yaml").write_text(
        "limits: {allocated_capital: 10000, max_position_pct: 10, max_concentration_pct: 25,"
        " max_daily_loss_pct: 2, max_orders_per_day: 5, price_band_pct: 1,"
        " max_consecutive_failures: 3}\nuniverse: [AAPL]\nsizing_mode: table\n"
        "rating_weights: {Buy: 1.0}\n", encoding="utf-8")
    store = _queue_one(home)
    store.decide("abc", "approve", channel="cli", actor="me")
    broker = FakeBroker(cash=10000.0, equity=10000.0, mode="paper")
    monkeypatch.setattr(ec, "_broker", lambda live=False: broker)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    result = runner.invoke(exec_app, ["daemon", "--once"])
    assert result.exit_code == 0, result.output
    assert store.get_intent("abc").state == IntentState.SUBMITTED


@pytest.mark.unit
def test_daemon_retires_graph_reanalysis_but_keeps_watch_and_queue(home, monkeypatch):
    import cli.exec_commands as ec
    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.broker.fake import FakeBroker

    (home / "execution.yaml").write_text(
        _EXEC_YAML + "watch:\n  enabled: true\n  max_quote_age_seconds: 30\n"
        "  provider_timeout_seconds: 2\n  failure_notification_threshold: 1\n"
        "  event_reanalysis:\n    enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ec, "_broker", lambda live=False: FakeBroker(cash=10000, equity=10000))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    result = runner.invoke(exec_app, ["daemon", "--once"])

    assert result.exit_code == 0, result.output
    assert "scoped MCP review events" in result.output
    events = AuditLog(ExecutionStore(home / "state.db")).events()
    retirement = [event for event in events if event["type"] == "legacy_event_reanalysis_migrated"]
    assert len(retirement) == 1
    assert retirement[0]["payload"]["reason"] == "graph_retired"
    assert "tr_wait_for_trigger" in retirement[0]["payload"]["remediation"]


_EXEC_YAML = (
    "limits: {allocated_capital: 10000, max_position_pct: 10, max_concentration_pct: 25,"
    " max_daily_loss_pct: 2, max_orders_per_day: 5, price_band_pct: 1,"
    " max_consecutive_failures: 3}\nuniverse: [AAPL, MSFT]\nsizing_mode: table\n"
    "rating_weights: {Buy: 1.0}\n"
)


@pytest.mark.unit
def test_internal_graph_commands_are_removed(home):
    command_names = {command.name for command in exec_app.registered_commands}
    assert "run" not in command_names
    assert "reflect" not in command_names


@pytest.mark.unit
def test_removed_graph_command_returns_unknown_command(home):
    result = runner.invoke(exec_app, ["run", "--universe"])
    assert result.exit_code == 2
    assert "No such command 'run'" in result.output
