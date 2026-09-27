"""Indicator series: same output as before, without per-row work (spec 015)."""

import numpy as np
import pandas as pd
import pytest

import tradingagents.dataflows.stockstats_utils as su
from tradingagents.dataflows import y_finance

INDICATORS = ["rsi", "macd", "macds", "boll_ub", "close_50_sma", "atr", "vwma"]


def _prices(n=400):
    rng = np.random.default_rng(7)
    close = 100 + np.cumsum(rng.normal(0, 1, n))
    dates = pd.bdate_range(end="2026-07-17", periods=n)
    return pd.DataFrame({"Date": dates, "Open": close, "High": close + 1, "Low": close - 1,
                         "Close": close, "Volume": rng.integers(1_000, 5_000, n)})


def _reference(data, indicator):
    """The pre-015 algorithm: wrap, format dates, iterrows."""
    from stockstats import wrap

    df = wrap(data.copy())
    df["Date"] = df["Date"].dt.strftime("%Y-%m-%d")
    df[indicator]
    out = {}
    for _, row in df.iterrows():
        value = row[indicator]
        out[row["Date"]] = "N/A" if pd.isna(value) else str(value)
    return out


@pytest.fixture()
def loads(monkeypatch):
    calls = []
    data = _prices()

    def fake_load(symbol, curr_date, fill_gaps=True):
        calls.append((symbol, curr_date))
        return data.copy()

    monkeypatch.setattr(su, "_load_ohlcv", fake_load)
    return data, calls


@pytest.mark.unit
@pytest.mark.parametrize("indicator", INDICATORS)
def test_output_is_identical_to_the_row_by_row_version(loads, indicator):
    data, _ = loads
    assert y_finance._get_stock_stats_bulk("AAPL", indicator, "2026-07-17") == _reference(data, indicator)


@pytest.mark.unit
def test_all_indicators_share_one_load_inside_a_run(loads):
    _, calls = loads
    with su.ohlcv_scope():
        for indicator in INDICATORS:
            y_finance._get_stock_stats_bulk("AAPL", indicator, "2026-07-17")
    assert len(calls) == 1


@pytest.mark.unit
def test_shared_frame_does_not_leak_between_dates(loads):
    data, calls = loads
    with su.ohlcv_scope():
        a = y_finance._get_stock_stats_bulk("AAPL", "rsi", "2026-07-17")
        b = y_finance._get_stock_stats_bulk("AAPL", "rsi", "2026-07-10")
    assert len(calls) == 2 and a == b   # same fake frame, but keyed separately by date


@pytest.mark.unit
def test_no_row_by_row_iteration(loads, monkeypatch):
    def boom(self):
        raise AssertionError("iterrows is too slow for 5 years of rows")

    monkeypatch.setattr(pd.DataFrame, "iterrows", boom)
    assert y_finance._get_stock_stats_bulk("AAPL", "rsi", "2026-07-17")


@pytest.mark.unit
def test_wrapped_frame_is_reused_across_indicators(loads, monkeypatch):
    import stockstats

    wraps = []
    real = stockstats.wrap
    # stockstats also wraps internally; count only wraps of plain price frames.
    monkeypatch.setattr(stockstats, "wrap",
                        lambda df: (type(df) is pd.DataFrame and wraps.append(1)) or real(df))
    with su.ohlcv_scope():
        for indicator in INDICATORS:
            y_finance._get_stock_stats_bulk("AAPL", indicator, "2026-07-17")
    assert len(wraps) == 1
