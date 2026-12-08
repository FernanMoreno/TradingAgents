import asyncio

from tradingagents.execution.broker.traderepublic.client import TradeRepublicClient, TRSettings


def test_available_cash_uses_trade_available_topic():
    class Session:
        settings = TRSettings()

        async def aclose(self):
            return None

    class WebSocket:
        def __init__(self):
            self.payloads = []

        async def request(self, payload, timeout):
            self.payloads.append(payload)
            return [{"accountNumber": "fixture", "currencyId": "EUR", "amount": "100"}]

        async def close(self):
            return None

    async def scenario():
        websocket = WebSocket()
        client = TradeRepublicClient(Session(), ws=websocket)
        rows = await client.available_cash()
        await client.aclose()
        return rows, websocket.payloads

    rows, payloads = asyncio.run(scenario())

    assert rows[0]["currencyId"] == "EUR"
    assert payloads == [{"type": "availableCash"}]
