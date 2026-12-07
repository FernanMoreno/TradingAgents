import asyncio
from decimal import Decimal

from tradingagents.execution.broker.traderepublic.provider import TradeRepublicProvider


class FixtureTRClient:
    async def cash(self):
        return {"total": {"amount": "1000", "currency": "EUR"},
                "available": {"amount": "700", "currency": "EUR"}}

    async def portfolio(self):
        return {"items": [{
            "instrumentId": "US0378331005",
            "exchangeId": "LSX",
            "shortName": "Apple",
            "tickerSymbol": "AAPL",
            "currency": "USD",
            "quantity": "2",
            "currentValue": {"amount": "400", "currency": "EUR"},
            "averagePrice": {"amount": "180", "currency": "USD"},
        }]}

    async def orders(self, terminated=False):
        return {"items": []}

    async def watchlists(self):
        return {"data": [{"id": "watch-1", "name": "Favorites", "type": "WATCHLIST"}]}

    async def watchlist_items(self, watchlist_id):
        assert watchlist_id == "watch-1"
        return {"items": [{
            "isin": "US0378331005",
            "core": {"shortName": "Apple", "tickerSymbol": "AAPL", "currency": "USD"},
        }]}

    async def instrument(self, isin):
        return {"isin": isin, "exchangeId": "LSX", "shortName": "Apple",
                "tickerSymbol": "AAPL", "currency": "USD"}

    async def ticker(self, isin, exchange_id=None):
        return {"bid": {"price": 199.9, "time": 1796400000000},
                "ask": {"price": 200.1, "time": 1796400000000},
                "last": {"price": 200, "time": 1796400000000}}

    async def search(self, query, *, asset_type="stock", page=1, page_size=20):
        return {"items": [{
            "isin": "US0378331005", "exchangeId": "LSX", "shortName": "Apple",
            "tickerSymbol": "AAPL", "currency": "USD",
        }]}


def test_provider_normalizes_cash_positions_orders_and_watchlists():
    async def scenario():
        provider = TradeRepublicProvider(FixtureTRClient(), now=lambda: 1796400001)
        snapshot = await provider.account_snapshot()
        watchlists = await provider.watchlists()
        quote = await provider.quote("US0378331005", "LSX")
        results = await provider.search("Apple")
        return snapshot, watchlists, quote, results

    snapshot, watchlists, quote, results = asyncio.run(scenario())

    assert snapshot.available_cash.amount == 700
    assert snapshot.positions[0].instrument.isin == "US0378331005"
    assert snapshot.positions[0].quantity == 2
    assert snapshot.orders == []
    assert watchlists[0].name == "Favorites"
    assert watchlists[0].items[0].data_symbol == "AAPL"
    assert quote.instrument.exchange_id == "LSX"
    assert quote.ask == Decimal("200.1")
    assert results[0].isin == "US0378331005"


def test_provider_rejects_incomplete_cash_and_malformed_quotes():
    class BrokenClient(FixtureTRClient):
        async def cash(self):
            return {"available": {"amount": "not-a-number", "currency": "EUR"}}

        async def ticker(self, isin, exchange_id=None):
            return {"bid": {"price": 201}, "ask": {"price": 200}}

    async def scenario():
        provider = TradeRepublicProvider(BrokenClient())
        try:
            await provider.account_snapshot()
        except ValueError as exc:
            assert "cash" in str(exc).lower()
        else:
            raise AssertionError("invalid cash was accepted")
        try:
            await provider.quote("US0378331005", "LSX")
        except ValueError as exc:
            assert "quote" in str(exc).lower()
        else:
            raise AssertionError("crossed quote was accepted")

    asyncio.run(scenario())
