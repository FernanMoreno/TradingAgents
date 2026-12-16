import time

import pytest

from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker, _process_id
from tradingagents.execution.models import OrderIntent, OrderSide


class OrderClient:
    def __init__(self, *, ask=100.1, submit_error=None):
        self.ask = ask
        self.submit_error = submit_error
        self.submissions = []

    async def instrument(self, isin):
        return {
            "isin": isin,
            "exchangeId": "LSX",
            "tickerSymbol": "AAPL",
            "currency": "USD",
        }

    async def ticker(self, isin, exchange_id=None):
        stamp = time.time()
        return {
            "bid": {"price": self.ask - 0.2, "time": stamp},
            "ask": {"price": self.ask, "time": stamp},
            "last": {"price": self.ask - 0.1, "time": stamp},
        }

    async def watchlists(self):
        return {"data": [{"id": "favorites", "name": "Favorites"}]}

    async def watchlist_items(self, watchlist_id):
        assert watchlist_id == "favorites"
        return {"items": [{
            "isin": "US0378331005",
            "exchangeId": "LSX",
            "tickerSymbol": "AAPL",
            "dataSymbol": "AAPL",
        }]}

    async def submit_order(self, request):
        self.submissions.append(request)
        if self.submit_error:
            raise self.submit_error
        return {"order_id": "tr-order-1", "status": "accepted"}

    async def aclose(self):
        return None


def _intent(*, order_type="limit", side=OrderSide.BUY, limit_price=101):
    return OrderIntent(
        intent_id="intent-1",
        client_order_id="ta-intent-1",
        run_id="run-1",
        ticker="AAPL",
        instrument_isin="US0378331005",
        exchange_id="LSX",
        trade_date="2026-12-07",
        side=side,
        qty=2,
        order_type=order_type,
        limit_price=limit_price,
        reference_price=100,
        instrument_currency="USD",
        rating="Buy" if side == OrderSide.BUY else "Sell",
        sizing_source="manual",
        mode="live",
    )


def test_limit_order_maps_broker_identity_and_does_not_retry():
    client = OrderClient()
    broker = TradeRepublicBroker(client_factory=lambda: client)

    order = broker.submit_limit(_intent())

    assert len(client.submissions) == 1
    payload = client.submissions[0].to_payload()
    assert payload["parameters"]["instrumentId"] == "US0378331005"
    assert payload["parameters"]["exchangeId"] == "LSX"
    assert payload["parameters"]["limit"] == 101.0
    assert order.status == "accepted"
    assert order.instrument_isin == "US0378331005"


def test_market_order_rechecks_the_approved_price_bound():
    moved = OrderClient(ask=102)
    broker = TradeRepublicBroker(client_factory=lambda: moved)

    with pytest.raises(BrokerError, match="risk bound"):
        broker.submit_market(_intent(order_type="market", limit_price=101))

    assert moved.submissions == []


def test_unknown_market_submission_is_never_retried():
    client = OrderClient(submit_error=BrokerUnknownResult("timeout after dispatch"))
    broker = TradeRepublicBroker(client_factory=lambda: client)

    with pytest.raises(BrokerUnknownResult):
        broker.submit_market(_intent(order_type="market", limit_price=101))

    assert len(client.submissions) == 1


def test_watch_market_data_resolves_the_users_favorites_by_stable_identity():
    client = OrderClient()
    broker = TradeRepublicBroker(client_factory=lambda: client)

    result = broker.market_snapshot(["AAPL"], timeout_seconds=30)

    assert set(result.quotes) == {"AAPL"}
    assert result.quotes["AAPL"].source == "trade_republic"
    assert result.quotes["AAPL"].ask == 100.1


def test_watch_market_data_refuses_unmapped_or_ambiguous_symbols():
    client = OrderClient()
    broker = TradeRepublicBroker(client_factory=lambda: client)

    with pytest.raises(ValueError, match="watchlist"):
        broker.market_snapshot(["MSFT"], timeout_seconds=30)


def test_snapshot_preserves_euro_account_currency_and_requires_complete_day_pnl():
    class SnapshotClient(OrderClient):
        async def account(self):
            return {"securitiesAccountNumber": "fixture-account"}

        async def cash(self):
            return {
                "total": {"amount": 1000, "currency": "EUR"},
                "available": {"amount": 900, "currency": "EUR"},
                "dayPL": {"amount": -5, "currency": "EUR"},
            }

        async def portfolio(self):
            return {"items": []}

        async def orders(self, terminated=False):
            return {"items": []}

        async def exchange_schedule(self, exchange_id):
            return {"isOpen": True, "nextClose": time.time() + 3600}

    broker = TradeRepublicBroker(client_factory=SnapshotClient)
    snapshot = broker.snapshot()

    assert snapshot.account_mode == "live"
    assert snapshot.currency == "EUR"
    assert snapshot.cash == 900
    assert snapshot.equity == 1000
    assert snapshot.day_pl == -5


def test_snapshot_fails_closed_for_active_linked_order():
    class LinkedOrderClient(OrderClient):
        async def account(self):
            return {"securitiesAccountNumber": "fixture-account"}

        async def cash(self):
            return {
                "total": {"amount": 1000, "currency": "EUR"},
                "available": {"amount": 900, "currency": "EUR"},
                "dayPL": {"amount": 0, "currency": "EUR"},
            }

        async def portfolio(self):
            return {"items": []}

        async def orders(self, terminated=False):
            if terminated:
                return {"items": []}
            return {"items": [_raw_order(
                status="open", order_id="tr-linked", client_order_id="foreign",
            ) | {"orderClass": "linked", "parentOrderId": "tr-parent"}]}

        async def exchange_schedule(self, exchange_id):
            return {"isOpen": True, "nextClose": time.time() + 3600}

    snapshot = TradeRepublicBroker(client_factory=LinkedOrderClient).snapshot()

    assert snapshot.open_orders is None


class ReconciliationClient(OrderClient):
    def __init__(self, *, active=None, terminated=None):
        super().__init__()
        self.active = active or []
        self.terminated = terminated or []
        self.order_queries = []

    async def orders(self, terminated=False):
        self.order_queries.append(terminated)
        return {"items": self.terminated if terminated else self.active}


def _raw_order(*, order_id="tr-order-1", status="canceled", mode="limit", price=99,
               stop_price=None, expiry="gfd", client_order_id="ta-intent-1"):
    row = {
        "orderId": order_id,
        "status": status,
        "instrument": {
            "isin": "US0378331005",
            "exchangeId": "LSX",
            "tickerSymbol": "AAPL",
            "dataSymbol": "AAPL",
            "currency": "EUR",
        },
        "side": "sell",
        "quantity": 10,
        "filledQuantity": 3,
        "mode": mode,
        "limit": price,
        "expiry": {"type": expiry},
        "clientProcessId": _process_id(client_order_id),
        "orderClass": "simple",
    }
    if stop_price is not None:
        row["stopPrice"] = stop_price
    return row


def test_find_order_reconciles_terminated_order_with_full_broker_contract():
    client = ReconciliationClient(terminated=[_raw_order()])
    broker = TradeRepublicBroker(client_factory=lambda: client)

    order = broker.find_order("ta-intent-1")

    assert client.order_queries == [False, True]
    assert order is not None
    assert order.id == "tr-order-1"
    assert order.client_order_id == "ta-intent-1"
    assert order.status == "canceled"
    assert order.filled_qty == 3
    assert order.symbol == "AAPL"
    assert order.instrument_isin == "US0378331005"
    assert order.exchange_id == "LSX"
    assert order.side == OrderSide.SELL
    assert order.qty == 10
    assert order.limit_price == 99
    assert order.order_type == "limit"
    assert order.time_in_force == "gfd"
    assert order.order_class == "simple"


def test_find_order_preserves_stop_price_and_does_not_choose_ambiguous_duplicates():
    client = ReconciliationClient(terminated=[
        _raw_order(mode="stopMarket", price=None, stop_price=95, expiry="gtc"),
    ])
    broker = TradeRepublicBroker(client_factory=lambda: client)

    order = broker.find_order("ta-intent-1")

    assert order is not None
    assert order.order_type == "stop"
    assert order.stop_price == 95
    assert order.time_in_force == "gtc"

    client = ReconciliationClient(
        active=[_raw_order(order_id="tr-open", status="open")],
        terminated=[_raw_order(order_id="tr-terminated")],
    )
    broker = TradeRepublicBroker(client_factory=lambda: client)
    with pytest.raises(BrokerUnknownResult, match="multiple"):
        broker.find_order("ta-intent-1")
