"""OHLCV reuse within a run and incremental downloads (spec 014)."""

from __future__ import annotations

import contextvars
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import pytest

import tradingagents.dataflows.stockstats_utils as su

NOW = pd.Timestamp("2026-07-20 12:00")   # a Monday


def _history(end="2026-07-17", years=5, close=lambda i: 100.0 + i * 0.01):
    dates = pd.bdate_range(end=end, periods=int(years * 252))
    return pd.DataFrame({"Date": dates, "Open": 1.0, "High": 1.0, "Low": 1.0,
                         "Close": [close(i) for i in range(len(dates))], "Volume": 1000})


def _setup(tmp_path, monkeypatch, cached: pd.DataFrame | None, download, age_hours=48):
    monkeypatch.setattr(su, "get_config", lambda: {"data_cache_dir": str(tmp_path)})
    monkeypatch.setattr(su.pd.Timestamp, "today", staticmethod(lambda: NOW))
    monkeypatch.setattr(su.yf, "download", download)
    if cached is not None:
        f = tmp_path / "AAPL-YFin-data.csv"
        cached.to_csv(f, index=False)
        t = (NOW - pd.Timedelta(hours=age_hours)).to_pydatetime().timestamp()
        os.utime(f, (t, t))
    return tmp_path / "AAPL-YFin-data.csv"


def _counting(frame: pd.DataFrame, calls: list):
    def download(*a, **k):
        calls.append(k.get("start"))
        return frame.set_index("Date")
    return download


# --- run memo -------------------------------------------------------------------------------


@pytest.mark.unit
def test_scope_reads_once_per_symbol_and_date(tmp_path, monkeypatch):
    reads = []
    _setup(tmp_path, monkeypatch, _history("2026-07-20"), None, age_hours=0)
    real = su.pd.read_csv
    monkeypatch.setattr(su.pd, "read_csv", lambda *a, **k: reads.append(1) or real(*a, **k))
    with su.ohlcv_scope():
        for _ in range(5):
            su.load_ohlcv("AAPL", "2026-07-17")
    assert len(reads) == 1
    for _ in range(2):
        su.load_ohlcv("AAPL", "2026-07-17")
    assert len(reads) == 3   # outside a scope nothing is kept


@pytest.mark.unit
def test_memo_returns_copies_and_keys_on_date_and_fill(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, _history("2026-07-20"), None, age_hours=0)
    with su.ohlcv_scope():
        first = su.load_ohlcv("AAPL", "2026-07-17")
        first.loc[first.index[-1], "Close"] = -1.0
        again = su.load_ohlcv("AAPL", "2026-07-17")
        assert again["Close"].iloc[-1] != -1.0
        earlier = su.load_ohlcv("AAPL", "2026-07-10")
        assert earlier["Date"].max() < again["Date"].max()   # no look-ahead through the memo
        raw = su.load_ohlcv("AAPL", "2026-07-17", fill_gaps=False)
        assert len(raw) <= len(again)


@pytest.mark.unit
def test_scopes_are_isolated_per_thread_and_nested_scopes_share(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, _history("2026-07-20"), None, age_hours=0)
    seen = []

    def worker():
        with su.ohlcv_scope():
            su.load_ohlcv("AAPL", "2026-07-17")
            seen.append(id(su._memo.get()))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(seen)) == 2

    with su.ohlcv_scope():
        outer = su._memo.get()
        with su.ohlcv_scope():
            assert su._memo.get() is outer


@pytest.mark.unit
def test_memo_reaches_threads_that_copy_the_context(tmp_path, monkeypatch):
    reads = []
    _setup(tmp_path, monkeypatch, _history("2026-07-20"), None, age_hours=0)
    real = su.pd.read_csv
    monkeypatch.setattr(su.pd, "read_csv", lambda *a, **k: reads.append(1) or real(*a, **k))
    with su.ohlcv_scope(), ThreadPoolExecutor(2) as pool:
        su.load_ohlcv("AAPL", "2026-07-17")
        ctx = contextvars.copy_context()
        pool.submit(ctx.run, su.load_ohlcv, "AAPL", "2026-07-17").result()
    assert len(reads) == 1


@pytest.mark.unit
def test_run_ticker_scopes_reference_price_and_evidence(tmp_path):
    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.broker.fake import FakeBroker
    from tradingagents.execution.config import ExecutionConfig
    from tradingagents.execution.runner import run_ticker
    from tradingagents.execution.store import ExecutionStore

    scopes = []

    class Graph:
        def propagate(self, ticker, trade_date, portfolio=None):
            scopes.append(su._memo.get())
            return {"final_decision_structured": {"rating": "Buy"}, "trader_proposal_structured": None}, "Buy"

    def price(ticker):
        scopes.append(su._memo.get())
        return 100.0

    def evidence(ticker, date, side):
        from tradingagents.evidence.models import EvidenceSummary
        scopes.append(su._memo.get())
        return EvidenceSummary(ticker=ticker, strength="strong")

    config = ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 1e4, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL"], "sizing_mode": "table", "rating_weights": {"Buy": 1.0},
        "vote_runs": 1, "vote_quorum": 1})
    store = ExecutionStore(tmp_path / "s.db")
    run_ticker(Graph(), "AAPL", "2026-09-28", config, FakeBroker(cash=1e4, equity=1e4), store,
               AuditLog(store), run_id="r", reference_price=price, evidence_fn=evidence)
    assert len(scopes) == 3 and scopes[0] is not None and all(s is scopes[0] for s in scopes)
    assert su._memo.get() is None


@pytest.mark.unit
def test_cli_run_reuses_ohlcv_for_historical_reference_price(tmp_path, monkeypatch):
    import time

    from typer.testing import CliRunner

    import cli.exec_commands as ec
    from tradingagents.execution.broker.fake import FakeBroker
    from tradingagents.graph import trading_graph

    trade_date = "2026-01-12"
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "paper")
    (tmp_path / "execution.yaml").write_text(
        "limits: {allocated_capital: 10000, max_position_pct: 10, "
        "max_concentration_pct: 25, max_daily_loss_pct: 2, max_orders_per_day: 5, "
        "price_band_pct: 1, max_consecutive_failures: 3}\n"
        "universe: [AAPL]\nsizing_mode: table\nrating_weights: {Buy: 1.0}\n"
        "evidence: {enabled: false}\nconcurrency: 1\n",
        encoding="utf-8",
    )
    reads = []

    def load(symbol, date, fill_gaps=True):
        reads.append((symbol, date, fill_gaps))
        return pd.DataFrame({"Close": [100.0]})

    monkeypatch.setattr(su, "_load_ohlcv", load)
    monkeypatch.setattr("tradingagents.dataflows.utils.get_current_date", lambda: "2026-10-08")
    monkeypatch.setattr(
        ec, "_broker",
        lambda live=False: FakeBroker(cash=10000, equity=10000, next_close=time.time() + 8 * 3600),
    )
    monkeypatch.setattr(ec, "_telegram", lambda _policy: (None, None))

    class Graph:
        config = {}

        def propagate(self, ticker, requested_date, portfolio=None):
            su.load_ohlcv(ticker, requested_date)
            return {"final_decision_structured": {"rating": "Buy"},
                    "trader_proposal_structured": None}, "Buy"

    monkeypatch.setattr(trading_graph, "TradingAgentsGraph", lambda **_kwargs: Graph())
    result = CliRunner().invoke(ec.exec_app, ["run", "--universe", "--date", trade_date])

    assert result.exit_code == 0, result.output
    assert reads == [("AAPL", trade_date, True)]


@pytest.mark.unit
def test_reference_price_loads_prices_when_no_run_memo_exists(monkeypatch):
    import cli.exec_commands as ec

    reads = []

    def load(symbol, date, fill_gaps=True):
        reads.append((symbol, date, fill_gaps))
        return pd.DataFrame({"Close": [98.0, 101.5]})

    monkeypatch.setattr(su, "_load_ohlcv", load)
    monkeypatch.setattr("tradingagents.dataflows.utils.get_current_date", lambda: "2026-10-08")

    assert ec._reference_price("AAPL") == 101.5
    assert reads == [("AAPL", "2026-10-08", True)]


# --- incremental download ---------------------------------------------------------------------


@pytest.mark.unit
def test_stale_cache_downloads_only_the_tail(tmp_path, monkeypatch):
    full = _history("2026-07-20")
    cached = full[full["Date"] <= pd.Timestamp("2026-07-16")]   # same prices, two days short
    tail = full[full["Date"] >= pd.Timestamp("2026-07-10")]
    calls = []
    f = _setup(tmp_path, monkeypatch, cached, _counting(tail, calls))
    out = su.load_ohlcv("AAPL", "2026-07-20")
    assert len(calls) == 1 and pd.Timestamp(calls[0]) >= pd.Timestamp("2026-07-10")
    assert out["Date"].max() == pd.Timestamp("2026-07-20")
    saved = pd.read_csv(f, parse_dates=["Date"])
    assert saved["Date"].is_unique and len(saved) == len(full)


@pytest.mark.unit
def test_adjusted_history_triggers_a_full_download(tmp_path, monkeypatch):
    cached = _history("2026-07-16")
    adjusted = _history("2026-07-20", close=lambda i: (100.0 + i * 0.01) * 0.98)   # dividend
    calls = []

    def download(*a, **k):
        calls.append(k.get("start"))
        frame = adjusted if len(calls) > 1 else adjusted[adjusted["Date"] >= pd.Timestamp("2026-07-10")]
        return frame.set_index("Date")

    f = _setup(tmp_path, monkeypatch, cached, download)
    su.load_ohlcv("AAPL", "2026-07-20")
    assert len(calls) == 2   # tail first, then the full reload
    saved = pd.read_csv(f, parse_dates=["Date"])
    assert len(saved) == len(adjusted)
    assert saved["Close"].iloc[0] == pytest.approx(adjusted["Close"].iloc[0])


@pytest.mark.unit
@pytest.mark.parametrize("cached", [
    _history("2026-07-16", years=1),            # too little history
    _history("2026-06-01"),                      # last date too old
])
def test_short_or_old_cache_downloads_everything(tmp_path, monkeypatch, cached):
    calls = []
    _setup(tmp_path, monkeypatch, cached, _counting(_history("2026-07-20"), calls))
    su.load_ohlcv("AAPL", "2026-07-20")
    assert len(calls) == 1
    assert pd.Timestamp(calls[0]) < pd.Timestamp("2022-01-01")   # the 5-year start
