"""Fundamentals fetched once per day (spec 016)."""

import datetime as dt
import re

import numpy as np
import pandas as pd
import pytest

from tradingagents.dataflows import daily_cache, y_finance
from tradingagents.dataflows.symbol_utils import NoMarketDataError


@pytest.fixture()
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_cache, "get_config", lambda: {"data_cache_dir": str(tmp_path)})
    return tmp_path


def _today(monkeypatch, day):
    monkeypatch.setattr(daily_cache, "_today", lambda: day)


# --- helpers ----------------------------------------------------------------------------------


@pytest.mark.unit
def test_json_hit_skips_compute_and_new_day_recomputes(cache_dir, monkeypatch):
    calls = []
    _today(monkeypatch, "2026-09-28")
    compute = lambda: calls.append(1) or {"a": 1.5, "b": None}  # noqa: E731
    assert daily_cache.daily_json("ns", ("X",), compute) == {"a": 1.5, "b": None}
    assert daily_cache.daily_json("ns", ("X",), compute) == {"a": 1.5, "b": None}
    assert len(calls) == 1
    _today(monkeypatch, "2026-09-29")
    daily_cache.daily_json("ns", ("X",), compute)
    assert len(calls) == 2
    assert len(list((cache_dir / "ns").glob("*.json"))) == 1   # yesterday pruned


@pytest.mark.unit
def test_empty_or_failed_results_are_not_stored(cache_dir, monkeypatch):
    _today(monkeypatch, "2026-09-28")
    calls = []
    daily_cache.daily_json("ns", ("X",), lambda: calls.append(1) or {})
    daily_cache.daily_json("ns", ("X",), lambda: calls.append(1) or {})
    assert len(calls) == 2
    with pytest.raises(RuntimeError):
        daily_cache.daily_json("ns", ("Y",), lambda: (_ for _ in ()).throw(RuntimeError("down")))
    frames = []
    daily_cache.daily_frame("ns2", ("X",), lambda: frames.append(1) or pd.DataFrame())
    daily_cache.daily_frame("ns2", ("X",), lambda: frames.append(1) or pd.DataFrame())
    assert len(frames) == 2


@pytest.mark.unit
def test_corrupt_file_is_a_miss(cache_dir, monkeypatch):
    _today(monkeypatch, "2026-09-28")
    daily_cache.daily_json("ns", ("X",), lambda: {"a": 1})
    [f] = list((cache_dir / "ns").glob("*.json"))
    f.write_text("{not json", encoding="utf-8")
    assert daily_cache.daily_json("ns", ("X",), lambda: {"a": 2}) == {"a": 2}


# --- y_finance functions ------------------------------------------------------------------------


def _statement():
    cols = pd.to_datetime(["2026-06-30", "2026-03-31", "2025-12-31"])
    return pd.DataFrame({c: [1.5e9 + i, np.nan, -3.25e7] for i, c in enumerate(cols)},
                        index=["Total Revenue", "Tax Effect", "Net Income"])


def _insiders():
    return pd.DataFrame({
        "Shares": [1000, 250], "Value": [150000.0, np.nan],
        "Text": ["Sale at price 150.00", "Stock Award"],
        "Insider": ["DOE JOHN", "ROE JANE"], "Position": ["CEO", "Director"],
        "Transaction": ["", ""], "Start Date": pd.to_datetime(["2026-09-01", "2026-06-15"]),
        "Ownership": ["D", "D"],
    })


class _Ticker:
    calls: list = []

    def __init__(self, symbol):
        self.symbol = symbol

    def _hit(self, name, value):
        _Ticker.calls.append(name)
        return value

    info = property(lambda self: self._hit("info", {"longName": "Apple", "marketCap": 3.1e12,
                                                    "trailingPE": 31.2, "beta": 1.25}))
    quarterly_balance_sheet = property(lambda self: self._hit("qbs", _statement()))
    balance_sheet = property(lambda self: self._hit("bs", _statement()))
    quarterly_cashflow = property(lambda self: self._hit("qcf", _statement()))
    cashflow = property(lambda self: self._hit("cf", _statement()))
    quarterly_income_stmt = property(lambda self: self._hit("qis", _statement()))
    income_stmt = property(lambda self: self._hit("is", _statement()))
    insider_transactions = property(lambda self: self._hit("ins", _insiders()))


def _strip_time(text):
    return re.sub(r"# Data retrieved on: .*\n", "", text)


@pytest.fixture()
def yahoo(cache_dir, monkeypatch):
    _Ticker.calls = []
    monkeypatch.setattr(y_finance.yf, "Ticker", _Ticker)
    monkeypatch.setattr(y_finance, "withhold_live_profile", lambda *a: None)
    _today(monkeypatch, dt.date.today().isoformat())
    return _Ticker.calls


@pytest.mark.unit
@pytest.mark.parametrize("call", [
    lambda: y_finance.get_fundamentals("AAPL"),
    lambda: y_finance.get_balance_sheet("AAPL", "quarterly", "2026-09-28"),
    lambda: y_finance.get_cashflow("AAPL", "annual", "2026-09-28"),
    lambda: y_finance.get_income_statement("AAPL", "quarterly", "2026-09-28"),
    lambda: y_finance.get_insider_transactions("AAPL", "2026-09-28"),
])
def test_second_call_is_cached_and_identical(yahoo, call):
    first = call()
    second = call()
    assert len(yahoo) == 1
    assert _strip_time(first) == _strip_time(second)


@pytest.mark.unit
def test_point_in_time_filters_still_apply_after_a_cache_read(yahoo):
    y_finance.get_balance_sheet("AAPL", "quarterly", "2026-09-28")        # warms the cache
    early = y_finance.get_balance_sheet("AAPL", "quarterly", "2026-04-15")
    assert "2026-03-31" in early and "2026-06-30" not in early
    y_finance.get_insider_transactions("AAPL", "2026-09-28")
    old = y_finance.get_insider_transactions("AAPL", "2026-07-01")
    assert "ROE JANE" in old and "DOE JOHN" not in old
    assert len(yahoo) == 2


@pytest.mark.unit
def test_stub_info_is_not_cached(yahoo, monkeypatch):
    stub = property(lambda self: self._hit("info", {"trailingPegRatio": None}))
    monkeypatch.setattr(_Ticker, "info", stub)
    for _ in range(2):
        with pytest.raises(NoMarketDataError):
            y_finance.get_fundamentals("AAPL")
    assert yahoo.count("info") == 2
