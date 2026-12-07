"""Fail-closed maintenance of broker-resident stops for existing long positions.

This pass does not submit entries. It cancels only proven simple entry parents. A broker acknowledgement
is only coverage when it proves an active GTC stop-market reservation. Prepared
requests survive process death; an uncertain absent lookup is never retried.
"""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal

from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.entry_lifecycle import configure_timeout, entry_expiry_pass
from tradingagents.execution.models import TERMINAL_ORDER_STATUSES, OrderSide, StopSpec
from tradingagents.execution.post_fill import (
    note_post_fill_observation,
    observe_post_fill,
    post_fill_floor,
    post_fill_pass,
)


@dataclass
class ProtectionPassResult:
    blocked: bool = False
    actions: list[str] = field(default_factory=list)
    reason: str | None = None
    account_key: str | None = None


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _orders(snapshot):
    if snapshot.open_orders is None:
        raise ValueError("protection_open_orders_incomplete")
    result = {}

    def visit(order):
        if order.id in result:
            if result[order.id].model_dump() != order.model_dump():
                raise ValueError("protection_order_duplicates_disagree")
            return
        result[order.id] = order
        for leg in getattr(order, "legs", []):
            visit(leg)

    for order in snapshot.open_orders:
        visit(order)
    return list(result.values())


def _coverage(order, floor):
    return (
        order.status in {"accepted", "new", "partially_filled"}
        and order.order_type == "stop"
        and order.time_in_force == "gtc"
        and order.protection_active is True
        and _positive(order.stop_price)
        and order.stop_price >= floor
    )


def protection_pass(store, broker, config, audit, now=None, notify=None, locked=False):
    """Run one observation/repair pass; callers may already own the lock.

    None/disabled policy is an explicit inactive maintenance path. Entry/live
    policy enforcement belongs to their independent guards.
    """
    policy = getattr(config, "protection", None)
    if policy is None or not policy.enabled:
        return ProtectionPassResult()
    configure_timeout(broker, config)
    lock = nullcontext() if locked else store.execution_lock()
    with lock:
        hook = getattr(broker, "confirmation_deadline", None)
        budget = hook(policy.confirmation_timeout_seconds) if callable(hook) else nullcontext()
        with budget:
            return _locked_protection_pass(store, broker, config, audit, now, notify)


def _locked_protection_pass(store, broker, config, audit, now, notify):
    policy = config.protection
    started = time.time() if now is None else now
    mode = getattr(config, "mode", getattr(broker, "mode", "unknown"))
    expected_mode = mode if mode != "unknown" else None
    store.set_protection_block("*", mode, "protection_pass_in_progress")
    terminal_observations = {}
    live_observations = {}
    result = ProtectionPassResult()
    observation = None
    repair_safe = True

    def event(kind, **payload):
        audit.append(
            "protection_" + kind,
            dict(
                version=1,
                account_key=result.account_key,
                mode=mode,
                observed_at=observation,
                policy_pct=policy.max_loss_per_position_pct,
                pass_started_at=started,
                **payload,
            ),
        )

    def block(reason, **payload):
        result.blocked = True
        result.reason = result.reason or reason
        store.set_protection_block(result.account_key or "*", mode, result.reason)
        event("gap_detected", reason=reason, **payload)
        if notify is not None:
            try:
                notify("Protection blocked: " + reason)
            except Exception as exc:
                event("notification_failed", reason=str(exc))

    def save(record, state, **updates):
        updated = record | updates | {"state": state}
        if not store.save_protection(updated, record["revision"]):
            raise ValueError("protection_revision_conflict")
        return store.get_protection(record["protection_id"])

    def validate(snapshot):
        nonlocal observation, mode
        observation = getattr(snapshot, "observed_at", None)
        account = getattr(snapshot, "account_key", None)
        if not isinstance(account, str) or not account.strip():
            raise ValueError("protection_account_unknown")
        if result.account_key is not None and result.account_key != account:
            raise ValueError("protection_account_changed")
        result.account_key = account
        verified_mode = snapshot.account_mode
        if verified_mode not in {"paper", "live"}:
            raise ValueError("protection_mode_unknown")
        if expected_mode is not None and verified_mode != expected_mode:
            raise ValueError("protection_mode_mismatch")
        if mode != "unknown" and verified_mode != mode:
            raise ValueError("protection_mode_changed")
        if hasattr(broker, "paper") and verified_mode != ("paper" if broker.paper else "live"):
            raise ValueError("protection_credentials_mode_mismatch")
        mode = verified_mode
        store.set_protection_block("*", mode, "protection_pass_in_progress")
        current_time = time.time()
        if (
            not _positive(observation)
            or current_time - observation > policy.pass_interval_seconds
            or observation > current_time + 1
        ):
            raise ValueError("protection_snapshot_stale")
        _orders(snapshot)

    def confirm(operation, order, recovered):
        record = store.get_protection(operation["protection_id"])
        spec = StopSpec.model_validate(operation["request"])
        if (
            order.client_order_id != spec.client_order_id
            or order.symbol != spec.symbol
            or order.side != OrderSide.SELL
            or order.qty != spec.qty
            or order.order_type != "stop"
            or order.time_in_force != "gtc"
            or order.stop_price != spec.stop_price
        ):
            raise ValueError("protection_broker_result_mismatch")
        terminal = order.status in TERMINAL_ORDER_STATUSES
        state = (
            "terminal_pending"
            if terminal
            else ("active" if _coverage(order, spec.stop_price) else "confirm_pending")
        )
        record = save(record, state, broker_order_id=order.id, last_observed_at=observation)
        if terminal:
            terminal_observations[record["protection_id"]] = (record, order)
        if terminal or state == "active":
            store.update_protection_operation(
                operation["operation_id"],
                operation["state"],
                "confirmed",
                {"broker_result": order.model_dump(mode="json")},
            )
            event(
                "recovered" if recovered else "placed",
                ticker=spec.symbol,
                position_epoch=record["position_epoch"],
                stop_order_id=order.id,
                client_order_id=order.client_order_id,
                qty=spec.qty,
                stop_price=spec.stop_price,
                protection_id=record["protection_id"],
                entry_cost=record["entry_cost"],
                source="broker",
            )
        return terminal

    def repair_positions(snapshot, allow_position_blocks=False):
        nonlocal repair_safe
        # An earlier managed-operation uncertainty is a fatal pre-repair
        # blocker. Accumulated per-position gaps may coexist with safe repair
        # elsewhere only after this pass passed global reservation validation.
        if not repair_safe or (result.blocked and not allow_position_blocks):
            return False
        snapshot = merge_exit_reservations(snapshot)
        # Lookup latency must not turn an old holdings observation into
        # current authority to create another reservation.
        validate(snapshot)
        orders = _orders(snapshot)
        snapshot_orders = {order.id: order for order in orders}
        for identity, order in live_observations.items():
            observed = snapshot_orders.get(identity)
            if observed is None or any(
                getattr(observed, key) != getattr(order, key)
                for key in (
                    "client_order_id",
                    "symbol",
                    "side",
                    "qty",
                    "filled_qty",
                    "status",
                    "order_type",
                    "stop_price",
                    "time_in_force",
                    "protection_active",
                )
            ):
                repair_safe = False
                block("protection_order_observations_disagree", stop_order_id=identity)
        # Validate all outstanding reservations before any submission.
        for order in orders:
            if order.status in TERMINAL_ORDER_STATUSES:
                continue
            if (
                not order.symbol
                or order.symbol != order.symbol.strip().upper()
                or order.side not in {OrderSide.BUY, OrderSide.SELL}
                or not _positive(order.qty)
                or not math.isfinite(order.filled_qty)
                or not 0 <= order.filled_qty <= order.qty
            ):
                raise ValueError("protection_order_metadata_incomplete")
            if (
                order.side == OrderSide.SELL
                and snapshot.positions.get(order.symbol, 0) == 0
                and order.status not in TERMINAL_ORDER_STATUSES
            ):
                repair_safe = False
                block("protection_sell_without_holdings", ticker=order.symbol)
        if not repair_safe:
            return False
        for ticker, qty in snapshot.positions.items():
            validate(snapshot)
            if qty == 0:
                continue
            if not _positive(qty) or int(qty) != qty:
                block("protection_whole_long_quantity_required", ticker=ticker)
                continue
            cost = (snapshot.position_avg_prices or {}).get(ticker)
            value = (snapshot.position_values or {}).get(ticker)
            price = value / qty if _positive(value) else None
            if not _positive(cost) or not _positive(price):
                block("protection_cost_or_price_unknown", ticker=ticker)
                continue
            floor = float(
                (
                    Decimal(str(cost)) * (1 - Decimal(str(policy.max_loss_per_position_pct)) / 100)
                ).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
            )
            floor = post_fill_floor(store, account, mode, ticker, cost, floor)
            from tradingagents.execution.post_fill_exit import post_fill_exit_floor
            floor = post_fill_exit_floor(store, account, mode, ticker, floor)
            floor = max([floor] + [r['stop_price'] for r in store.list_protections(account, mode)
                if r['ticker'] == ticker and not r.get('position_closed', False)
                and r['state'] in {'active', 'confirm_pending', 'unknown'}])
            if price <= floor:
                block(
                    "protection_floor_breached",
                    ticker=ticker,
                    stop_price=floor,
                    current_price=price,
                )
                continue
            sells = [
                o
                for o in orders
                if o.symbol == ticker
                and o.side == OrderSide.SELL
                and o.status not in TERMINAL_ORDER_STATUSES
            ]
            reserved = sum(o.qty - o.filled_qty for o in sells)
            covered = sum(o.qty - o.filled_qty for o in sells if _coverage(o, floor))
            if reserved > qty:
                block("protection_oversell_reservations", ticker=ticker)
                continue
            if covered >= qty:
                continue
            free = qty - reserved
            if free < 1 or int(free) != free:
                block("protection_reserved_coverage_gap", ticker=ticker)
                continue
            history = [r for r in store.list_protections(account, mode) if r["ticker"] == ticker]
            latest = history[-1] if history else None
            epoch = (
                latest["position_epoch"]
                if latest and not latest.get("position_closed", False)
                else uuid.uuid4().hex
            )
            generation = (
                max((r["generation"] for r in history if r["position_epoch"] == epoch), default=-1)
                + 1
            )
            # Failed generations remain historical; recovery never erases audit facts.
            if latest and latest["state"] == "failed":
                save(latest, "terminal", terminal_status="rejected")
            identity = hashlib.sha256(
                f"{account}|{mode}|{ticker}|{epoch}|{generation}".encode()
            ).hexdigest()[:28]
            cid = "protect-" + identity
            spec = StopSpec(
                client_order_id=cid,
                account_key=account,
                mode=mode,
                symbol=ticker,
                qty=int(free),
                stop_price=floor,
            )
            record = {
                "protection_id": cid,
                "account_key": account,
                "mode": mode,
                "ticker": ticker,
                "position_epoch": epoch,
                "generation": generation,
                "state": "planned",
                "qty": int(free),
                "entry_cost": cost,
                "stop_price": floor,
                "client_order_id": cid,
            }
            if not store.save_protection(record):
                raise ValueError("protection_prepare_conflict")
            record = store.get_protection(cid)
            operation = {
                "operation_id": cid,
                "protection_id": cid,
                "account_key": account,
                "mode": mode,
                "client_order_id": cid,
                "state": "prepared",
                "generation": generation,
                "kind": "create",
                "request": spec.model_dump(),
            }
            if not store.prepare_protection_operation(operation):
                raise ValueError("protection_operation_duplicate")
            store.update_protection_operation(cid, "prepared", "submitting")
            operation["state"] = "submitting"
            try:
                order = broker.submit_stop(spec)
            except BrokerUnknownResult as exc:
                store.update_protection_operation(
                    cid, "submitting", "unknown", {"reason": str(exc)}
                )
                save(record, "unknown")
                repair_safe = False
                event("unknown", ticker=ticker, client_order_id=cid, reason=str(exc))
                block("protection_submit_unknown", ticker=ticker)
                continue
            except BrokerError as exc:
                store.update_protection_operation(cid, "submitting", "failed", {"reason": str(exc)})
                save(record, "failed")
                repair_safe = False
                event("rejected", ticker=ticker, client_order_id=cid, reason=str(exc))
                block("protection_submit_rejected", ticker=ticker)
                continue
            terminal = confirm(operation, order, False)
            result.actions.append("placed:" + ticker)
            if terminal or not _coverage(order, floor):
                repair_safe = False
            if terminal or not _coverage(order, floor) or covered + free < qty:
                block("protection_coverage_gap", ticker=ticker)
        return True

    def merge_exit_reservations(snapshot):
        if snapshot.open_orders is None:
            return snapshot
        # Exit commitments may be invisible at the venue or survive a damaged
        # intent state. Merge the independently verified immutable journal.
        from tradingagents.execution.post_fill_exit import post_fill_exit_reservations
        reservations = post_fill_exit_reservations(store, snapshot)
        if reservations:
            orders = {order.client_order_id: order for order in snapshot.open_orders or []}
            orders.update({order.client_order_id: order for order in reservations})
            snapshot = snapshot.model_copy(update={"open_orders": list(orders.values())})
        return snapshot

    def current_snapshot():
        return merge_exit_reservations(broker.snapshot())

    try:
        snapshot = current_snapshot()
        validate(snapshot)
        if not broker.capabilities().position_stops:
            raise ValueError("protection_position_stops_unsupported")
        account = result.account_key
        from tradingagents.execution.post_fill_exit import recover_post_fill_exits
        exit_reasons = recover_post_fill_exits(store, broker, config, audit, snapshot)
        if store.list_post_fill_exits(account, mode):
            snapshot = current_snapshot()
            validate(snapshot)
        refresh = False
        # Every unfinished operation is reconciled, including flat positions.
        for operation in store.list_protection_operations(account, mode):
            order = broker.find_order(operation["client_order_id"])
            if order is None:
                block("protection_operation_unknown", operation_id=operation["operation_id"])
                continue
            refresh = confirm(operation, order, True) or refresh
        records = store.list_protections(account, mode)
        for record in records:
            operation = store.get_protection_operation(record["client_order_id"])
            if record["state"] == "planned" and operation is None:
                # No venue mutation is permitted before the operation is durable.
                # This is the one crash window whose absence proves no send.
                save(
                    record,
                    "terminal",
                    terminal_status="never_prepared",
                    position_closed=snapshot.positions.get(record["ticker"], 0) == 0,
                )
                continue
            if (
                record["state"] == "failed"
                and operation is not None
                and operation["state"] == "failed"
                and snapshot.positions.get(record["ticker"], 0) == 0
            ):
                save(record, "terminal", terminal_status="rejected", position_closed=True)
                continue
            if (
                record["state"] == "terminal"
                and not record.get("position_closed", False)
                and snapshot.positions.get(record["ticker"], 0) == 0
            ):
                save(record, "terminal", position_closed=True)
                continue
            if record["state"] not in {"active", "confirm_pending", "terminal_pending"}:
                continue
            order = broker.find_order(record["client_order_id"])
            if order is None:
                block("protection_order_unknown", ticker=record["ticker"])
            elif order.status in TERMINAL_ORDER_STATUSES:
                terminal_observations[record["protection_id"]] = (record, order)
                refresh = True
            else:
                live_observations[order.id] = order
        if refresh:
            snapshot = current_snapshot()
            validate(snapshot)
        for record, order in terminal_observations.values():
            save(
                record,
                "terminal",
                terminal_status=order.status,
                position_closed=snapshot.positions.get(record["ticker"], 0) == 0,
            )
            complete = (
                order.status == "filled"
                and _positive(order.filled_qty)
                and _positive(order.filled_avg_price)
                and _positive(order.filled_at)
            )
            # A terminal cumulative identity deduplicates the broker's final
            # average fill snapshot; it is not an invented individual fill ID.
            event(
                "triggered" if order.status == "filled" else "closed",
                ticker=record["ticker"],
                position_epoch=record["position_epoch"],
                protection_id=record["protection_id"],
                stop_order_id=order.id,
                qty=order.filled_qty,
                fill_price=order.filled_avg_price,
                fill_at=order.filled_at,
                entry_cost=record["entry_cost"],
                trigger_price=record["stop_price"],
                source="broker",
                complete=complete,
                cumulative=True,
                fill_id="terminal:" + order.id + ":" + str(order.filled_qty) if complete else None,
            )
        note_post_fill_observation(store, snapshot)
        # Existing holdings get the shared budget first: a slow entry lookup
        # cannot repeatedly starve a fast, verifiable resident-stop repair.
        if not repair_positions(snapshot):
            return result
        validate(snapshot)
        if result.actions:
            snapshot = current_snapshot()
            validate(snapshot)
        snapshot, post_fill_reasons = post_fill_pass(store, broker, policy, audit, snapshot, validate)
        # Parent reconciliation can expose a new partial fill; protect it before cancellation.
        if store.list_post_fills(account, mode):
            repair_positions(snapshot, allow_position_blocks=True)
            snapshot = current_snapshot()
            validate(snapshot)
        snapshot, expiry_reasons = entry_expiry_pass(store, broker, policy, audit, snapshot, validate)
        # Entry lookups/cancellation refresh holdings, including partial fills.
        # Repair residual shares under the SAME remaining budget; never clear
        # the global block between the two phases.
        repair_positions(snapshot, allow_position_blocks=True)
        if store.list_post_fills(account, mode):
            snapshot = current_snapshot()
            validate(snapshot)
            note_post_fill_observation(store, snapshot)
            for reason in observe_post_fill(store, audit, snapshot):
                block(reason)
        from tradingagents.execution.post_fill_exit import finish_post_fill_exits
        if store.list_post_fill_exits(account, mode):
            snapshot = current_snapshot()
            validate(snapshot)
            for reason in finish_post_fill_exits(store, config, audit, snapshot):
                block(reason)
        for reason in exit_reasons:
            block(reason)
        if post_fill_reasons:
            block(post_fill_reasons[0])
        if expiry_reasons:
            block(expiry_reasons[0])
        if not result.blocked:
            # A slow acknowledgement may prove an order exists while the
            # holdings/coverage observation has aged. Keep the durable active
            # order, but require a fresh subsequent pass to clear buy blocking.
            validate(snapshot)
            if not store.clear_protection_block_if_complete(account, mode):
                block("protection_unfinished_state")
    except Exception as exc:
        block(str(exc) or "protection_observation_failed")
    return result
