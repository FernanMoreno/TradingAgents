"""Exact listing identity and exchange-clock contracts."""

from datetime import datetime, timezone

import pytest

from tradingagents.execution.broker.traderepublic.models import InstrumentIdentity
from tradingagents.execution.models import BrokerSnapshot, OrderSide
from tradingagents.execution.session_clock import session_date
from tradingagents.execution.watch import _close_intent, _session_date


def test_exchange_session_date_does_not_depend_on_host_timezone():
    instant = datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc).timestamp()

    assert session_date(instant, "Europe/Berlin") == "2026-01-02"
    assert session_date(instant, "America/New_York") == "2026-01-01"
    assert _session_date(instant, "Europe/Berlin") == "2026-01-02"


def test_resolver_prefers_account_currency_listing_and_records_source():
    from tradingagents.execution.broker.traderepublic.instruments import InstrumentResolver

    usd = InstrumentIdentity(
        isin="US0378331005", exchange_id="NASDAQ", ticker="AAPL", currency="USD",
    )
    eur = InstrumentIdentity(
        isin="US0378331005", exchange_id="LSX", ticker="AAPL", currency="EUR",
    )
    resolver = InstrumentResolver(discover=lambda _ticker: [usd, eur])

    result = resolver.resolve("AAPL", account_currency="EUR")

    assert (result.isin, result.exchange_id, result.currency) == (
        "US0378331005", "LSX", "EUR",
    )
    assert result.source == "traderepublic_search"
    assert result.resolved_at.tzinfo is timezone.utc


def test_resolver_fails_closed_when_no_listing_matches_cash_currency():
    from tradingagents.execution.broker.traderepublic.instruments import (
        InstrumentResolver,
        UnresolvedInstrumentError,
    )

    usd = InstrumentIdentity(
        isin="US0378331005", exchange_id="NASDAQ", ticker="AAPL", currency="USD",
    )
    resolver = InstrumentResolver(discover=lambda _ticker: [usd])

    with pytest.raises(UnresolvedInstrumentError, match="currency_mismatch"):
        resolver.resolve("AAPL", account_currency="EUR")


def test_live_watch_close_carries_exact_held_listing():
    instrument = InstrumentIdentity(
        isin="DE0007164600", exchange_id="LSX", ticker="SAP", currency="EUR",
    )

    intent = _close_intent(
        "account-a", "live", "2026-12-15", "SAP", 2, 99.5,
        instrument=instrument,
    )

    assert intent.side == OrderSide.SELL
    assert (intent.instrument_isin, intent.exchange_id, intent.instrument_currency) == (
        "DE0007164600", "LSX", "EUR",
    )


def test_broker_snapshot_preserves_position_listing_identity():
    snapshot = BrokerSnapshot(
        cash=1000, equity=1100, positions={"SAP": 1}, position_values={"SAP": 100},
        position_instruments={
            "SAP": {"isin": "DE0007164600", "exchange_id": "LSX", "currency": "EUR"},
        }, open_orders=[], market_open=True, account_mode="live", account_key="account-a",
    )

    assert snapshot.position_instruments["SAP"]["isin"] == "DE0007164600"
