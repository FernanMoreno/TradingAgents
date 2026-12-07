"""Protective routing must never fall through to an ordinary limit order."""
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from cli.exec_commands import exec_app
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import BrokerSnapshot
from tradingagents.execution.pending import process_pending
from tradingagents.execution.store import ExecutionStore


def config():
    cfg = ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10,
                   "max_concentration_pct": 25, "max_daily_loss_pct": 2,
                   "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "sizing_mode": "table", "rating_weights": {"Buy": 1, "Overweight": 0.5, "Underweight": 0.5},
        "universe": ["AAPL"], "evidence": {"enabled": False},
        "vote_runs": 1, "vote_quorum": 1,
    })
    return cfg.model_copy(update={"protection": SimpleNamespace(
        enabled=True, max_loss_per_position_pct=5, pass_interval_seconds=5,
        confirmation_timeout_seconds=2, entry_expiry_minutes_before_close=5)})


def snapshot():
    return BrokerSnapshot(cash=10000, equity=10000, positions={}, position_values={},
                          open_orders=[], market_open=True, account_mode="paper",
                          account_key="test-account")


def buy(cfg):
    return build_intent({"rating": "Buy"}, None, "AAPL", "2026-09-30", "test", cfg,
                        snapshot(), 100)


@pytest.mark.unit
def test_enabled_buy_without_capability_cannot_pass_gate(tmp_path):
    cfg = config()
    store = ExecutionStore(tmp_path / "state.db")
    result = evaluate(buy(cfg), snapshot(), cfg, store)
    assert not result.ok and result.reason == "protection_capability_unsupported"


@pytest.mark.unit
def test_pending_runs_maintenance_even_when_empty_and_killed(tmp_path, monkeypatch):
    from tradingagents.execution import pending
    cfg = config()
    store = ExecutionStore(tmp_path / "state.db")
    store.activate_kill_switch("operator", activated_by="operator")
    seen = []
    monkeypatch.setattr(pending, "_maintain_protection", lambda *a, **kw: seen.append(kw), raising=False)
    process_pending(store, FakeBroker(cash=10000, equity=10000), cfg, AuditLog(store), now=123)
    assert seen and seen[0]["locked"] is True


@pytest.mark.unit
def test_protect_command_missing_policy_refuses_before_broker(tmp_path, monkeypatch):
    import cli.exec_commands as commands
    cfg = config().model_copy(update={"protection": None})
    monkeypatch.setattr(commands, "load_execution_config", lambda *a: cfg)
    monkeypatch.setattr(commands, "_broker", lambda *a: pytest.fail("broker created"))
    result = CliRunner().invoke(exec_app, ["protect", "--once"])
    assert result.exit_code == 3 and "protection_policy_required" in result.output


@pytest.mark.unit
def test_live_policy_guard_precedes_evaluation(monkeypatch):
    import cli.exec_commands as commands
    cfg = config().model_copy(update={"protection": None, "allow_live": True})
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "live")
    monkeypatch.setenv("TRADINGAGENTS_LIVE_CONFIRM", commands.LIVE_PHRASE)
    monkeypatch.setattr(commands, "_evaluation_report", lambda *a: pytest.fail("evaluation called"))
    with pytest.raises(Exception) as error:
        commands._live_mode(cfg)
    assert getattr(error.value, "exit_code", None) == 3


@pytest.mark.unit
def test_live_maintenance_does_not_require_entry_capability(monkeypatch, tmp_path):
    import cli.exec_commands as commands
    cfg = config().model_copy(update={"allow_live": True})
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "live")
    monkeypatch.setenv("TRADINGAGENTS_LIVE_CONFIRM", commands.LIVE_PHRASE)
    monkeypatch.setattr(commands, "load_execution_config", lambda *a: cfg)
    monkeypatch.setattr(commands, "_store", lambda: ExecutionStore(tmp_path / "state.db"))
    modes = []
    monkeypatch.setattr(commands, "_broker", lambda live: modes.append(live) or object())
    from tradingagents.execution import runner
    monkeypatch.setattr(runner, "_maintain_protection", lambda *a, **kw:
                        SimpleNamespace(actions=[], blocked=False))
    result = CliRunner().invoke(exec_app, ["protect", "--once"])
    assert result.exit_code == 0 and modes == [True]


@pytest.mark.unit
def test_qualified_native_buy_is_refused_without_expiry_lifecycle(tmp_path):
    from tradingagents.execution.models import IntentState, ProtectionCapabilities
    from tradingagents.execution.runner import _submit
    cfg = config()
    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(cash=10000, equity=10000, account_key="test-account",
                        capabilities=ProtectionCapabilities(position_stops=True, native_oto=True,
                                                            first_fill_protected=True))
    intent = buy(cfg)
    store.insert_intent(intent)
    result = _submit(intent, broker, store, AuditLog(store), config=cfg)
    assert result.state == IntentState.REJECTED_BY_GATE
    assert result.reason == "protection_entry_lifecycle_unsupported"
    assert broker.orders == {}
    assert store.orders_sent_on(intent.trade_date) == 0


@pytest.mark.unit
def test_known_managed_stop_refuses_sell_even_when_adapter_claims_atomic(tmp_path):
    from tradingagents.execution.models import ProtectionCapabilities
    cfg = config()
    store = ExecutionStore(tmp_path / "state.db")
    snap = snapshot().model_copy(update={"positions": {"AAPL": 4},
                                       "position_values": {"AAPL": 400}})
    intent = build_intent({"rating": "Sell"}, None, "AAPL", "2026-09-30", "sell", cfg, snap, 100)
    store.save_protection({"protection_id": "managed", "account_key": snap.account_key,
                           "mode": "paper", "ticker": "AAPL", "position_epoch": "epoch",
                           "generation": 1, "state": "active", "broker_order_id": "stop-1"})
    result = evaluate(intent, snap, cfg, store,
                      protection_capabilities=ProtectionCapabilities(atomic_protected_exit=True))
    assert not result.ok and result.reason == "protection_exit_capability_unsupported"
    assert store.get_protection("managed")["broker_order_id"] == "stop-1"


@pytest.mark.unit
def test_daemon_prioritizes_monotonic_maintenance_and_records_slow_queue(tmp_path, monkeypatch):
    import time

    import cli.exec_commands as commands
    from tradingagents.execution import pending, runner
    cfg = config()
    store = ExecutionStore(tmp_path / "state.db")
    clock = SimpleNamespace(value=0.0)
    order = []
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "paper")
    monkeypatch.setattr(commands, "load_execution_config", lambda *a: cfg)
    monkeypatch.setattr(commands, "_store", lambda: store)
    monkeypatch.setattr(commands, "_broker", lambda *a: object())
    monkeypatch.setattr(commands, "_policies", lambda: SimpleNamespace(current=lambda: None, last_error=None))
    monkeypatch.setattr(commands, "_telegram", lambda *a: (None, None))
    monkeypatch.setattr(time, "monotonic", lambda: clock.value)
    def maintain(*a, **kw):
        order.append(("protect", clock.value))
        if len([item for item in order if item[0] == "protect"]) == 2:
            raise KeyboardInterrupt
    def queue(*a, **kw):
        order.append(("queue", clock.value))
        assert kw["maintain"] is False and kw["deadline"] == 5
        clock.value += 7  # A broker operation exceeded its configured budget.
        return []
    monkeypatch.setattr(runner, "_maintain_protection", maintain)
    monkeypatch.setattr(pending, "process_pending", queue)
    monkeypatch.setattr(time, "sleep", lambda seconds: setattr(clock, "value", clock.value + seconds))
    result = CliRunner().invoke(exec_app, ["daemon", "--interval", "15"])
    assert result.exit_code != 0
    assert order == [("protect", 0), ("queue", 0), ("protect", 7)]
    late = [event for event in AuditLog(store).events() if event["type"] == "protection_pass_late"]
    assert late[0]["payload"]["lateness_seconds"] == 2


@pytest.mark.unit
def test_blocked_maintenance_cannot_be_erased_by_later_fresh_book(tmp_path, monkeypatch):
    from tradingagents.execution import runner
    from tradingagents.execution.models import IntentState, ProtectionCapabilities
    cfg = config()
    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(cash=10000, equity=10000, account_key="test-account",
                        capabilities=ProtectionCapabilities(position_stops=True, native_oto=True,
                                                            first_fill_protected=True))
    monkeypatch.setattr(runner, "_maintain_protection", lambda *a, **kw:
                        SimpleNamespace(blocked=True, reason="read_failed"))
    with store.execution_lock():
        result = runner._gate_and_send(buy(cfg), None, cfg, broker, store, AuditLog(store),
                                       None, None, lambda: 123, False)
    assert result.state == IntentState.REJECTED_BY_GATE and not broker.orders


@pytest.mark.unit
def test_first_fill_capability_cannot_approve_entry_without_remainder_expiry(tmp_path):
    from tradingagents.execution.models import ProtectionCapabilities
    cfg = config()
    store = ExecutionStore(tmp_path / "state.db")
    result = evaluate(buy(cfg), snapshot(), cfg, store,
                      protection_capabilities=ProtectionCapabilities(position_stops=True, native_oto=True,
                                                                    first_fill_protected=True))
    assert not result.ok and result.reason == "protection_entry_lifecycle_unsupported"
