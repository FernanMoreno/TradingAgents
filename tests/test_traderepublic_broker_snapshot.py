import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import tradingagents.execution.broker.traderepublic.broker as broker_module
from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker
from tradingagents.execution.broker.traderepublic.models import (
    AccountSnapshot,
    InstrumentIdentity,
    MoneyAmount,
    PositionSnapshot,
)


def test_broker_snapshot_marks_quote_derived_values_as_estimated(monkeypatch):
    account = AccountSnapshot(
        available_cash=MoneyAmount(amount=Decimal("700"), currency="EUR"),
        total_cash=MoneyAmount(amount=Decimal("1000"), currency="EUR"),
        positions=[PositionSnapshot(
            instrument=InstrumentIdentity(
                isin="US0378331005",
                exchange_id="LSX",
                ticker="AAPL",
                listing_currency="EUR",
            ),
            quantity=Decimal("2"),
            current_value=MoneyAmount(amount=Decimal("400"), currency="EUR"),
            current_value_source="fresh_listing_quote",
            current_value_observed_at=datetime(2026, 12, 17, tzinfo=timezone.utc),
        )],
        orders=[],
        observed_at=datetime(2026, 12, 17, tzinfo=timezone.utc),
        equity=MoneyAmount(amount=Decimal("1400"), currency="EUR"),
        equity_is_estimated=True,
    )

    async def account_snapshot(_provider):
        return account

    async def market_clock(_provider, _exchange_id):
        return {"is_open": True, "next_close": None}

    monkeypatch.setattr(broker_module.TradeRepublicProvider, "account_snapshot", account_snapshot)
    monkeypatch.setattr(broker_module.TradeRepublicProvider, "market_clock", market_clock)
    broker = TradeRepublicBroker(client_factory=lambda: object())
    monkeypatch.setattr(broker, "_run", lambda action: asyncio.run(action(object())))

    snapshot = broker.snapshot()

    assert snapshot.position_values == {"AAPL": 400.0}
    assert snapshot.equity == 1400.0
    assert snapshot.position_values_estimated is True
    assert snapshot.equity_estimated is True
