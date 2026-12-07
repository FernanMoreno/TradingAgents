"""Offline live authorization and frozen post-fill recovery contracts."""
import hashlib
import time

import pytest

from tests.test_post_fill_execution import MissingUnknownBroker, config, run
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.models import IntentState
from tradingagents.execution.pending import process_pending
from tradingagents.execution.post_fill import prepare_post_fill
from tradingagents.execution.protection import protection_pass
from tradingagents.execution.runner import _submit
from tradingagents.execution.store import ExecutionStore

pytestmark = pytest.mark.unit


def setup(tmp_path, broker_class=FakeBroker):
    store = ExecutionStore(tmp_path / 'live.db')
    broker = broker_class(10000, 10000, mode='live', account_key='offline-account',
                          next_close=time.time() + 3600)
    broker.paper = False
    cfg = config().model_copy(update={'allow_live': True})
    return store, broker, cfg


def approved(tmp_path, broker_class=FakeBroker):
    store, broker, cfg = setup(tmp_path, broker_class)
    outcome = run(store, broker, cfg, live_enabled=True)
    assert outcome.state == IntentState.PENDING_APPROVAL
    assert not broker.orders
    assert store.decide(outcome.intent.intent_id, 'approve', 'cli', 'operator')[0]
    return store, broker, cfg, store.get_intent(outcome.intent.intent_id)


def test_live_requires_human_even_without_explicit_approval_policy(tmp_path):
    store, broker, cfg = setup(tmp_path)
    outcome = run(store, broker, cfg, live_enabled=True)
    assert outcome.state == IntentState.PENDING_APPROVAL
    assert outcome.intent.qty == 5
    assert not broker.orders


def test_approved_live_entry_preserves_evidence_size_and_actual_mode(tmp_path):
    store, broker, cfg, intent = approved(tmp_path)
    process_pending(store, broker, cfg, AuditLog(store), time.time(), live_enabled=True)
    sent = store.get_intent(intent.intent_id)
    assert sent.state == IntentState.SUBMITTED and sent.qty == 5
    parent = broker.find_order(intent.client_order_id)
    assert parent.qty == 5 and parent.time_in_force == 'gtc' and not parent.legs
    row = store.list_post_fills(broker.account_key, 'live')[0]
    assert row['mode'] == 'live'
    assert row['post_fill_id'] == 'post-fill-' + hashlib.sha256(
        f'{broker.account_key}|live|{intent.client_order_id}'.encode()).hexdigest()
    assert not store.list_post_fills(broker.account_key, 'paper')
    with pytest.raises(ValueError, match='immutable'):
        store.save_post_fill(row | {'mode': 'paper'}, row['revision'])


@pytest.mark.parametrize('authorization', ['flag', 'config', 'credentials', 'intent_mode'])
def test_preparation_rechecks_live_authorization(tmp_path, authorization):
    store, broker, cfg, intent = approved(tmp_path)
    if authorization == 'config':
        cfg.allow_live = False
    if authorization == 'credentials':
        broker.paper = True
    if authorization == 'intent_mode':
        intent = intent.model_copy(update={'mode': 'paper'})
    with pytest.raises(ValueError):
        prepare_post_fill(intent, broker, store, cfg, AuditLog(store),
                          live_enabled=authorization != 'flag')
    assert not broker.orders
    assert not store.list_post_fills(broker.account_key, 'live')


def test_direct_submission_requires_durable_human_decision(tmp_path):
    store, broker, cfg = setup(tmp_path)
    outcome = run(store, broker, cfg, live_enabled=True)
    assert outcome.state == IntentState.PENDING_APPROVAL
    intent = outcome.intent
    store.transition(intent.intent_id, IntentState.PENDING_APPROVAL, IntentState.PROPOSED)
    result = _submit(intent, broker, store, AuditLog(store), config=cfg, live_enabled=True)
    assert result.state == IntentState.REJECTED_BY_GATE
    assert result.reason == 'post_fill_live_approval_required'
    assert not broker.orders


def test_direct_submit_default_does_not_infer_live_authorization(tmp_path):
    store, broker, cfg, intent = approved(tmp_path)
    assert store.reopen(intent, expected=IntentState.APPROVED)
    result = _submit(intent, broker, store, AuditLog(store), config=cfg)
    assert result.state == IntentState.REJECTED_BY_GATE
    assert not broker.orders


def test_live_partial_fills_restart_keep_original_expiry_and_coverage(tmp_path):
    store, broker, cfg, intent = approved(tmp_path)
    process_pending(store, broker, cfg, AuditLog(store), time.time(), live_enabled=True)
    row = store.list_post_fills(broker.account_key, 'live')[0]
    broker.fill(intent.client_order_id, 2, 100)
    assert not protection_pass(store, broker, cfg, AuditLog(store)).blocked
    assert sum(o.qty for o in broker.orders.values() if o.side == 'sell') == 2
    restarted = ExecutionStore(tmp_path / 'live.db')
    broker.fill(intent.client_order_id, 3, 100)
    assert not protection_pass(restarted, broker, cfg, AuditLog(restarted)).blocked
    active = [o for o in broker.snapshot().open_orders if o.side == 'sell']
    assert sum(o.qty - o.filled_qty for o in active) == 5
    assert all(o.stop_price >= 95 for o in active)
    assert restarted.list_post_fills(broker.account_key, 'live')[0]['expires_at'] == row['expires_at']
    assert len([o for o in broker.orders.values() if o.side == 'buy']) == 1


def test_unknown_live_parent_remains_query_only_after_restart(tmp_path):
    store, broker, cfg, intent = approved(tmp_path, MissingUnknownBroker)
    process_pending(store, broker, cfg, AuditLog(store), time.time(), live_enabled=True)
    assert store.get_intent(intent.intent_id).state == IntentState.UNKNOWN
    restarted = ExecutionStore(tmp_path / 'live.db')
    process_pending(restarted, broker, cfg, AuditLog(restarted), time.time(), live_enabled=True)
    assert broker.posts == 1
    assert restarted.protection_blocked(broker.account_key, 'live')


@pytest.mark.parametrize('change', ['cash', 'kill_switch', 'account', 'nonce', 'expiry_approval'])
def test_final_live_preparation_refuses_changed_authorized_scope(tmp_path, change):
    store, broker, cfg, intent = approved(tmp_path)
    if change == 'cash':
        broker.cash = 0
    elif change == 'kill_switch':
        store.activate_kill_switch('offline test', activated_by='test')
    elif change == 'account':
        broker.account_key = 'other-account'
    elif change == 'nonce':
        intent = intent.model_copy(update={'nonce': 'new-queue'})
    else:
        with store.connect() as conn:
            conn.execute("UPDATE approvals SET channel='expiry', actor='system'")
    with pytest.raises(ValueError):
        prepare_post_fill(intent, broker, store, cfg, AuditLog(store), live_enabled=True)
    assert not broker.orders
    assert not store.list_post_fills(broker.account_key, 'live')


def test_approved_pending_live_refuses_revoked_switch(tmp_path):
    store, broker, cfg, intent = approved(tmp_path)
    process_pending(store, broker, cfg, AuditLog(store), time.time())
    assert store.get_intent(intent.intent_id).state == IntentState.REJECTED_BY_GATE
    assert not broker.orders


def test_late_human_approval_cannot_authorize_live_preparation(tmp_path):
    store, broker, cfg, intent = approved(tmp_path)
    with store.connect() as conn:
        conn.execute('UPDATE approvals SET at=?', (intent.expires_at + 1,))
    with pytest.raises(ValueError, match='post_fill_live_approval_required'):
        prepare_post_fill(intent, broker, store, cfg, AuditLog(store), live_enabled=True)
    assert not broker.orders
    assert not store.list_post_fills(broker.account_key, 'live')


def test_pending_revalidation_cannot_silently_resize_human_approved_quantity(tmp_path):
    store, broker, cfg, intent = approved(tmp_path)
    broker.cash = 350
    process_pending(store, broker, cfg, AuditLog(store), time.time(), live_enabled=True)
    assert store.get_intent(intent.intent_id).state == IntentState.REJECTED_BY_GATE
    assert not broker.orders


def test_pending_cannot_rebind_human_approval_to_another_account(tmp_path):
    store, broker, cfg, intent = approved(tmp_path)
    broker.account_key = 'other-account'
    process_pending(store, broker, cfg, AuditLog(store), time.time(), live_enabled=True)
    assert store.get_intent(intent.intent_id).state == IntentState.REJECTED_BY_GATE
    assert not broker.orders
    assert not store.list_post_fills('other-account', 'live')


def test_mutable_caller_expiry_cannot_extend_late_approval(tmp_path):
    store, broker, cfg, intent = approved(tmp_path)
    with store.connect() as conn:
        conn.execute('UPDATE approvals SET at=?', (intent.expires_at + 1,))
    supplied = intent.model_copy(update={'expires_at': intent.expires_at + 3600})
    with pytest.raises(ValueError, match='post_fill_live_approval_required'):
        prepare_post_fill(supplied, broker, store, cfg, AuditLog(store), live_enabled=True)
    assert not broker.orders


@pytest.mark.parametrize('missing', ['config', 'protection', 'disabled'])
def test_direct_live_submit_cannot_omit_required_configuration(tmp_path, missing):
    store, broker, cfg, intent = approved(tmp_path)
    assert store.reopen(intent, expected=IntentState.APPROVED)
    if missing == 'config':
        cfg = None
    elif missing == 'protection':
        cfg.protection = None
    else:
        cfg.protection.enabled = False
    outcome = _submit(intent, broker, store, AuditLog(store), config=cfg, live_enabled=True)
    assert outcome.state == IntentState.REJECTED_BY_GATE
    assert not broker.orders


@pytest.mark.parametrize('field,value', [('stop_loss_price', 90), ('reference_price', 99),
                                         ('run_id', 'other-run'), ('trade_date', '2026-09-30')])
@pytest.mark.parametrize('path', ['pending', 'direct'])
def test_live_approval_freezes_analysis_request_fields(tmp_path, field, value, path):
    store, broker, cfg, intent = approved(tmp_path)
    changed = intent.model_copy(update={field: value})
    if path == 'pending':
        store.replace_body(changed)
        process_pending(store, broker, cfg, AuditLog(store), time.time(), live_enabled=True)
        assert store.get_intent(intent.intent_id).state == IntentState.REJECTED_BY_GATE
    else:
        with pytest.raises(ValueError, match='post_fill_approval_scope_changed'):
            prepare_post_fill(changed, broker, store, cfg, AuditLog(store), live_enabled=True)
    assert not broker.orders
