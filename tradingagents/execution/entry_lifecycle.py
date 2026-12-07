"""Frozen simple-root GTC BUY expiry; uncertain requests recover by query only.

This journal deliberately has no StopSpec operations and grants no certificate
of first-fill protection. Its caller owns the account execution lock and shared
confirmation deadline, and repairs holdings after every cancellation race.
"""
from __future__ import annotations

import hashlib
import math
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from tradingagents.execution.broker.port import BrokerNotSent
from tradingagents.execution.models import TERMINAL_ORDER_STATUSES, IntentState, OrderSide

_CANCELABLE_PARENT_STATUSES = frozenset({"accepted", "new", "partially_filled"})


def configure_timeout(broker, config):
    policy = getattr(config, 'protection', None)
    hook = getattr(broker, 'configure_operation_timeout', None)
    if policy is not None and policy.enabled and callable(hook):
        hook(policy.confirmation_timeout_seconds)


def _matches(record, order):
    return (
        order.id == record['broker_order_id'] and order.client_order_id == record['client_order_id']
        and order.symbol == record['ticker'] and order.side == OrderSide.BUY
        and order.qty == record['qty'] and order.limit_price == record['limit_price']
        and order.order_type == 'limit' and order.time_in_force == 'gtc'
        and order.order_class == 'simple' and order.parent_order_id is None and not order.legs
        and type(order.filled_qty) in (int, float) and math.isfinite(order.filled_qty)
        and 0 <= order.filled_qty <= record['qty']
        and (order.status != 'filled' or order.filled_qty == record['qty'])
    )



def _order_tree(snapshot):
    orders, nested = {}, set()
    def visit(order, child=False):
        if child:
            nested.add(order.id)
        if order.id in orders:
            return
        orders[order.id] = order
        for leg in order.legs:
            visit(leg, True)
    for order in snapshot.open_orders:
        visit(order)
    return list(orders.values()), nested


def _root_proof(record, snapshot):
    orders, nested = _order_tree(snapshot)
    if record['broker_order_id'] in nested or any(
        order.parent_order_id == record['broker_order_id']
        or (order.client_order_id == record['client_order_id'] and order.id != record['broker_order_id'])
        for order in orders
    ):
        raise ValueError('entry_expiry_linked_group_unsupported')


def _historical_proof(store, audit, intent, account, mode):
    if intent.mode != mode or intent.side != OrderSide.BUY or intent.qty <= 0:
        raise ValueError('entry_expiry_intent_mismatch')
    if not audit.verify()[0]:
        raise ValueError('entry_expiry_audit_corrupt')
    evidence = [e['payload'] for e in audit.events(intent.intent_id) if e['type'] == 'gate_evidence']
    if not evidence:
        raise ValueError('entry_expiry_gate_evidence_missing')
    evidence = evidence[-1]
    snapshot, original = evidence.get('snapshot', {}), evidence.get('intent', {})
    if (evidence.get('version') != 1 or evidence.get('ok') is not True
            or evidence.get('stage') not in {'proposal', 'approved'}
            or snapshot.get('account_key') != account or snapshot.get('account_mode') != mode
            or any(original.get(key) != getattr(intent, key) for key in
                   ('intent_id', 'client_order_id', 'ticker', 'side', 'qty', 'limit_price', 'mode', 'execution_date'))):
        raise ValueError('entry_expiry_gate_evidence_mismatch')


def entry_expiry_pass(store, broker, policy, audit, snapshot, validate):
    """Return (fresh snapshot, refusal reasons); repair priority remains the caller's.

    A terminal lookup is staged locally, then finalized only after a complete
    fresh holdings/open-orders observation. An acknowledgement alone never frees
    a reservation. Exceptions during fresh observation propagate to the caller.
    """
    account, mode = snapshot.account_key, snapshot.account_mode
    reasons = []
    terminal = []
    refresh = False

    def event(kind, record=None, reason=None, order=None, intent=None):
        record = record or {}
        audit.append('entry_expiry_' + kind, {
            'version': 1, 'account_key': account, 'mode': mode,
            'intent_id': record.get('intent_id', getattr(intent, 'intent_id', None)),
            'client_order_id': record.get('client_order_id', getattr(order, 'client_order_id', None)),
            'broker_order_id': record.get('broker_order_id', getattr(order, 'id', None)),
            'expires_at': record.get('expires_at'), 'session_close': record.get('session_close'),
            'observed_at': time.time(), 'filled_qty': getattr(order, 'filled_qty', None),
            'reason': reason, 'adoption_source': record.get('adoption_source'),
        }, intent_id=record.get('intent_id', getattr(intent, 'intent_id', None)))

    def refuse(reason, record=None, order=None, intent=None):
        reasons.append(reason)
        event('refused', record, reason, order, intent)

    def save(record, state, **updates):
        if not store.save_entry_lifecycle(record | updates | {'state': state}, record['revision']):
            raise ValueError('entry_expiry_revision_conflict')
        return store.get_entry_lifecycle(record['lifecycle_id'])

    try:
        records = store.list_entry_lifecycles(account, mode)
    except (ValueError, TypeError, KeyError) as exc:
        refuse('entry_expiry_journal_corrupt:' + str(exc))
        return snapshot, reasons
    known = {r['client_order_id']: r for r in records}
    # Only currently observed local intents are adoption candidates. Historical
    # unfinished rows are processed below regardless of open-order presence.
    for order in _order_tree(snapshot)[0]:
        intent = store.find_by_client_order_id(order.client_order_id)
        if intent is None or intent.side != OrderSide.BUY or intent.state not in {
            IntentState.SUBMITTING, IntentState.SUBMITTED, IntentState.UNKNOWN
        }:
            continue
        if order.client_order_id in known:
            if known[order.client_order_id]['state'] == 'terminal':
                refuse('entry_expiry_terminal_order_reappeared', known[order.client_order_id], order)
            continue
        try:
            _historical_proof(store, audit, intent, account, mode)
            candidate = {'broker_order_id': order.id, 'client_order_id': intent.client_order_id,
                         'ticker': intent.ticker, 'qty': intent.qty, 'limit_price': intent.limit_price}
            _root_proof(candidate, snapshot)
            if not _matches(candidate, order):
                raise ValueError('entry_expiry_parent_metadata_unsupported')
            if order.status not in _CANCELABLE_PARENT_STATUSES | TERMINAL_ORDER_STATUSES:
                raise ValueError('entry_expiry_parent_status_unsupported')
            validate(snapshot)
            clock = broker.clock()
            close = getattr(clock, 'next_close', None)
            if type(close) not in (int, float) or not math.isfinite(close) or close <= 0:
                raise ValueError('entry_expiry_session_unknown')
            session_zone = ZoneInfo(getattr(broker, 'session_timezone', 'America/New_York'))
            session = datetime.fromtimestamp(close, session_zone).date().isoformat()
            current = datetime.fromtimestamp(time.time(), session_zone).date().isoformat()
            if session != current or intent.execution_date != session or close < time.time():
                raise ValueError('entry_expiry_original_session_unknown')
            identity = hashlib.sha256(f'{account}|{mode}|{intent.client_order_id}'.encode()).hexdigest()
            record = candidate | {
                'lifecycle_id': 'entry-' + identity, 'account_key': account, 'mode': mode,
                'intent_id': intent.intent_id, 'execution_date': intent.execution_date,
                'session_close': close, 'expires_at': close - policy.entry_expiry_minutes_before_close * 60,
                'expiry_offset_minutes': policy.entry_expiry_minutes_before_close,
                'policy_pct': policy.max_loss_per_position_pct, 'adoption_source': 'observed_session_adoption',
                'request': {'kind': 'cancel_simple_parent', 'broker_order_id': order.id,
                            'client_order_id': order.client_order_id}, 'state': 'observing',
            }
            if not store.save_entry_lifecycle(record):
                raise ValueError('entry_expiry_enrolment_conflict')
            record = store.get_entry_lifecycle(record['lifecycle_id'])
            records.append(record)
            known[order.client_order_id] = record
            event('enrolled', record, order=order)
        except Exception as exc:
            refuse(str(exc), order=order, intent=intent)
    observed = {o.client_order_id: o for o in snapshot.open_orders}
    for record in records:
        if record['state'] == 'terminal':
            continue
        try:
            intent = store.get_intent(record['intent_id'])
            if intent is None:
                raise ValueError('entry_expiry_intent_missing')
            _historical_proof(store, audit, intent, account, mode)
            if (intent.client_order_id != record['client_order_id'] or intent.ticker != record['ticker']
                    or intent.qty != record['qty'] or intent.limit_price != record['limit_price']
                    or intent.execution_date != record['execution_date']):
                raise ValueError('entry_expiry_local_identity_changed')
            _root_proof(record, snapshot)
            order = observed.get(record['client_order_id'])
            if record['state'] in {'observing', 'prepared'}:
                if order is None:
                    # Absence is never permission to resend, even before expiry.
                    record = save(record, 'confirm_pending')
                elif not _matches(record, order):
                    raise ValueError('entry_expiry_parent_identity_mismatch')
                elif order.status in TERMINAL_ORDER_STATUSES:
                    record = save(record, 'confirm_pending')
                elif order.status not in _CANCELABLE_PARENT_STATUSES:
                    # Transitional/unknown parent facts authorize observation,
                    # never a second cancellation or a guess about execution.
                    record = save(record, 'confirm_pending')
                elif time.time() < record['expires_at']:
                    if record['state'] == 'prepared':
                        refuse('entry_expiry_prepared_before_deadline', record, order)
                    continue
                else:
                    validate(snapshot)
                    if record['state'] == 'observing':
                        record = save(record, 'prepared')
                    record = save(record, 'cancel_requesting')
                    # From this durable boundary onwards, restart may only query.
                    refresh = True
                    event('requested', record, order=order)
                    try:
                        broker.cancel(record['request']['broker_order_id'])
                    except BrokerNotSent as exc:
                        # Only adapter proof that no worker was dispatched can
                        # reopen this request. Defer retry to a fresh pass.
                        record = save(record, 'prepared', reason='proven_not_sent', not_sent_detail=str(exc))
                        refuse('entry_expiry_proven_not_sent', record, order)
                        continue
                    except Exception as exc:
                        record = save(record, 'unknown', reason=str(exc))
                        event('unknown', record, str(exc), order)
                    else:
                        record = save(record, 'confirm_pending')
            # cancel_requesting is the crash-after-durable-request window.
            # Do not resend, even when lookup returns a still-open parent.
            refresh = True
            order = broker.find_order(record['client_order_id'])
            if order is None:
                raise ValueError('entry_expiry_confirmation_absent')
            if not _matches(record, order):
                raise ValueError('entry_expiry_confirmation_mismatch')
            record = save(record, 'confirm_pending')
            if order.status in TERMINAL_ORDER_STATUSES:
                terminal.append((record, order))
                refresh = True
            else:
                raise ValueError('entry_expiry_confirmation_nonterminal')
        except Exception as exc:
            # BaseException intentionally escapes: a crash leaves the last durable
            # state available to the next process, without inventing a response.
            if record['state'] not in {'unknown', 'terminal'}:
                record = save(record, 'unknown', reason=str(exc))
            reasons.append(str(exc))
            event('unknown', record, str(exc))
    if refresh:
        snapshot = broker.snapshot()
        validate(snapshot)
    for record, order in terminal:
        # A stale/disagreeing open reservation is retained conservatively.
        try:
            _root_proof(record, snapshot)
        except ValueError as exc:
            refuse(str(exc), record, order)
            continue
        if any((o.id == order.id or o.client_order_id == order.client_order_id)
               and (not _matches(record, o) or o.status != order.status
                    or o.filled_qty != order.filled_qty) for o in snapshot.open_orders):
            refuse('entry_expiry_terminal_snapshot_disagrees', record, order)
            continue
        record = save(record, 'terminal', terminal_result=order.model_dump(mode='json'),
                      confirmed_at=time.time())
        event('confirmed', record, order=order)
    return snapshot, reasons
