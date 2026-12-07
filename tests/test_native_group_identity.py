"""Native diagnostic groups must never certify unrelated idempotent requests."""
import pytest

from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.models import OrderIntent, OrderSide, ProtectionCapabilities, StopSpec


def entry(**changes):
    data = {'intent_id': 'entry', 'client_order_id': 'entry', 'run_id': 'run', 'ticker': 'AAPL',
            'trade_date': '2026-09-30', 'side': OrderSide.BUY, 'qty': 4, 'limit_price': 100,
            'reference_price': 100, 'rating': 'Buy', 'sizing_source': 'test', 'mode': 'paper'}
    return OrderIntent(**(data | changes))


def stop(**changes):
    return StopSpec(**({'client_order_id': 'stop', 'account_key': 'acct', 'mode': 'paper',
                        'symbol': 'AAPL', 'qty': 4, 'stop_price': 95} | changes))


def broker():
    return FakeBroker(1000, 1400, positions={'AAPL': 4}, account_key='acct',
                      capabilities=ProtectionCapabilities(position_stops=True, native_oto=True,
                                                          first_fill_protected=True,
                                                          atomic_protected_exit=True))


def saved(b):
    return {cid: order.model_dump(mode='json') for cid, order in b.orders.items()}


@pytest.mark.parametrize('kind', ['entry', 'exit'])
def test_native_submission_refuses_plain_order_identity_collision(kind):
    b = broker()
    proposal = entry(side=OrderSide.BUY if kind == 'entry' else OrderSide.SELL)
    old = b.submit_stop(stop(client_order_id='existing'))
    b.submit_limit(proposal)
    before = saved(b)
    with pytest.raises(BrokerError):
        if kind == 'entry':
            b.submit_protected_entry(proposal, stop())
        else:
            b.submit_protected_exit(proposal, stop(), old.id)
    assert saved(b) == before


@pytest.mark.parametrize('kind', ['entry', 'exit'])
@pytest.mark.parametrize('change', ['limit', 'stop', 'child', 'mode'])
def test_native_replay_refuses_changed_immutable_request(kind, change):
    b = broker()
    proposal = entry(side=OrderSide.BUY if kind == 'entry' else OrderSide.SELL)
    child = stop()
    old = b.submit_stop(stop(client_order_id='existing'))
    submit = (lambda i, s: b.submit_protected_entry(i, s)) if kind == 'entry' else (
        lambda i, s: b.submit_protected_exit(i, s, old.id))
    submit(proposal, child)
    before = saved(b)
    if change == 'limit':
        proposal = proposal.model_copy(update={'limit_price': 101})
    elif change == 'stop':
        child = child.model_copy(update={'stop_price': 96})
    elif change == 'child':
        child = child.model_copy(update={'client_order_id': 'other-stop'})
    else:
        proposal = proposal.model_copy(update={'mode': 'live'})
    with pytest.raises(BrokerError):
        submit(proposal, child)
    assert saved(b) == before


def test_diagnostic_group_cannot_be_relabelled_first_fill_protected():
    b = broker()
    parent = b.submit_oto_diagnostic(entry(), stop())
    before = saved(b)
    with pytest.raises(BrokerError):
        b.submit_protected_entry(entry(), stop())
    assert saved(b) == before
    b.fill('entry', 1, 100)
    assert parent.legs[0].protection_active is False


@pytest.mark.parametrize('kind', ['entry', 'exit'])
def test_same_native_request_recovers_lost_reply_after_partial_fill(kind):
    b = broker()
    old = b.submit_stop(stop(client_order_id='existing'))
    proposal = entry(side=OrderSide.BUY if kind == 'entry' else OrderSide.SELL)
    submit = (lambda: b.submit_protected_entry(proposal, stop())) if kind == 'entry' else (
        lambda: b.submit_protected_exit(proposal, stop(), old.id))
    b.fail_next = 'unknown'
    with pytest.raises(BrokerUnknownResult):
        submit()
    b.fill('entry', 1, 100)
    before = saved(b)
    assert submit() is b.find_order('entry')
    assert saved(b) == before


@pytest.mark.parametrize('change', ['side', 'type', 'status', 'floor'])
def test_atomic_transfer_rejects_invalid_or_weaker_stop_before_mutation(change):
    b = broker()
    old = b.submit_stop(stop(client_order_id='existing'))
    child = stop()
    if change == 'side':
        old.side = OrderSide.BUY
    elif change == 'type':
        old.order_type = 'limit'
    elif change == 'status':
        old.status = 'canceled'
    else:
        child = stop(stop_price=90)
    before = saved(b)
    with pytest.raises(BrokerError):
        b.submit_protected_exit(entry(side=OrderSide.SELL), child, old.id)
    assert saved(b) == before


@pytest.mark.parametrize('kind', ['entry', 'exit'])
def test_atomic_transfer_refuses_stop_owned_by_another_live_group(kind):
    b = broker()
    if kind == 'entry':
        parent = b.submit_protected_entry(entry(), stop())
        b.fill('entry', 1, 100)
        child = b.find_order('stop')
        proposal = entry(client_order_id='exit2', side=OrderSide.SELL, qty=1)
        replacement = stop(client_order_id='stop2', qty=1)
    else:
        old = b.submit_stop(stop(client_order_id='existing'))
        parent = b.submit_protected_exit(entry(side=OrderSide.SELL), stop(), old.id)
        child = b.find_order('stop')
        proposal = entry(client_order_id='exit2', side=OrderSide.SELL)
        replacement = stop(client_order_id='stop2')
    before = saved(b)
    with pytest.raises(BrokerError):
        b.submit_protected_exit(proposal, replacement, child.id)
    assert saved(b) == before
    assert child.protection_active is True and parent.status in {'accepted', 'partially_filled'}
