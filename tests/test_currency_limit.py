"""Exposure per instrument currency and an optional cap (spec 047)."""

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from cli.exec_commands import exec_app
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.models import (
    BrokerOrder,
    BrokerSnapshot,
    OrderIntent,
    OrderSide,
)
from tradingagents.execution.risk import currency_exposure, currency_of
from tradingagents.execution.store import ExecutionStore

CURRENCIES = {"AAPL": "USD", "MSFT": "USD", "SAP": "EUR"}


def _payload(pct=30, currencies=CURRENCIES, universe=("AAPL", "MSFT", "SAP")):
    limits = {"allocated_capital": 100000, "max_position_pct": 50, "max_concentration_pct": 100,
              "max_daily_loss_pct": 50, "max_orders_per_day": 100, "price_band_pct": 1,
              "max_consecutive_failures": 3}
    if pct is not None:
        limits["max_currency_pct"] = pct
    payload = {"limits": limits, "universe": list(universe), "sizing_mode": "table",
               "evidence": {"enabled": False},
               "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5}}
    if currencies is not None:
        payload["currencies"] = currencies
    return payload


def _config(**kw):
    return ExecutionConfig.model_validate(_payload(**kw))


def _intent(ticker="AAPL", qty=200, side=OrderSide.BUY):
    return OrderIntent(intent_id="i", client_order_id="c", run_id="r", ticker=ticker,
                       trade_date="2026-09-30", side=side, qty=qty, limit_price=100,
                       reference_price=100, rating="Buy" if side == OrderSide.BUY else "Sell",
                       sizing_source="table", mode="paper")


def _snap(positions=None, values="auto", orders=(), currency="EUR", broker=None):
    positions = positions or {}
    if values == "auto":
        values = {s: q * 100 for s, q in positions.items()}
    return BrokerSnapshot(cash=100000, equity=100000, positions=positions, position_values=values,
                          open_orders=list(orders), market_open=True, account_mode="paper",
                          currency=currency, instrument_currencies=broker)


@pytest.fixture()
def store(tmp_path):
    return ExecutionStore(tmp_path / "state.db")


# --- config ------------------------------------------------------------------------------------


@pytest.mark.unit
def test_everything_is_optional_and_normalised():
    config = _config(pct=None, currencies=None)
    assert config.limits.max_currency_pct is None and config.currencies == {}
    assert _config(pct=None, currencies={" aapl ": " usd "}).currencies == {"AAPL": "USD"}


@pytest.mark.unit
@pytest.mark.parametrize("pct", [0, -1, 101, float("nan")])
def test_cap_must_be_a_real_percentage(pct):
    with pytest.raises(ValidationError):
        _config(pct=pct)


@pytest.mark.unit
@pytest.mark.parametrize("currencies", [{"AAPL": "DOLLAR"}, {"AAPL": "U1D"}, {"NOPE": "USD"}])
def test_bad_declarations_are_rejected(currencies):
    with pytest.raises(ValidationError):
        _config(pct=None, currencies=currencies)


@pytest.mark.unit
def test_cap_does_not_require_every_ticker_to_be_declared():
    assert _config(currencies={"AAPL": "USD"}).limits.max_currency_pct == 30


# --- currency_exposure -------------------------------------------------------------------------


@pytest.mark.unit
def test_exposure_sums_values_and_open_buys_per_currency():
    order = BrokerOrder(id="o", client_order_id="co", status="new", symbol="AAPL", side=OrderSide.BUY,
                        qty=10, filled_qty=4, limit_price=100, order_type="limit")
    snap = _snap({"MSFT": 100, "SAP": 50}, orders=[order])
    assert currency_exposure(snap, CURRENCIES) == {"USD": 10000 + 600, "EUR": 5000}


@pytest.mark.unit
@pytest.mark.parametrize("snap", [
    _snap({"MSFT": 1}, values=None),
    _snap({"MSFT": 1}, values={"MSFT": float("nan")}),
    _snap({"OTHER": 1}),
])
def test_exposure_is_none_when_data_or_declaration_is_missing(snap):
    assert currency_exposure(snap, CURRENCIES) is None


@pytest.mark.unit
def test_exposure_is_none_without_an_order_list():
    assert currency_exposure(_snap().model_copy(update={"open_orders": None}), CURRENCIES) is None


# --- broker first, config as fallback ------------------------------------------------------------


@pytest.mark.unit
def test_broker_currency_wins_over_the_config_and_config_fills_the_gaps():
    snap = _snap(broker={"msft": "gbp"})
    assert currency_of(snap, CURRENCIES, "MSFT") == "GBP"
    assert currency_of(snap, CURRENCIES, "AAPL") == "USD"
    assert currency_of(snap, {}, "AAPL") is None
    assert currency_of(_snap(), CURRENCIES, " sap ") == "EUR"


@pytest.mark.unit
def test_exposure_uses_the_broker_currency_without_any_config():
    snap = _snap({"MSFT": 100, "SAP": 50}, broker={"MSFT": "USD", "SAP": "EUR"})
    assert currency_exposure(snap, {}) == {"USD": 10000, "EUR": 5000}


@pytest.mark.unit
def test_gate_caps_on_broker_currency_when_config_is_empty(store):
    config = _config(currencies={"AAPL": "USD"})  # AAPL not held: only the fallback knows it
    snap = _snap({"MSFT": 200}, broker={"MSFT": "USD"})
    result = evaluate(_intent("AAPL", 200), snap, config, store)
    assert result.ok and result.intent.qty == 100


@pytest.mark.unit
def test_new_ticker_without_any_currency_is_rejected(store):
    config = _config(currencies={})
    result = evaluate(_intent("AAPL", 10), _snap({"MSFT": 1}, broker={"MSFT": "USD"}), config, store)
    assert not result.ok and result.reason == "risk_data_incomplete"


@pytest.mark.unit
def test_broker_says_the_base_currency_so_the_cap_does_not_apply(store):
    snap = _snap({"AAPL": 400}, broker={"AAPL": "EUR"})  # config says USD; the broker wins
    result = evaluate(_intent("AAPL", 50), snap, _config(), store)
    assert result.ok and result.intent.qty == 50


# --- Trade Republic snapshot reads the currency ---------------------------------------------------


@pytest.mark.unit
def test_trade_republic_snapshot_reports_instrument_currencies():
    import time

    from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker

    class Client:
        async def account(self):
            return {"securitiesAccountNumber": "fixture-account"}

        async def cash(self):
            return {"total": {"amount": 1000, "currency": "EUR"},
                    "available": {"amount": 900, "currency": "EUR"},
                    "dayPL": {"amount": 0, "currency": "EUR"}}

        async def portfolio(self):
            return {"items": [{
                "instrumentId": "US0378331005", "exchangeId": "LSX", "shortName": "Apple",
                "tickerSymbol": "AAPL", "currency": "USD", "quantity": "2",
                "currentValue": {"amount": "400", "currency": "EUR"},
                "averagePrice": {"amount": "180", "currency": "USD"}}]}

        async def orders(self, terminated=False):
            return {"items": []}

        async def exchange_schedule(self, exchange_id):
            return {"isOpen": True, "nextClose": time.time() + 3600}

    snapshot = TradeRepublicBroker(client_factory=Client).snapshot()
    assert snapshot.instrument_currencies == {"AAPL": "USD"}
    assert currency_exposure(snapshot, {}) == {"USD": 400.0}


# --- gate (acceptance b-e) ---------------------------------------------------------------------


@pytest.mark.unit
def test_buy_over_the_cap_is_cut_to_the_room(store):
    # 30% of 100000 = 30000; 20000 of USD held leaves room for 100 shares at 100.
    result = evaluate(_intent("AAPL", 200), _snap({"MSFT": 200}), _config(), store)
    assert result.ok and result.intent.qty == 100


@pytest.mark.unit
def test_buy_at_the_cap_is_rejected(store):
    result = evaluate(_intent("AAPL", 10), _snap({"MSFT": 300}), _config(), store)
    assert not result.ok and result.reason == "currency_limit"


@pytest.mark.unit
def test_base_currency_is_never_capped(store):
    held = {"SAP": 400}  # 40000 EUR is above 30% but EUR is the account currency
    result = evaluate(_intent("SAP", 50), _snap(held), _config(), store)
    assert result.ok and result.intent.qty == 50


@pytest.mark.unit
def test_other_currency_holdings_do_not_eat_the_room(store):
    result = evaluate(_intent("AAPL", 200), _snap({"SAP": 400}), _config(), store)
    assert result.ok and result.intent.qty == 200


@pytest.mark.unit
def test_missing_data_rejects_when_enabled(store):
    result = evaluate(_intent("AAPL", 10), _snap({"MSFT": 1}, values=None), _config(), store)
    assert not result.ok and result.reason == "risk_data_incomplete"


@pytest.mark.unit
def test_missing_data_is_ignored_when_disabled(store):
    config = _config(pct=None, currencies=None)
    assert evaluate(_intent("AAPL", 10), _snap({"OTHER": 1}), config, store).ok


@pytest.mark.unit
def test_sell_is_never_cut(store):
    result = evaluate(_intent("MSFT", 100, OrderSide.SELL), _snap({"MSFT": 300}), _config(), store)
    assert result.ok and result.intent.qty == 100


@pytest.mark.unit
def test_open_buys_count_before_they_fill(store):
    order = BrokerOrder(id="o", client_order_id="co", status="new", symbol="MSFT", side=OrderSide.BUY,
                        qty=300, filled_qty=0, limit_price=100, order_type="limit")
    result = evaluate(_intent("AAPL", 10), _snap(orders=[order]), _config(), store)
    assert not result.ok and result.reason == "currency_limit"


# --- command (acceptance a) --------------------------------------------------------------------


class _Broker:
    def __init__(self, snapshot):
        self._snapshot = snapshot

    def snapshot(self):
        return self._snapshot


@pytest.fixture()
def cli(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    monkeypatch.delenv("TRADINGAGENTS_EXEC_MODE", raising=False)
    (tmp_path / "execution.yaml").write_text(yaml.safe_dump(_payload(pct=None)), encoding="utf-8")

    def run(snapshot):
        monkeypatch.setattr("cli.exec_commands._broker", lambda live=False: _Broker(snapshot))
        return CliRunner().invoke(exec_app, ["exposure"])

    return run


@pytest.mark.unit
def test_command_sums_per_currency_and_marks_the_base(cli):
    result = cli(_snap({"MSFT": 100, "AAPL": 50, "SAP": 20}))
    assert result.exit_code == 0, result.output
    assert "USD: 15,000.00 EUR 15.0% of equity" in result.output
    assert "EUR (base): 2,000.00 EUR 2.0% of equity" in result.output


@pytest.mark.unit
def test_command_with_an_empty_book(cli):
    result = cli(_snap())
    assert result.exit_code == 0 and "No positions" in result.output


@pytest.mark.unit
def test_command_exits_non_zero_without_position_values(cli):
    result = cli(_snap({"MSFT": 1}, values=None))
    assert result.exit_code != 0 and "no position values" in result.output


@pytest.mark.unit
def test_command_names_a_ticker_with_no_currency(cli):
    result = cli(_snap({"OTHER": 1}, values={"OTHER": 100}))
    assert result.exit_code != 0 and "OTHER" in result.output
