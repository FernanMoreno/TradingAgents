"""Post-fill recovery uses durable SQLite and offline broker observations."""
import pytest

from tests.test_entry_expiry import CLOSE, setup as maintenance_setup
from tests.test_post_fill_execution import config as execution_config
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.models import BrokerSnapshot
from tradingagents.execution.protection import protection_pass
from tradingagents.execution.store import ExecutionStore

pytestmark = pytest.mark.unit


def policy():
    config = execution_config('native_first_fill')
    config.protection.pass_interval_seconds = 30
    config.protection.confirmation_timeout_seconds = 5
    config.protection.entry_expiry_minutes_before_close = 30
    return config


def setup(tmp_path, monkeypatch):
    store, audit, broker, clock = maintenance_setup(tmp_path, monkeypatch)
    original = broker.snapshot
    def complete_snapshot():
        values = vars(original()).copy()
        values.update(cash=10000, equity=10000, day_pl=0, market_open=True)
        return BrokerSnapshot.model_validate(values)
    broker.snapshot = complete_snapshot
    return store, audit, broker, clock


def prepare(tmp_path, monkeypatch):
    from tradingagents.execution.post_fill import prepare_post_fill
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    config = policy()
    config.protection.entry_protection_mode = 'post_fill'
    intent = store.get_intent('intent')
    marked = prepare_post_fill(intent, broker, store, config, audit)
    return store, audit, broker, clock, config, marked


def test_journal_precedes_send_unknown_absence_blocks_across_restart(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    assert marked.entry_protection_mode == 'post_fill'
    assert store.list_post_fills('account-a', 'paper')[0]['state'] == 'submitting'
    broker.orders.clear()
    assert protection_pass(store, broker, config, audit).blocked
    reopened = ExecutionStore(tmp_path / 'execution.db')
    assert protection_pass(reopened, broker, policy(), AuditLog(reopened)).blocked
    assert broker.orders == {}


def test_partial_fill_repair_tighter_stop_and_no_duplicate(tmp_path, monkeypatch):
    from tradingagents.execution.post_fill import prepare_post_fill
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    config = policy()
    config.protection.entry_protection_mode = 'post_fill'
    intent = store.get_intent('intent').model_copy(update={'stop_loss_price': 98.0})
    prepare_post_fill(intent, broker, store, config, audit)
    broker.orders['entry'].filled_qty = 2
    broker.orders['entry'].status = 'partially_filled'
    broker.positions['AAPL'] = 2
    assert not protection_pass(store, broker, config, audit).blocked
    stops = [o for o in broker.orders.values() if o.side == 'sell']
    assert [(o.qty, o.stop_price) for o in stops] == [(2, 98)]
    assert not protection_pass(store, broker, config, audit).blocked
    assert len([o for o in broker.orders.values() if o.side == 'sell']) == 1


def test_next_day_lookup_recovers_terminal_with_original_expiry(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    clock[0] += 86400
    broker.next_close += 86400
    broker.orders['entry'].status = 'filled'
    broker.orders['entry'].filled_qty = 4
    broker.positions['AAPL'] = 4
    assert not protection_pass(store, broker, policy(), audit).blocked
    record = store.list_entry_lifecycles('account-a', 'paper')[0]
    assert record['expires_at'] == CLOSE - 1800
    assert record['state'] == 'terminal'


def test_journal_immutable_cas_and_account_scope(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    row = store.list_post_fills('account-a', 'paper')[0]
    with pytest.raises(ValueError, match='immutable'):
        store.save_post_fill(row | {'qty': 9}, row['revision'])
    assert not store.save_post_fill(row, row['revision'] + 1)
    assert store.protection_blocked('account-a', 'paper')
    assert not store.protection_blocked('account-b', 'paper')


def test_changed_policy_never_loosens_frozen_stop(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.positions['AAPL'] = 2
    broker.orders['entry'].filled_qty = 2
    broker.orders['entry'].status = 'partially_filled'
    config.protection.max_loss_per_position_pct = 20.0
    assert not protection_pass(store, broker, config, audit).blocked
    assert [o.stop_price for o in broker.orders.values() if o.side == 'sell'] == [95.01]


def test_new_partial_fill_creates_only_free_residual(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.positions['AAPL'] = 2
    broker.orders['entry'].filled_qty = 2
    broker.orders['entry'].status = 'partially_filled'
    assert not protection_pass(store, broker, config, audit).blocked
    broker.positions['AAPL'] = 3
    broker.orders['entry'].filled_qty = 3
    assert not protection_pass(store, broker, config, audit).blocked
    assert sorted(o.qty for o in broker.orders.values() if o.side == 'sell') == [1, 2]
    observations = [e['payload'] for e in audit.events('intent') if e['type'] == 'post_fill_observation']
    assert observations[-1]['covered_qty'] == 3
    assert observations[-1]['gap_seconds'] is None


def test_recovery_rejects_parent_request_mismatch(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.orders['entry'].qty = 99
    assert protection_pass(store, broker, config, audit).blocked
    assert not store.list_entry_lifecycles('account-a', 'paper')


def test_missing_preparation_audit_cannot_authorize_recovery(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    with store.connect() as conn:
        conn.execute("DELETE FROM audit WHERE type = 'post_fill_prepared'")
    assert protection_pass(store, broker, config, audit).blocked


def test_observation_bound_includes_time_spent_repairing(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.positions['AAPL'] = 2
    broker.orders['entry'].filled_qty = 2
    broker.orders['entry'].status = 'partially_filled'
    submit = broker.submit_stop
    def delayed_stop(spec):
        clock[0] += config.protection.pass_interval_seconds + 1
        return submit(spec)
    broker.submit_stop = delayed_stop
    protection_pass(store, broker, config, audit)
    protection_pass(store, broker, config, audit)
    events = [e['payload'] for e in audit.events('intent') if e['type'] == 'post_fill_observation']
    assert events[-1]['interval_breached'] is True


def test_unknown_stop_recovery_does_not_duplicate_with_later_fill(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.positions['AAPL'] = 2
    broker.orders['entry'].filled_qty = 2
    broker.orders['entry'].status = 'partially_filled'
    broker.failure = 'unknown'
    assert protection_pass(store, broker, config, audit).blocked
    broker.positions['AAPL'] = 3
    broker.orders['entry'].filled_qty = 3
    reopened = ExecutionStore(tmp_path / 'execution.db')
    assert not protection_pass(reopened, broker, config, AuditLog(reopened)).blocked
    assert sorted(o.qty for o in broker.orders.values() if o.side == 'sell') == [1, 2]
    assert broker.submissions == 2


def test_terminal_state_requires_matching_broker_proof(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    record = store.list_post_fills('account-a', 'paper')[0]
    with pytest.raises(ValueError, match='proof'):
        store.save_post_fill(record | {'state': 'terminal'}, record['revision'])


def test_closed_exposure_does_not_query_archived_parent_or_leak_floor(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.orders['entry'].status = 'canceled'
    assert not protection_pass(store, broker, config, audit).blocked
    broker.orders.clear()
    broker.lookups.clear()
    assert not protection_pass(store, broker, config, audit).blocked
    assert 'entry' not in broker.lookups


def test_terminal_fill_observation_bound_includes_slow_repair(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.positions['AAPL'] = 4
    broker.orders['entry'].filled_qty = 4
    broker.orders['entry'].status = 'filled'
    submit = broker.submit_stop
    def delayed_stop(spec):
        clock[0] += config.protection.pass_interval_seconds + 1
        return submit(spec)
    broker.submit_stop = delayed_stop
    protection_pass(store, broker, config, audit)
    protection_pass(store, broker, config, audit)
    observations = [e['payload'] for e in audit.events('intent') if e['type'] == 'post_fill_observation']
    assert observations[-1]['interval_breached'] is True


def test_new_fill_in_final_measurement_keeps_buy_block(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.positions['AAPL'] = 2
    broker.orders['entry'].filled_qty = 2
    broker.orders['entry'].status = 'partially_filled'
    original = broker.snapshot
    calls = [0]
    def final_fill_snapshot():
        calls[0] += 1
        if calls[0] == 5:
            broker.positions['AAPL'] = 3
            broker.orders['entry'].filled_qty = 3
        return original()
    broker.snapshot = final_fill_snapshot
    assert protection_pass(store, broker, config, audit).blocked
    observation = [e['payload'] for e in audit.events('intent') if e['type'] == 'post_fill_observation'][-1]
    assert observation['coverage_observed_at'] is None
    assert observation['filled_qty'] == 3
    assert observation['uncovered_qty'] == 1


@pytest.mark.parametrize('qty', [float('nan'), -1, 0.5])
def test_preparation_refuses_invalid_baseline_holdings(tmp_path, monkeypatch, qty):
    from tradingagents.execution.post_fill import prepare_post_fill
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    config = policy()
    config.protection.entry_protection_mode = 'post_fill'
    broker.positions['AAPL'] = qty
    with pytest.raises(ValueError, match='pre_entry_qty|risk_data_incomplete'):
        prepare_post_fill(store.get_intent('intent'), broker, store, config, audit)
    assert store.list_post_fills('account-a', 'paper') == []


def test_preparation_rechecks_expiry_after_clock_latency(tmp_path, monkeypatch):
    from tradingagents.execution.post_fill import prepare_post_fill
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    config = policy()
    config.protection.entry_protection_mode = 'post_fill'
    clock[0] = CLOSE - 1801
    original = broker.clock
    def delayed_clock():
        clock[0] += 2
        return original()
    broker.clock = delayed_clock
    with pytest.raises(ValueError, match='entry_expired'):
        prepare_post_fill(store.get_intent('intent'), broker, store, config, audit)
    assert store.list_post_fills('account-a', 'paper') == []


def test_confirmed_terminal_parent_does_not_require_perpetual_broker_retention(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.positions['AAPL'] = 4
    broker.orders['entry'].filled_qty = 4
    broker.orders['entry'].status = 'filled'
    assert not protection_pass(store, broker, config, audit).blocked
    del broker.orders['entry']
    broker.lookups.clear()
    assert not protection_pass(store, broker, config, audit).blocked
    assert 'entry' not in broker.lookups


@pytest.mark.parametrize('fresh_cash,reason', [(0, 'insufficient_cash'), (200, 'post_fill_authorized_quantity_changed')])
def test_runner_rechecks_fresh_preparation_risk_without_resizing(tmp_path, fresh_cash, reason):
    import inspect
    import time

    from tests.test_post_fill_execution import run
    from tradingagents.execution.broker.fake import FakeBroker
    class CashChangesAtPreparation(FakeBroker):
        def snapshot(self):
            result = super().snapshot()
            if any(frame.function == 'prepare_post_fill' for frame in inspect.stack()):
                result.cash = fresh_cash
            return result
    store = ExecutionStore(tmp_path / 'cash-change.db')
    broker = CashChangesAtPreparation(10000, 10000, next_close=time.time() + 3600)
    outcome = run(store, broker)
    assert outcome.reason == reason
    assert not broker.orders
    assert store.list_post_fills('fake-paper', 'paper') == []


def test_preparation_recheck_keeps_invisible_local_buy_reservations(tmp_path, monkeypatch):
    from tradingagents.execution.models import IntentState
    from tradingagents.execution.post_fill import prepare_post_fill
    store, audit, broker, clock = setup(tmp_path, monkeypatch)
    config = policy()
    config.protection.entry_protection_mode = 'post_fill'
    intent = store.get_intent('intent')
    unseen = intent.model_copy(update={'intent_id': 'unseen', 'client_order_id': 'unseen',
                                      'ticker': 'MSFT', 'qty': 100, 'state': IntentState.UNKNOWN})
    store.insert_intent(unseen)
    with pytest.raises(ValueError, match='insufficient_cash'):
        prepare_post_fill(intent, broker, store, config, audit)
    assert not store.list_post_fills('account-a', 'paper')
    assert audit.events('intent')[-1]['type'] == 'post_fill_preparation_gate'


def test_same_quantity_replacement_exposure_preserves_gap_start(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.positions['AAPL'] = 2
    broker.orders['entry'].filled_qty = 2
    broker.orders['entry'].status = 'partially_filled'
    assert not protection_pass(store, broker, config, audit).blocked
    old_stop = next(o for o in broker.orders.values() if o.side == 'sell')
    # The resident stop sells the first two shares while the entry buys its
    # remaining two. Holdings stay at two; the fully filled parent leaves the
    # open list, so neither an increase in holdings nor an open parent helps.
    old_stop.status = 'filled'
    old_stop.filled_qty = 2
    broker.orders['entry'].filled_qty = 4
    broker.orders['entry'].status = 'filled'
    submit = broker.submit_stop
    def delayed_stop(spec):
        clock[0] += config.protection.pass_interval_seconds + 1
        return submit(spec)
    broker.submit_stop = delayed_stop
    protection_pass(store, broker, config, audit)
    reopened = ExecutionStore(tmp_path / 'execution.db')
    protection_pass(reopened, broker, config, AuditLog(reopened))
    observation = [e['payload'] for e in audit.events('intent') if e['type'] == 'post_fill_observation'][-1]
    assert observation['filled_qty'] == 4
    assert observation['interval_breached'] is True
    assert observation['coverage_observed_at'] - observation['first_fill_observed_at'] >= 31
    assert broker.submissions == 2


def test_restored_coverage_consumes_pending_gap_without_new_entry_fill(tmp_path, monkeypatch):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.positions['AAPL'] = 2
    broker.orders['entry'].filled_qty = 2
    broker.orders['entry'].status = 'partially_filled'
    assert not protection_pass(store, broker, config, audit).blocked
    old_stop = next(o for o in broker.orders.values() if o.side == 'sell')
    old_stop.status = 'canceled'
    clock[0] += 60
    assert not protection_pass(store, broker, config, audit).blocked
    record = store.list_post_fills('account-a', 'paper')[0]
    assert record.get('pending_quantity_observed_at') is None
    assert record['first_fill_observed_at'] == clock[0]
    clock[0] += 100
    broker.positions['AAPL'] = 3
    broker.orders['entry'].filled_qty = 3
    assert not protection_pass(store, broker, config, audit).blocked
    observation = [e['payload'] for e in audit.events('intent') if e['type'] == 'post_fill_observation'][-1]
    assert observation['first_fill_observed_at'] == clock[0]
    assert observation['coverage_observed_at'] == clock[0]
    assert observation['interval_breached'] is None


@pytest.mark.parametrize('missing_cost', [None, float('nan')])
def test_missing_entry_cost_does_not_starve_other_holdings_repair(tmp_path, monkeypatch, missing_cost):
    store, audit, broker, clock, config, marked = prepare(tmp_path, monkeypatch)
    broker.positions.update(AAPL=2, MSFT=1)
    broker.costs['MSFT'] = 100
    broker.prices['MSFT'] = 110
    broker.orders['entry'].filled_qty = 2
    broker.orders['entry'].status = 'partially_filled'
    original = broker.snapshot
    def incomplete_cost_snapshot():
        snapshot = original()
        snapshot.position_avg_prices['AAPL'] = missing_cost
        return snapshot
    broker.snapshot = incomplete_cost_snapshot
    result = protection_pass(store, broker, config, audit)
    assert result.blocked
    assert any(o.symbol == 'MSFT' and o.side == 'sell' and o.qty == 1 for o in broker.orders.values())
    assert not any(o.symbol == 'AAPL' and o.side == 'sell' for o in broker.orders.values())
