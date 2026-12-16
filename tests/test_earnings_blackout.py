"""Earnings blackout window for new buys (spec 046)."""

from datetime import date

import pytest
from pydantic import ValidationError

from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.earnings import (
    ConfigEarnings,
    EarningsInfo,
    YahooEarnings,
    assess,
    earnings_source,
)
from tradingagents.execution.gate import evaluate
from tradingagents.execution.models import BrokerSnapshot, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore

TRADE_DAY = "2026-09-30"


def _config(blackout=None, **extra):
    limits = {"allocated_capital": 100000, "max_position_pct": 50, "max_concentration_pct": 100,
              "max_daily_loss_pct": 50, "max_orders_per_day": 100, "price_band_pct": 1,
              "max_consecutive_failures": 3}
    payload = {"limits": limits, "universe": ["AAPL"], "sizing_mode": "table",
               "evidence": {"enabled": False},
               "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5}}
    if blackout is not None:
        payload["earnings_blackout"] = blackout
    payload.update(extra)
    return ExecutionConfig.model_validate(payload)


def _intent(qty=100, side=OrderSide.BUY):
    return OrderIntent(intent_id="i", client_order_id="c", run_id="r", ticker="AAPL",
                       trade_date=TRADE_DAY, side=side, qty=qty, limit_price=100,
                       reference_price=100, rating="Buy" if side == OrderSide.BUY else "Sell",
                       sizing_source="table", mode="paper")


def _snap(positions=None):
    positions = positions or {}
    return BrokerSnapshot(cash=100000, equity=100000, positions=positions,
                          position_values={s: q * 100 for s, q in positions.items()},
                          open_orders=[], market_open=True, account_mode="paper")


class _Source:
    def __init__(self, next_date=None, last_date=None, confirmed=True, error=None, raw=None):
        self.info = EarningsInfo(next_date, last_date, "fake", confirmed)
        self.error, self.raw, self.calls = error, raw, []

    def lookup(self, ticker, as_of, days_before):
        self.calls.append((ticker, as_of, days_before))
        if self.error:
            raise self.error
        return self.raw if self.raw is not None else self.info


@pytest.fixture()
def store(tmp_path):
    return ExecutionStore(tmp_path / "state.db")


# --- config ------------------------------------------------------------------------------------


@pytest.mark.unit
def test_blackout_is_off_by_default_and_reads_nothing():
    config = _config()
    assert config.earnings_blackout is None and earnings_source(config) is None


@pytest.mark.unit
@pytest.mark.parametrize("bad", [{"days_before": -1}, {"days_before": 31}, {"days_after": 31},
                                 {"fraction": 0}, {"fraction": 1}, {"action": "halve"},
                                 {"dates": {"AAPL": ["not-a-date"]}}, {"dates": {"MSFT": ["2026-10-02"]}},
                                 {"surprise": 1}])
def test_bad_blackout_config_is_rejected(bad):
    with pytest.raises(ValidationError):
        _config(bad)


@pytest.mark.unit
def test_config_dates_are_normalised():
    config = _config({"dates": {" aapl ": ["2026-10-02", "2026-10-02"]}})
    assert config.earnings_blackout.dates == {"AAPL": [date(2026, 10, 2)]}


# --- assess ------------------------------------------------------------------------------------


def _policy(**kw):
    return _config({"days_before": 3, "days_after": 2, **kw}).earnings_blackout


@pytest.mark.unit
@pytest.mark.parametrize("next_date,status,away", [
    (date(2026, 9, 30), "inside", 0), (date(2026, 10, 3), "inside", 3),
    (date(2026, 10, 4), "outside", 4)])
def test_next_date_window(next_date, status, away):
    detail = assess(EarningsInfo(next_date, None, "config", True), TRADE_DAY, _policy())
    assert detail["status"] == status and detail["days_away"] == away


@pytest.mark.unit
def test_recent_release_counts_inside_days_after_only():
    inside = assess(EarningsInfo(date(2026, 11, 1), date(2026, 9, 28), "config", True), TRADE_DAY, _policy())
    outside = assess(EarningsInfo(date(2026, 11, 1), date(2026, 9, 27), "config", True), TRADE_DAY, _policy())
    assert inside["status"] == "inside" and inside["days_away"] == -2
    assert outside["status"] == "outside"


@pytest.mark.unit
@pytest.mark.parametrize("info", [None, "2026-10-02", EarningsInfo(None, None, "x", True),
                                  EarningsInfo(None, date(2026, 1, 1), "x", True)])
def test_missing_or_unusable_info_is_unknown(info):
    detail = assess(info, TRADE_DAY, _policy())
    assert detail == {"status": "unknown", "reason": "earnings_date_unknown"}


@pytest.mark.unit
def test_bad_decision_date_is_unknown():
    assert assess(EarningsInfo(date(2026, 10, 1), None, "x", True), "garbage", _policy())["status"] == "unknown"


# --- gate (acceptance a-f) ---------------------------------------------------------------------


@pytest.mark.unit
def test_buy_two_days_before_a_known_date_is_blocked(store):
    source = _Source(next_date=date(2026, 10, 2))
    result = evaluate(_intent(), _snap(), _config({}), store, earnings=source)
    assert not result.ok and result.reason == "earnings_blackout"
    assert result.earnings["date"] == "2026-10-02" and result.earnings["source"] == "fake"
    assert result.earnings["window"] == {"days_before": 3, "days_after": 0}


@pytest.mark.unit
def test_reduce_halves_the_buy(store):
    config = _config({"action": "reduce", "fraction": 0.5})
    result = evaluate(_intent(101), _snap(), config, store, earnings=_Source(next_date=date(2026, 10, 2)))
    assert result.ok and result.intent.qty == 50 and result.earnings["status"] == "inside"


@pytest.mark.unit
def test_reduce_to_zero_is_a_rejection(store):
    config = _config({"action": "reduce", "fraction": 0.5})
    result = evaluate(_intent(1), _snap(), config, store, earnings=_Source(next_date=date(2026, 10, 2)))
    assert not result.ok and result.reason == "earnings_blackout"


@pytest.mark.unit
def test_buy_outside_the_window_is_untouched(store):
    result = evaluate(_intent(), _snap(), _config({}), store, earnings=_Source(next_date=date(2026, 10, 20)))
    assert result.ok and result.intent.qty == 100 and result.earnings["status"] == "outside"


@pytest.mark.unit
def test_unknown_date_does_not_block_and_is_audited(store):
    result = evaluate(_intent(), _snap(), _config({}), store, earnings=_Source(raw=None, next_date=None))
    assert result.ok and result.intent.qty == 100
    assert result.earnings == {"status": "unknown", "reason": "earnings_date_unknown"}


@pytest.mark.unit
@pytest.mark.parametrize("source", [_Source(error=RuntimeError("down")), _Source(raw="not-a-date"),
                                    _Source(raw=12345), None])
def test_a_bad_provider_fails_to_unknown_not_to_a_crash(store, source):
    result = evaluate(_intent(), _snap(), _config({}), store, earnings=source)
    assert result.ok and result.earnings["status"] == "unknown"


@pytest.mark.unit
def test_sell_is_never_checked(store):
    source = _Source(next_date=date(2026, 10, 1))
    result = evaluate(_intent(10, OrderSide.SELL), _snap({"AAPL": 50}), _config({}), store, earnings=source)
    assert result.ok and result.earnings is None and source.calls == []


@pytest.mark.unit
def test_disabled_blackout_reads_nothing_and_changes_nothing(store):
    source = _Source(next_date=date(2026, 10, 1))
    result = evaluate(_intent(), _snap(), _config(), store, earnings=source)
    assert result.ok and result.intent.qty == 100 and result.earnings is None and source.calls == []


@pytest.mark.unit
def test_gate_asks_with_the_ticker_decision_date_and_window(store):
    source = _Source(next_date=date(2026, 10, 20))
    evaluate(_intent(), _snap(), _config({"days_before": 5}), store, earnings=source)
    assert source.calls == [("AAPL", TRADE_DAY, 5)]


# --- sources -----------------------------------------------------------------------------------


@pytest.mark.unit
def test_config_source_finds_nearest_next_and_latest_past_and_is_confirmed():
    policy = _config({"dates": {"AAPL": ["2026-07-30", "2026-10-29", "2026-10-02", "2026-09-01"]}}).earnings_blackout
    info = ConfigEarnings(policy).lookup("aapl", TRADE_DAY, 3)
    assert info == EarningsInfo(date(2026, 10, 2), date(2026, 9, 1), "config", True)
    assert ConfigEarnings(policy).lookup("MSFT", TRADE_DAY, 3) is None


def _yahoo(values, calls=None):
    def fetch(ticker, timeout):
        if calls is not None:
            calls.append(ticker)
        if isinstance(values, Exception):
            raise values
        return values
    return YahooEarnings(fetcher=fetch)


@pytest.mark.unit
def test_yahoo_keeps_a_near_date_but_flags_it_unconfirmed():
    info = _yahoo([date(2026, 10, 2), date(2026, 7, 30)]).lookup("AAPL", TRADE_DAY, 3)
    assert info == EarningsInfo(date(2026, 10, 2), date(2026, 7, 30), "yahoo", False)


@pytest.mark.unit
def test_yahoo_drops_a_far_projection():
    info = _yahoo([date(2027, 1, 28), date(2026, 7, 30)]).lookup("AAPL", TRADE_DAY, 3)
    assert info.next_date is None and info.last_date == date(2026, 7, 30)


@pytest.mark.unit
@pytest.mark.parametrize("values", [[], None, ["junk", 5, None], RuntimeError("net")])
def test_yahoo_garbage_or_failure_is_none(values):
    assert _yahoo(values).lookup("AAPL", TRADE_DAY, 3) is None


@pytest.mark.unit
def test_yahoo_caches_results_but_not_failures():
    calls = []
    ok = _yahoo([date(2026, 10, 2)], calls)
    ok.lookup("AAPL", TRADE_DAY, 3), ok.lookup("AAPL", TRADE_DAY, 3)
    assert calls == ["AAPL"]
    bad = _yahoo(RuntimeError("net"), calls)
    bad.lookup("AAPL", TRADE_DAY, 3), bad.lookup("AAPL", TRADE_DAY, 3)
    assert calls.count("AAPL") == 3


@pytest.mark.unit
def test_operator_dates_win_over_yahoo(monkeypatch):
    config = _config({"use_yahoo": True, "dates": {"AAPL": ["2026-10-20"]}})
    source = earnings_source(config)
    info = source.lookup("AAPL", TRADE_DAY, 3)
    assert info.source == "config" and info.confirmed


@pytest.mark.unit
def test_yahoo_is_not_built_unless_enabled():
    layered = earnings_source(_config({}))
    assert len(layered._sources) == 1
    assert len(earnings_source(_config({"use_yahoo": True}))._sources) == 2


# --- call sites --------------------------------------------------------------------------------


@pytest.mark.unit
def test_production_call_sites_pass_the_earnings_source_and_runner_audits_it():
    import inspect

    from tradingagents.execution import pending, post_fill, runner

    for module in (runner, pending, post_fill):
        assert "earnings=earnings_source(config)" in inspect.getsource(module), module.__name__
    assert '"earnings": result.earnings' in inspect.getsource(runner)
