"""Explicit asynchronous entry protection; recovery never submits a BUY.

The caller owns the execution lock. An absent parent lookup is uncertainty, not
proof of rejection. Frozen requests survive policy changes and session changes.
"""
from __future__ import annotations

import hashlib
import math
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from tradingagents.execution.earnings import earnings_source
from tradingagents.execution.entry_lifecycle import _historical_proof, _matches, _root_proof
from tradingagents.execution.gate import evaluate
from tradingagents.execution.liquidity import liquidity_source
from tradingagents.execution.models import TERMINAL_ORDER_STATUSES, BrokerOrder, OrderSide
from tradingagents.execution.risk import execution_snapshot


def _save(store, record, **updates):
    if not store.save_post_fill(record | updates, record['revision']):
        raise ValueError('post_fill_revision_conflict')
    return store.get_post_fill(record['post_fill_id'])


def validate_post_fill_approval_scope(intent, snapshot, audit):
    """Bind a fresh gate to the proposal approved by the operator, across sessions."""
    proposals = [event['payload'] for event in audit.events(intent.intent_id)
                 if event['type'] == 'gate_evidence' and event['payload'].get('stage') == 'proposal'
                 and event['payload'].get('ok') is True]
    proof = proposals[-1] if proposals else {}
    original, book = proof.get('intent', {}), proof.get('snapshot', {})
    fields = ('intent_id', 'client_order_id', 'ticker', 'side', 'qty', 'limit_price', 'mode')
    if intent.mode == 'live' or intent.side == OrderSide.SELL:
        fields += ('stop_loss_price', 'reference_price', 'run_id', 'trade_date')
    if intent.side == OrderSide.SELL:
        fields += ('exit_protection_mode',)
    # execution_date advances after a timely human approval waits for a session;
    # prepare_post_fill independently validates the fresh gate and original close.
    if (proof.get('version') != 1 or book.get('account_key') != snapshot.account_key
            or book.get('account_mode') != snapshot.account_mode
            or any(key not in original or original[key] != getattr(intent, key) for key in fields)):
        raise ValueError('post_fill_approval_scope_changed')


def prepare_post_fill(intent, broker, store, config, audit, *, live_enabled=False):
    policy = config.protection
    snapshot = execution_snapshot(broker, store)
    if (policy is None or not policy.enabled or policy.entry_protection_mode != 'post_fill'
            or snapshot.account_mode not in {'paper', 'live'}
            or intent.mode != snapshot.account_mode
            or intent.side != OrderSide.BUY or intent.qty <= 0
            or not snapshot.account_key or not broker.capabilities().position_stops):
        raise ValueError('post_fill_policy_mode_required')
    if hasattr(broker, 'paper') and snapshot.account_mode != ('paper' if broker.paper else 'live'):
        raise ValueError('post_fill_credentials_mode_mismatch')
    if snapshot.account_mode == 'live':
        if not (live_enabled and config.allow_live):
            raise ValueError('live_not_enabled')
        if not store.has_manual_approval(intent):
            raise ValueError('post_fill_live_approval_required')
        validate_post_fill_approval_scope(intent, snapshot, audit)
    now = time.time()
    if snapshot.observed_at is None or not 0 <= now - snapshot.observed_at <= policy.pass_interval_seconds:
        raise ValueError('post_fill_snapshot_stale')
    _historical_proof(store, audit, intent, snapshot.account_key, snapshot.account_mode)
    gate = evaluate(intent, snapshot, config, store, apply_evidence=False,
                    protection_capabilities=broker.capabilities(), live_enabled=live_enabled,
                    liquidity=liquidity_source(config), earnings=earnings_source(config))
    reason = gate.reason if not gate.ok else (
        'post_fill_authorized_quantity_changed' if gate.intent.qty != intent.qty else None)
    audit.append('post_fill_preparation_gate', {
        'version': 1, 'ok': reason is None, 'reason': reason,
        'intent': intent.model_dump(mode='json'), 'result_intent': gate.intent.model_dump(mode='json'),
        'snapshot': snapshot.model_dump(mode='json'), 'apply_evidence': False,
    }, intent_id=intent.intent_id)
    if reason is not None:
        raise ValueError(reason)
    clock = broker.clock()
    close = clock.next_close
    now = time.time()
    if not clock.is_open or getattr(snapshot, 'market_open', True) is not True:
        raise ValueError('post_fill_market_closed')
    if not 0 <= now - snapshot.observed_at <= policy.pass_interval_seconds:
        raise ValueError('post_fill_snapshot_stale')
    if type(close) not in (int, float) or not math.isfinite(close) or close <= now:
        raise ValueError('post_fill_original_session_unknown')
    session_zone = ZoneInfo(getattr(broker, 'session_timezone', 'America/New_York'))
    session = datetime.fromtimestamp(close, session_zone).date().isoformat()
    if session != datetime.fromtimestamp(now, session_zone).date().isoformat() or intent.execution_date != session:
        raise ValueError('post_fill_original_session_unknown')
    expiry = close - policy.entry_expiry_minutes_before_close * 60
    if now >= expiry:
        raise ValueError('post_fill_entry_expired')
    identity = hashlib.sha256(f'{snapshot.account_key}|{snapshot.account_mode}|{intent.client_order_id}'.encode()).hexdigest()
    record = {'post_fill_id': 'post-fill-' + identity, 'account_key': snapshot.account_key, 'mode': snapshot.account_mode,
        'intent_id': intent.intent_id, 'client_order_id': intent.client_order_id, 'run_id': intent.run_id,
        'ticker': intent.ticker, 'qty': intent.qty, 'limit_price': intent.limit_price, 'execution_date': intent.execution_date,
        'session_close': close, 'expires_at': expiry, 'expiry_offset_minutes': policy.entry_expiry_minutes_before_close,
        'policy_pct': policy.max_loss_per_position_pct, 'pass_interval_seconds': policy.pass_interval_seconds,
        'tighter_stop': intent.stop_loss_price, 'prepared_at': now, 'pre_entry_qty': snapshot.positions.get(intent.ticker, 0), 'state': 'submitting'}
    if not store.save_post_fill(record):
        raise ValueError('post_fill_already_prepared_query_only')
    audit.append('post_fill_prepared', dict(version=1, **record), intent_id=intent.intent_id)
    return intent.model_copy(update={'entry_protection_mode': 'post_fill'})


def fail_post_fill(store, intent, audit, reason):
    """Only the caller's definitive refusal can close a pre-submission request."""
    for event in audit.events(intent.intent_id):
        if event['type'] != 'post_fill_prepared':
            continue
        record = store.get_post_fill(event['payload']['post_fill_id'])
        if record and record['state'] == 'submitting':
            record = _save(store, record, state='failed', reason=reason)
            audit.append('post_fill_failed', dict(version=1, **record), intent_id=intent.intent_id)


def post_fill_pass(store, broker, policy, audit, snapshot, validate):
    """Reconcile parent identity and enroll its ORIGINAL expiry; query only."""
    reasons = []
    account, mode = snapshot.account_key, snapshot.account_mode
    for record in store.list_post_fills(account, mode):
        if record['state'] == 'failed' or record.get('position_closed'):
            continue
        try:
            intent = store.get_intent(record['intent_id'])
            if intent is None:
                raise ValueError('post_fill_intent_missing')
            _historical_proof(store, audit, intent, account, mode)
            if any(getattr(intent, k) != record[k] for k in
                   ('intent_id', 'client_order_id', 'run_id', 'ticker', 'qty', 'limit_price', 'execution_date')):
                raise ValueError('post_fill_intent_changed')
            proof = [e['payload'] for e in audit.events(intent.intent_id) if e['type'] == 'post_fill_prepared']
            if len(proof) != 1 or any(proof[0].get(k) != record[k] for k in store._POST_FILL_IMMUTABLE):
                raise ValueError('post_fill_request_proof_missing')
            order = (BrokerOrder.model_validate(record['last_parent']) if record['state'] == 'terminal'
                     else broker.find_order(record['client_order_id']))
            if order is None:
                raise ValueError('post_fill_parent_unknown')
            candidate = record | {'broker_order_id': record.get('broker_order_id', order.id)}
            _root_proof(candidate, snapshot)
            if not _matches(candidate, order) or order.status not in TERMINAL_ORDER_STATUSES | {'accepted', 'new', 'partially_filled'}:
                raise ValueError('post_fill_parent_metadata_mismatch')
            snapshot = broker.snapshot()
            validate(snapshot)
            _root_proof(candidate, snapshot)
            lifecycle_id = 'entry-' + hashlib.sha256(f'{account}|{mode}|{record["client_order_id"]}'.encode()).hexdigest()
            if store.get_entry_lifecycle(lifecycle_id) is None:
                enrollment = {k: record[k] for k in ('account_key', 'mode', 'intent_id', 'client_order_id',
                    'ticker', 'qty', 'limit_price', 'execution_date', 'session_close', 'expires_at',
                    'expiry_offset_minutes', 'policy_pct')}
                enrollment.update(lifecycle_id=lifecycle_id, broker_order_id=order.id,
                    adoption_source='post_fill_journal', state='observing', request={
                    'kind': 'cancel_simple_parent', 'broker_order_id': order.id, 'client_order_id': order.client_order_id})
                if not store.save_entry_lifecycle(enrollment):
                    raise ValueError('post_fill_expiry_enrollment_conflict')
            updates = {'state': 'terminal' if order.status in TERMINAL_ORDER_STATUSES else 'observing',
                           'broker_order_id': order.id, 'last_parent': order.model_dump(mode='json')}
            if order.filled_qty > record.get('last_filled_qty', 0):
                updates.update(last_filled_qty=order.filled_qty, first_fill_observed_at=(record.get('pending_quantity_observed_at') or snapshot.observed_at), coverage_observed_at=None, pending_quantity_observed_at=None)
            if order.status in TERMINAL_ORDER_STATUSES and snapshot.positions.get(record['ticker'], 0) == 0:
                updates['position_closed'] = True
            record = _save(store, record, **updates)
        except Exception as exc:
            if record['state'] not in {'terminal', 'failed'}:
                _save(store, record, state='unknown', reason=str(exc))
            reasons.append(str(exc))
            audit.append('post_fill_unknown', {'version': 1, 'account_key': account, 'mode': mode,
                'intent_id': record['intent_id'], 'client_order_id': record['client_order_id'], 'reason': str(exc)},
                intent_id=record['intent_id'])
    return snapshot, reasons


def post_fill_floor(store, account, mode, ticker, cost, floor):
    """Keep the frozen risk bound and analysis stop while this exposure exists."""
    from decimal import ROUND_CEILING, Decimal
    for record in store.list_post_fills(account, mode):
        if record['ticker'] != ticker or record['state'] == 'failed' or record.get('position_closed'):
            continue
        frozen = float((Decimal(str(cost)) * (1 - Decimal(str(record['policy_pct'])) / 100)).quantize(
            Decimal('0.01'), rounding=ROUND_CEILING))
        floor = max(floor, frozen, record['tighter_stop'] or 0)
    return floor


def observe_post_fill(store, audit, snapshot):
    """Version-1 measurements describe latest reported fills, never first-fill assurance."""
    from tradingagents.execution.protection import _coverage, _orders
    reasons = []
    for record in store.list_post_fills(snapshot.account_key, snapshot.account_mode):
        parent = record.get('last_parent')
        if parent is None or record['state'] == 'failed' or record.get('position_closed'):
            continue
        for observed_parent in snapshot.open_orders:
            if (observed_parent.client_order_id == record['client_order_id']
                    and _matches(record | {'broker_order_id': record.get('broker_order_id')}, observed_parent)
                    and observed_parent.filled_qty >= parent['filled_qty']):
                parent = observed_parent.model_dump(mode='json')
        held = snapshot.positions.get(record['ticker'], 0)
        cost = (snapshot.position_avg_prices or {}).get(record['ticker'], 0)
        floor = post_fill_floor(store, snapshot.account_key, snapshot.account_mode, record['ticker'], cost, 0)
        stops = [o for o in _orders(snapshot) if o.symbol == record['ticker'] and o.side == OrderSide.SELL and _coverage(o, floor)]
        covered = min(held, sum(o.qty - o.filled_qty for o in stops))
        now = snapshot.observed_at
        fill_at = parent.get('filled_at')
        activation = max((o.activated_at for o in stops), default=None) if stops and all(o.activated_at is not None for o in stops) and covered >= held > 0 else None
        def valid(v, observed_at=now):
            return type(v) in (int, float) and math.isfinite(v) and 0 < v <= observed_at
        authentic = valid(fill_at) and valid(activation) and activation >= fill_at
        gap = activation - fill_at if authentic else None
        first = record.get('first_fill_observed_at')
        coverage_at = record.get('coverage_observed_at')
        if covered < held and coverage_at is not None:
            first, coverage_at = now, None
            record = _save(store, record, first_fill_observed_at=first, coverage_observed_at=None)
        if covered >= held > 0 and first is not None and coverage_at is None:
            coverage_at = now
            record = _save(store, record, coverage_observed_at=coverage_at, pending_quantity_observed_at=None)
        bound = (coverage_at or now) - first if first is not None else None
        interval = record['pass_interval_seconds']
        breached = True if (gap is not None and gap > interval) or (bound is not None and bound > interval) else (False if authentic else None)
        payload = {k: record[k] for k in ('account_key', 'mode', 'intent_id', 'client_order_id', 'ticker', 'run_id', 'execution_date', 'pass_interval_seconds')}
        payload.update(version=1, observed_at=now, filled_qty=parent['filled_qty'], held_qty=held,
            covered_qty=covered, uncovered_qty=max(0, held-covered), fill_at=fill_at, activation_at=activation,
            gap_seconds=gap, timing_basis='latest_reported_fill' if authentic else 'observation_bounds',
            first_fill_observed_at=first, coverage_observed_at=coverage_at, interval_breached=breached,
            first_fill_protected=False)
        audit.append('post_fill_observation', payload, intent_id=record['intent_id'])
        if payload['uncovered_qty'] > 0:
            reasons.append('post_fill_fresh_coverage_gap')
    return reasons


def note_post_fill_observation(store, snapshot):
    """Persist quantity increases and coverage loss before spending the repair budget."""
    from tradingagents.execution.protection import _coverage, _orders
    orders = _orders(snapshot)
    by_cid = {o.client_order_id: o for o in snapshot.open_orders}
    for record in store.list_post_fills(snapshot.account_key, snapshot.account_mode):
        if record['state'] == 'failed' or record.get('position_closed'):
            continue
        order = by_cid.get(record['client_order_id'])
        held = snapshot.positions.get(record['ticker'], 0)
        if held > record.get('observed_held_qty', record['pre_entry_qty']):
            record = _save(store, record, observed_held_qty=held,
                pending_quantity_observed_at=record.get('pending_quantity_observed_at') or snapshot.observed_at)
        cost = (snapshot.position_avg_prices or {}).get(record['ticker'])
        if held > 0 and type(cost) in (int, float) and math.isfinite(cost) and cost > 0:
            floor = post_fill_floor(store, snapshot.account_key, snapshot.account_mode,
                                   record['ticker'], cost, 0)
            covered = sum(o.qty - o.filled_qty for o in orders
                          if o.symbol == record['ticker'] and o.side == OrderSide.SELL and _coverage(o, floor))
            if covered < held:
                # A stop can sell old shares while the parent buys the same
                # quantity. Net holdings then hide the new uncovered exposure.
                # Preserve the first deficit observation across retries/restart.
                gap_start = (record.get('pending_quantity_observed_at')
                             or (record.get('first_fill_observed_at')
                                 if record.get('coverage_observed_at') is None else None)
                             or snapshot.observed_at)
                record = _save(store, record, pending_quantity_observed_at=gap_start,
                               first_fill_observed_at=gap_start, coverage_observed_at=None)
        if order is None or not _matches(record | {'broker_order_id': record.get('broker_order_id', order.id)}, order):
            continue
        if order.filled_qty > record.get('last_filled_qty', 0):
            _save(store, record, last_filled_qty=order.filled_qty,
                  first_fill_observed_at=record.get('pending_quantity_observed_at') or snapshot.observed_at, coverage_observed_at=None, pending_quantity_observed_at=None)
