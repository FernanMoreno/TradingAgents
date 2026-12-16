"""Decision log loading for the gate replay: formats, validation, duplicates."""

import json

import pytest

from tradingagents.replay.decisions import load_decisions
from tradingagents.simulation import SimulationError


def _jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


@pytest.mark.unit
def test_jsonl_decisions_load_with_optional_fields(tmp_path):
    path = _jsonl(tmp_path / "d.jsonl", [
        {"ticker": "aapl", "date": "2026-01-05", "rating": "Buy", "stop_loss": 95.5,
         "position_sizing": "5% of portfolio"},
        {"ticker": "MSFT", "date": "2026-01-06", "rating": "Hold"},
    ])
    decisions = load_decisions(path)
    assert [(d.ticker, d.date, d.rating) for d in decisions] == [
        ("AAPL", "2026-01-05", "Buy"), ("MSFT", "2026-01-06", "Hold")]
    assert decisions[0].stop_loss == 95.5 and decisions[0].position_sizing == "5% of portfolio"
    assert decisions[1].stop_loss is None


@pytest.mark.unit
def test_csv_decisions_load(tmp_path):
    path = tmp_path / "d.csv"
    path.write_text("ticker,date,rating,stop_loss\nAAPL,2026-01-05,Sell,\nMSFT,2026-01-06,Buy,90\n",
                    encoding="utf-8")
    decisions = load_decisions(path)
    assert decisions[0].stop_loss is None and decisions[1].stop_loss == 90.0


@pytest.mark.unit
@pytest.mark.parametrize("row", [
    {"ticker": "AAPL", "date": "2026-01-05", "rating": "Maybe"},
    {"ticker": "AAPL", "date": "01/05/2026", "rating": "Buy"},
    {"ticker": "", "date": "2026-01-05", "rating": "Buy"},
    {"ticker": "AAPL", "date": "2026-01-05", "rating": "Buy", "stop_loss": -1},
    {"ticker": "AAPL", "date": "2026-01-05", "rating": "Buy", "stop_loss": "x"},
    {"ticker": "AAPL", "date": "2026-01-05"},
])
def test_invalid_rows_are_refused_with_the_line_number(tmp_path, row):
    path = _jsonl(tmp_path / "d.jsonl", [{"ticker": "MSFT", "date": "2026-01-02", "rating": "Hold"}, row])
    with pytest.raises(SimulationError, match="line 2"):
        load_decisions(path)


@pytest.mark.unit
def test_duplicate_ticker_date_is_refused(tmp_path):
    row = {"ticker": "AAPL", "date": "2026-01-05", "rating": "Buy"}
    path = _jsonl(tmp_path / "d.jsonl", [row, {**row, "rating": "Sell"}])
    with pytest.raises(SimulationError, match="duplicate"):
        load_decisions(path)


@pytest.mark.unit
def test_unreadable_or_unknown_format_is_refused(tmp_path):
    with pytest.raises(SimulationError):
        load_decisions(tmp_path / "missing.jsonl")
    other = tmp_path / "d.txt"
    other.write_text("x", encoding="utf-8")
    with pytest.raises(SimulationError, match="jsonl or csv"):
        load_decisions(other)
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(SimulationError, match="line 1"):
        load_decisions(bad)
