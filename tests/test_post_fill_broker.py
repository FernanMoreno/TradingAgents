"""Offline simple-entry contracts; post-fill requests attach no conditional legs."""

import pytest
from pydantic import ValidationError

from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ProtectionPolicy
from tradingagents.execution.models import OrderIntent, OrderSide


def intent(**changes):
    return OrderIntent.model_validate(dict(
        intent_id="i", client_order_id="entry", run_id="r", ticker="AAPL",
        trade_date="2026-10-01", side=OrderSide.BUY, qty=2, limit_price=101,
        reference_price=100, rating="Buy", sizing_source="table", mode="paper", **changes,
    ))


@pytest.mark.unit
@pytest.mark.parametrize("marker,wanted", [(None, "day"), ("native_first_fill", "day"),
                                          ("post_fill", "gtc")])
def test_fake_post_fill_entry_preserves_simple_limit_duration(marker, wanted):
    broker = FakeBroker(cash=1000, equity=1000)

    order = broker.submit_limit(intent(entry_protection_mode=marker))

    assert order.time_in_force == wanted
    assert order.order_type == "limit"
    assert order.order_class in {None, "simple"}
    assert order.legs == []
    assert not order.protection_active
    assert not broker.capabilities().first_fill_protected


@pytest.mark.unit
def test_fake_post_fill_parent_has_no_protection_or_child():
    broker = FakeBroker(cash=1000, equity=1000)

    parent = broker.submit_limit(intent(entry_protection_mode="post_fill"))

    assert (parent.order_type, parent.time_in_force, parent.order_class) == ("limit", "gtc", "simple")
    assert parent.parent_order_id is None
    assert parent.legs == []
    assert not parent.protection_active
    broker.fill("entry", 1, 100)
    assert len(broker.snapshot().open_orders) == 1
    assert parent.legs == []
    assert not broker.capabilities().first_fill_protected


@pytest.mark.unit
def test_policy_and_intent_default_to_strict_and_no_marker():
    assert ProtectionPolicy(enabled=False).entry_protection_mode == "native_first_fill"
    assert intent().entry_protection_mode is None
    policy = ProtectionPolicy(enabled=False, entry_protection_mode="post_fill")
    assert policy.model_dump()["entry_protection_mode"] == "post_fill"
    marked = intent(entry_protection_mode="post_fill")
    assert OrderIntent.model_validate(marked.model_dump()).entry_protection_mode == "post_fill"


@pytest.mark.unit
@pytest.mark.parametrize("invalid", ["oto", "POST_FILL", "", True, 1])
def test_invalid_entry_protection_modes_are_refused(invalid):
    with pytest.raises(ValidationError):
        ProtectionPolicy(enabled=False, entry_protection_mode=invalid)
    with pytest.raises(ValidationError):
        intent(entry_protection_mode=invalid)
