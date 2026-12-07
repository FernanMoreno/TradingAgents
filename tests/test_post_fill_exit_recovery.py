"""Durable exit cancellation/IOC boundaries use disposable SQLite."""
import time
from datetime import datetime, timezone

import pytest

from tests.test_post_fill_execution import config
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.models import IntentState, OrderIntent, OrderSide
from tradingagents.execution.protection import protection_pass
from tradingagents.execution.store import ExecutionStore

pytestmark = pytest.mark.unit


def setup(tmp_path):
    store = ExecutionStore(tmp_path / 'exit.db')
    audit = AuditLog(store)
    cfg = config()
    broker = FakeBroker(10000, 10400, positions={'AAPL': 4}, next_close=time.time() + 1800)
    assert not protection_pass(store, broker, cfg, audit).blocked
    day = datetime.now(timezone.utc).date().isoformat()
    intent = OrderIntent(intent_id='exit', client_order_id='exit-cid', run_id='exit-run', ticker='AAPL',
        trade_date=day, execution_date=day, side='sell', qty=4, limit_price=100, reference_price=100,
        rating='Sell', sizing_source='position', mode='paper')
    store.insert_intent(intent)
    audit.append('gate_evidence', {'version': 1, 'stage': 'proposal', 'ok': True,
        'intent': intent.model_dump(mode='json'), 'snapshot': broker.snapshot().model_dump(mode='json')}, intent_id=intent.intent_id)
    return store, audit, cfg, broker, intent


def submit(args):
    from tradingagents.execution.post_fill_exit import submit_post_fill_exit
    store, audit, cfg, broker, intent = args
    return submit_post_fill_exit(intent, broker, store, cfg, audit)


def test_exit_api_exists():
    from tradingagents.execution import post_fill_exit
    assert callable(post_fill_exit.submit_post_fill_exit)


def test_full_exit_journal_cas_frozen_and_restart(tmp_path):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    result = submit(args)
    assert result.state == IntentState.SUBMITTED
    row = store.list_post_fill_exits(broker.account_key, 'paper')[0]
    assert row['state'] == 'restoring'
    assert row['floor'] == 95
    with pytest.raises(ValueError, match='immutable'):
        store.save_post_fill_exit(row | {'floor': 90}, row['revision'])
    assert not store.save_post_fill_exit(row, row['revision'] + 1)
    assert store.protection_blocked(broker.account_key, 'paper')
    assert not store.protection_blocked('other', 'paper')
    reopened = ExecutionStore(store.path)
    assert reopened.get_post_fill_exit(row['exit_id']) == row
    assert submit((reopened, AuditLog(reopened), cfg, broker, intent)).reason == 'post_fill_exit_query_only'
    assert len([o for o in broker.orders.values() if o.time_in_force == 'ioc']) == 1


@pytest.mark.parametrize('kind', ['partial', 'fractional', 'foreign', 'group'])
def test_preflight_refuses_without_cancel(tmp_path, kind):
    from tradingagents.execution.post_fill_exit import exit_preflight
    store, audit, cfg, broker, intent = setup(tmp_path)
    snapshot = broker.snapshot()
    if kind == 'partial':
        intent = intent.model_copy(update={'qty': 2})
    elif kind == 'fractional':
        snapshot.positions['AAPL'] = 4.5
    elif kind == 'foreign':
        snapshot.open_orders[0].client_order_id = 'foreign'
    else:
        snapshot.open_orders[0].order_class = 'oco'
    with pytest.raises(ValueError):
        exit_preflight(intent, snapshot, cfg, store, broker.capabilities())
    assert all(o.status == 'accepted' for o in broker.orders.values())


def test_missing_ack_recovery_never_sends_second_sell(tmp_path):
    from tradingagents.execution.broker.port import BrokerUnknownResult
    from tradingagents.execution.post_fill_exit import (
        post_fill_exit_reservations,
        recover_post_fill_exits,
    )
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    sends = []
    def lost(request):
        sends.append(request)
        raise BrokerUnknownResult('absent acceptance')
    broker.submit_ioc_exit = lost
    assert submit(args).state == IntentState.UNKNOWN
    reopened = ExecutionStore(store.path)
    assert recover_post_fill_exits(reopened, broker, cfg, AuditLog(reopened), broker.snapshot())
    assert len(sends) == 1
    reserved = post_fill_exit_reservations(reopened, broker.snapshot())
    assert len(reserved) == 1 and reserved[0].qty == 4


def test_crash_after_cancel_recovers_query_only_and_frozen_floor(tmp_path):
    from tradingagents.execution.post_fill_exit import post_fill_exit_floor, recover_post_fill_exits
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    cancel = broker.cancel
    def crash(identity):
        cancel(identity)
        raise KeyboardInterrupt('process died')
    broker.cancel = crash
    with pytest.raises(KeyboardInterrupt):
        submit(args)
    reopened = ExecutionStore(store.path)
    cfg.protection.max_loss_per_position_pct = 20
    assert not recover_post_fill_exits(reopened, broker, cfg, AuditLog(reopened), broker.snapshot())
    assert reopened.list_post_fill_exits(broker.account_key, 'paper')[0]['state'] == 'restoring'
    assert post_fill_exit_floor(reopened, broker.account_key, 'paper', 'AAPL', 80) == 95
    assert not any(o.time_in_force == 'ioc' for o in broker.orders.values())


def test_cancel_ack_not_terminal_never_sends(tmp_path):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    broker.cancel = lambda identity: None
    assert submit(args).state == IntentState.FAILED
    assert not any(o.time_in_force == 'ioc' for o in broker.orders.values())
    assert store.list_post_fill_exits(broker.account_key, 'paper')[0]['state'] == 'unknown'


def test_stop_fill_aborts_original_quantity(tmp_path):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    cancel = broker.cancel
    def fill_then_cancel(identity):
        order = next(o for o in broker.orders.values() if o.id == identity)
        broker.fill(order.client_order_id, 1, 95)
        cancel(identity)
    broker.cancel = fill_then_cancel
    assert submit(args).state == IntentState.FAILED
    assert not any(o.time_in_force == 'ioc' for o in broker.orders.values())
    assert store.list_post_fill_exits(broker.account_key, 'paper')[0]['state'] == 'restoring'


def add_parent(store, audit, broker, intent):
    parent = intent.model_copy(update={'intent_id': 'buy', 'client_order_id': 'buy-cid',
        'side': OrderSide.BUY, 'qty': 2, 'state': IntentState.SUBMITTED, 'entry_protection_mode': 'post_fill'})
    store.insert_intent(parent)
    audit.append('gate_evidence', {'version': 1, 'stage': 'proposal', 'ok': True,
        'intent': parent.model_dump(mode='json'), 'snapshot': broker.snapshot().model_dump(mode='json')}, intent_id='buy')
    return broker.submit_limit(parent)


def test_parent_fill_aborts_before_any_stop_cancellation(tmp_path):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    parent = add_parent(store, audit, broker, intent)
    cancel = broker.cancel
    def fill_then_cancel(identity):
        assert identity == parent.id
        broker.fill(parent.client_order_id, 1, 100)
        cancel(identity)
    broker.cancel = fill_then_cancel
    assert submit(args).state == IntentState.FAILED
    assert next(o for o in broker.orders.values() if o.order_type == 'stop').status == 'accepted'
    assert broker.positions['AAPL'] == 5
    assert not any(o.time_in_force == 'ioc' for o in broker.orders.values())


def test_same_holdings_parent_and_stop_fills_abort_before_stop_cancel(tmp_path):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    parent = add_parent(store, audit, broker, intent)
    stop = next(o for o in broker.orders.values() if o.order_type == 'stop')
    cancel = broker.cancel
    def two_fills(identity):
        if identity == parent.id:
            broker.fill(parent.client_order_id, 1, 100)
            broker.fill(stop.client_order_id, 1, 95)
        cancel(identity)
    broker.cancel = two_fills
    assert submit(args).state == IntentState.FAILED
    assert stop.status == 'partially_filled'
    assert not any(o.time_in_force == 'ioc' for o in broker.orders.values())


def test_ack_lookup_different_broker_identity_stays_unknown(tmp_path):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    original = broker.submit_ioc_exit
    def mismatched_ack(request):
        ack = original(request)
        return ack.model_copy(update={'id': 'different-id'})
    broker.submit_ioc_exit = mismatched_ack
    assert submit(args).state == IntentState.UNKNOWN
    assert store.list_post_fill_exits(broker.account_key, 'paper')[0]['state'] == 'unknown'


def test_replaced_or_day_ioc_lookup_never_releases_reservation(tmp_path):
    from tradingagents.execution.post_fill_exit import (
        post_fill_exit_reservations,
        recover_post_fill_exits,
    )
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    broker.fail_next = 'unknown'
    # Stop cancellation does not consume fail_next; IOC records a terminal order.
    assert submit(args).state == IntentState.UNKNOWN
    broker.orders[intent.client_order_id].time_in_force = 'day'
    assert recover_post_fill_exits(store, broker, cfg, audit, broker.snapshot())
    assert len(post_fill_exit_reservations(store, broker.snapshot())) == 1
    broker.orders[intent.client_order_id].time_in_force = 'ioc'
    broker.orders[intent.client_order_id].status = 'replaced'
    assert recover_post_fill_exits(store, broker, cfg, audit, broker.snapshot())
    assert len(post_fill_exit_reservations(store, broker.snapshot())) == 1


def test_original_session_expiry_after_stop_cancellation_aborts(tmp_path, monkeypatch):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    clock = [time.time()]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    broker.next_close = clock[0] + 10
    cancel = broker.cancel
    def late_cancel(identity):
        cancel(identity)
        clock[0] += 11
    broker.cancel = late_cancel
    assert submit(args).state == IntentState.FAILED
    assert not any(o.time_in_force == 'ioc' for o in broker.orders.values())


@pytest.mark.parametrize('missing_timestamps', [False, True])
def test_final_observation_actual_broker_gap_or_unknown(tmp_path, missing_timestamps):
    from tradingagents.execution.post_fill_exit import finish_post_fill_exits
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    if missing_timestamps:
        cancel = broker.cancel
        def no_timestamp(identity):
            cancel(identity)
            next(order for order in broker.orders.values() if order.id == identity).canceled_at = None
        broker.cancel = no_timestamp
    assert submit(args).state == IntentState.SUBMITTED
    assert not protection_pass(store, broker, cfg, audit).blocked
    assert not finish_post_fill_exits(store, cfg, audit, broker.snapshot())
    observation = [e['payload'] for e in audit.events('exit') if e['type'] == 'post_fill_exit_observation'][-1]
    assert observation['state'] == 'complete' and observation['held_qty'] == 4
    assert observation['covered_qty'] == 4 and observation['uncovered_qty'] == 0
    if missing_timestamps:
        assert observation['gap_seconds'] is None and observation['interval_breached'] is None
    else:
        assert observation['gap_seconds'] >= 0 and observation['interval_breached'] is False


def test_preparation_audit_missing_prevents_recovery(tmp_path):
    from tradingagents.execution.post_fill_exit import recover_post_fill_exits
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    broker.fail_next = 'unknown'
    assert submit(args).state == IntentState.UNKNOWN
    with store.connect() as conn:
        conn.execute("DELETE FROM audit WHERE type='post_fill_exit_prepared'")
    assert recover_post_fill_exits(store, broker, cfg, audit, broker.snapshot())
    assert store.list_post_fill_exits(broker.account_key, 'paper')[0]['state'] == 'unknown'


def test_visible_foreign_ioc_identity_invalidates_risk_book(tmp_path):
    from tradingagents.execution.broker.port import BrokerUnknownResult
    from tradingagents.execution.risk import execution_snapshot
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    def missing_ack(request):
        raise BrokerUnknownResult('no acknowledgement')
    broker.submit_ioc_exit = missing_ack
    assert submit(args).state == IntentState.UNKNOWN
    from tradingagents.execution.models import BrokerOrder
    broker.orders[intent.client_order_id] = BrokerOrder(id='foreign-id', client_order_id=intent.client_order_id,
        symbol='AAPL', side='sell', qty=1, limit_price=100, order_type='limit', time_in_force='day',
        order_class='simple', status='accepted')
    assert execution_snapshot(broker, store).open_orders is None


def test_corrupt_frozen_source_blocks_restart(tmp_path):
    import json
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    assert submit(args).state == IntentState.SUBMITTED
    record = store.list_post_fill_exits(broker.account_key, 'paper')[0]
    record['stops'][0]['stop_price'] = 80
    with store.connect() as conn:
        conn.execute('UPDATE post_fill_exits SET body=? WHERE exit_id=?', (json.dumps(record), record['exit_id']))
    reopened = ExecutionStore(store.path)
    with pytest.raises(ValueError, match='corrupt'):
        reopened.list_post_fill_exits(broker.account_key, 'paper')
    assert reopened.protection_blocked(broker.account_key, 'paper')


def test_cancel_confirmed_proof_cannot_be_erased(tmp_path):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    assert submit(args).state == IntentState.SUBMITTED
    row = store.list_post_fill_exits(broker.account_key, 'paper')[0]
    identity = next(iter(row['cancellations']))
    row['cancellations'][identity].pop('confirmed_at')
    with pytest.raises(ValueError, match='immutable'):
        store.save_post_fill_exit(row, row['revision'])


def test_terminal_ioc_cumulative_fill_cannot_regress_in_journal(tmp_path):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    broker.ioc_fill_qty = 2
    assert submit(args).state == IntentState.SUBMITTED
    row = store.list_post_fill_exits(broker.account_key, 'paper')[0]
    with pytest.raises(ValueError, match='fill'):
        store.save_post_fill_exit(row | {'last_filled_qty': 0}, row['revision'])


def test_final_clock_latency_cannot_send_after_original_close(tmp_path, monkeypatch):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    now = [time.time()]
    monkeypatch.setattr(time, 'time', lambda: now[0])
    cfg.protection.pass_interval_seconds = 30
    broker.next_close = now[0] + 10
    calls = [0]
    original = broker.clock
    def slow_clock():
        calls[0] += 1
        if calls[0] > 1:
            now[0] += 11
        return original()
    broker.clock = slow_clock
    assert submit(args).state == IntentState.FAILED
    assert not any(o.time_in_force == 'ioc' for o in broker.orders.values())


def test_observation_bound_includes_cancel_latency_without_fabricated_gap(tmp_path, monkeypatch):
    from tradingagents.execution.post_fill_exit import finish_post_fill_exits
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    now = [time.time()]
    monkeypatch.setattr(time, 'time', lambda: now[0])
    cancel = broker.cancel
    requested = now[0]
    def slow_cancel(identity):
        now[0] += 10
        cancel(identity)
        next(order for order in broker.orders.values() if order.id == identity).canceled_at = None
    broker.cancel = slow_cancel
    assert submit(args).state == IntentState.SUBMITTED
    assert not protection_pass(store, broker, cfg, audit).blocked
    assert not finish_post_fill_exits(store, cfg, audit, broker.snapshot())
    observation = [event['payload'] for event in audit.events('exit') if event['type'] == 'post_fill_exit_observation'][-1]
    assert observation['observation_start_at'] == requested
    assert observation['observation_end_at'] - observation['observation_start_at'] >= 10
    assert observation['gap_seconds'] is None and observation['interval_breached'] is None


def test_old_session_lost_ack_recovers_without_resubmission_at_frozen_floor(tmp_path, monkeypatch):
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    broker.fail_next = 'unknown'
    assert submit(args).state == IntentState.UNKNOWN
    now = time.time() + 86400
    monkeypatch.setattr(time, 'time', lambda: now)
    broker.next_close = now + 3600
    cfg.protection.max_loss_per_position_pct = 20
    reopened = ExecutionStore(store.path)
    assert not protection_pass(reopened, broker, cfg, AuditLog(reopened)).blocked
    assert len([o for o in broker.orders.values() if o.time_in_force == 'ioc']) == 1
    restored = [o for o in broker.orders.values() if o.order_type == 'stop' and o.status == 'accepted']
    assert len(restored) == 1 and restored[0].stop_price == 95
    record = reopened.list_post_fill_exits(broker.account_key, 'paper')[0]
    assert record['state'] == 'complete'
    measurement = [event['payload'] for event in AuditLog(reopened).events('exit')
                   if event['type'] == 'post_fill_exit_observation'][-1]
    assert measurement['interval_breached'] is True


def _exit_cas_worker(path, exit_id, start, ready, results, name):
    """Each process reads the same revision before either may write."""
    store = ExecutionStore(path)
    record = store.get_post_fill_exit(exit_id)
    ready.put(name)
    if not start.wait(20):
        raise RuntimeError('exit CAS start timed out')
    won = store.save_post_fill_exit(record | {'reason': name}, record['revision'])
    immutable = []
    for change in ({'dispatch_started': False}, {'cancellations': {}}):
        current = store.get_post_fill_exit(exit_id)
        try:
            store.save_post_fill_exit(current | change, current['revision'])
        except ValueError as exc:
            immutable.append(str(exc))
    results.put((name, won, immutable))


def _exit_dispatch_worker(path, broker, cfg, intent, start, ready, results, dispatches):
    """Independent broker copies share only the durable store and send counter."""
    from tradingagents.execution.post_fill_exit import submit_post_fill_exit
    store = ExecutionStore(path)
    original = broker.submit_ioc_exit
    def counted_send(request):
        with dispatches.get_lock():
            dispatches.value += 1
        return original(request)
    broker.submit_ioc_exit = counted_send
    ready.put(True)
    if not start.wait(20):
        raise RuntimeError('exit dispatch start timed out')
    with store.execution_lock():
        result = submit_post_fill_exit(intent, broker, store, cfg, AuditLog(store))
    results.put((result.state.value, result.reason))


def _join_exit_workers(workers):
    for worker in workers:
        worker.join(20)
        assert worker.exitcode == 0


def _stop_exit_workers(workers):
    for worker in workers:
        if worker.is_alive():
            worker.terminate()
        worker.join(5)


def test_real_sqlite_two_process_exit_cas_preserves_mutation_proofs(tmp_path):
    import multiprocessing
    args = setup(tmp_path)
    store, audit, cfg, broker, intent = args
    assert submit(args).state == IntentState.SUBMITTED
    original = store.list_post_fill_exits(broker.account_key, 'paper')[0]
    context = multiprocessing.get_context('spawn')
    start, ready, results = context.Event(), context.Queue(), context.Queue()
    workers = [context.Process(target=_exit_cas_worker,
        args=(store.path, original['exit_id'], start, ready, results, name)) for name in ('first', 'second')]
    try:
        for worker in workers:
            worker.start()
        assert {ready.get(timeout=30), ready.get(timeout=30)} == {'first', 'second'}
        start.set()
        outcomes = [results.get(timeout=30), results.get(timeout=30)]
        _join_exit_workers(workers)
    finally:
        _stop_exit_workers(workers)
    assert sorted(won for _, won, _ in outcomes) == [False, True]
    assert all(len(errors) == 2 and all('immutable' in error for error in errors)
               for _, _, errors in outcomes)
    final = ExecutionStore(store.path).get_post_fill_exit(original['exit_id'])
    assert final['revision'] == original['revision'] + 1
    assert final['reason'] == next(name for name, won, _ in outcomes if won)
    assert final['cancellations'] == original['cancellations']
    assert final['dispatch_started'] is True


def test_two_process_authorized_exit_dispatches_once_under_execution_lock(tmp_path):
    import multiprocessing
    store, audit, cfg, broker, intent = setup(tmp_path)
    context = multiprocessing.get_context('spawn')
    start, ready, results = context.Event(), context.Queue(), context.Queue()
    dispatches = context.Value('i', 0)
    workers = [context.Process(target=_exit_dispatch_worker,
        args=(store.path, broker, cfg, intent, start, ready, results, dispatches)) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        assert ready.get(timeout=30) and ready.get(timeout=30)
        start.set()
        outcomes = [results.get(timeout=30), results.get(timeout=30)]
        _join_exit_workers(workers)
    finally:
        _stop_exit_workers(workers)
    assert dispatches.value == 1
    assert sorted(reason or '' for _, reason in outcomes) == ['', 'post_fill_exit_query_only']
    assert all(state == 'submitted' for state, _ in outcomes)
    reopened = ExecutionStore(store.path)
    records = reopened.list_post_fill_exits(broker.account_key, 'paper')
    assert len(records) == 1 and records[0]['state'] == 'restoring'
    assert reopened.orders_sent_on(intent.execution_date) == 1
    assert len([event for event in AuditLog(reopened).events(intent.intent_id)
                if event['type'] == 'post_fill_exit_submitting']) == 1
