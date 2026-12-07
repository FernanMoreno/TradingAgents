"""The daemon schedules watch independently from queue and stop maintenance."""

from types import SimpleNamespace

from typer.testing import CliRunner

from cli.exec_commands import exec_app
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.store import ExecutionStore


def _config(*, interval=30, protection=None):
    config = ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10,
                   "max_concentration_pct": 25, "max_daily_loss_pct": 2,
                   "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL"], "sizing_mode": "table",
        "rating_weights": {"Buy": 1, "Overweight": 0.5, "Underweight": 0.5},
        "watch": {"enabled": True, "interval_seconds": interval,
                  "max_quote_age_seconds": 60, "provider_timeout_seconds": 3,
                  "failure_notification_threshold": 2},
    })
    return config.model_copy(update={"protection": protection})


def _wire_daemon(monkeypatch, tmp_path, config):
    import cli.exec_commands as commands

    store = ExecutionStore(tmp_path / "state.db")
    broker = FakeBroker(cash=10000, equity=10000)
    monkeypatch.setattr(commands, "load_execution_config", lambda path: config)
    monkeypatch.setattr(commands, "_live_mode", lambda cfg: False)
    monkeypatch.setattr(commands, "_store", lambda: store)
    monkeypatch.setattr(commands, "_policies", lambda: SimpleNamespace(
        current=lambda: None, last_error=None,
    ))
    monkeypatch.setattr(commands, "_telegram", lambda policy: (None, None))
    monkeypatch.setattr(commands, "_broker", lambda live: broker)
    return store, broker


def test_daemon_once_runs_one_watch_and_keeps_the_pending_queue_pass(monkeypatch, tmp_path):
    from tradingagents.execution import pending, watch

    config = _config(protection=None)
    store, _ = _wire_daemon(monkeypatch, tmp_path, config)
    watch_calls, queue_calls = [], []
    monkeypatch.setattr(watch, "run_watch_pass", lambda *args, **kwargs:
                        watch_calls.append(kwargs) or SimpleNamespace(status="ok"))
    monkeypatch.setattr(pending, "process_pending", lambda *args, **kwargs:
                        queue_calls.append(kwargs) or [])

    result = CliRunner().invoke(exec_app, ["daemon", "--once"])

    assert result.exit_code == 0
    assert len(watch_calls) == 1
    assert len(queue_calls) == 1
    assert queue_calls[0]["maintain"] is True
    assert queue_calls[0]["deadline"] is not None
    assert store.path.exists()


def test_watch_deadline_runs_independently_of_queue_and_protection(monkeypatch, tmp_path):
    import time

    from tradingagents.execution import pending, runner, watch

    clock = SimpleNamespace(value=0.0)
    watch_times, protection_times, queue_times = [], [], []
    stop_at = 135.0

    class StopDaemon(Exception):
        pass

    def sleep(seconds):
        clock.value += seconds
        if clock.value >= stop_at:
            raise StopDaemon

    monkeypatch.setattr(time, "monotonic", lambda: clock.value)
    monkeypatch.setattr(time, "sleep", sleep)
    config = _config(interval=30, protection=SimpleNamespace(
        enabled=True, pass_interval_seconds=60,
    ))
    _wire_daemon(monkeypatch, tmp_path, config)
    monkeypatch.setattr(watch, "run_watch_pass", lambda *args, **kwargs:
                        watch_times.append(clock.value) or SimpleNamespace(status="ok"))
    monkeypatch.setattr(runner, "_maintain_protection", lambda *args, **kwargs:
                        protection_times.append(clock.value))

    def process_queue(*args, **kwargs):
        queue_times.append(clock.value)
        assert kwargs["maintain"] is False
        assert kwargs["deadline"] is not None
        return []

    monkeypatch.setattr(pending, "process_pending", process_queue)
    result = CliRunner().invoke(exec_app, ["daemon", "--interval", "15"])

    assert isinstance(result.exception, StopDaemon)
    assert watch_times == [0, 30, 60, 90, 120]
    assert protection_times == [0, 60, 120]
    assert queue_times == [0, 15, 30, 45, 60, 75, 90, 105, 120]
