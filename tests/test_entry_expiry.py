"""Durable simple-root entry expiry, using a real SQLite journal and offline venue."""
import time
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tests.test_execution_protection import PositionBroker, policy
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerUnknownResult
from tradingagents.execution.models import BrokerOrder, IntentState, OrderIntent
from tradingagents.execution.protection import protection_pass
from tradingagents.execution.store import ExecutionStore

pytestmark = pytest.mark.unit
NOW = datetime(2026, 10, 1, 15, 0, tzinfo=ZoneInfo('America/New_York')).timestamp()
CLOSE = NOW + 3600
EXPIRY = CLOSE - 1800

class EntryBroker(PositionBroker):
    def __init__(self):
        super().__init__()
        self.positions = {}
        self.cancelled = []
        self.lookups = []
        self.clocks = 0
        self.next_close = CLOSE
        self.cancel_failure = None
        self.absent = False
        self.partial = 0

    def snapshot(self):
        snapshot = super().snapshot()
        snapshot.open_orders = [o for o in snapshot.open_orders if o.status not in {'canceled', 'filled'}]
        return snapshot

    def clock(self):
        self.clocks += 1
        return SimpleNamespace(is_open=True, next_close=self.next_close)

    def cancel(self, order_id):
        self.cancelled.append(order_id)
        order = self.orders['entry']
        self.orders['entry'] = order.model_copy(update={'status': 'canceled', 'filled_qty': self.partial})
        if self.partial:
            self.positions['AAPL'] = self.partial
        if self.cancel_failure:
            raise self.cancel_failure

    def find_order(self, cid):
        self.lookups.append(cid)
        return None if self.absent and cid == 'entry' else super().find_order(cid)


def setup(tmp_path, monkeypatch, at=NOW):
    clock = [at]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    store = ExecutionStore(tmp_path / 'execution.db')
    audit = AuditLog(store)
    broker = EntryBroker()
    intent = OrderIntent(intent_id='intent', client_order_id='entry', run_id='r', ticker='AAPL',
                         trade_date='2026-10-01', execution_date='2026-10-01', side='buy', qty=4,
                         limit_price=100, reference_price=100, rating='buy', sizing_source='test',
                         mode='paper', state=IntentState.SUBMITTED)
    store.insert_intent(intent)
    audit.append('gate_evidence', {'version': 1, 'stage': 'proposal', 'ok': True, 'intent': intent.model_dump(mode='json'),
                                 'snapshot': {'account_key': 'account-a', 'account_mode': 'paper'}},
                 intent_id=intent.intent_id)
    broker.orders['entry'] = BrokerOrder(id='parent', client_order_id='entry', symbol='AAPL', side='buy',
                                        qty=4, limit_price=100, status='accepted', order_type='limit',
                                        order_class='simple', time_in_force='gtc')
    return store, audit, broker, clock


def run(store, audit, broker):
    return protection_pass(store, broker, policy(), audit)


def test_before_deadline_then_exact_expiry_preserves_intent_and_count(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    before = store.orders_sent_on('2026-10-01')
    assert not run(store, audit, broker).blocked
    row = store.list_entry_lifecycles('account-a', 'paper')[0]
    assert row['expires_at'] == EXPIRY and row['adoption_source'] == 'observed_session_adoption'
    assert broker.cancelled == []
    clock[0] = EXPIRY
    assert not run(store, audit, broker).blocked
    assert broker.cancelled == ['parent']
    assert store.get_entry_lifecycle(row['lifecycle_id'])['state'] == 'terminal'
    assert store.get_intent('intent').state == IntentState.SUBMITTED
    assert store.orders_sent_on('2026-10-01') == before


def test_lost_ack_restart_queries_only_and_keeps_block_on_absence(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    broker.cancel_failure = BrokerUnknownResult('lost acknowledgement')
    broker.absent = True
    assert run(store, audit, broker).blocked
    store = ExecutionStore(store.path)
    assert run(store, AuditLog(store), broker).blocked
    assert broker.cancelled == ['parent']
    assert store.protection_blocked('account-a', 'paper')
    broker.absent = False
    assert not run(store, AuditLog(store), broker).blocked
    assert broker.cancelled == ['parent']


def test_partial_fill_refresh_repairs_acquired_shares(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    broker.partial = 2
    assert not run(store, audit, broker).blocked
    stops = [o for o in broker.orders.values() if o.side == 'sell']
    assert len(stops) == 1 and stops[0].qty == 2
    assert broker.cancelled == ['parent']


@pytest.mark.parametrize('change', ['group', 'missing_group', 'parent', 'account', 'old_day', 'limit'])
def test_unverified_observed_parent_refuses_mutation(tmp_path, monkeypatch, change):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    changes = {'group': {'order_class': 'oto'}, 'missing_group': {'order_class': None},
               'parent': {'parent_order_id': 'other'}, 'limit': {'limit_price': 99}}
    if change in changes:
        broker.orders['entry'] = broker.orders['entry'].model_copy(update=changes[change])
    elif change == 'account':
        broker.account = 'different'
    elif change == 'old_day':
        clock[0] += 86400
        broker.next_close += 86400
    assert run(store, audit, broker).blocked
    assert broker.cancelled == []


def test_expiry_unknown_still_repairs_existing_position(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    broker.cancel_failure = BrokerUnknownResult('lost')
    broker.absent = True
    broker.positions['AAPL'] = 3
    assert run(store, audit, broker).blocked
    assert broker.submissions == 1


def test_real_sqlite_frozen_fields_cas_and_account_separation(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    run(store, audit, broker)
    row = store.list_entry_lifecycles('account-a', 'paper')[0]
    reopened = ExecutionStore(store.path)
    assert reopened.get_entry_lifecycle(row['lifecycle_id']) == row
    assert not reopened.save_entry_lifecycle(row)
    other = row | {'lifecycle_id': 'other', 'account_key': 'account-b'}
    assert reopened.save_entry_lifecycle(other)
    assert len(reopened.list_entry_lifecycles('account-b', 'paper')) == 1
    for changes in ({'expires_at': EXPIRY + 1}, {'session_close': CLOSE + 60, 'expires_at': EXPIRY + 60},
                    {'request': {'kind': 'cancel_simple_parent', 'broker_order_id': 'wrong', 'client_order_id': 'entry'}},
                    {'qty': True}, {'qty': 2.5}, {'expires_at': float('nan')}):
        with pytest.raises(ValueError):
            reopened.save_entry_lifecycle(row | changes | {'state': 'prepared'}, row['revision'])
    assert reopened.save_entry_lifecycle(row | {'state': 'prepared'}, row['revision'])
    assert not store.save_entry_lifecycle(row | {'state': 'prepared'}, row['revision'])
    assert reopened.protection_blocked('account-a', 'paper')


def test_journal_corruption_blocks_and_refuses_cancellation(tmp_path, monkeypatch):
    import json
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    run(store, audit, broker)
    row = store.list_entry_lifecycles('account-a', 'paper')[0]
    damaged = row | {'expires_at': EXPIRY + 60, 'session_close': CLOSE + 60}
    with store.connect() as conn:
        conn.execute('UPDATE entry_lifecycles SET body = ?', (json.dumps(damaged),))
    clock[0] = EXPIRY
    assert store.protection_blocked('account-a', 'paper')
    assert run(store, audit, broker).blocked
    assert broker.cancelled == []
    with pytest.raises(ValueError, match='corrupt'):
        store.list_entry_lifecycles('account-a', 'paper')


def test_gate_audit_chain_corruption_cannot_authorize_cancel(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    with store.connect() as conn:
        conn.execute("UPDATE audit SET hash = 'bad' WHERE type = 'gate_evidence'")
    assert not audit.verify()[0]
    assert run(store, audit, broker).blocked
    assert broker.cancelled == [] and store.list_entry_lifecycles('account-a', 'paper') == []
    assert store.protection_blocked('account-a', 'paper')


def test_nonexecutable_gate_cannot_authorize_cancel(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    original = audit.events('intent')[0]['payload']
    audit.append('gate_evidence', original | {'stage': 'preflight'}, intent_id='intent')
    assert run(store, audit, broker).blocked
    assert broker.cancelled == []


@pytest.mark.parametrize('crash_boundary', ['prepared', 'cancel_requesting', 'cancel'])
def test_crash_restart_never_resends_after_durable_request(tmp_path, monkeypatch, crash_boundary):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    original_save, original_cancel = store.save_entry_lifecycle, broker.cancel
    def crash_save(record, expected_revision=None):
        changed = original_save(record, expected_revision)
        if record['state'] == crash_boundary:
            raise KeyboardInterrupt('simulated process death')
        return changed
    def crash_cancel(identity):
        original_cancel(identity)
        raise KeyboardInterrupt('accepted then process died')
    if crash_boundary == 'cancel':
        broker.cancel = crash_cancel
    else:
        store.save_entry_lifecycle = crash_save
    with pytest.raises(KeyboardInterrupt):
        run(store, audit, broker)
    store = ExecutionStore(store.path)
    broker.cancel = original_cancel
    result = run(store, AuditLog(store), broker)
    if crash_boundary == 'cancel_requesting':
        assert result.blocked and broker.cancelled == []
        # Request may or may not have reached the venue: uncertainty is permanent
        # until a terminal broker fact, never resolved by blindly resending.
    else:
        assert not result.blocked and broker.cancelled == ['parent']


def test_frozen_deadline_recovers_next_day_without_session_rollover(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    run(store, audit, broker)
    before = store.list_entry_lifecycles('account-a', 'paper')[0]
    calls = broker.clocks
    clock[0] += 86400
    broker.next_close += 86400
    assert not run(store, audit, broker).blocked
    after = store.list_entry_lifecycles('account-a', 'paper')[0]
    assert before['expires_at'] == after['expires_at'] == EXPIRY
    assert broker.clocks == calls and broker.cancelled == ['parent']


def test_nonterminal_lookup_never_retries_cancel(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    def accepted_only(identity):
        broker.cancelled.append(identity)
    broker.cancel = accepted_only
    assert run(store, audit, broker).blocked
    assert run(ExecutionStore(store.path), audit, broker).blocked
    assert broker.cancelled == ['parent']


def test_partial_fill_unknown_refresh_preserves_shares_and_independent_stop(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    broker.positions['AAPL'] = 1
    # Existing stop is a separate root reservation and must survive cancellation.
    assert broker.submit_stop(SimpleNamespace(client_order_id='independent', symbol='AAPL', qty=1, stop_price=96))
    broker.partial = 3
    broker.cancel_failure = BrokerUnknownResult('ack lost')
    broker.absent = True
    assert run(store, audit, broker).blocked
    assert broker.orders['independent'].status == 'accepted'
    assert sum(o.qty for o in broker.orders.values() if o.side == 'sell') == 3
    assert broker.cancelled == ['parent']


def test_two_workers_cancel_once(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    def worker():
        local_store = ExecutionStore(store.path)
        return run(local_store, AuditLog(local_store), broker)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: worker(), range(2)))
    assert all(not r.blocked for r in results)
    assert broker.cancelled == ['parent']


def test_kill_switch_does_not_disable_expiry(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    store.activate_kill_switch('operator stopped new entries', 'test')
    assert not run(store, audit, broker).blocked
    assert broker.cancelled == ['parent'] and store.kill_switch().active


def test_shared_maintenance_confirmation_context_starts_after_lock(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    calls = []
    original_lock = store.execution_lock
    @contextmanager
    def lock():
        with original_lock():
            calls.append('locked')
            yield
    @contextmanager
    def deadline(seconds):
        assert calls[-1] == 'locked' and seconds == 5
        calls.append('budget')
        yield
        calls.append('done')
    original_snapshot = broker.snapshot
    def snapshot():
        assert 'budget' in calls and 'done' not in calls
        return original_snapshot()
    store.execution_lock = lock
    broker.snapshot = snapshot
    broker.configure_operation_timeout = lambda seconds: calls.append(('sticky', seconds))
    broker.confirmation_deadline = deadline
    assert not run(store, audit, broker).blocked
    assert calls.count('budget') == 1 and calls[-1] == 'done'


def test_pending_without_maintenance_still_configures_sticky_timeout(tmp_path, monkeypatch):
    from tradingagents.execution.pending import process_pending
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    calls = []
    broker.configure_operation_timeout = calls.append
    process_pending(store, broker, policy(), audit, NOW, maintain=False)
    assert calls == [5]


def test_observed_terminal_parent_never_sends_cancel(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    broker.orders['entry'] = broker.orders['entry'].model_copy(update={'status': 'filled', 'filled_qty': 4})
    broker.positions['AAPL'] = 4
    snapshots = [0]
    original_snapshot = broker.snapshot
    def snapshot():
        result = original_snapshot()
        snapshots[0] += 1
        if snapshots[0] <= 2:
            result.open_orders.append(broker.orders['entry'])
        return result
    broker.snapshot = snapshot
    assert not run(store, audit, broker).blocked
    assert broker.cancelled == [] and broker.submissions == 1
    assert store.list_entry_lifecycles('account-a', 'paper')[0]['state'] == 'terminal'


def test_terminal_refresh_conflicting_client_identity_retains_block(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    original_snapshot = broker.snapshot
    calls = [0]
    def snapshot():
        result = original_snapshot()
        calls[0] += 1
        if calls[0] > 1:
            result.open_orders.append(broker.orders['entry'].model_copy(update={'id': 'successor', 'status': 'accepted'}))
        return result
    broker.snapshot = snapshot
    assert run(store, audit, broker).blocked
    assert store.list_entry_lifecycles('account-a', 'paper')[0]['state'] != 'terminal'


@pytest.mark.parametrize('nested', [False, True])
def test_simple_label_with_linked_or_nested_child_refuses_cancel(tmp_path, monkeypatch, nested):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    child = BrokerOrder(id='child', client_order_id='child-cid', status='held', symbol='AAPL',
                        side='sell', qty=4, order_type='stop', time_in_force='gtc', stop_price=95,
                        parent_order_id='parent')
    if nested:
        broker.orders['entry'] = broker.orders['entry'].model_copy(update={'legs': [child]})
    else:
        broker.orders['child'] = child
    assert run(store, audit, broker).blocked
    assert broker.cancelled == []


def test_group_link_appearing_after_enrolment_refuses_cancel(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    assert not run(store, audit, broker).blocked
    broker.orders['child'] = BrokerOrder(id='child', client_order_id='child', status='held', symbol='AAPL',
                                        side='sell', qty=4, parent_order_id='parent')
    clock[0] = EXPIRY
    assert run(store, audit, broker).blocked
    assert broker.cancelled == []


def test_missing_unknown_clock_refuses_enrolment(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    broker.next_close = None
    assert run(store, audit, broker).blocked
    assert broker.cancelled == [] and store.list_entry_lifecycles('account-a', 'paper') == []


def test_runner_configures_timeout_before_any_broker_observation(tmp_path, monkeypatch):
    from tradingagents.execution.runner import submit_prepared_intent
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    from tests.test_paper_evaluation import _config

    config = _config(protection={
        "enabled": True,
        "max_loss_per_position_pct": 5,
        "pass_interval_seconds": 30,
        "confirmation_timeout_seconds": 5,
        "entry_expiry_minutes_before_close": 30,
    })
    intent = OrderIntent(
        intent_id="timeout-check", client_order_id="timeout-check", run_id="test-run",
        ticker="AAPL", trade_date="2026-10-01", side="buy", qty=1, limit_price=100,
        reference_price=100, rating="Buy", sizing_source="test", mode="paper",
    )
    calls = []
    broker.configure_operation_timeout = lambda value: calls.append(('timeout', value))
    original = broker.snapshot
    def snapshot():
        assert calls and calls[0] == ('timeout', 5)
        calls.append('snapshot')
        return original()
    broker.snapshot = snapshot
    store.activate_kill_switch('stopped', 'test')
    result = submit_prepared_intent(intent, config, broker, store, audit)
    assert result.reason == 'kill_switch' and 'snapshot' in calls


def test_zero_offset_expires_exactly_at_frozen_close(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    config = policy()
    config.protection.entry_expiry_minutes_before_close = 0
    assert not protection_pass(store, broker, config, audit).blocked
    assert store.list_entry_lifecycles('account-a', 'paper')[0]['expires_at'] == CLOSE
    clock[0] = CLOSE
    assert not protection_pass(store, broker, config, audit).blocked
    assert broker.cancelled == ['parent']


def test_boolean_cas_revision_rejected_without_changes(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    run(store, audit, broker)
    row = store.list_entry_lifecycles('account-a', 'paper')[0]
    assert store.save_entry_lifecycle(row | {'state': 'prepared'}, row['revision'])
    row = store.get_entry_lifecycle(row['lifecycle_id'])
    assert row['revision'] == 1
    with pytest.raises(ValueError, match='revision'):
        store.save_entry_lifecycle(row | {'state': 'cancel_requesting'}, True)
    assert store.get_entry_lifecycle(row['lifecycle_id']) == row


def test_unknown_replay_partial_fill_refreshes_before_stop_repair(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    broker.cancel = lambda identity: broker.cancelled.append(identity)
    broker.absent = True
    assert run(store, audit, broker).blocked
    broker.absent = False
    original_lookup = broker.find_order
    def lookup(cid):
        if cid == 'entry':
            broker.positions['AAPL'] = 2
            broker.orders['entry'] = broker.orders['entry'].model_copy(update={'status': 'partially_filled', 'filled_qty': 2})
        return original_lookup(cid)
    broker.find_order = lookup
    assert run(ExecutionStore(store.path), audit, broker).blocked
    assert broker.cancelled == ['parent']
    assert sum(o.qty for o in broker.orders.values() if o.side == 'sell') == 2


def test_observing_scope_expires_without_another_maintenance_pass(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    assert not run(store, audit, broker).blocked
    assert not store.protection_blocked('account-a', 'paper')
    clock[0] = EXPIRY
    assert store.protection_blocked('account-a', 'paper')


def test_unfinished_lookups_share_one_budget_and_do_not_reset_deadline(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    elapsed, active, entered = [0], [False], [0]
    @contextmanager
    def deadline(seconds):
        assert not active[0]
        entered[0] += 1
        active[0] = True
        try:
            yield
        finally:
            active[0] = False
    def bounded(name, cost):
        original = getattr(broker, name)
        def call(*args):
            assert active[0]
            elapsed[0] += cost
            if elapsed[0] > 5:
                raise BrokerUnknownResult('shared confirmation deadline exhausted')
            return original(*args)
        setattr(broker, name, call)
    broker.confirmation_deadline = deadline
    for name, cost in [('snapshot', 1), ('clock', 1), ('cancel', 1), ('find_order', 3), ('submit_stop', 1)]:
        bounded(name, cost)
    result = run(store, audit, broker)
    assert result.blocked and entered[0] == 1
    assert broker.cancelled == ['parent']
    assert store.list_entry_lifecycles('account-a', 'paper')[0]['state'] == 'unknown'


def test_prepared_restart_before_deadline_never_sends_early_cancel(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    assert not run(store, audit, broker).blocked
    row = store.list_entry_lifecycles('account-a', 'paper')[0]
    assert store.save_entry_lifecycle(row | {'state': 'prepared'}, row['revision'])
    assert run(ExecutionStore(store.path), audit, broker).blocked
    assert broker.cancelled == []
    clock[0] = EXPIRY
    assert not run(store, audit, broker).blocked
    assert broker.cancelled == ['parent']


def test_slow_expiry_lookup_cannot_starve_unrelated_existing_holding(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    assert not run(store, audit, broker).blocked
    clock[0] = EXPIRY
    broker.positions['MSFT'] = 2
    broker.costs['MSFT'] = 100
    broker.prices['MSFT'] = 110
    elapsed, active, calls = [0], [False], []
    @contextmanager
    def deadline(seconds):
        assert not active[0]
        active[0] = True
        elapsed[0] = 0
        try:
            yield
        finally:
            active[0] = False
    original_lookup, original_submit, original_snapshot = broker.find_order, broker.submit_stop, broker.snapshot
    def lookup(cid):
        assert active[0]
        calls.append('lookup:' + cid)
        if cid == 'entry':
            elapsed[0] += 5
            raise BrokerUnknownResult('entry lookup consumes entire shared budget')
        if elapsed[0] >= 5:
            raise BrokerUnknownResult('deadline exhausted')
        return original_lookup(cid)
    def submit(spec):
        assert active[0] and elapsed[0] < 5
        calls.append('submit:' + spec.symbol)
        return original_submit(spec)
    def snapshot():
        assert active[0]
        if elapsed[0] >= 5:
            raise BrokerUnknownResult('deadline exhausted')
        return original_snapshot()
    broker.find_order, broker.submit_stop, broker.snapshot = lookup, submit, snapshot
    broker.confirmation_deadline = deadline
    for _ in range(2):
        assert run(store, audit, broker).blocked
    stops = [o for o in broker.orders.values() if o.symbol == 'MSFT' and o.side == 'sell']
    assert len(stops) == 1 and stops[0].qty == 2
    assert calls.index('submit:MSFT') < calls.index('lookup:entry')
    assert broker.cancelled == ['parent']


class SQLiteEntryBroker(EntryBroker):
    """A process-shared offline venue backed by actual SQLite, independent of the journal."""
    def __init__(self, path):
        super().__init__()
        self.path = path
    def refresh_orders(self):
        import sqlite3
        with sqlite3.connect(self.path) as conn:
            self.orders = {cid: BrokerOrder.model_validate_json(body) for cid, body in
                           conn.execute('SELECT cid, body FROM expiry_test_venue')}
    def snapshot(self):
        self.refresh_orders()
        return super().snapshot()
    def find_order(self, cid):
        self.refresh_orders()
        return super().find_order(cid)
    def cancel(self, order_id):
        import sqlite3
        self.refresh_orders()
        super().cancel(order_id)
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE expiry_test_venue SET body = ? WHERE cid = ?',
                         (self.orders['entry'].model_dump_json(), 'entry'))
            conn.execute('INSERT INTO expiry_test_cancellations(parent_id) VALUES (?)', (order_id,))


def expiry_process_worker(path):
    from unittest.mock import patch
    with patch('time.time', return_value=EXPIRY):
        store = ExecutionStore(path)
        return run(store, AuditLog(store), SQLiteEntryBroker(path)).blocked


def test_two_real_process_workers_cancel_one_parent(tmp_path, monkeypatch):
    import multiprocessing
    import sqlite3
    from concurrent.futures import ProcessPoolExecutor
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    with sqlite3.connect(store.path) as conn:
        conn.execute('CREATE TABLE expiry_test_venue(cid TEXT PRIMARY KEY, body TEXT)')
        conn.execute('INSERT INTO expiry_test_venue VALUES (?, ?)', ('entry', broker.orders['entry'].model_dump_json()))
        conn.execute('CREATE TABLE expiry_test_cancellations(parent_id TEXT)')
    with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context('spawn')) as pool:
        assert list(pool.map(expiry_process_worker, [str(store.path), str(store.path)])) == [False, False]
    with sqlite3.connect(store.path) as conn:
        assert conn.execute('SELECT parent_id FROM expiry_test_cancellations').fetchall() == [('parent',)]
    assert store.list_entry_lifecycles('account-a', 'paper')[0]['state'] == 'terminal'


def test_proven_not_sent_cancellation_remains_prepared_for_next_pass(tmp_path, monkeypatch):
    from tradingagents.execution.broker.port import BrokerNotSent
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    original_cancel = broker.cancel
    attempts = [0]
    def cancel(identity):
        attempts[0] += 1
        if attempts[0] == 1:
            raise BrokerNotSent('budget exhausted before any worker start')
        original_cancel(identity)
    broker.cancel = cancel
    assert run(store, audit, broker).blocked
    assert store.list_entry_lifecycles('account-a', 'paper')[0]['state'] == 'prepared'
    assert attempts[0] == 1 and broker.cancelled == [] and 'entry' not in broker.lookups
    assert not run(ExecutionStore(store.path), audit, broker).blocked
    assert attempts[0] == 2 and broker.cancelled == ['parent']


def test_error_text_cannot_fabricate_proven_not_sent_retry(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    attempts = []
    def cancel(identity):
        attempts.append(identity)
        raise BrokerUnknownResult('proven_not_sent')
    broker.cancel = cancel
    assert run(store, audit, broker).blocked
    assert store.list_entry_lifecycles('account-a', 'paper')[0]['state'] == 'unknown'
    assert run(ExecutionStore(store.path), audit, broker).blocked
    assert attempts == ['parent']


@pytest.mark.parametrize('status', ['mystery', 'pending_cancel', 'pending_replace', 'held', 'pending_new'])
def test_unknown_or_transitional_parent_status_refuses_cancel(tmp_path, monkeypatch, status):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    broker.orders['entry'] = broker.orders['entry'].model_copy(update={'status': status})
    assert run(store, audit, broker).blocked
    assert broker.cancelled == []
    assert store.list_entry_lifecycles('account-a', 'paper') == []


def test_enrolled_pending_cancel_is_query_only_until_terminal(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    assert not run(store, audit, broker).blocked
    clock[0] = EXPIRY
    broker.orders['entry'] = broker.orders['entry'].model_copy(update={'status': 'pending_cancel'})
    assert run(store, audit, broker).blocked
    assert broker.cancelled == [] and 'entry' in broker.lookups
    broker.orders['entry'] = broker.orders['entry'].model_copy(update={'status': 'canceled'})
    assert not run(ExecutionStore(store.path), audit, broker).blocked
    assert broker.cancelled == []


def test_unrelated_position_gap_does_not_skip_safe_residual_repair(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    broker.positions['MSFT'] = 1
    broker.prices['MSFT'] = 110
    broker.partial = 2
    result = run(store, audit, broker)
    assert result.blocked and broker.cancelled == ['parent']
    assert broker.positions['AAPL'] == 2
    assert sum(o.qty for o in broker.orders.values() if o.side == 'sell' and o.symbol == 'AAPL') == 2
    assert store.protection_blocked('account-a', 'paper')


def test_uncertain_first_phase_stop_prevents_second_phase_duplicate(tmp_path, monkeypatch):
    store, audit, broker, clock = setup(tmp_path, monkeypatch, EXPIRY)
    broker.positions['AAPL'] = 1
    broker.failure = 'unknown'
    broker.partial = 2
    assert run(store, audit, broker).blocked
    assert broker.cancelled == ['parent'] and broker.submissions == 1
    assert sum(o.qty for o in broker.orders.values() if o.side == 'sell') == 1
    # Recovery first proves the uncertain stop before a later residual repair.
    assert not run(ExecutionStore(store.path), audit, broker).blocked
    assert broker.submissions == 2
    assert sum(o.qty for o in broker.orders.values() if o.side == 'sell') == 2
