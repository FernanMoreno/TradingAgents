import asyncio
from decimal import Decimal

import pytest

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


def test_provider_normalizes_current_cash_and_category_position_payloads():
    class CurrentSchemaClient(FixtureTRClient):
        async def cash(self):
            return [
                {"accountNumber": "cash-account", "currencyId": "EUR", "amount": "1000"},
                {"accountNumber": "cash-account", "currencyId": "USD", "amount": "50"},
            ]

        async def available_cash(self):
            return [
                {"accountNumber": "cash-account", "currencyId": "EUR", "amount": "700"},
                {"accountNumber": "cash-account", "currencyId": "USD", "amount": "25"},
            ]

        async def portfolio(self):
            return {"categories": [
                {"type": "stocksAndETFs", "positions": [{
                    "isin": "US0378331005",
                    "netSize": "2",
                    "averageBuyIn": "180",
                }]},
                {"type": "bonds", "positions": []},
            ]}

    async def scenario():
        return await TradeRepublicProvider(CurrentSchemaClient()).account_snapshot()

    snapshot = asyncio.run(scenario())

    assert snapshot.total_cash.amount == 1000
    assert snapshot.total_cash.currency == "EUR"
    assert snapshot.available_cash.amount == 700
    assert snapshot.available_cash.currency == "EUR"
    assert len(snapshot.positions) == 1
    assert snapshot.positions[0].quantity == 2
    assert snapshot.positions[0].average_price.amount == 180
    assert snapshot.positions[0].average_price.currency == "USD"
    assert snapshot.positions[0].current_value is None
    assert snapshot.equity is None


def test_provider_keeps_position_when_average_buy_in_currency_is_ambiguous():
    class CurrencylessAverageBuyInClient(FixtureTRClient):
        async def cash(self):
            return [{"accountNumber": "cash-account", "currencyId": "EUR", "amount": "1000"}]

        async def available_cash(self):
            return [{"accountNumber": "cash-account", "currencyId": "EUR", "amount": "700"}]

        async def portfolio(self):
            return {"categories": [{
                "categoryType": "stocksAndETFs",
                "positions": [{
                    "isin": "US0378331005",
                    "netSize": "2",
                    "averageBuyIn": "180.00",
                }],
            }]}

        async def instrument(self, isin):
            return {
                "isin": isin,
                "shortName": "Apple",
                "homeSymbol": "AAPL",
                "currency": "USD",
                "notionalCurrency": "USD",
                "exchangeIds": ["LSX", "XETRA"],
                "listings": [{"currencyId": "USD"}, {"currencyId": "EUR"}],
            }

    async def scenario():
        return await TradeRepublicProvider(CurrencylessAverageBuyInClient()).account_snapshot()

    snapshot = asyncio.run(scenario())

    assert len(snapshot.positions) == 1
    assert snapshot.positions[0].quantity == 2
    assert snapshot.positions[0].instrument.currency is None
    assert snapshot.positions[0].average_price is None
    assert snapshot.positions[0].current_value is None
    assert snapshot.equity is None


def test_provider_keeps_explicit_average_buy_in_currency_without_instrument_currency():
    class ExplicitAverageBuyInCurrencyClient(FixtureTRClient):
        async def portfolio(self):
            return {"categories": [{"positions": [{
                "isin": "US0378331005",
                "netSize": "2",
                "averageBuyIn": {"amount": "180.00", "currencyId": "USD"},
            }]}]}

        async def instrument(self, isin):
            return {"isin": isin, "shortName": "Apple", "homeSymbol": "AAPL"}

    async def scenario():
        return await TradeRepublicProvider(ExplicitAverageBuyInCurrencyClient()).account_snapshot()

    snapshot = asyncio.run(scenario())

    assert snapshot.positions[0].average_price.amount == 180
    assert snapshot.positions[0].average_price.currency == "USD"


@pytest.mark.parametrize(
    ("notional_currency", "explicit_currency", "listings", "expected_currency"),
    [
        ("USD", None, [{"currencyId": "USD"}, {"currencyId": "USD"}], "USD"),
        (None, None, [{"currencyId": "USD"}, {"currencyId": "USD"}], "USD"),
        ("USD", None, [{"currencyId": "USD"}, {"currencyId": "EUR"}], None),
        ("USD", None, [{"currencyId": "USD"}, {}], None),
        ("USD", "USD", [{"currencyId": "USD"}, {}], None),
    ],
)
def test_provider_uses_only_unambiguous_instrument_currency_for_average_buy_in(
    notional_currency, explicit_currency, listings, expected_currency,
):
    class NotionalCurrencyClient(FixtureTRClient):
        async def portfolio(self):
            return {"categories": [{"positions": [{
                "isin": "US0378331005",
                "netSize": "2",
                "averageBuyIn": "180.00",
            }]}]}

        async def instrument(self, isin):
            return {
                "isin": isin,
                "tickerSymbol": "AAPL",
                "currency": explicit_currency,
                "notionalCurrency": notional_currency,
                "exchangeIds": ["LSX", "XETRA"],
                "listings": listings,
            }

    async def scenario():
        return await TradeRepublicProvider(NotionalCurrencyClient()).account_snapshot()

    snapshot = asyncio.run(scenario())

    assert snapshot.positions[0].quantity == 2
    assert snapshot.positions[0].instrument.currency == expected_currency
    if expected_currency:
        assert snapshot.positions[0].average_price.amount == 180
        assert snapshot.positions[0].average_price.currency == expected_currency
    else:
        assert snapshot.positions[0].average_price is None


def test_provider_rejects_ambiguous_current_cash_rows():
    class AmbiguousCashClient(FixtureTRClient):
        async def cash(self):
            return [
                {"accountNumber": "cash-account-a", "currencyId": "EUR", "amount": "1000"},
                {"accountNumber": "cash-account-b", "currencyId": "EUR", "amount": "500"},
            ]

        async def available_cash(self):
            return [
                {"accountNumber": "cash-account-a", "currencyId": "EUR", "amount": "700"},
                {"accountNumber": "cash-account-b", "currencyId": "EUR", "amount": "300"},
            ]

    async def scenario():
        await TradeRepublicProvider(AmbiguousCashClient()).account_snapshot()

    try:
        asyncio.run(scenario())
    except ValueError as exc:
        assert "ambiguous" in str(exc).lower()
    else:
        raise AssertionError("ambiguous account cash was accepted")


def test_provider_rejects_cash_rows_for_different_accounts():
    class MismatchedCashClient(FixtureTRClient):
        async def cash(self):
            return [{"accountNumber": "cash-account-a", "currencyId": "EUR", "amount": "1000"}]

        async def available_cash(self):
            return [{"accountNumber": "cash-account-b", "currencyId": "EUR", "amount": "700"}]

    async def scenario():
        await TradeRepublicProvider(MismatchedCashClient()).account_snapshot()

    try:
        asyncio.run(scenario())
    except ValueError as exc:
        assert "account" in str(exc).lower()
    else:
        raise AssertionError("cash rows from different accounts were paired")


def test_provider_normalizes_flattened_watchlist_instrument_fields():
    class FlattenedWatchlistClient(FixtureTRClient):
        async def watchlist_items(self, watchlist_id):
            assert watchlist_id == "watch-1"
            return {"items": [
                {
                    "isin": "US0378331005",
                    "core.tickerSymbol": "AAPL",
                    "core.shortName": "Apple",
                    "core.currency": "USD",
                },
                {"isin": "US5949181045", "core.shortName": "Microsoft"},
            ]}

        async def instrument(self, isin):
            if isin == "US5949181045":
                return {"isin": isin, "homeSymbol": "MSFT", "shortName": "Microsoft", "currency": "USD"}
            return await super().instrument(isin)

    async def scenario():
        return await TradeRepublicProvider(FlattenedWatchlistClient()).watchlists()

    watchlists = asyncio.run(scenario())

    assert watchlists[0].items[0].ticker == "AAPL"
    assert watchlists[0].items[0].name == "Apple"
    assert watchlists[0].items[0].currency == "USD"
    assert watchlists[0].items[1].ticker == "MSFT"
    assert watchlists[0].items[1].name == "Microsoft"
