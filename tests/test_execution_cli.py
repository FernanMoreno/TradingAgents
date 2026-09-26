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


_EXEC_YAML = (
    "limits: {allocated_capital: 10000, max_position_pct: 10, max_concentration_pct: 25,"
    " max_daily_loss_pct: 2, max_orders_per_day: 5, price_band_pct: 1,"
    " max_consecutive_failures: 3}\nuniverse: [AAPL, MSFT]\nsizing_mode: table\n"
    "rating_weights: {Buy: 1.0}\n"
)


@pytest.mark.unit
def test_run_needs_tickers_or_universe(home):
    (home / "execution.yaml").write_text(_EXEC_YAML, encoding="utf-8")
    result = runner.invoke(exec_app, ["run"])
    assert result.exit_code == 2 and "--universe" in result.output


@pytest.mark.unit
def test_skip_if_closed_exits_before_building_the_graph(home, monkeypatch):
    import cli.exec_commands as ec
    from tradingagents.execution.broker.fake import FakeBroker

    (home / "execution.yaml").write_text(_EXEC_YAML, encoding="utf-8")
    monkeypatch.setattr(ec, "_broker", lambda live=False: FakeBroker(cash=1.0, equity=1.0, market_open=False))

    def no_graph(*a, **k):
        raise AssertionError("graph must not be built when the market is closed")

    monkeypatch.setattr("tradingagents.graph.trading_graph.TradingAgentsGraph", no_graph)
    result = runner.invoke(exec_app, ["run", "--universe", "--skip-if-closed"])
    assert result.exit_code == 0, result.output
    assert "market closed" in result.output.lower()


@pytest.mark.unit
def test_run_without_config_exits_with_code_3(home):
    result = runner.invoke(exec_app, ["run", "--tickers", "AAPL"])
    assert result.exit_code == 3


@pytest.mark.unit
def test_run_refuses_an_unknown_mode(home, monkeypatch):
    (home / "execution.yaml").write_text(_EXEC_YAML, encoding="utf-8")
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "real")
    result = runner.invoke(exec_app, ["run", "--tickers", "AAPL"])
    assert result.exit_code == 3 and "paper or live" in result.output
