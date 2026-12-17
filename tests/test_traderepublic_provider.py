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
    assert snapshot.positions[0].current_value_source == "broker_reported"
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


def test_provider_marks_missing_stock_value_with_fresh_exact_listing_quote():
    class QuoteValuationClient(FixtureTRClient):
        ticker_calls = []

        async def portfolio(self):
            return {"categories": [{"categoryType": "stocksAndETFs", "positions": [{
                "isin": "US0378331005",
                "netSize": "2",
                "averageBuyIn": "180.00",
                "instrumentType": "stock",
            }]}]}

        async def instrument(self, isin):
            return {
                "isin": isin,
                "shortName": "Apple",
                "tickerSymbol": "AAPL",
                "currency": "USD",
                "notionalCurrency": "USD",
                "exchangeIds": ["LSX", "XETR"],
                "listings": [
                    {"slug": "LSX", "currencyId": "EUR"},
                    {"slug": "XETR", "currencyId": "EUR"},
                    {"slug": "NASDAQ", "currencyId": "USD"},
                ],
            }

        async def ticker(self, isin, exchange_id=None):
            self.ticker_calls.append((isin, exchange_id))
            return {
                "bid": {"price": "199.90", "time": 1_700_000_000},
                "ask": {"price": "200.10", "time": 1_700_000_000},
                "last": {"price": "200.00", "time": 1_700_000_000},
            }

    async def scenario():
        client = QuoteValuationClient()
        snapshot = await TradeRepublicProvider(
            client, now=lambda: 1_700_000_005,
        ).account_snapshot()
        return client, snapshot

    client, snapshot = asyncio.run(scenario())
    position = snapshot.positions[0]

    assert position.current_value.amount == Decimal("400.00")
    assert position.current_value.currency == "EUR"
    assert position.current_value_source == "fresh_listing_quote"
    assert position.current_value_observed_at.timestamp() == 1_700_000_000
    assert position.instrument.currency is None
    assert position.average_price is None
    assert snapshot.equity.amount == Decimal("1400")
    assert snapshot.equity_is_estimated is True
    assert client.ticker_calls == [("US0378331005", "LSX")]


def _valuation_client(*, listings=None, instrument_type="stock", last_time=1_700_000_000,
                      last_price="200", second_instrument_type=None):
    class ValuationClient(FixtureTRClient):
        def __init__(self):
            self.ticker_calls = []

        async def portfolio(self):
            positions = [{
                "isin": "US0378331005",
                "netSize": "2",
                "averageBuyIn": "180.00",
                "instrumentType": instrument_type,
            }]
            if second_instrument_type:
                positions.append({
                    "isin": "US0378331005",
                    "netSize": "1",
                    "instrumentType": second_instrument_type,
                })
            return {"categories": [{"categoryType": "stocksAndETFs", "positions": positions}]}

        async def instrument(self, isin):
            return {
                "isin": isin,
                "shortName": "Apple",
                "tickerSymbol": "AAPL",
                "currency": "USD",
                "notionalCurrency": "USD",
                "exchangeIds": ["LSX"],
                "listings": listings if listings is not None else [
                    {"slug": "LSX", "currencyId": "EUR"},
                ],
            }

        async def ticker(self, isin, exchange_id=None):
            self.ticker_calls.append((isin, exchange_id))
            quote = {
                "bid": {"price": "199.90", "time": 1_700_000_000},
                "ask": {"price": "200.10", "time": 1_700_000_000},
            }
            if last_price is not None:
                quote["last"] = {"price": last_price, "time": last_time}
            return quote

    return ValuationClient()


@pytest.mark.parametrize("last_time", [1_699_999_000, 1_700_000_100])
def test_provider_leaves_stale_or_future_quote_valuation_unknown(last_time):
    async def scenario():
        client = _valuation_client(last_time=last_time)
        snapshot = await TradeRepublicProvider(
            client, now=lambda: 1_700_000_005,
        ).account_snapshot()
        return client, snapshot

    client, snapshot = asyncio.run(scenario())

    assert snapshot.positions[0].current_value is None
    assert snapshot.equity is None
    assert snapshot.orders == []
    assert len(client.ticker_calls) == 1


def test_provider_does_not_guess_currency_for_duplicate_exact_listing_matches():
    client = _valuation_client(listings=[
        {"slug": "LSX", "currencyId": "EUR"},
        {"slug": "LSX", "currencyId": "CHF"},
    ])

    async def scenario():
        return await TradeRepublicProvider(
            client, now=lambda: 1_700_000_005,
        ).account_snapshot()

    snapshot = asyncio.run(scenario())

    assert snapshot.positions[0].instrument.listing_currency is None
    assert snapshot.positions[0].current_value is None
    assert snapshot.equity is None
    assert client.ticker_calls == []


def test_provider_ignores_malformed_exact_listing_currency():
    client = _valuation_client(listings=[{"slug": "LSX", "currencyId": "EURO"}])

    async def scenario():
        return await TradeRepublicProvider(
            client, now=lambda: 1_700_000_005,
        ).account_snapshot()

    snapshot = asyncio.run(scenario())

    assert snapshot.positions[0].instrument.listing_currency is None
    assert snapshot.positions[0].current_value is None
    assert snapshot.equity is None
    assert client.ticker_calls == []


def test_provider_does_not_quote_unsupported_or_special_term_positions():
    client = _valuation_client(instrument_type="derivative")

    async def scenario():
        return await TradeRepublicProvider(
            client, now=lambda: 1_700_000_005,
        ).account_snapshot()

    snapshot = asyncio.run(scenario())

    assert snapshot.positions[0].current_value is None
    assert snapshot.equity is None
    assert client.ticker_calls == []


def test_provider_keeps_equity_unknown_if_any_position_cannot_be_valued():
    client = _valuation_client(second_instrument_type="derivative")

    async def scenario():
        return await TradeRepublicProvider(
            client, now=lambda: 1_700_000_005,
        ).account_snapshot()

    snapshot = asyncio.run(scenario())

    assert snapshot.positions[0].current_value.amount == Decimal("400")
    assert snapshot.positions[1].current_value is None
    assert snapshot.equity is None


def test_provider_keeps_account_read_when_quote_last_is_missing_or_nonpositive():
    cases = [(None, 1_700_000_000), ("0", 1_700_000_000), ("200", None)]
    for last_price, last_time in cases:
        client = _valuation_client(last_price=last_price, last_time=last_time)

        async def scenario(client=client):
            return await TradeRepublicProvider(
                client, now=lambda: 1_700_000_005,
            ).account_snapshot()

        snapshot = asyncio.run(scenario())
        assert snapshot.positions[0].current_value is None
        assert snapshot.equity is None
        assert snapshot.orders == []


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
