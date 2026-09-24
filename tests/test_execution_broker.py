"""BrokerPort contract, run against FakeBroker and AlpacaBroker with a fake SDK client."""

from types import SimpleNamespace

import pytest

from tradingagents.execution.broker.alpaca import AlpacaBroker
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.broker.port import BrokerUnknownResult, ModeMismatch
from tradingagents.execution.models import OrderIntent, OrderSide


def _intent(cid="ta-1", qty=2, side=OrderSide.BUY):
    return OrderIntent(
        intent_id="i", client_order_id=cid, run_id="r", ticker="AAPL", trade_date="2026-09-25",
        side=side, qty=qty, limit_price=101.0, reference_price=100.0, rating="Buy",
        sizing_source="table", mode="paper",
    )


class FakeTradingClient:
    """Stands in for alpaca.trading.client.TradingClient."""

    def __init__(self, paper_account=True):
        self.orders = {}
        self.fail_submit = None
        self.paper_account = paper_account

    def get_account(self):
        return SimpleNamespace(cash="1000", equity="1500", last_equity="1600",
                               account_number="PA123" if self.paper_account else "123")

    def get_all_positions(self):
        return [SimpleNamespace(symbol="MSFT", qty="4", avg_entry_price="300", market_value="1240")]

    def get_orders(self, filter=None):
        return list(self.orders.values())

    def get_clock(self):
        return SimpleNamespace(is_open=True, next_open=None, next_close=None)

    def get_order_by_client_id(self, client_id):
        if client_id not in self.orders:
            raise LookupError("not found")
        return self.orders[client_id]

    def submit_order(self, order_data):
        if self.fail_submit:
            raise self.fail_submit
        order = SimpleNamespace(id=f"o-{len(self.orders)}", client_order_id=order_data.client_order_id,
                                status="accepted", filled_qty="0", symbol=order_data.symbol)
        self.orders[order_data.client_order_id] = order
        return order

    def cancel_order_by_id(self, order_id):
        pass


def _request_factory(**kwargs):
    return SimpleNamespace(**kwargs)


@pytest.fixture(params=["fake", "alpaca"])
def broker(request):
    if request.param == "fake":
        return FakeBroker(cash=1000.0, equity=1500.0, positions={"MSFT": 4}, mode="paper")
    return AlpacaBroker(paper=True, client=FakeTradingClient(), request_factory=_request_factory)


@pytest.mark.unit
def test_snapshot_reports_mode_cash_and_positions(broker):
    snap = broker.snapshot()
    assert snap.account_mode == "paper"
    assert snap.cash == pytest.approx(1000.0)
    assert snap.position_qty("MSFT") == 4
    assert snap.position_qty("AAPL") == 0


@pytest.mark.unit
def test_clock_reports_market_open(broker):
    assert broker.clock().is_open is True


@pytest.mark.unit
def test_submit_is_idempotent_by_client_order_id(broker):
    first = broker.submit_limit(_intent())
    assert broker.find_order("ta-1").id == first.id
    assert broker.find_order("ta-missing") is None


@pytest.mark.unit
def test_alpaca_network_error_is_reported_as_unknown_result():
    client = FakeTradingClient()
    client.fail_submit = ConnectionError("reset")
    broker = AlpacaBroker(paper=True, client=client, request_factory=_request_factory)
    with pytest.raises(BrokerUnknownResult):
        broker.submit_limit(_intent())


@pytest.mark.unit
def test_alpaca_mode_mismatch_is_detected():
    broker = AlpacaBroker(paper=True, client=FakeTradingClient(paper_account=False),
                          request_factory=_request_factory)
    with pytest.raises(ModeMismatch):
        broker.snapshot()


@pytest.mark.unit
def test_alpaca_rejects_non_equity_symbols():
    broker = AlpacaBroker(paper=True, client=FakeTradingClient(), request_factory=_request_factory)
    intent = _intent().model_copy(update={"ticker": "BTC/USD"})
    with pytest.raises(ValueError):
        broker.submit_limit(intent)


@pytest.mark.unit
def test_default_request_factory_builds_a_real_alpaca_limit_order():
    pytest.importorskip("alpaca")
    from alpaca.trading.enums import OrderSide as AlpacaSide, TimeInForce

    from tradingagents.execution.broker.alpaca import _default_request_factory

    request = _default_request_factory(symbol="AAPL", qty=2, side="buy", limit_price=101.0,
                                       client_order_id="ta-1")
    assert request.side == AlpacaSide.BUY
    assert request.time_in_force == TimeInForce.DAY
    assert request.limit_price == 101.0 and request.client_order_id == "ta-1"


@pytest.mark.unit
def test_fake_broker_can_simulate_unknown_result():
    broker = FakeBroker(cash=1000.0, equity=1000.0, mode="paper", fail_next="unknown")
    with pytest.raises(BrokerUnknownResult):
        broker.submit_limit(_intent())
    # The order still reached the venue; reconciliation finds it.
    assert broker.find_order("ta-1") is not None
