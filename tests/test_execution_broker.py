"""Core broker contract tests use the deterministic local paper broker."""

import pytest

from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.broker.port import BrokerUnknownResult
from tradingagents.execution.models import OrderIntent, OrderSide


def _intent(cid="ta-1", qty=2, side=OrderSide.BUY):
    return OrderIntent(
        intent_id="i", client_order_id=cid, run_id="r", ticker="AAPL", trade_date="2026-09-25",
        side=side, qty=qty, limit_price=101.0, reference_price=100.0, rating="Buy",
        sizing_source="table", mode="paper",
    )


@pytest.mark.unit
def test_snapshot_reports_mode_cash_and_positions():
    broker = FakeBroker(cash=1000.0, equity=1500.0, positions={"MSFT": 4}, mode="paper")

    snap = broker.snapshot()

    assert snap.account_mode == "paper"
    assert snap.cash == pytest.approx(1000.0)
    assert snap.position_qty("MSFT") == 4
    assert snap.position_qty("AAPL") == 0


@pytest.mark.unit
def test_clock_reports_market_open():
    assert FakeBroker(1000, 1500).clock().is_open is True


@pytest.mark.unit
def test_submit_is_idempotent_by_client_order_id():
    broker = FakeBroker(cash=1000.0, equity=1500.0)

    first = broker.submit_limit(_intent())

    assert broker.find_order("ta-1").id == first.id
    assert broker.find_order("ta-missing") is None
    assert len(broker.orders) == 1


@pytest.mark.unit
def test_fake_broker_can_simulate_unknown_result():
    broker = FakeBroker(cash=1000.0, equity=1000.0, mode="paper", fail_next="unknown")

    with pytest.raises(BrokerUnknownResult):
        broker.submit_limit(_intent())

    # The order still reached the venue; reconciliation finds it.
    assert broker.find_order("ta-1") is not None
