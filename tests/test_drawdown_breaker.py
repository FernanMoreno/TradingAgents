"""Peak drawdown circuit breaker: config, store peak, gate, operator reset, evaluation read path."""

import math
import threading

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from cli.exec_commands import exec_app
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.config import ExecutionConfig, HardLimits
from tradingagents.execution.evaluation import _known_daily_loss, _recorded_limits
from tradingagents.execution.gate import evaluate
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import BrokerSnapshot
from tradingagents.execution.store import ExecutionStore

LIMITS = {
    "allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
    "max_daily_loss_pct": 2, "max_orders_per_day": 50, "price_band_pct": 1,
    "max_consecutive_failures": 3,
}
GO_LIVE = {"min_weeks": 0.0, "min_decisions": 2, "min_hit_rate_20d_pct": 55,
           "max_drawdown_pct": 10, "min_avg_excess_return_pct": 0, "max_inconsistency_pct": 100}


def _config(limits=None, **overrides):
    data = {
        "limits": {**LIMITS, **(limits or {})}, "universe": ["AAPL", "MSFT"],
        "sizing_mode": "table",
        "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5},
        "evidence": {"enabled": False},
    }
    data.update(overrides)
    return ExecutionConfig.model_validate(data)


def _snap(equity=10000.0, **overrides):
    base = {"cash": 10000.0, "equity": equity, "day_pl": 0.0, "positions": {},
            "market_open": True, "account_mode": "paper", "open_orders": [],
            "account_key": "acct-1"}
    base.update(overrides)
    base.setdefault("position_values", {s: q * 100 for s, q in base["positions"].items()})
    return BrokerSnapshot(**base)


def _intent(rating, snap, config):
    return build_intent(decision={"rating": rating}, trader=None, ticker="AAPL",
                        trade_date="2026-09-25", run_id="run-1", config=config,
                        snapshot=snap, reference_price=100.0)


@pytest.fixture()
def store(tmp_path):
    return ExecutionStore(tmp_path / "state.db")


def _buy(store, equity, config, **snap_overrides):
    snap = _snap(equity, **snap_overrides)
    return evaluate(_intent("Buy", snap, config), snap, config, store)


def _sell(store, equity, config):
    snap = _snap(equity, positions={"AAPL": 5})
    return evaluate(_intent("Sell", snap, config), snap, config, store)


# --- configuration (US3) ------------------------------------------------------------


@pytest.mark.unit
def test_limit_is_optional_and_defaults_to_none():
    assert HardLimits.model_validate(LIMITS).max_drawdown_pct is None
    assert _config().limits.max_drawdown_pct is None


@pytest.mark.unit
@pytest.mark.parametrize("bad", [0, -5, 100.5, float("nan"), float("inf")])
def test_invalid_limit_is_refused(bad):
    with pytest.raises(ValidationError):
        _config({"max_drawdown_pct": bad})


@pytest.mark.unit
def test_limit_of_100_is_accepted():
    assert _config({"max_drawdown_pct": 100}).limits.max_drawdown_pct == 100


@pytest.mark.unit
def test_go_live_without_the_limit_is_refused_with_a_specific_message():
    with pytest.raises(ValidationError, match=r"limits\.max_drawdown_pct"):
        _config(go_live=GO_LIVE)
    assert _config({"max_drawdown_pct": 10}, go_live=GO_LIVE).go_live is not None


# --- store peak (US2) ----------------------------------------------------------------


@pytest.mark.unit
def test_peak_only_rises_and_tracks_last_equity(store):
    store.observe_equity("a", "paper", 10000, 10)
    store.observe_equity("a", "paper", 9500, 10)
    state = store.observe_equity("a", "paper", 9800, 10)
    assert (state.peak, state.equity) == (10000, 9800)
    assert store.observe_equity("a", "paper", 10500, 10).peak == 10500


@pytest.mark.unit
@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, -math.inf, True, "9000", None])
def test_invalid_equity_never_changes_the_peak(store, bad):
    store.observe_equity("a", "paper", 10000, 10)
    state = store.observe_equity("a", "paper", bad, 10)
    assert state.usable is False
    after = store.drawdown_state("a", "paper")
    assert (after.peak, after.equity) == (10000, 10000)


@pytest.mark.unit
def test_accounts_and_modes_keep_separate_peaks(store):
    store.observe_equity("a", "paper", 10000, 10)
    store.observe_equity("b", "paper", 500, 10)
    store.observe_equity("a", "live", 700, 10)
    assert store.drawdown_state("a", "paper").peak == 10000
    assert store.drawdown_state("b", "paper").peak == 500
    assert store.drawdown_state("a", "live").peak == 700
    assert store.drawdown_state("zzz", "paper") is None


@pytest.mark.unit
def test_peak_and_halt_survive_reopen_and_schema_is_idempotent(tmp_path):
    path = tmp_path / "state.db"
    first = ExecutionStore(path)
    first.observe_equity("a", "paper", 10000, 10)
    assert first.observe_equity("a", "paper", 8900, 10).halted
    again = ExecutionStore(path)
    state = again.drawdown_state("a", "paper")
    assert (state.peak, state.halted) == (10000, True)


@pytest.mark.unit
def test_parallel_updates_end_at_the_highest_peak(store):
    values = [10000 + step for step in range(0, 400, 7)]
    threads = [threading.Thread(target=store.observe_equity, args=("a", "paper", v, 10))
               for v in values]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert store.drawdown_state("a", "paper").peak == max(values)


@pytest.mark.unit
def test_reset_sets_peak_to_equity_and_clears_the_halt(store):
    store.observe_equity("a", "paper", 10000, 10)
    assert store.observe_equity("a", "paper", 8900, 10).halted
    old, new = store.reset_equity_peak("a", "paper", 8900)
    assert (old, new) == (10000, 8900)
    state = store.drawdown_state("a", "paper")
    assert (state.peak, state.halted) == (8900, False)


@pytest.mark.unit
@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, True])
def test_reset_refuses_unusable_equity(store, bad):
    store.observe_equity("a", "paper", 10000, 10)
    with pytest.raises(ValueError):
        store.reset_equity_peak("a", "paper", bad)
    assert store.drawdown_state("a", "paper").peak == 10000


# --- gate (US1) ----------------------------------------------------------------------


@pytest.mark.unit
def test_slow_bleed_halts_buys_but_not_sells(store):
    cfg = _config({"max_drawdown_pct": 10})
    assert _buy(store, 10000, cfg).ok
    assert _buy(store, 9500, cfg).ok
    blocked = _buy(store, 8900, cfg)
    assert (blocked.ok, blocked.reason) == (False, "max_drawdown")
    assert _sell(store, 8900, cfg).ok
    assert not store.kill_switch().active


@pytest.mark.unit
def test_halt_holds_after_equity_recovers(store):
    cfg = _config({"max_drawdown_pct": 10})
    _buy(store, 10000, cfg)
    assert _buy(store, 8900, cfg).reason == "max_drawdown"
    assert _buy(store, 9900, cfg).reason == "max_drawdown"


@pytest.mark.unit
def test_exact_boundary_halts(store):
    cfg = _config({"max_drawdown_pct": 10})
    _buy(store, 10000, cfg)
    assert _buy(store, 9000, cfg).reason == "max_drawdown"


@pytest.mark.unit
def test_without_the_limit_nothing_changes_and_no_peak_is_recorded(store):
    cfg = _config()
    assert _buy(store, 10000, cfg).ok
    assert _buy(store, 5000, cfg).ok
    assert store.drawdown_state("acct-1", "paper") is None


@pytest.mark.unit
def test_missing_account_key_fails_closed_for_buys_only(store):
    cfg = _config({"max_drawdown_pct": 10})
    assert _buy(store, 10000, cfg, account_key=None).reason == "max_drawdown_unverifiable"
    snap = _snap(positions={"AAPL": 5}, account_key=None)
    assert evaluate(_intent("Sell", snap, cfg), snap, cfg, store).ok


@pytest.mark.unit
def test_invalid_equity_reading_does_not_loosen_the_brake(store):
    cfg = _config({"max_drawdown_pct": 10})
    _buy(store, 10000, cfg)
    snap = _snap(0.0)
    result = evaluate(_intent("Buy", _snap(), cfg), snap, cfg, store)
    assert (result.ok, result.reason) == (False, "max_drawdown_unverifiable")
    assert store.drawdown_state("acct-1", "paper").peak == 10000


@pytest.mark.unit
def test_first_halt_writes_one_audit_event(store):
    cfg = _config({"max_drawdown_pct": 10})
    _buy(store, 10000, cfg)
    _buy(store, 8900, cfg)
    _buy(store, 8800, cfg)
    events = [e for e in _events(store) if e["type"] == "drawdown_halt"]
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["peak"] == 10000 and payload["equity"] == 8900
    assert payload["limit_pct"] == 10 and payload["drawdown_pct"] == pytest.approx(11.0)


def _events(store):
    with store.connect() as conn:
        rows = conn.execute("SELECT type, payload_json FROM audit ORDER BY seq").fetchall()
    import json
    return [{"type": r["type"], "payload": json.loads(r["payload_json"])} for r in rows]


@pytest.mark.unit
def test_daily_loss_still_activates_the_kill_switch_first(store):
    cfg = _config({"max_drawdown_pct": 10})
    result = _buy(store, 10000, cfg, day_pl=-500.0)
    assert result.reason == "max_daily_loss" and store.kill_switch().active


# --- operator command (US4) ----------------------------------------------------------


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    monkeypatch.delenv("TRADINGAGENTS_EXEC_MODE", raising=False)
    return tmp_path


@pytest.mark.unit
def test_cli_reset_clears_the_halt_and_audits_it(home):
    local = ExecutionStore(home / "state.db")
    local.observe_equity("acct-1", "paper", 10000, 10)
    local.observe_equity("acct-1", "paper", 8900, 10)
    runner = CliRunner()
    result = runner.invoke(exec_app, ["drawdown", "reset", "--account-key", "acct-1",
                                      "--mode", "paper", "--equity", "8900",
                                      "--reason", "reviewed loss", "--yes"])
    assert result.exit_code == 0, result.output
    state = local.drawdown_state("acct-1", "paper")
    assert (state.peak, state.halted) == (8900, False)
    event = [e for e in _events(local) if e["type"] == "drawdown_reset"][0]["payload"]
    assert event["old_peak"] == 10000 and event["new_peak"] == 8900
    assert event["reason"] == "reviewed loss" and event["by"] == "operator"
    assert AuditLog(local) is not None


@pytest.mark.unit
def test_cli_reset_needs_confirmation_and_usable_equity(home):
    local = ExecutionStore(home / "state.db")
    local.observe_equity("acct-1", "paper", 10000, 10)
    runner = CliRunner()
    args = ["drawdown", "reset", "--account-key", "acct-1", "--mode", "paper",
            "--reason", "x"]
    declined = runner.invoke(exec_app, [*args, "--equity", "9000"], input="n\n")
    assert declined.exit_code != 0 and local.drawdown_state("acct-1", "paper").peak == 10000
    bad = runner.invoke(exec_app, [*args, "--equity", "0", "--yes"])
    assert bad.exit_code != 0 and local.drawdown_state("acct-1", "paper").peak == 10000


@pytest.mark.unit
def test_cli_status_shows_peak_equity_and_halt(home):
    local = ExecutionStore(home / "state.db")
    local.observe_equity("acct-1", "paper", 10000, 10)
    local.observe_equity("acct-1", "paper", 8900, 10)
    out = CliRunner().invoke(exec_app, ["drawdown", "status"]).output
    assert "acct-1" in out and "10000" in out and "8900" in out and "HALTED" in out


@pytest.mark.unit
def test_cli_status_with_no_records(home):
    out = CliRunner().invoke(exec_app, ["drawdown", "status"]).output
    assert "No drawdown" in out


# --- evaluation read path (composition regression) ------------------------------------


@pytest.mark.unit
def test_recorded_limits_survive_the_optional_field():
    without = {"version": 1, "limits": LIMITS}
    with_limit = {"version": 1, "limits": {**LIMITS, "max_drawdown_pct": 10}}
    assert _recorded_limits(without) is not None
    assert _recorded_limits(with_limit).max_drawdown_pct == 10


@pytest.mark.unit
def test_known_daily_loss_survives_the_optional_field():
    for limits in (LIMITS, {**LIMITS, "max_drawdown_pct": 10}):
        payload = {"version": 1, "account_mode": "paper",
                   "snapshot": {"account_mode": "paper", "day_pl": -300.0},
                   "limits": limits}
        assert _known_daily_loss(payload) == 1
