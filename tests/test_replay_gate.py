"""Replay of recorded decisions through the production sizing and gate with simulated fills."""

import csv
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cli.simulation_commands import sim_app
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import BrokerSnapshot
from tradingagents.replay import run_replay
from tradingagents.simulation import SimulationError, load_scenario, read_report, run_simulation

LIMITS = {
    "allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
    "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
    "max_consecutive_failures": 3,
}
EXEC = {
    "limits": LIMITS, "universe": ["AAA", "BBB"], "sizing_mode": "table",
    "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5},
    "evidence": {"enabled": False},
}
FREE = {"version": 1, "commission_fixed": 0, "commission_bps": 0, "spread_bps": 0,
        "slippage_bps": 0, "max_participation_pct": 1, "max_wait_bars": 3}
COSTLY = {**FREE, "commission_fixed": 1, "commission_bps": 10, "spread_bps": 10, "slippage_bps": 20}

# date, open, high, low, close, volume. The 01-06 bar opens at 90 but closes at 100:
# an order sized from the decision-bar close must not use that open.
BARS = [
    ("2026-01-05", 100, 101, 99, 100, 10000),
    ("2026-01-06", 90, 101, 89, 100, 10000),
    ("2026-01-07", 100, 102, 99, 101, 10000),
    ("2026-01-08", 101, 103, 100, 102, 10000),
    ("2026-01-09", 102, 104, 101, 103, 10000),
]


def _candles(path: Path, rows=BARS):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        writer.writerows(rows)


def _scenario(tmp_path, decisions, *, cash=10000, positions=None, fill=FREE, limits=None,
              symbols=("AAA", "BBB"), rows=BARS, extra=None):
    for symbol in symbols:
        _candles(tmp_path / f"{symbol}.csv", rows)
    (tmp_path / "decisions.jsonl").write_text(
        "\n".join(json.dumps(d) for d in decisions) + "\n", encoding="utf-8")
    execution = json.loads(json.dumps(EXEC))
    execution["limits"].update(limits or {})
    execution.update(extra or {})
    config = {
        "schema_version": 1, "name": "replay-demo", "currency": "USD", "initial_cash": cash,
        "initial_positions": positions or {},
        "initial_prices": dict.fromkeys(positions or {}, 100),
        "instruments": {s: {"candles": f"{s}.csv", "currency": "USD"} for s in symbols},
        "strategy": {"type": "decision_log", "decision_log": "decisions.jsonl",
                     "execution_limits": execution},
        "fill_model": fill,
    }
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _run(tmp_path, scenario, name="run"):
    run_dir = run_replay(scenario, output_root=tmp_path / name, run_id="replay-1")
    events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()]
    return run_dir, read_report(run_dir), events


def _snapshot(cash=10000.0, positions=None):
    positions = positions or {}
    return BrokerSnapshot(cash=cash, equity=cash + sum(q * 100 for q in positions.values()),
                          day_pl=0.0, positions=positions,
                          position_values={s: q * 100.0 for s, q in positions.items()},
                          open_orders=[], market_open=True, account_mode="paper",
                          account_key="replay")


BUY_AAA = {"ticker": "AAA", "date": "2026-01-06", "rating": "Buy"}


# --- US1: production sizing and gate -----------------------------------------------


@pytest.mark.unit
def test_order_quantity_equals_the_production_intent_builder(tmp_path):
    _, report, events = _run(tmp_path, _scenario(tmp_path, [BUY_AAA]))
    direct = build_intent({"rating": "Buy"}, None, "AAA", "2026-01-06", "x",
                          ExecutionConfig.model_validate(EXEC), _snapshot(), 100.0)
    order = next(e for e in events if e["event"] == "order_submitted")
    assert order["quantity"] == direct.qty == 10
    assert order["limit_price"] == pytest.approx(direct.limit_price)
    assert report["metrics"]["orders_filled"] == 1


@pytest.mark.unit
def test_reference_price_is_the_decision_bar_close_and_fill_is_later(tmp_path):
    _, _, events = _run(tmp_path, _scenario(tmp_path, [BUY_AAA]))
    order = next(e for e in events if e["event"] == "order_submitted")
    fill = next(e for e in events if e["event"] == "fill")
    # Close 100 -> limit 101.0. Sizing from the 01-06 open (90) would give another limit.
    assert order["timestamp"].startswith("2026-01-06") and order["limit_price"] == pytest.approx(101.0)
    assert fill["timestamp"] > order["timestamp"] and fill["timestamp"].startswith("2026-01-07")


@pytest.mark.unit
def test_gate_cut_quantity_is_used_for_the_order(tmp_path):
    # A 5% concentration cap allows 5 of the 10 shares the table asked for: the gate cuts the order.
    scenario = _scenario(tmp_path, [BUY_AAA], limits={"max_concentration_pct": 5})
    _, report, events = _run(tmp_path, scenario)
    assert report["replay"]["orders_cut_by_gate"] == 1
    order = next(e for e in events if e["event"] == "order_submitted")
    assert order["quantity"] == 5


@pytest.mark.unit
def test_gate_rejection_has_the_production_reason_and_no_fill(tmp_path):
    decisions = [BUY_AAA, {"ticker": "BBB", "date": "2026-01-06", "rating": "Buy"}]
    _, report, events = _run(tmp_path, _scenario(tmp_path, decisions, limits={"max_orders_per_day": 1}))
    rejected = [e for e in events if e["event"] == "gate_rejected"]
    assert [(e["symbol"], e["reason"]) for e in rejected] == [("BBB", "max_orders_per_day")]
    assert not any(e["event"] == "order_submitted" and e["symbol"] == "BBB" for e in events)
    assert not any(e["event"] == "fill" and e["symbol"] == "BBB" for e in events)
    assert report["metrics"]["gate_rejection_reasons"] == {"max_orders_per_day": 1}
    assert report["metrics"]["gate_rejected_orders"] == 1


@pytest.mark.unit
def test_sell_and_underweight_use_the_production_quantity(tmp_path):
    sell = _scenario(tmp_path, [{"ticker": "AAA", "date": "2026-01-06", "rating": "Sell"}],
                     positions={"AAA": 8}, symbols=("AAA",))
    _, _, events = _run(tmp_path, sell, "sell")
    assert next(e for e in events if e["event"] == "order_submitted")["quantity"] == 8
    under = _scenario(tmp_path, [{"ticker": "AAA", "date": "2026-01-06", "rating": "Underweight"}],
                      positions={"AAA": 8}, symbols=("AAA",))
    _, _, events = _run(tmp_path, under, "under")
    assert next(e for e in events if e["event"] == "order_submitted")["quantity"] == 4


@pytest.mark.unit
def test_hold_creates_no_order_and_a_missing_bar_is_reported(tmp_path):
    decisions = [{"ticker": "AAA", "date": "2026-01-06", "rating": "Hold"},
                 {"ticker": "AAA", "date": "2026-02-01", "rating": "Buy"}]
    _, report, events = _run(tmp_path, _scenario(tmp_path, decisions))
    assert not any(e["event"] in {"order_submitted", "gate_rejected"} for e in events)
    assert report["replay"]["decisions_without_bar"] == 1
    assert report["replay"]["decisions_loaded"] == 2


# --- US2: costs and report -----------------------------------------------------------


@pytest.mark.unit
def test_costs_lower_net_equity_by_at_least_the_reported_costs(tmp_path):
    free = _run(tmp_path, _scenario(tmp_path, [BUY_AAA], fill=FREE), "free")[1]["metrics"]
    costly = _run(tmp_path, _scenario(tmp_path, [BUY_AAA], fill=COSTLY), "costly")[1]["metrics"]
    reported = costly["total_fees"] + costly["spread_slippage_cost"]
    assert reported > 0
    assert free["final_equity"] - costly["final_equity"] >= reported - 0.05


@pytest.mark.unit
def test_report_has_replay_section_and_labels(tmp_path):
    _, report, _ = _run(tmp_path, _scenario(tmp_path, [BUY_AAA]))
    replay = report["replay"]
    assert replay["orders_proposed"] == 1
    assert "future" in replay["contamination_label"]
    assert replay["buy_and_hold_equal_weight"]["final_equity"] > 0
    assert report["execution_boundary"]["production_gate_used"] is True
    assert report["execution_boundary"]["live_broker_used"] is False
    assert report["metrics"]["max_drawdown_pct"] >= 0


# --- US3: determinism, boundaries -----------------------------------------------------


@pytest.mark.unit
def test_two_replays_write_identical_files(tmp_path):
    scenario = _scenario(tmp_path, [BUY_AAA, {"ticker": "BBB", "date": "2026-01-07", "rating": "Buy"}],
                         fill=COSTLY)
    first, _, _ = _run(tmp_path, scenario, "a")
    second, _, _ = _run(tmp_path, scenario, "b")
    for name in ("events.jsonl", "fills.csv", "portfolio.csv", "report.json"):
        assert (first / name).read_bytes() == (second / name).read_bytes()


@pytest.mark.unit
def test_orders_per_day_counts_accepted_orders_across_days(tmp_path):
    decisions = [BUY_AAA, {"ticker": "BBB", "date": "2026-01-07", "rating": "Buy"}]
    _, _, events = _run(tmp_path, _scenario(tmp_path, decisions, limits={"max_orders_per_day": 1}))
    # One order per decision day is allowed: the counter is per day, not per run.
    assert [e["symbol"] for e in events if e["event"] == "order_submitted"] == ["AAA", "BBB"]


@pytest.mark.unit
def test_decision_log_without_the_adapter_names_the_replay_command(tmp_path):
    scenario = _scenario(tmp_path, [BUY_AAA])
    with pytest.raises(SimulationError, match="sim replay"):
        run_simulation(scenario, output_root=tmp_path / "plain")


@pytest.mark.unit
def test_fingerprint_changes_with_the_decision_file(tmp_path):
    scenario = _scenario(tmp_path, [BUY_AAA])
    before = load_scenario(scenario).fingerprint
    (tmp_path / "decisions.jsonl").write_text(
        json.dumps({**BUY_AAA, "rating": "Sell"}) + "\n", encoding="utf-8")
    assert load_scenario(scenario).fingerprint != before


@pytest.mark.unit
@pytest.mark.parametrize("bad", [
    {"ticker": "ZZZ", "date": "2026-01-06", "rating": "Buy"},
])
def test_unknown_ticker_is_refused(tmp_path, bad):
    with pytest.raises(SimulationError, match="ZZZ"):
        run_replay(_scenario(tmp_path, [bad]), output_root=tmp_path / "r")


@pytest.mark.unit
def test_two_bars_on_a_decision_date_are_refused(tmp_path):
    rows = [("2026-01-06T09:30:00Z", 100, 101, 99, 100, 1000),
            ("2026-01-06T15:30:00Z", 100, 101, 99, 100, 1000),
            ("2026-01-07T09:30:00Z", 100, 101, 99, 100, 1000)]
    scenario = _scenario(tmp_path, [BUY_AAA], rows=rows)
    with pytest.raises(SimulationError, match="one bar"):
        run_replay(scenario, output_root=tmp_path / "r")


@pytest.mark.unit
def test_execution_limits_use_the_production_validator(tmp_path):
    scenario = _scenario(tmp_path, [BUY_AAA], limits={"max_position_pct": 500})
    with pytest.raises(SimulationError, match="execution_limits"):
        run_replay(scenario, output_root=tmp_path / "r")


@pytest.mark.unit
def test_existing_strategies_reject_replay_keys(tmp_path):
    scenario = _scenario(tmp_path, [BUY_AAA])
    config = json.loads(scenario.read_text())
    config["strategy"] = {"type": "sma_crossover", "fast_window": 2, "slow_window": 3,
                          "quantity": 1, "decision_log": "decisions.jsonl"}
    scenario.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(SimulationError, match="decision_log"):
        load_scenario(scenario)


@pytest.mark.unit
def test_cli_replay_prints_the_run_directory(tmp_path):
    scenario = _scenario(tmp_path, [BUY_AAA])
    result = CliRunner().invoke(sim_app, ["replay", str(scenario), "--output-root",
                                          str(tmp_path / "cli"), "--run-id", "cli-1"])
    assert result.exit_code == 0, result.output
    assert "Replayed run" in result.output and (tmp_path / "cli" / "cli-1" / "report.json").is_file()


@pytest.mark.unit
def test_simulation_package_has_no_execution_or_network_imports():
    root = Path(__file__).resolve().parents[1] / "tradingagents" / "simulation"
    banned = ("tradingagents.execution", "tradingagents.dataflows", "import requests", "import httpx",
              "import urllib", "import yfinance")
    for source in root.glob("*.py"):
        text = source.read_text(encoding="utf-8")
        assert not [b for b in banned if b in text], source.name


# --- optional sizer hook (spec 043) ------------------------------------------------------


def _qty(tmp_path, sizer, name="s"):
    scenario = _scenario(tmp_path, [BUY_AAA])
    run_dir = run_replay(scenario, output_root=tmp_path / name, run_id="s-1", sizer=sizer)
    events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()]
    orders = [e for e in events if e["event"] == "order_submitted"]
    return (orders[0]["quantity"] if orders else None), read_report(run_dir)


@pytest.mark.unit
def test_a_larger_sizer_never_exceeds_the_production_quantity(tmp_path):
    qty, _ = _qty(tmp_path, lambda ctx: 500)
    assert qty == 10


@pytest.mark.unit
def test_a_smaller_sizer_shrinks_the_order(tmp_path):
    qty, report = _qty(tmp_path, lambda ctx: 3)
    assert qty == 3 and report["replay"]["sizer_used"] is True


@pytest.mark.unit
def test_a_zero_sizer_creates_no_order_and_is_counted(tmp_path):
    qty, report = _qty(tmp_path, lambda ctx: 0)
    assert qty is None and report["replay"]["orders_sized_to_zero"] == 1


@pytest.mark.unit
def test_no_sizer_is_identical_to_the_plain_replay(tmp_path):
    scenario = _scenario(tmp_path, [BUY_AAA])
    plain = run_replay(scenario, output_root=tmp_path / "p", run_id="same")
    again = run_replay(scenario, output_root=tmp_path / "q", run_id="same", sizer=None)
    for name in ("events.jsonl", "fills.csv", "portfolio.csv", "report.json"):
        assert (plain / name).read_bytes() == (again / name).read_bytes()


@pytest.mark.unit
def test_sizer_context_has_no_lookahead(tmp_path):
    seen = []

    def sizer(ctx):
        seen.append(ctx)
        return 10

    _qty(tmp_path, sizer, "ctx")
    ctx = seen[0]
    # The decision is dated 01-06, the second bar: the sizer sees two bars, the last is the decision bar.
    assert len(ctx["history"]) == 2 and ctx["history"][-1][0].startswith("2026-01-06")
    assert ctx["price"] == 100.0 and ctx["held"] == 0 and ctx["ticker"] == "AAA"


@pytest.mark.unit
def test_group_cap_cuts_the_replayed_order(tmp_path):
    """Spec 044: a group cap holds in the replay lab with no replay code of its own."""
    scenario = _scenario(tmp_path, [BUY_AAA], positions={"BBB": 5}, limits={"max_group_pct": 7})
    config = json.loads(scenario.read_text())
    config["strategy"]["execution_limits"]["groups"] = {"pair": ["AAA", "BBB"]}
    scenario.write_text(json.dumps(config), encoding="utf-8")
    _, report, events = _run(tmp_path, scenario)
    # 7% of 10000 leaves 200 of room beyond the 500 held in BBB; at the 101 limit that is 1 share.
    assert report["replay"]["orders_cut_by_gate"] == 1
    assert next(e for e in events if e["event"] == "order_submitted")["quantity"] == 1


@pytest.mark.unit
def test_adv_limit_uses_scenario_candles_before_the_decision_only(tmp_path):
    """Spec 045: the replay supplies ADV from its own bars, never from the decision bar or later."""
    # One bar (volume 10000) precedes the 01-06 decision: 0.05% allows 5 shares of the 10 asked for.
    scenario = _scenario(tmp_path, [BUY_AAA],
                         limits={"max_adv_participation_pct": 0.05, "adv_window_days": 1})
    _, report, events = _run(tmp_path, scenario)
    assert report["replay"]["orders_cut_by_gate"] == 1
    assert next(e for e in events if e["event"] == "order_submitted")["quantity"] == 5


@pytest.mark.unit
def test_adv_limit_without_history_rejects_in_the_replay(tmp_path):
    scenario = _scenario(tmp_path, [{"ticker": "AAA", "date": "2026-01-05", "rating": "Buy"}],
                         limits={"max_adv_participation_pct": 5, "adv_window_days": 1})
    _, _, events = _run(tmp_path, scenario)
    assert any(e.get("reason") == "liquidity_data_unavailable" or "liquidity_data_unavailable" in json.dumps(e)
               for e in events)


@pytest.mark.unit
def test_earnings_blackout_blocks_the_replayed_order_from_scenario_dates(tmp_path):
    """Spec 046: dates written into the scenario config feed the same gate check."""
    scenario = _scenario(tmp_path, [BUY_AAA], extra={
        "earnings_blackout": {"days_before": 3, "dates": {"AAA": ["2026-01-08"]}}})
    _, report, events = _run(tmp_path, scenario)
    assert not any(e["event"] == "order_submitted" for e in events)
    assert any("earnings_blackout" in json.dumps(e) for e in events)


@pytest.mark.unit
def test_earnings_blackout_without_dates_does_not_block_the_replay(tmp_path):
    scenario = _scenario(tmp_path, [BUY_AAA], extra={"earnings_blackout": {"days_before": 3}})
    _, _, events = _run(tmp_path, scenario)
    assert any(e["event"] == "order_submitted" for e in events)
