"""Live trading guard (US7): two independent switches, and live never skips a human."""

import pytest
from typer.testing import CliRunner

from cli.exec_commands import LIVE_PHRASE, exec_app
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import BrokerSnapshot
from tradingagents.execution.store import ExecutionStore

runner = CliRunner()
LIMITS = ("limits: {allocated_capital: 10000, max_position_pct: 10, max_concentration_pct: 25,"
          " max_daily_loss_pct: 2, max_orders_per_day: 5, price_band_pct: 1,"
          " max_consecutive_failures: 3}\nuniverse: [AAPL]\nsizing_mode: table\n"
          "rating_weights: {Buy: 1.0}\n")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "live")
    monkeypatch.delenv("TRADINGAGENTS_LIVE_CONFIRM", raising=False)
    return tmp_path


@pytest.mark.unit
def test_live_is_off_by_default():
    assert ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 1, "max_position_pct": 1, "max_concentration_pct": 1,
                   "max_daily_loss_pct": 1, "max_orders_per_day": 1, "price_band_pct": 1,
                   "max_consecutive_failures": 1},
        "universe": ["AAPL"], "sizing_mode": "table", "rating_weights": {"Buy": 1.0},
    }).allow_live is False


@pytest.mark.unit
def test_live_without_allow_live_is_refused(home):
    (home / "execution.yaml").write_text(LIMITS, encoding="utf-8")
    result = runner.invoke(exec_app, ["run", "--tickers", "AAPL"], env={"TRADINGAGENTS_LIVE_CONFIRM": LIVE_PHRASE})
    assert result.exit_code == 3 and "allow_live" in result.output


@pytest.mark.unit
def test_live_without_the_exact_phrase_is_refused(home):
    (home / "execution.yaml").write_text(LIMITS + "allow_live: true\n", encoding="utf-8")
    result = runner.invoke(exec_app, ["run", "--tickers", "AAPL"], env={"TRADINGAGENTS_LIVE_CONFIRM": "yes"})
    assert result.exit_code == 3 and "TRADINGAGENTS_LIVE_CONFIRM" in result.output


@pytest.mark.unit
def test_live_daemon_is_guarded_too(home):
    (home / "execution.yaml").write_text(LIMITS, encoding="utf-8")
    assert runner.invoke(exec_app, ["daemon", "--once"]).exit_code == 3


@pytest.mark.unit
def test_gate_rejects_live_unless_enabled(tmp_path):
    cfg = ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL"], "sizing_mode": "table", "rating_weights": {"Buy": 1.0},
        "evidence": {"enabled": False}, "allow_live": True,
    })
    snap = BrokerSnapshot(cash=10000, equity=10000, market_open=True, account_mode="live",
                          position_values={}, open_orders=[])
    intent = build_intent({"rating": "Buy"}, None, "AAPL", "2026-09-28", "r", cfg, snap, 100.0)
    store = ExecutionStore(tmp_path / "s.db")
    assert evaluate(intent, snap, cfg, store).reason == "live_not_enabled"
    assert evaluate(intent, snap, cfg, store, live_enabled=True).reason == "protection_policy_required"


@pytest.mark.unit
def test_gate_never_accepts_live_when_config_forbids_it(tmp_path):
    cfg = ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL"], "sizing_mode": "table", "rating_weights": {"Buy": 1.0},
        "evidence": {"enabled": False},
    })
    snap = BrokerSnapshot(cash=10000, equity=10000, market_open=True, account_mode="live",
                          position_values={}, open_orders=[])
    intent = build_intent({"rating": "Buy"}, None, "AAPL", "2026-09-28", "r", cfg, snap, 100.0)
    assert evaluate(intent, snap, cfg, ExecutionStore(tmp_path / "s.db"), live_enabled=True).reason \
        == "live_not_enabled"


@pytest.mark.parametrize("mode,supported", [("post_fill", True), ("native_first_fill", False)])
def test_live_capability_is_selected_by_explicit_protection_mode(home, monkeypatch, mode, supported):
    from cli import exec_commands as ec
    from tests.test_paper_evaluation import CRITERIA, _config
    from tests.test_post_fill_live_evaluation import policy, ready_history
    from tests.test_protection_evaluation import report

    order, events = ready_history()
    cfg = _config(allow_live=True, protection=policy().model_copy(update={"entry_protection_mode": mode}),
                  go_live=CRITERIA)
    monkeypatch.setenv("TRADINGAGENTS_LIVE_CONFIRM", LIVE_PHRASE)
    monkeypatch.setattr(ec, "_evaluation_report", lambda config: report(events, [order],
                                                                      protection_policy=config.protection))
    if supported:
        assert ec._live_mode(cfg) is True
    else:
        with pytest.raises(ec.typer.Exit):
            ec._live_mode(cfg)


def test_cli_evaluation_uses_selected_post_fill_policy(home, monkeypatch):
    from cli import exec_commands as ec
    from tests.test_paper_evaluation import CRITERIA, _closes, _config
    from tests.test_post_fill_live_evaluation import policy, ready_history
    from tradingagents.execution.audit import AuditLog

    order, events = ready_history()
    store = ec._store()
    store.insert_intent(order)
    audit = AuditLog(store)
    for event in events:
        audit.append(event["type"], event["payload"], intent_id=event.get("intent_id"))
    monkeypatch.setattr(ec, "_price_series", _closes)
    result = ec._evaluation_report(_config(go_live=CRITERIA, protection=policy()))
    assert any(c["name"] == "post_fill_readiness_complete" for c in result.criteria)
    assert result.metrics["protection_policy"]["entry_protection_mode"] == "post_fill"
