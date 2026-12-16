"""Order size limited to a share of average daily volume (spec 045)."""

from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.liquidity import YahooLiquidity, liquidity_source
from tradingagents.execution.models import BrokerSnapshot, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore


def _config(pct=10, window=None, **limits):
    base = {"allocated_capital": 100000, "max_position_pct": 50, "max_concentration_pct": 100,
            "max_daily_loss_pct": 50, "max_orders_per_day": 100, "price_band_pct": 1,
            "max_consecutive_failures": 3}
    if pct is not None:
        base["max_adv_participation_pct"] = pct
    if window is not None:
        base["adv_window_days"] = window
    base.update(limits)
    return ExecutionConfig.model_validate({
        "limits": base, "universe": ["AAPL"], "sizing_mode": "table", "evidence": {"enabled": False},
        "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5}})


def _intent(qty=100, side=OrderSide.BUY):
    return OrderIntent(intent_id="i", client_order_id="c", run_id="r", ticker="AAPL",
                       trade_date="2026-09-30", side=side, qty=qty, limit_price=100,
                       reference_price=100, rating="Buy" if side == OrderSide.BUY else "Sell",
                       sizing_source="table", mode="paper")


def _snap(positions=None):
    positions = positions or {}
    return BrokerSnapshot(cash=100000, equity=100000, positions=positions,
                          position_values={s: q * 100 for s, q in positions.items()},
                          open_orders=[], market_open=True, account_mode="paper")


class _Source:
    def __init__(self, adv=None, error=None):
        self.adv_value, self.error, self.calls = adv, error, []

    def adv(self, ticker, as_of, window_days):
        self.calls.append((ticker, as_of, window_days))
        if self.error:
            raise self.error
        return self.adv_value


@pytest.fixture()
def store(tmp_path):
    return ExecutionStore(tmp_path / "state.db")


# --- config ----------------------------------------------------------------------------------


@pytest.mark.unit
def test_limit_is_optional_with_a_default_window():
    config = _config(pct=None)
    assert config.limits.max_adv_participation_pct is None and config.limits.adv_window_days == 20


@pytest.mark.unit
@pytest.mark.parametrize("pct", [0, -5, 101, float("nan")])
def test_participation_must_be_a_real_percentage(pct):
    with pytest.raises(ValidationError):
        _config(pct=pct)


@pytest.mark.unit
@pytest.mark.parametrize("window", [0, 251])
def test_window_is_bounded(window):
    with pytest.raises(ValidationError):
        _config(window=window)


@pytest.mark.unit
def test_no_source_is_built_when_the_limit_is_unset():
    assert liquidity_source(_config(pct=None)) is None
    assert liquidity_source(_config(pct=10)) is not None


# --- gate ------------------------------------------------------------------------------------


@pytest.mark.unit
def test_an_order_above_the_participation_is_cut(store):
    result = evaluate(_intent(100), _snap(), _config(10), store, liquidity=_Source(300))
    assert result.ok and result.intent.qty == 30
    assert result.liquidity == {"adv": 300, "pct": 10, "window_days": 20}


@pytest.mark.unit
def test_an_order_within_the_participation_is_untouched(store):
    result = evaluate(_intent(20), _snap(), _config(10), store, liquidity=_Source(300))
    assert result.ok and result.intent.qty == 20


@pytest.mark.unit
def test_an_allowance_below_one_share_is_rejected(store):
    result = evaluate(_intent(5), _snap(), _config(10), store, liquidity=_Source(9))
    assert not result.ok and result.reason == "adv_limit"


@pytest.mark.unit
@pytest.mark.parametrize("source", [None, _Source(None), _Source(0), _Source(float("nan")),
                                    _Source(error=TimeoutError("slow")),
                                    _Source(error=RuntimeError("boom"))])
def test_missing_or_broken_liquidity_fails_closed(store, source):
    result = evaluate(_intent(5), _snap(), _config(10), store, liquidity=source)
    assert not result.ok and result.reason == "liquidity_data_unavailable"


@pytest.mark.unit
def test_the_source_is_asked_for_the_decision_date_and_window(store):
    source = _Source(10000)
    evaluate(_intent(5), _snap(), _config(10, window=30), store, liquidity=source)
    assert source.calls == [("AAPL", "2026-09-30", 30)]


@pytest.mark.unit
def test_a_sell_is_never_cut_and_never_reads_liquidity(store):
    source = _Source(1)
    result = evaluate(_intent(10, OrderSide.SELL), _snap({"AAPL": 10}), _config(10), store,
                      liquidity=source)
    assert result.ok and result.intent.qty == 10 and source.calls == []


@pytest.mark.unit
def test_an_unset_limit_reads_nothing(store):
    source = _Source(1)
    result = evaluate(_intent(100), _snap(), _config(pct=None), store, liquidity=source)
    assert result.ok and result.intent.qty == 100 and source.calls == []
    assert result.liquidity is None


# --- Yahoo adapter, offline --------------------------------------------------------------------


def _bars(days_back_start, count, volume=1000, today=date(2026, 9, 30)):
    rows = []
    for i in range(count):
        day = today - timedelta(days=days_back_start - i)
        rows.append((day.isoformat(), volume))
    return rows


def _fetcher(rows):
    def fetch(ticker, timeout_seconds):
        return rows
    return fetch


@pytest.mark.unit
def test_adv_is_the_mean_volume_of_completed_bars_before_the_date():
    rows = _bars(25, 24, volume=1000) + [("2026-09-30", 999999)]  # today's partial bar must not count
    source = YahooLiquidity(history_fetcher=_fetcher(rows))
    assert source.adv("AAPL", "2026-09-30", 20) == 1000


@pytest.mark.unit
def test_adv_uses_only_the_requested_window():
    rows = [(d, 100) for d, _ in _bars(40, 20)] + [(d, 500) for d, _ in _bars(20, 20)]
    source = YahooLiquidity(history_fetcher=_fetcher(rows))
    assert source.adv("AAPL", "2026-09-30", 10) == 500


@pytest.mark.unit
def test_stale_or_short_history_is_unavailable():
    stale = _bars(60, 25)  # latest bar is far older than the allowed lag
    assert YahooLiquidity(history_fetcher=_fetcher(stale)).adv("AAPL", "2026-09-30", 20) is None
    short = _bars(5, 3)
    assert YahooLiquidity(history_fetcher=_fetcher(short)).adv("AAPL", "2026-09-30", 20) is None


@pytest.mark.unit
def test_a_fetch_failure_is_unavailable_not_an_exception():
    def boom(ticker, timeout_seconds):
        raise RuntimeError("network down")
    assert YahooLiquidity(history_fetcher=boom).adv("AAPL", "2026-09-30", 20) is None


@pytest.mark.unit
def test_a_second_request_is_served_from_the_cache():
    calls = []

    def fetch(ticker, timeout_seconds):
        calls.append(ticker)
        return _bars(25, 24)

    source = YahooLiquidity(history_fetcher=fetch)
    source.adv("AAPL", "2026-09-30", 20)
    source.adv("AAPL", "2026-09-30", 20)
    assert calls == ["AAPL"]


@pytest.mark.unit
def test_bad_rows_are_ignored():
    rows = _bars(25, 24) + [("not-a-date", 5), ("2026-09-29", -4), ("2026-09-28", float("nan"))]
    assert YahooLiquidity(history_fetcher=_fetcher(rows)).adv("AAPL", "2026-09-30", 20) == 1000


# --- call sites and replay ---------------------------------------------------------------------


@pytest.mark.unit
def test_production_call_sites_pass_the_liquidity_source():
    import inspect

    from tradingagents.execution import pending, post_fill, runner

    for module in (runner, pending, post_fill):
        assert "liquidity=liquidity_source(config)" in inspect.getsource(module), module.__name__
