"""One authorized full-position IOC exit; durable recovery never submits SELLs.

Callers own execution_lock and the shared broker deadline. Cancellation intent is
committed before I/O. Neither a cancel acknowledgement nor an absent lookup
releases a reservation. The ordinary protection pass owns residual restoration.
"""
from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from zoneinfo import ZoneInfo

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.entry_lifecycle import _historical_proof
from tradingagents.execution.models import BrokerOrder, IntentState, OrderSide

_ACTIVE = {'accepted', 'new', 'partially_filled'}
_TERMINAL = {'canceled', 'expired', 'rejected', 'filled'}
_SCOPE = ('exit_id', 'account_key', 'mode', 'intent_id', 'client_order_id', 'run_id', 'ticker', 'execution_date')


@dataclass
class ExitResult:
    state: IntentState
    reason: str | None = None


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _save(store, record, **updates):
    if not store.save_post_fill_exit(record | updates, record['revision']):
        raise ValueError('post_fill_exit_revision_conflict')
    return store.get_post_fill_exit(record['exit_id'])


def _scope(record):
    return dict(version=1, **{key: record[key] for key in _SCOPE})


def _snapshot(snapshot, account, mode, interval):
    if not account or snapshot.account_key != account or snapshot.account_mode != mode:
        raise ValueError('post_fill_exit_account_changed')
    if (not _positive(snapshot.observed_at) or not 0 <= time.time() - snapshot.observed_at <= interval
            or snapshot.open_orders is None or snapshot.position_values is None
            or snapshot.position_avg_prices is None):
        raise ValueError('post_fill_exit_snapshot_incomplete')
    if any(type(qty) not in (int, float) or not math.isfinite(qty) or qty < 0
           for qty in snapshot.positions.values()):
        raise ValueError('post_fill_exit_holdings_invalid')
    ids, clients = set(), set()
    for order in snapshot.open_orders:
        if order.id in ids or order.client_order_id in clients:
            raise ValueError('post_fill_exit_duplicate_order')
        ids.add(order.id)
        clients.add(order.client_order_id)


def _simple(order):
    return order.parent_order_id is None and not order.legs and order.order_class in {None, 'simple'}


def _fills(order):
    return (_positive(order.qty) and type(order.filled_qty) in (int, float)
            and math.isfinite(order.filled_qty) and 0 <= order.filled_qty <= order.qty
            and (order.status != 'filled' or order.filled_qty == order.qty))


def _floor(snapshot, ticker, policy):
    cost = snapshot.position_avg_prices.get(ticker)
    if not _positive(cost):
        raise ValueError('post_fill_exit_cost_unknown')
    return float((Decimal(str(cost)) * (1 - Decimal(str(policy.max_loss_per_position_pct)) / 100)).quantize(
        Decimal('0.01'), rounding=ROUND_CEILING))


def _owned_stop(store, snapshot, order):
    candidates = [row for row in store.list_protections(snapshot.account_key, snapshot.account_mode)
                  if row.get('broker_order_id') == order.id and row.get('client_order_id') == order.client_order_id
                  and row['ticker'] == order.symbol and row['state'] == 'active'
                  and row.get('qty') == order.qty and row.get('stop_price') == order.stop_price]
    if len(candidates) != 1:
        return False
    operations = store.list_protection_operations(snapshot.account_key, snapshot.account_mode, unfinished_only=False)
    return any(operation['protection_id'] == candidates[0]['protection_id']
               and operation['state'] == 'confirmed' and operation['kind'] == 'create'
               and operation.get('request', {}).get('client_order_id') == order.client_order_id
               and operation.get('request', {}).get('qty') == order.qty
               and operation.get('request', {}).get('stop_price') == order.stop_price
               for operation in operations)


def exit_preflight(intent, snapshot, config, store, capabilities):
    """Read-only proof; returned IDs may be excluded only during risk preflight."""
    policy = config.protection
    if (policy is None or not policy.enabled or policy.entry_protection_mode != 'post_fill'
            or not capabilities or not capabilities.position_stops
            or not (getattr(capabilities, 'ioc_limit_exit', False)
                    or getattr(capabilities, 'single_order_exit', False))
            or intent.side != OrderSide.SELL or intent.mode != snapshot.account_mode
            or snapshot.account_mode not in {'paper', 'live'}):
        raise ValueError('post_fill_exit_capability_unsupported')
    _snapshot(snapshot, snapshot.account_key, intent.mode, policy.pass_interval_seconds)
    held = snapshot.positions.get(intent.ticker, 0)
    if type(intent.qty) is not int or intent.qty <= 0 or held != intent.qty or int(held) != held:
        raise ValueError('post_fill_exit_full_position_required')
    _floor(snapshot, intent.ticker, policy)
    for row in store.list_post_fill_exits(snapshot.account_key, intent.mode):
        if row['ticker'] == intent.ticker and row['client_order_id'] != intent.client_order_id and row['state'] not in {'complete', 'aborted'}:
            raise ValueError('post_fill_exit_unresolved')
    stops = set()
    audit = AuditLog(store)
    for order in snapshot.open_orders:
        if order.symbol != intent.ticker:
            # Unknown symbol may conceal a conflicting reservation.
            if not order.symbol:
                raise ValueError('post_fill_exit_order_unknown')
            continue
        if not _simple(order) or not _fills(order) or order.status not in _ACTIVE:
            raise ValueError('post_fill_exit_conflicting_order')
        if order.side == OrderSide.SELL:
            if (order.order_type != 'stop' or order.time_in_force != 'gtc' or order.protection_active is not True
                    or not _positive(order.stop_price) or not _owned_stop(store, snapshot, order)):
                raise ValueError('post_fill_exit_stop_not_owned')
            stops.add(order.id)
        elif order.side == OrderSide.BUY:
            parent = store.find_by_client_order_id(order.client_order_id)
            if (parent is None or parent.state not in {IntentState.SUBMITTING, IntentState.SUBMITTED, IntentState.UNKNOWN}
                    or order.order_type != 'limit' or order.time_in_force != 'gtc' or order.order_class != 'simple'
                    or parent.ticker != order.symbol or parent.qty != order.qty or parent.limit_price != order.limit_price):
                raise ValueError('post_fill_exit_parent_not_owned')
            _historical_proof(store, audit, parent, snapshot.account_key, snapshot.account_mode)
        else:
            raise ValueError('post_fill_exit_order_unknown')
    # An invisible or unresolved managed stop cannot be canceled safely.
    for row in store.list_protections(snapshot.account_key, snapshot.account_mode):
        if row['ticker'] == intent.ticker and row['state'] != 'terminal' and row.get('broker_order_id') not in stops:
            raise ValueError('post_fill_exit_managed_stop_unknown')
    return stops


def _authorization(intent, snapshot, store, audit, config, live_enabled):
    from tradingagents.execution.post_fill import validate_post_fill_approval_scope
    if not audit.verify()[0]:
        raise ValueError('post_fill_exit_audit_corrupt')
    validate_post_fill_approval_scope(intent, snapshot, audit)
    evidence = [e['payload'] for e in audit.events(intent.intent_id) if e['type'] == 'gate_evidence']
    latest = evidence[-1] if evidence else {}
    original = latest.get('intent', {})
    book = latest.get('snapshot', {})
    fields = ('intent_id', 'client_order_id', 'ticker', 'instrument_isin', 'exchange_id',
              'side', 'qty', 'order_type', 'limit_price', 'reference_price',
              'stop_loss_price', 'mode', 'run_id', 'trade_date', 'execution_date')
    if (latest.get('version') != 1 or latest.get('ok') is not True or latest.get('stage') not in {'proposal', 'approved'}
            or book.get('account_key') != snapshot.account_key or book.get('account_mode') != snapshot.account_mode
            or any(key not in original or original[key] != getattr(intent, key) for key in fields)):
        raise ValueError('post_fill_exit_gate_evidence_mismatch')
    if intent.mode == 'live':
        if not live_enabled or not config.allow_live:
            raise ValueError('live_not_enabled')
        if not store.has_manual_approval(intent):
            raise ValueError('post_fill_exit_live_approval_required')


def _gate(intent, snapshot, store, config, broker, audit, live_enabled, stage):
    from tradingagents.execution.gate import evaluate
    gate = evaluate(intent, snapshot, config, store, apply_evidence=False,
                    protection_capabilities=broker.capabilities(), live_enabled=live_enabled)
    reason = gate.reason if not gate.ok else ('post_fill_exit_quantity_changed' if gate.intent.qty != intent.qty else None)
    audit.append('post_fill_exit_gate', {'version': 1, 'stage': stage, 'ok': reason is None, 'reason': reason,
        'intent': intent.model_dump(mode='json'), 'snapshot': snapshot.model_dump(mode='json'), 'apply_evidence': False}, intent_id=intent.intent_id)
    if reason:
        raise ValueError(reason)


def _same(source, order):
    keys = ('id', 'client_order_id', 'symbol', 'side', 'qty', 'limit_price', 'stop_price', 'order_type', 'time_in_force', 'order_class', 'parent_order_id')
    return (order is not None and _simple(order) and _fills(order)
            and all(getattr(order, key) == source[key] for key in keys)
            and order.filled_qty >= source['filled_qty'] and order.status in _ACTIVE | _TERMINAL)


def _terminal_stop(store, record, order):
    for protection in store.list_protections(record['account_key'], record['mode']):
        if (protection.get('broker_order_id') == order.id and protection['state'] != 'terminal'
                and not store.save_protection(protection | {'state': 'terminal', 'terminal_status': order.status,
                    'last_observed_at': time.time()}, protection['revision'])):
            raise ValueError('post_fill_exit_protection_revision_conflict')


def _confirm_cancel(store, broker, record, source):
    order = broker.find_order(source['client_order_id'])
    if not _same(source, order) or order.status not in _TERMINAL:
        raise ValueError('post_fill_exit_cancel_unconfirmed')
    fresh = broker.snapshot()
    _snapshot(fresh, record['account_key'], record['mode'], record['pass_interval_seconds'])
    if any(o.id == source['id'] or o.client_order_id == source['client_order_id']
           or o.parent_order_id == source['id'] for o in fresh.open_orders):
        raise ValueError('post_fill_exit_cancel_observations_disagree')
    cancellations = dict(record.get('cancellations', {}))
    cancellations[source['id']] = cancellations[source['id']] | {
        'confirmed_at': fresh.observed_at, 'order': order.model_dump(mode='json')}
    updates = {'cancellations': cancellations}
    if source['side'] == 'sell':
        updates['observation_start_at'] = record.get('observation_start_at') or fresh.observed_at
    record = _save(store, record, **updates)
    if source['side'] == 'sell':
        _terminal_stop(store, record, order)
    return record, fresh


def _proof(store, audit, record):
    if not audit.verify()[0]:
        raise ValueError('post_fill_exit_audit_corrupt')
    proofs = [e['payload'] for e in audit.events(record['intent_id']) if e['type'] == 'post_fill_exit_prepared']
    if len(proofs) != 1 or any(proofs[0].get(key) != record.get(key) for key in store._EXIT_IMMUTABLE):
        raise ValueError('post_fill_exit_preparation_proof_missing')


def _ioc(record, order):
    protocol = record.get('protocol', 'serial_ioc')
    order_type = record.get('order_type', 'limit')
    expected_price = None if protocol == 'serial_cancel' and order_type == 'market' else record['limit_price']
    expected_tif = 'gfd' if protocol == 'serial_cancel' else 'ioc'
    if (order is None or order.client_order_id != record['client_order_id'] or order.symbol != record['ticker']
            or order.side != OrderSide.SELL or order.qty != record['qty'] or order.limit_price != expected_price
            or order.order_type != order_type or order.time_in_force != expected_tif or order.order_class != 'simple'
            or not _simple(order) or not _fills(order) or order.status not in _ACTIVE | _TERMINAL
            or order.filled_qty < record.get('last_filled_qty', 0)
            or (record.get('broker_order_id') and order.id != record['broker_order_id'])):
        raise ValueError('post_fill_exit_order_unknown')


def _reconcile_ioc(store, broker, audit, record):
    order = broker.find_order(record['client_order_id'])
    _ioc(record, order)
    snapshot = broker.snapshot()
    _snapshot(snapshot, record['account_key'], record['mode'], record['pass_interval_seconds'])
    for visible in snapshot.open_orders:
        if visible.client_order_id == record['client_order_id']:
            _ioc(record, visible)
            if visible.id != order.id or visible.filled_qty != order.filled_qty or visible.status != order.status:
                raise ValueError('post_fill_exit_ioc_observations_disagree')
        if visible.parent_order_id == order.id or any(leg.id == order.id for leg in visible.legs):
            raise ValueError('post_fill_exit_ioc_linked')
    expected = record['qty'] - order.filled_qty
    if snapshot.positions.get(record['ticker'], 0) != expected:
        raise ValueError('post_fill_exit_ioc_holdings_disagree')
    if order.status in _TERMINAL and any(o.id == order.id for o in snapshot.open_orders):
        raise ValueError('post_fill_exit_ioc_terminal_visible')
    record = _save(store, record, state='restoring' if order.status in _TERMINAL else 'unknown',
                   broker_order_id=order.id, last_order=order.model_dump(mode='json'), last_filled_qty=order.filled_qty)
    intent = store.get_intent(record['intent_id'])
    if (intent and intent.state in {IntentState.SUBMITTING, IntentState.UNKNOWN}
            and store.transition(intent.intent_id, intent.state, IntentState.SUBMITTED)):
        store.reset_failures()
        audit.append('submitted', {'order_id': order.id, 'client_order_id': order.client_order_id,
            'status': order.status, 'exit_protection_mode': record.get('protocol', 'serial_ioc')},
            intent_id=intent.intent_id)
    return record


def _cancel_open_exit_remainder(store, broker, audit, record):
    """Cancel an active GFD remainder once; never resend an uncertain cancel."""
    if record.get('protocol') != 'serial_cancel' or record.get('exit_cancel_requested_at') is not None:
        return record
    order = broker.find_order(record['client_order_id'])
    _ioc(record, order)
    if order.status in _TERMINAL:
        return _save(store, record, state='restoring', broker_order_id=order.id,
                     last_order=order.model_dump(mode='json'), last_filled_qty=order.filled_qty)
    requested_at = time.time()
    record = _save(store, record, state='canceling', exit_cancel_requested_at=requested_at)
    audit.append('post_fill_exit_canceling', _scope(record) | {
        'order_id': order.id, 'requested_at': requested_at,
        'reason': 'cancel_unfilled_gfd_remainder',
    }, intent_id=record['intent_id'])
    broker.cancel(order.id)
    confirmed = broker.find_order(record['client_order_id'])
    _ioc(record, confirmed)
    if confirmed.status not in _TERMINAL:
        raise ValueError('post_fill_exit_remainder_cancel_unconfirmed')
    snapshot = broker.snapshot()
    _snapshot(snapshot, record['account_key'], record['mode'], record['pass_interval_seconds'])
    expected = record['qty'] - confirmed.filled_qty
    if snapshot.positions.get(record['ticker'], 0) != expected:
        raise ValueError('post_fill_exit_holdings_disagree_after_cancel')
    if any(row.id == confirmed.id or row.client_order_id == confirmed.client_order_id
           for row in snapshot.open_orders):
        raise ValueError('post_fill_exit_cancel_observations_disagree')
    record = _save(store, record, state='restoring', broker_order_id=confirmed.id,
                   last_order=confirmed.model_dump(mode='json'), last_filled_qty=confirmed.filled_qty,
                   exit_cancel_confirmed_at=snapshot.observed_at)
    audit.append('post_fill_exit_cancel_confirmed', _scope(record) | {
        'order_id': confirmed.id, 'status': confirmed.status,
        'filled_qty': confirmed.filled_qty, 'observed_at': snapshot.observed_at,
    }, intent_id=record['intent_id'])
    return record


def submit_post_fill_exit(intent, broker, store, config, audit, *, live_enabled=False):
    """Only this initial authorized call may dispatch the frozen IOC request."""
    from tradingagents.execution.risk import execution_snapshot
    existing = store.get_intent(intent.intent_id)
    if existing is None:
        return ExitResult(IntentState.REJECTED_BY_GATE, 'post_fill_exit_intent_missing')
    # A prepared cancellation is single-shot even when no IOC was dispatched.
    if any(row['client_order_id'] == intent.client_order_id for row in store.list_post_fill_exits(
            getattr(broker, 'account_key', None), intent.mode)):
        return ExitResult(existing.state, 'post_fill_exit_query_only')
    record = None
    try:
        if existing.state not in {IntentState.PROPOSED, IntentState.APPROVED}:
            return ExitResult(existing.state, 'post_fill_exit_query_only')
        if any(getattr(existing, key) != getattr(intent, key) for key in
               ('client_order_id', 'qty', 'limit_price', 'ticker', 'instrument_isin', 'exchange_id',
                'order_type', 'mode', 'side', 'run_id', 'reference_price')):
            raise ValueError('post_fill_exit_stored_request_changed')
        snapshot = execution_snapshot(broker, store)
        _authorization(intent, snapshot, store, audit, config, live_enabled)
        stop_ids = exit_preflight(intent, snapshot, config, store, broker.capabilities())
        _gate(intent, snapshot, store, config, broker, audit, live_enabled, 'preparation')
        clock = broker.clock()
        _snapshot(snapshot, snapshot.account_key, intent.mode, config.protection.pass_interval_seconds)
        now = time.time()
        if not clock.is_open or not snapshot.market_open or not _positive(clock.next_close) or clock.next_close <= now:
            raise ValueError('post_fill_exit_session_closed')
        session_zone = ZoneInfo(getattr(broker, 'session_timezone', 'America/New_York'))
        session = datetime.fromtimestamp(clock.next_close, session_zone).date()
        if session != datetime.fromtimestamp(now, session_zone).date():
            raise ValueError('post_fill_exit_session_unknown')
        orders = [o for o in snapshot.open_orders if o.symbol == intent.ticker]
        stops = [o.model_dump(mode='json') for o in orders if o.id in stop_ids]
        parents = [o.model_dump(mode='json') for o in orders if o.side == OrderSide.BUY]
        floor = max([_floor(snapshot, intent.ticker, config.protection)] + [o['stop_price'] for o in stops])
        floor = post_fill_exit_floor(store, snapshot.account_key, intent.mode, intent.ticker, floor)
        protocol = intent.exit_protection_mode or (
            'serial_ioc' if broker.capabilities().ioc_limit_exit else 'serial_cancel'
        )
        order_type = 'limit' if protocol == 'serial_ioc' else intent.order_type
        if protocol not in {'serial_ioc', 'serial_cancel'} or order_type not in {'limit', 'market'}:
            raise ValueError('post_fill_exit_protocol_unsupported')
        identity = hashlib.sha256(f'{snapshot.account_key}|{intent.mode}|{intent.client_order_id}'.encode()).hexdigest()
        record = {'exit_id': 'exit-' + identity, 'account_key': snapshot.account_key, 'mode': intent.mode,
            'intent_id': intent.intent_id, 'client_order_id': intent.client_order_id, 'run_id': intent.run_id,
            'ticker': intent.ticker, 'instrument_isin': intent.instrument_isin,
            'exchange_id': intent.exchange_id, 'execution_date': intent.execution_date,
            'qty': intent.qty, 'limit_price': intent.limit_price, 'order_type': order_type,
            'protocol': protocol,
            'floor': floor, 'policy_pct': config.protection.max_loss_per_position_pct,
            'pass_interval_seconds': config.protection.pass_interval_seconds, 'prepared_at': now,
            'session_close': clock.next_close, 'parents': parents, 'stops': stops, 'state': 'prepared',
            'cancellations': {}, 'dispatch_started': False}
        if not store.save_post_fill_exit(record):
            return ExitResult(existing.state, 'post_fill_exit_query_only')
        record = store.get_post_fill_exit(record['exit_id'])
        audit.append('post_fill_exit_prepared', dict(version=1, **record), intent_id=intent.intent_id)
        for source in parents + stops:
            # Fresh quantity proof before every mutation, especially before the
            # first stop cancellation after a parent fill race.
            fresh = broker.snapshot()
            _snapshot(fresh, record['account_key'], record['mode'], record['pass_interval_seconds'])
            if fresh.positions.get(intent.ticker, 0) != intent.qty:
                raise ValueError('post_fill_exit_quantity_changed')
            if time.time() >= record['session_close']:
                raise ValueError('post_fill_exit_session_closed')
            cancellations = dict(record['cancellations'])
            cancellations[source['id']] = {'requested_at': time.time()}
            updates = {'state': 'canceling', 'cancellations': cancellations}
            if source['side'] == 'sell':
                updates['observation_start_at'] = record.get('observation_start_at') or cancellations[source['id']]['requested_at']
            record = _save(store, record, **updates)
            audit.append('post_fill_exit_canceling', _scope(record) | {'order_id': source['id'],
                'requested_at': cancellations[source['id']]['requested_at']}, intent_id=intent.intent_id)
            broker.cancel(source['id'])
            record, fresh = _confirm_cancel(store, broker, record, source)
            if (fresh.positions.get(intent.ticker, 0) != intent.qty
                    or record['cancellations'][source['id']]['order']['filled_qty'] != source['filled_qty']):
                raise ValueError('post_fill_exit_quantity_changed')
        fresh = execution_snapshot(broker, store)
        _snapshot(fresh, record['account_key'], record['mode'], record['pass_interval_seconds'])
        _authorization(intent, fresh, store, audit, config, live_enabled)
        clock = broker.clock()
        if time.time() >= record['session_close'] or not clock.is_open:
            raise ValueError('post_fill_exit_session_closed')
        _gate(intent, fresh, store, config, broker, audit, live_enabled, 'final')
        _snapshot(fresh, record['account_key'], record['mode'], record['pass_interval_seconds'])
        if time.time() >= record['session_close']:
            raise ValueError('post_fill_exit_session_closed')
        marked = intent.model_copy(update={
            'exit_protection_mode': protocol,
            'order_type': order_type,
        })
        store.replace_body(marked)
        record = _save(store, record, state='submitting', dispatch_started=True, submitted_at=time.time())
        if not store.transition(intent.intent_id, existing.state, IntentState.SUBMITTING):
            # No venue call occurred, but the journal boundary is conservative.
            raise ValueError('post_fill_exit_intent_transition_conflict')
        audit.append('post_fill_exit_submitting', dict(version=1, **record), intent_id=intent.intent_id)
        try:
            if protocol == 'serial_ioc':
                order = broker.submit_ioc_exit(marked)
            elif order_type == 'market':
                order = broker.submit_market(marked)
            else:
                order = broker.submit_limit(marked)
        except BrokerUnknownResult:
            raise
        except BrokerError as exc:
            record = _save(store, record, state='restoring', definitive_refusal=True, reason=str(exc))
            if store.transition(intent.intent_id, IntentState.SUBMITTING, IntentState.FAILED, str(exc)):
                store.record_failure()
                audit.append('failed', {'error': str(exc)}, intent_id=intent.intent_id)
            return ExitResult(IntentState.FAILED, str(exc))
        _ioc(record, order)
        record = _save(store, record, broker_order_id=order.id, last_filled_qty=order.filled_qty,
                       last_order=order.model_dump(mode='json'))
        record = _reconcile_ioc(store, broker, audit, record)
        if protocol == 'serial_cancel' and record['state'] == 'unknown':
            record = _cancel_open_exit_remainder(store, broker, audit, record)
        pending_reason = 'post_fill_exit_pending' if record['state'] != 'restoring' else None
        return ExitResult(IntentState.SUBMITTED, pending_reason)
    except Exception as exc:
        reason = str(exc)
        if record is None:
            store.transition(intent.intent_id, existing.state, IntentState.REJECTED_BY_GATE, reason)
            return ExitResult(IntentState.REJECTED_BY_GATE, reason)
        record = store.get_post_fill_exit(record['exit_id'])
        dispatched = record.get('dispatch_started', False)
        uncertain_cancel = any('confirmed_at' not in item for item in record.get('cancellations', {}).values())
        record = _save(store, record, state='unknown' if dispatched or uncertain_cancel else 'restoring', reason=reason)
        current = store.get_intent(intent.intent_id)
        target = IntentState.UNKNOWN if dispatched else IntentState.FAILED
        if current and store.transition(intent.intent_id, current.state, target, reason):
            if dispatched:
                store.record_failure()
            audit.append('unknown_result' if dispatched else 'post_fill_exit_aborted',
                _scope(record) | {'reason': reason, 'client_order_id': intent.client_order_id}, intent_id=intent.intent_id)
        return ExitResult(target, reason)


def recover_post_fill_exits(store, broker, config, audit, snapshot):
    """Reconcile only: never resubmit; a frozen GFD exit may be canceled once."""
    reasons = []
    for record in store.list_post_fill_exits(snapshot.account_key, snapshot.account_mode):
        if record['state'] in {'complete', 'aborted'}:
            continue
        try:
            _snapshot(snapshot, record['account_key'], record['mode'], record['pass_interval_seconds'])
            _proof(store, audit, record)
            if record.get('dispatch_started') and not record.get('definitive_refusal'):
                if record['state'] != 'restoring':
                    record = _reconcile_ioc(store, broker, audit, record)
                if (record['state'] == 'unknown' and record.get('protocol') == 'serial_cancel'
                        and record.get('exit_cancel_requested_at') is None):
                    record = _cancel_open_exit_remainder(store, broker, audit, record)
                if record['state'] == 'unknown':
                    reasons.append('post_fill_exit_pending')
                continue
            for source in record['parents'] + record['stops']:
                attempt = record.get('cancellations', {}).get(source['id'])
                if attempt is not None:
                    if 'confirmed_at' not in attempt:
                        record, _ = _confirm_cancel(store, broker, record, source)
                    elif source['side'] == 'sell':
                        _terminal_stop(store, record, BrokerOrder.model_validate(attempt['order']))
            if record['state'] != 'restoring':
                record = _save(store, record, state='restoring', reason='post_fill_exit_recovery_aborted_before_send')
            intent = store.get_intent(record['intent_id'])
            if intent and intent.state in {IntentState.PROPOSED, IntentState.APPROVED}:
                store.transition(intent.intent_id, intent.state, IntentState.FAILED, 'post_fill_exit_recovery_aborted_before_send')
        except Exception as exc:
            reasons.append(str(exc))
            if record['state'] != 'unknown':
                _save(store, record, state='unknown', reason=str(exc))
    return reasons


def post_fill_exit_floor(store, account, mode, ticker, floor):
    for record in store.list_post_fill_exits(account, mode):
        if record['ticker'] == ticker and record['state'] not in {'complete', 'aborted'}:
            floor = max(floor, record['floor'])
    return floor


def post_fill_exit_reservations(store, snapshot):
    """Reserve worst-case invisible IOC quantities independently of intent state."""
    reservations = []
    visible = {order.client_order_id: order for order in snapshot.open_orders or []}
    for record in store.list_post_fill_exits(snapshot.account_key, snapshot.account_mode):
        if (record['state'] not in {'submitting', 'unknown'} or not record.get('dispatch_started')
                or record.get('definitive_refusal')):
            continue
        _proof(store, AuditLog(store), record)
        observed = visible.get(record['client_order_id'])
        if observed is not None and not observed.id.startswith('local:'):
            _ioc(record, observed)
            if observed.status not in _ACTIVE:
                raise ValueError('post_fill_exit_terminal_requires_reconciliation')
            continue
        reservations.append(BrokerOrder(id='local:' + record['exit_id'],
            client_order_id=record['client_order_id'], symbol=record['ticker'], side=OrderSide.SELL,
            status='unknown', qty=record['qty'], filled_qty=record.get('last_filled_qty', 0),
            limit_price=(None if record.get('order_type') == 'market' else record['limit_price']),
            order_type=record.get('order_type', 'limit'),
            time_in_force='gfd' if record.get('protocol') == 'serial_cancel' else 'ioc',
            order_class='simple'))
    return reservations


def finish_post_fill_exits(store, config, audit, snapshot):
    """Measure fresh residual coverage; missing venue timestamps remain unknown."""
    from tradingagents.execution.protection import _coverage
    reasons = []
    for record in store.list_post_fill_exits(snapshot.account_key, snapshot.account_mode):
        if record['state'] in {'complete', 'aborted'}:
            continue
        try:
            _snapshot(snapshot, record['account_key'], record['mode'], record['pass_interval_seconds'])
            _proof(store, audit, record)
            held = snapshot.positions.get(record['ticker'], 0)
            sells = [order for order in snapshot.open_orders if order.symbol == record['ticker'] and order.side == OrderSide.SELL]
            if any(not _fills(order) for order in sells):
                raise ValueError('post_fill_exit_restoration_invalid')
            covering = [order for order in sells if _coverage(order, record['floor'])]
            covered = sum(order.qty - order.filled_qty for order in covering)
            reserved = sum(order.qty - order.filled_qty for order in sells)
            finished = record['state'] == 'restoring' and covered == held and reserved == held
            canceled = [attempt['order'] for identity, attempt in record.get('cancellations', {}).items()
                        if any(source['id'] == identity for source in record['stops']) and 'order' in attempt]
            starts = [order.get('canceled_at') for order in canceled]
            start = min(starts) if starts and all(_positive(value) for value in starts) else None
            end = None
            if finished and start is not None:
                if held:
                    ends = [order.activated_at for order in covering]
                    if ends and all(_positive(value) for value in ends):
                        end = max(ends)
                else:
                    end = record.get('last_order', {}).get('filled_at')
            valid = start is not None and _positive(end) and start <= end <= snapshot.observed_at
            gap = end - start if valid else None
            observation = _scope(record) | {'observed_at': snapshot.observed_at, 'held_qty': held,
                'covered_qty': covered, 'uncovered_qty': max(held - covered, 0), 'filled_qty': record.get('last_filled_qty', 0),
                'gap_start_at': start, 'gap_end_at': end if valid else None, 'gap_seconds': gap,
                'observation_start_at': record.get('observation_start_at'), 'observation_end_at': snapshot.observed_at if finished else None,
                'interval_breached': gap > record['pass_interval_seconds'] if gap is not None else None,
                'timing_basis': 'broker' if valid else ('observed_bound' if record.get('observation_start_at') else 'unknown'),
                'state': 'complete' if finished else record['state'], 'floor': record['floor'], 'pass_interval_seconds': record['pass_interval_seconds']}
            # Audit before terminal CAS: a crash may duplicate a measurement, but
            # never leaves a complete journal without its causal observation.
            audit.append('post_fill_exit_observation', observation, intent_id=record['intent_id'])
            if finished:
                _save(store, record, state='complete', completed_at=snapshot.observed_at)
            else:
                reasons.append('post_fill_exit_restoration_pending')
        except Exception as exc:
            reasons.append(str(exc))
    return reasons
