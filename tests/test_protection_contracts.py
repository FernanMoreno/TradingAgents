"""Offline protection contracts and deterministic fake-broker state changes."""

import pytest
from pydantic import ValidationError

from tradingagents.execution import models
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.models import OrderIntent, OrderSide


def intent(side=OrderSide.BUY):
    return OrderIntent(intent_id="entry", client_order_id="entry", run_id="run", ticker="AAPL",
                       trade_date="2026-09-30", side=side, qty=4, limit_price=100,
                       reference_price=100, rating="Buy", sizing_source="test", mode="paper")


def stop(**updates):
    data = {"client_order_id": "stop", "account_key": "acct", "mode": "paper",
            "symbol": "AAPL", "qty": 4, "stop_price": 95}
    return models.StopSpec(**(data | updates))


def test_stop_contract_rejects_nonpositive_fractional_and_nonfinite_values():
    for updates in ({"qty": 0}, {"qty": 1.5}, {"qty": True}, {"stop_price": float("inf")},
                    {"stop_price": float("nan")}, {"stop_price": 0}, {"time_in_force": "day"}):
        with pytest.raises(ValidationError):
            stop(**updates)


def test_unsupported_entries_and_exit_transfers_refuse_without_mutation():
    broker = FakeBroker(1000, 1400)
    assert broker.capabilities().first_fill_protected is False
    assert broker.capabilities().atomic_protected_exit is False

    with pytest.raises(BrokerError, match="capability"):
        broker.submit_protected_entry(intent(), stop())
    with pytest.raises(BrokerError, match="capability"):
        broker.submit_protected_exit(intent(OrderSide.SELL), stop(), "existing")

    assert broker.orders == {}


def test_fake_oto_partial_fill_does_not_activate_child_and_cancel_preserves_shares():
    broker = FakeBroker(1000, 1000, account_key="acct")
    parent = broker.submit_oto_diagnostic(intent(), stop())
    broker.fill("entry", 1, 100, at=10)
    assert broker.snapshot().positions == {"AAPL": 1}
    assert broker.snapshot().position_avg_prices == {"AAPL": 100}
    assert broker.find_order("stop").protection_active is False
    broker.cancel(parent.id)
    assert broker.snapshot().positions == {"AAPL": 1}
    assert broker.find_order("stop").status == "canceled"


def test_fake_oto_full_fill_activates_child_and_stop_fill_updates_holdings():
    broker = FakeBroker(1000, 1000, account_key="acct")
    broker.submit_oto_diagnostic(intent(), stop())
    broker.fill("entry", 1, 100, at=10)
    broker.fill("entry", 3, 102, at=20)
    child = broker.find_order("stop")
    assert child.protection_active is True and child.activated_at == 20
    assert broker.snapshot().position_avg_prices == {"AAPL": 101.5}
    broker.fill("stop", 4, 93, at=30)
    assert broker.snapshot().positions == {}
    assert broker.cash == 966
    assert child.filled_avg_price == 93


def test_fake_stop_lost_reply_is_reconciled_without_duplicate():
    broker = FakeBroker(1000, 1400, positions={"AAPL": 4}, account_key="acct", fail_next="unknown")
    with pytest.raises(BrokerUnknownResult):
        broker.submit_stop(stop())
    assert broker.find_order("stop").protection_active is True
    broker.submit_stop(stop())
    assert len(broker.orders) == 1


def test_fake_protects_only_acquired_partial_entry_shares():
    broker = FakeBroker(1000, 1000, account_key="acct", capabilities=models.ProtectionCapabilities(
        position_stops=True, native_oto=True, first_fill_protected=True))
    broker.submit_protected_entry(intent(), stop())
    broker.fill("entry", 1, 100, at=10)
    child = broker.find_order("stop")
    assert child.qty == 1 and child.protection_active is True
    assert child.activated_at == 10
    broker.cancel("entry")
    assert child.status == "accepted"
    assert child.qty == 1 and child.protection_active is True


def test_fake_atomic_exit_preserves_stop_during_partial_sell():
    broker = FakeBroker(1000, 1400, positions={"AAPL": 4}, account_key="acct",
                        capabilities=models.ProtectionCapabilities(position_stops=True,
                                                                   atomic_protected_exit=True))
    previous = broker.submit_stop(stop())
    parent = broker.submit_protected_exit(intent(OrderSide.SELL), stop(client_order_id="exit-stop"),
                                          previous.id)
    assert previous.status == "canceled"
    residual = broker.find_order("exit-stop")
    assert residual.protection_active is True and residual.qty == 4
    broker.fill("entry", 1, 103, at=10)
    assert residual.qty == 3 and residual.protection_active is True
    broker.fill("exit-stop", 3, 93, at=20)
    assert broker.snapshot().positions == {}
    assert parent.status == "canceled"


def test_fake_lost_entry_reply_preserves_first_fill_contract():
    broker = FakeBroker(1000, 1000, account_key="acct", fail_next="unknown",
                        capabilities=models.ProtectionCapabilities(position_stops=True,
                            native_oto=True, first_fill_protected=True))
    with pytest.raises(BrokerUnknownResult):
        broker.submit_protected_entry(intent(), stop())
    broker.fill("entry", 1, 100, at=10)
    assert broker.find_order("stop").protection_active is True
    assert broker.find_order("stop").qty == 1


def test_fake_stop_trigger_cancels_unfilled_entry_remainder():
    broker = FakeBroker(1000, 1000, account_key="acct",
                        capabilities=models.ProtectionCapabilities(position_stops=True,
                            native_oto=True, first_fill_protected=True))
    broker.submit_protected_entry(intent(), stop())
    broker.fill("entry", 1, 100, at=10)
    broker.fill("stop", 1, 93, at=20)
    assert broker.find_order("entry").status == "canceled"
    assert broker.snapshot().positions == {}


def test_oto_child_identity_collision_refuses_before_entry_submission():
    broker = FakeBroker(1000, 1400, positions={"AAPL": 4}, account_key="acct")
    original = broker.submit_stop(stop())
    with pytest.raises(BrokerError):
        broker.submit_oto_diagnostic(intent(), stop())
    assert list(broker.orders) == ["stop"]
    assert broker.find_order("stop") is original and original.protection_active is True


def test_inconsistent_exit_capabilities_refuse_before_any_mutation():
    broker = FakeBroker(1000, 1400, positions={"AAPL": 4}, account_key="acct")
    previous = broker.submit_stop(stop())
    broker._capabilities = models.ProtectionCapabilities(atomic_protected_exit=True)
    with pytest.raises(BrokerError):
        broker.submit_protected_exit(intent(OrderSide.SELL), stop(client_order_id="exit-stop"),
                                     previous.id)
    assert list(broker.orders) == ["stop"]
    assert previous.protection_active is True
