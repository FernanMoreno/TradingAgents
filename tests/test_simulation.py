"""Offline portfolio simulator contracts: timing, accounting, and data provenance."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pandas as pd
import pytest

from cli.simulation_data import fetch_history
from tradingagents.simulation import (
    SimulationError,
    read_report,
    run_simulation,
    validate_scenario,
)

ROWS = [
    ("2026-01-02", 10, 10.2, 9.8, 10, 100),
    ("2026-01-05", 9, 9.2, 8.8, 9, 100),
    ("2026-01-06", 8, 8.2, 7.8, 8, 100),
    ("2026-01-07", 11, 11.2, 10.8, 11, 100),
    ("2026-01-08", 12, 12.2, 11.8, 12, 100),
    ("2026-01-09", 13, 13.2, 12.8, 13, 100),
]


def _write_candles(path: Path, rows=ROWS) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        writer.writerows(rows)


def _scenario(tmp_path: Path, *, rows=ROWS, strategy=None, fill_model=None, faults=None):
    _write_candles(tmp_path / "demo.csv", rows)
    config = {
        "schema_version": 1,
        "name": "demo-portfolio",
        "currency": "EUR",
        "initial_cash": 1000,
        "initial_positions": {},
        "initial_prices": {},
        "instruments": {"DEMO": {"candles": "demo.csv", "currency": "EUR", "favorite": True}},
        "strategy": {
            "type": "sma_crossover",
            "fast_window": 2,
            "slow_window": 3,
            "quantity": 2,
            "order_type": "market",
            "limit_offset_bps": 0,
        },
        "fill_model": {
            "version": 1,
            "commission_fixed": 1,
            "commission_bps": 5,
            "spread_bps": 2,
            "slippage_bps": 3,
            "max_participation_pct": 1,
            "max_wait_bars": 2,
        },
        "faults": {
            "reject_order_numbers": [],
            "unknown_result_order_numbers": [],
            "stale_candle_timestamps": [],
        },
    }
    if strategy:
        config["strategy"].update(strategy)
    if fill_model:
        config["fill_model"].update(fill_model)
    if faults:
        config["faults"].update(faults)
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(config), encoding="utf-8")
    return scenario_path


def test_sma_signal_fills_on_a_later_bar_and_report_is_net_of_costs(tmp_path):
    scenario = _scenario(tmp_path)

    run_dir = run_simulation(scenario, output_root=tmp_path / "runs", run_id="net-return")
    report = read_report(run_dir)
    events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()]
    decision = next(event for event in events if event["event"] == "order_submitted")
    fill = next(event for event in events if event["event"] == "fill")

    assert decision["side"] == "buy"
    assert fill["timestamp"] > decision["timestamp"]
    assert fill["price"] > 12  # adverse half-spread plus slippage
    assert fill["fee"] > 1  # fixed fee plus variable commission
    assert report["status"] == "simulated"
    assert report["metrics"]["final_equity"] > report["metrics"]["initial_equity"]
    assert report["metrics"]["total_fees"] > 1
    assert report["metrics"]["max_drawdown_pct"] >= 0
    assert report["currency"] == "EUR"
    assert report["data_sources"][0]["sha256"] == hashlib.sha256(
        (tmp_path / "demo.csv").read_bytes()
    ).hexdigest()


def test_replaying_identical_inputs_writes_identical_events_and_portfolio(tmp_path):
    scenario = _scenario(tmp_path)

    first = run_simulation(scenario, output_root=tmp_path / "run-a", run_id="same")
    second = run_simulation(scenario, output_root=tmp_path / "run-b", run_id="same")

    for filename in ("events.jsonl", "portfolio.csv", "fills.csv", "report.json"):
        assert (first / filename).read_bytes() == (second / filename).read_bytes()


def test_partial_fills_are_applied_over_later_bars(tmp_path):
    rows = list(ROWS)
    rows[4] = (*rows[4][:5], 2)
    rows[5] = (*rows[5][:5], 2)
    scenario = _scenario(
        tmp_path,
        rows=rows,
        fill_model={"max_participation_pct": 0.5},
    )

    run_dir = run_simulation(scenario, output_root=tmp_path / "runs", run_id="partial")
    fills = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text().splitlines()
        if json.loads(line)["event"] == "fill"
    ]

    assert [fill["quantity"] for fill in fills] == [1, 1]
    assert fills[0]["timestamp"] < fills[1]["timestamp"]


def test_limit_order_that_never_reaches_price_expires_without_a_fill(tmp_path):
    scenario = _scenario(
        tmp_path,
        strategy={"order_type": "limit", "limit_offset_bps": 500},
    )

    run_dir = run_simulation(scenario, output_root=tmp_path / "runs", run_id="no-fill")
    events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()]

    assert not any(event["event"] == "fill" for event in events)
    assert any(
        event["event"] == "order_cancelled" and event["reason"] == "expired"
        for event in events
    )


def test_stale_candle_is_skipped_for_fill_and_signal_evaluation(tmp_path):
    scenario = _scenario(
        tmp_path,
        faults={"stale_candle_timestamps": ["2026-01-08"]},
    )

    run_dir = run_simulation(scenario, output_root=tmp_path / "runs", run_id="stale")
    events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()]
    fills = [event for event in events if event["event"] == "fill"]

    assert any(event["event"] == "stale_candle_skipped" for event in events)
    assert len(fills) == 1
    assert fills[0]["timestamp"] == "2026-01-09"
    assert read_report(run_dir)["metrics"]["stale_candles_skipped"] == 1


def test_recorded_signals_trade_a_multi_instrument_portfolio(tmp_path):
    _write_candles(tmp_path / "demo.csv")
    _write_candles(tmp_path / "other.csv", [
        (timestamp, open_price / 2, high / 2, low / 2, close / 2, volume)
        for timestamp, open_price, high, low, close, volume in ROWS
    ])
    (tmp_path / "signals.csv").write_text(
        "timestamp,action,quantity\n2026-01-07,buy,2\n2026-01-08,sell,2\n",
        encoding="utf-8",
    )
    (tmp_path / "other-signals.csv").write_text("timestamp,action\n", encoding="utf-8")
    config = {
        "schema_version": 1,
        "name": "two-instrument-portfolio",
        "currency": "EUR",
        "initial_cash": 1000,
        "initial_positions": {"OTHER": 3},
        "initial_prices": {"OTHER": 5},
        "instruments": {
            "DEMO": {"candles": "demo.csv", "signals": "signals.csv", "currency": "EUR", "favorite": True},
            "OTHER": {"candles": "other.csv", "signals": "other-signals.csv", "currency": "EUR", "favorite": False},
        },
        "strategy": {"type": "signals_csv", "quantity": 1, "order_type": "market"},
        "fill_model": {
            "version": 1,
            "commission_fixed": 1,
            "commission_bps": 0,
            "spread_bps": 0,
            "slippage_bps": 0,
            "max_participation_pct": 1,
            "max_wait_bars": 2,
        },
    }
    scenario = tmp_path / "portfolio.json"
    scenario.write_text(json.dumps(config), encoding="utf-8")

    run_dir = run_simulation(scenario, output_root=tmp_path / "runs", run_id="portfolio")
    report = read_report(run_dir)

    assert report["metrics"]["initial_equity"] == 1015
    assert report["metrics"]["realized_pnl"] == 0
    assert report["metrics"]["ending_positions"] == {"OTHER": 3}
    assert report["metrics"]["final_equity"] == 1019.5
    assert report["favorites"] == ["DEMO"]


def test_simultaneous_buys_share_cash_in_recorded_symbol_order(tmp_path):
    for symbol in ("AAA", "BBB"):
        _write_candles(tmp_path / f"{symbol}.csv")
        (tmp_path / f"{symbol}-signals.csv").write_text(
                "timestamp,action,quantity\n2026-01-07,buy,83\n", encoding="utf-8"
        )
    config = {
        "schema_version": 1,
        "name": "cash-contention",
        "currency": "EUR",
        "initial_cash": 1000,
        "instruments": {
            symbol: {"candles": f"{symbol}.csv", "signals": f"{symbol}-signals.csv",
                     "currency": "EUR"}
            for symbol in ("BBB", "AAA")
        },
        "strategy": {"type": "signals_csv", "quantity": 83},
        "fill_model": {
            "version": 1,
            "commission_fixed": 0,
            "commission_bps": 0,
            "spread_bps": 0,
            "slippage_bps": 0,
            "max_participation_pct": 1,
            "max_wait_bars": 2,
        },
    }
    scenario = tmp_path / "cash.json"
    scenario.write_text(json.dumps(config), encoding="utf-8")

    run_dir = run_simulation(scenario, output_root=tmp_path / "runs", run_id="cash")
    events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()]
    fills = [event for event in events if event["event"] == "fill"]
    rejected = [event for event in events if event["event"] == "order_rejected"]

    assert [fill["symbol"] for fill in fills] == ["AAA"]
    assert fills[0]["quantity"] == 83
    assert [(event["symbol"], event["reason"]) for event in rejected] == [
        ("BBB", "insufficient_cash")
    ]


@pytest.mark.parametrize(
    ("faults", "expected_event"),
    [
        ({"reject_order_numbers": [1]}, "order_rejected"),
        ({"unknown_result_order_numbers": [1]}, "order_unknown"),
    ],
)
def test_order_faults_are_recorded_without_blind_retry(tmp_path, faults, expected_event):
    scenario = _scenario(tmp_path, faults=faults)

    run_dir = run_simulation(scenario, output_root=tmp_path / "runs", run_id="fault")
    events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()]

    assert sum(event["event"] == expected_event for event in events) == 1
    assert not any(event["event"] == "fill" for event in events)


def test_invalid_or_remote_candle_sources_fail_before_run_creation(tmp_path):
    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text())
    config["instruments"]["DEMO"]["candles"] = "https://example.com/data.csv"
    scenario.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(SimulationError, match="local"):
        validate_scenario(scenario)
    assert not (tmp_path / "runs").exists()


def test_unknown_live_or_network_settings_are_rejected(tmp_path):
    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text())
    config["broker"] = "traderepublic"
    scenario.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(SimulationError, match="unsupported scenario field"):
        validate_scenario(scenario)


def test_fetched_data_currency_must_match_portfolio_currency(tmp_path):
    scenario = _scenario(tmp_path)
    candle_path = tmp_path / "demo.csv"
    (tmp_path / "demo.metadata.json").write_text(
        json.dumps({
            "provider": "yfinance",
            "currency": "USD",
            "price_basis": "adjusted",
            "sha256": hashlib.sha256(candle_path.read_bytes()).hexdigest(),
        }),
        encoding="utf-8",
    )

    with pytest.raises(SimulationError, match="does not match fetched data currency"):
        validate_scenario(scenario)


def test_invalid_interval_in_data_provenance_is_rejected(tmp_path):
    scenario = _scenario(tmp_path)
    candle_path = tmp_path / "demo.csv"
    (tmp_path / "demo.metadata.json").write_text(
        json.dumps({
            "provider": "fixture",
            "interval": 5,
            "sha256": hashlib.sha256(candle_path.read_bytes()).hexdigest(),
        }),
        encoding="utf-8",
    )

    with pytest.raises(SimulationError, match="invalid interval in data provenance"):
        validate_scenario(scenario)


def test_duplicate_candle_timestamps_are_rejected_before_outputs(tmp_path):
    rows = [*ROWS, ROWS[-1]]
    scenario = _scenario(tmp_path, rows=rows)

    with pytest.raises(SimulationError, match="timestamp"):
        run_simulation(scenario, output_root=tmp_path / "runs", run_id="invalid")
    assert not (tmp_path / "runs").exists()


def test_explicit_yahoo_fetch_saves_adjusted_csv_and_provenance(tmp_path):
    frame = pd.DataFrame(
        {
            "Open": [10.0, 11.0],
            "High": [10.5, 11.5],
            "Low": [9.5, 10.5],
            "Close": [10.2, 11.2],
            "Volume": [100, 120],
        },
        index=pd.to_datetime(["2025-01-02", "2025-01-03"]),
    )
    calls = []

    def downloader(**kwargs):
        calls.append(kwargs)
        return frame

    paths = fetch_history(
        ["DEMO"],
        start="2025-01-01",
        end="2025-01-05",
        interval="1d",
        currency="EUR",
        output_dir=tmp_path / "history",
        downloader=downloader,
    )

    csv_path = paths["DEMO"]
    metadata = json.loads(csv_path.with_suffix(".metadata.json").read_text())
    assert csv_path.exists()
    assert metadata["provider"] == "yfinance"
    assert metadata["currency"] == "EUR"
    assert metadata["auto_adjust"] is True
    assert metadata["sha256"] == hashlib.sha256(csv_path.read_bytes()).hexdigest()
    assert calls[0]["auto_adjust"] is True
    assert calls[0]["start"] == "2025-01-01"
    assert calls[0]["end"] == "2025-01-05"

    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text())
    config["instruments"]["DEMO"]["candles"] = csv_path.relative_to(tmp_path).as_posix()
    scenario.write_text(json.dumps(config), encoding="utf-8")
    run_dir = run_simulation(scenario, output_root=tmp_path / "runs", run_id="yahoo-input")
    source = read_report(run_dir)["data_sources"][0]
    assert source["provider"] == "yfinance"
    assert source["price_basis"] == "Yahoo Finance adjusted OHLC (yfinance auto_adjust=true)"


def test_explicit_yahoo_fetch_skips_and_records_invalid_ohlc_rows(tmp_path):
    frame = pd.DataFrame(
        {
            "Open": [10.0, 11.0, 12.0],
            "High": [10.5, 11.5, 12.5],
            "Low": [9.5, 10.5, 11.5],
            "Close": [10.2, 12.0, 12.2],
            "Volume": [100, 120, 130],
        },
        index=pd.to_datetime(["2025-01-02", "2025-01-03", "2025-01-04"]),
    )

    paths = fetch_history(
        ["DEMO"], start="2025-01-01", end="2025-01-05", interval="1d", currency="EUR",
        output_dir=tmp_path / "history", downloader=lambda **kwargs: frame,
    )

    csv_path = paths["DEMO"]
    metadata = json.loads(csv_path.with_suffix(".metadata.json").read_text())
    with csv_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 2
    assert metadata["rejected_invalid_ohlc_rows"] == ["2025-01-03T00:00:00Z"]


def test_simulation_cli_validates_the_bundled_scenario(tmp_path):
    from typer.testing import CliRunner

    from cli.simulation_commands import sim_app

    scenario = _scenario(tmp_path)
    result = CliRunner().invoke(sim_app, ["validate", str(scenario)])

    assert result.exit_code == 0, result.output
    assert "DEMO" in result.output
