from tradingagents.execution.broker.traderepublic.market_data_only import (
    TradeRepublicMarketDataOnly,
)
from tradingagents.execution.broker.traderepublic.provider import TradeRepublicProvider


class _Client:
    async def instrument(self, isin):
        return {
            "isin": isin, "exchangeId": "LSX", "tickerSymbol": "SAP",
            "currency": "EUR",
        }

    async def cash(self):
        raise AssertionError("shadow market data must not expose account cash")

    async def orders(self, terminated=False):
        raise AssertionError("shadow market data must not expose live orders")

    async def aclose(self):
        return None


def test_shadow_market_data_facade_exposes_instrument_reads_only():
    adapter = TradeRepublicMarketDataOnly(client_factory=_Client)

    async def inspect(provider: TradeRepublicProvider):
        assert hasattr(provider.client, "instrument")
        assert not hasattr(provider.client, "cash")
        assert not hasattr(provider.client, "orders")
        assert not hasattr(provider.client, "submit_order")
        return await provider.instrument("DE0007164600", "LSX")

    identity = adapter.run(inspect)

    assert identity.isin == "DE0007164600"
    assert identity.exchange_id == "LSX"
    assert identity.currency == "EUR"
