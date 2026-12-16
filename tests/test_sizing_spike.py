"""Spike harness for volatility-aware sizing: pure functions only, no production code."""

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "sizing_spike.py"
_spec = importlib.util.spec_from_file_location("sizing_spike", _PATH)
spike = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(spike)


def _bars(closes, spread=1.0):
    return [(f"2026-01-{i + 1:02d}", c, c + spread, c - spread, c) for i, c in enumerate(closes)]


@pytest.mark.unit
def test_atr_is_the_mean_true_range_and_needs_enough_history():
    bars = _bars([100.0] * 20, spread=1.0)
    assert spike.atr(bars, 14) == pytest.approx(2.0)
    assert spike.atr(bars[:10], 14) is None


@pytest.mark.unit
def test_atr_counts_gaps_in_the_true_range():
    bars = _bars([100.0] * 14, spread=1.0)
    bars.append(("2026-01-15", 110.0, 111.0, 109.0, 110.0))  # gap up 10 over prior close
    assert spike.atr(bars, 14) > 2.0


@pytest.mark.unit
def test_fixed_table_matches_the_production_formula():
    # cap 10% of 10000 = 1000; weight 0.5 -> 500; price 100 -> 5 shares.
    assert spike.size_fixed_table(10000, 100.0, max_position_pct=10, weight=0.5) == 5
    assert spike.size_fixed_table(10000, 600.0, max_position_pct=10, weight=1.0) == 1
    assert spike.size_fixed_table(10000, 1500.0, max_position_pct=10, weight=1.0) == 0


@pytest.mark.unit
def test_risk_fraction_sizes_by_stop_distance_and_never_exceeds_the_cap():
    # risk 1% of 10000 = 100; stop 2*ATR 3 = 6 -> 16 shares; cap 10% = 1000/50 = 20 shares.
    assert spike.size_risk_fraction(10000, 50.0, atr_value=3.0, risk_pct=1, atr_multiple=2,
                                    max_position_pct=10) == 16
    # A tiny stop would ask for more than the cap allows: the cap wins.
    assert spike.size_risk_fraction(10000, 50.0, atr_value=0.1, risk_pct=1, atr_multiple=2,
                                    max_position_pct=10) == 20
    assert spike.size_risk_fraction(10000, 50.0, atr_value=None, risk_pct=1, atr_multiple=2,
                                    max_position_pct=10) == 0


@pytest.mark.unit
def test_inverse_vol_shrinks_with_volatility_and_respects_the_cap():
    calm = spike.size_inverse_vol(10000, 10.0, vol_pct=1.0, target_vol_pct=2.0, max_position_pct=10)
    wild = spike.size_inverse_vol(10000, 10.0, vol_pct=4.0, target_vol_pct=2.0, max_position_pct=10)
    assert calm == 100 and wild == 50
    assert spike.size_inverse_vol(10000, 10.0, vol_pct=0.0, target_vol_pct=2.0, max_position_pct=10) == 0


@pytest.mark.unit
def test_rounding_report_flags_unaffordable_instruments():
    report = spike.rounding_report({"CHEAP": 50.0, "PRICEY": 1500.0}, capital=10000,
                                   max_position_pct=10, weight=1.0)
    assert report["CHEAP"]["zero_shares"] is False and report["CHEAP"]["qty"] == 20
    assert report["PRICEY"]["zero_shares"] is True and report["PRICEY"]["qty"] == 0
    assert 0 <= report["CHEAP"]["unused_cap_pct"] <= 100


def _scenario():
    closes = [100.0, 100.0, 102.0, 104.0, 103.0, 106.0, 108.0, 107.0, 110.0, 111.0]
    return {"AAA": _bars(closes)}, [("AAA", "2026-01-02", "Buy"), ("AAA", "2026-01-08", "Sell")]


@pytest.mark.unit
def test_variant_runner_fills_next_open_and_reports_metrics():
    bars, decisions = _scenario()
    result = spike.run_variant(decisions, bars, lambda ctx: 5, initial_cash=10000, cost_bps=0)
    assert result["trades"] == 2 and result["decisions"] == 2
    assert result["net_return_pct"] > 0
    assert result["max_drawdown_pct"] >= 0 and result["turnover"] > 0


@pytest.mark.unit
def test_costs_reduce_the_return_by_at_least_the_cost_paid():
    bars, decisions = _scenario()
    free = spike.run_variant(decisions, bars, lambda ctx: 5, initial_cash=10000, cost_bps=0)
    costly = spike.run_variant(decisions, bars, lambda ctx: 5, initial_cash=10000, cost_bps=50)
    assert costly["net_return_pct"] < free["net_return_pct"]


@pytest.mark.unit
def test_last_bar_decision_cannot_trade_and_no_lookahead_in_sizer_context():
    bars, _ = _scenario()
    seen = []

    def sizer(ctx):
        seen.append((ctx["date"], len(ctx["history"])))
        return 1

    spike.run_variant([("AAA", "2026-01-10", "Buy"), ("AAA", "2026-01-03", "Buy")], bars, sizer,
                      initial_cash=10000, cost_bps=0)
    # The sizer sees only bars up to and including the decision date.
    assert ("2026-01-03", 3) in seen


@pytest.mark.unit
def test_window_filter_and_markdown_table():
    bars, decisions = _scenario()
    rows = spike.compare(decisions, bars, {"table": lambda ctx: 5, "one": lambda ctx: 1},
                         windows=[("2026-01-01", "2026-01-10")], initial_cash=10000, cost_bps=10)
    assert {row["variant"] for row in rows} == {"table", "one"}
    text = spike.markdown_table(rows)
    assert text.startswith("| variant") and "table" in text and "decisions" in text


# --- replay mode (spec 043): variants through the production gate --------------------------


def _rows(symbol_seed=0, n=120):
    import math

    rows = []
    for i in range(n):
        price = 100 + 12 * math.sin((i + symbol_seed) / 9.0) + 0.05 * i
        day = 1 + i
        month = 1 + (day - 1) // 28
        date = f"2026-{month:02d}-{(day - 1) % 28 + 1:02d}"
        rows.append({"timestamp": date, "open": f"{price:.2f}", "high": f"{price + 1.5:.2f}",
                     "low": f"{price - 1.5:.2f}", "close": f"{price:.2f}", "volume": "1000000"})
    return rows


@pytest.mark.unit
def test_proxy_decisions_follow_sma_crossovers_and_start_after_warmup():
    rows = _rows()
    decisions = spike.proxy_decisions({"AAA": rows}, fast=5, slow=20)
    assert decisions and all(r in {"Buy", "Sell"} for _, _, r in decisions)
    assert min(d for _, d, _ in decisions) >= rows[20]["timestamp"]
    assert {r for _, _, r in decisions} == {"Buy", "Sell"}


def _replay_rows(tmp_path):
    rows = {"AAA": _rows(0), "BBB": _rows(5)}
    decisions = spike.proxy_decisions(rows, fast=5, slow=20)
    sizers = {
        "fixed_table": spike.sizer_table(),
        "risk_fraction_atr": spike.sizer_risk(risk_pct=1.0, atr_window=14, atr_multiple=2.0),
        "inverse_volatility": spike.sizer_inverse_vol(target_vol_pct=1.0),
    }
    windows = [("2026-02-01", "2026-03-31"), ("2026-04-01", "2026-05-15")]
    return spike.replay_compare(rows, decisions, sizers, windows=windows, workdir=tmp_path,
                                cost_bps=10, initial_cash=10000)


@pytest.mark.unit
def test_replay_compare_runs_each_variant_and_window_through_the_gate(tmp_path):
    out = _replay_rows(tmp_path)
    assert {r["variant"] for r in out} == {"fixed_table", "risk_fraction_atr", "inverse_volatility"}
    assert len(out) == 6
    for row in out:
        assert row["decisions"] > 0 and "net_return_pct" in row and "gate_rejected" in row
    # Shrink-only: no variant can trade more shares than the production table in a window.
    for window in {r["window"] for r in out}:
        by_variant = {r["variant"]: r for r in out if r["window"] == window}
        table_turnover = by_variant["fixed_table"]["turnover"]
        assert all(r["turnover"] <= table_turnover + 1e-9 for r in by_variant.values())


@pytest.mark.unit
def test_replay_compare_is_reproducible_and_labelled_proxy(tmp_path):
    first = _replay_rows(tmp_path / "a")
    second = _replay_rows(tmp_path / "b")
    assert first == second
    text = spike.markdown_table(first, extra=("orders_filled", "gate_rejected"))
    assert "orders_filled" in text
    assert "proxy" in spike.PROXY_LABEL.lower()
