"""Generic IOC protocol tests use only the deterministic fake broker."""

import pytest

from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.models import OrderIntent, ProtectionCapabilities, StopSpec


def intent(**changes):
    data = {
        "intent_id": "i", "client_order_id": "exit", "run_id": "r", "ticker": "AAPL",
        "trade_date": "2026-10-01", "side": "sell", "qty": 4, "limit_price": 99.123,
        "reference_price": 100, "rating": "Sell", "sizing_source": "position", "mode": "paper",
        "exit_protection_mode": "serial_ioc",
    }
    return OrderIntent(**(data | changes))


def test_capability_is_protocol_only_and_defaults_fail_closed():
    assert not ProtectionCapabilities().ioc_limit_exit
    broker = FakeBroker(100, 100)
    assert broker.capabilities().ioc_limit_exit
    assert not broker.capabilities().atomic_protected_exit


@pytest.mark.parametrize("change", [
    {"side": "buy"}, {"qty": 0}, {"mode": "live"},
    {"ticker": "BTC/USD"}, {"exit_protection_mode": None},
])
def test_invalid_ioc_rejected_before_submission(change):
    broker = FakeBroker(100, 500, {"AAPL": 4})

    with pytest.raises((BrokerError, ValueError)):
        broker.submit_ioc_exit(intent(**change))

    assert broker.orders == {}


@pytest.mark.parametrize("filled", [0, 2, 4])
def test_fake_terminal_ioc_and_immutable_replay(filled):
    broker = FakeBroker(100, 500, {"AAPL": 4})
    broker.ioc_fill_qty = filled

    order = broker.submit_ioc_exit(intent())

    assert order.filled_qty == filled
    assert order.status == ("filled" if filled == 4 else "canceled")
    assert (order.canceled_at is not None) == (filled < 4)
    assert broker.snapshot().position_qty("AAPL") == 4 - filled
    assert not broker.snapshot().open_orders
    order.qty = 999  # a returned observation cannot rewrite the frozen request
    assert broker.submit_ioc_exit(intent()).qty == 4
    for change in ({"qty": 3}, {"limit_price": 98}, {"ticker": "MSFT"}):
        with pytest.raises(BrokerError):
            broker.submit_ioc_exit(intent(**change))


def test_fake_lost_ack_reconciles_terminal_and_reject_does_not_trade():
    broker = FakeBroker(100, 500, {"AAPL": 4})
    broker.ioc_fill_qty = 2
    broker.fail_next = "unknown"

    with pytest.raises(BrokerUnknownResult):
        broker.submit_ioc_exit(intent())

    assert broker.find_order("exit").filled_qty == 2
    assert broker.find_order("exit").status == "canceled"
    broker.fail_next = "error"
    with pytest.raises(BrokerError):
        broker.submit_ioc_exit(intent(client_order_id="rejected", qty=2))
    assert broker.snapshot().position_qty("AAPL") == 2


def test_fake_refuses_reserved_holdings_and_ordinary_identity_collision():
    broker = FakeBroker(100, 500, {"AAPL": 4})
    stop = broker.submit_stop(StopSpec(
        client_order_id="stop", account_key="fake-paper", mode="paper",
        symbol="AAPL", qty=1, stop_price=90,
    ))

    with pytest.raises(BrokerError):
        broker.submit_ioc_exit(intent())
    broker.cancel(stop.id)
    assert broker.find_order("stop").canceled_at is not None
    broker.submit_limit(intent())
    with pytest.raises(BrokerError):
        broker.submit_ioc_exit(intent())


def test_fake_cancel_cannot_relabel_filled_ioc_as_canceled():
    broker = FakeBroker(100, 500, {"AAPL": 4})
    broker.ioc_fill_qty = 4

    order = broker.submit_ioc_exit(intent())
    broker.cancel(order.id)

    assert broker.find_order("exit").status == "filled"
    assert broker.find_order("exit").canceled_at is None
