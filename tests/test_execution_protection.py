"""Protection maintenance uses confirmed broker facts and durable SQLite state."""

import time
from types import SimpleNamespace

import pytest

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.port import BrokerError, BrokerUnknownResult
from tradingagents.execution.models import BrokerOrder, BrokerSnapshot, OrderSide
from tradingagents.execution.store import ExecutionStore

pytestmark = pytest.mark.unit


def policy():
    return SimpleNamespace(
        mode="paper",
        protection=SimpleNamespace(
            enabled=True,
            max_loss_per_position_pct=5,
            pass_interval_seconds=30,
            confirmation_timeout_seconds=5,
            entry_expiry_minutes_before_close=30,
        ),
    )


class PositionBroker:
    """Offline venue double; accepted requests reserve real shares in its snapshot."""

    def __init__(self):
        self.positions = {"AAPL": 3}
        self.costs = {"AAPL": 100.01}
        self.prices = {"AAPL": 110}
        self.orders = {}
        self.failure = None
        self.account = "account-a"
        self.observed_at = None
        self.open_complete = True
        self.submissions = 0

    def capabilities(self):
        return SimpleNamespace(position_stops=True)

    def snapshot(self):
        position_values = {symbol: quantity * self.prices[symbol]
                           for symbol, quantity in self.positions.items()}
        return BrokerSnapshot(
            cash=10_000,
            equity=10_000 + sum(position_values.values()),
            market_open=True,
            account_key=self.account,
            account_mode="paper",
            positions=dict(self.positions),
            position_avg_prices=dict(self.costs),
            position_values=position_values,
            open_orders=list(self.orders.values()) if self.open_complete else None,
            observed_at=self.observed_at or time.time(),
        )

    def find_order(self, cid):
        return self.orders.get(cid)

    def submit_stop(self, spec):
        self.submissions += 1
        failure, self.failure = self.failure, None
        if failure == "error":
            raise BrokerError("rejected")
        order = BrokerOrder(
            id="broker-" + spec.client_order_id,
            client_order_id=spec.client_order_id,
            symbol=spec.symbol,
            side=OrderSide.SELL,
            qty=spec.qty,
            status="accepted",
        )
        order = order.model_copy(
            update={
                "order_type": "stop",
                "stop_price": spec.stop_price,
                "time_in_force": "gtc",
                "protection_active": True,
            }
        )
        self.orders[spec.client_order_id] = order
        if failure == "unknown":
            raise BrokerUnknownResult("lost reply")
        return order


def run(tmp_path, broker=None, config=None, notify=None):
    from tradingagents.execution.protection import protection_pass

    store = ExecutionStore(tmp_path / "execution.db")
    audit = AuditLog(store)
    broker = broker or PositionBroker()
    result = protection_pass(store, broker, config or policy(), audit, notify=notify)
    return result, store, audit, broker


def test_stop_floor_rounds_up_and_second_pass_is_idempotent(tmp_path):
    result, store, audit, broker = run(tmp_path)
    assert not result.blocked
    order = next(iter(broker.orders.values()))
    assert (order.qty, order.stop_price, order.time_in_force) == (3, 95.01, "gtc")
    assert not run(tmp_path, broker)[0].blocked
    assert broker.submissions == 1
    assert not store.protection_blocked("account-a", "paper")
    assert audit.verify()[0]
    assert any(e["type"] == "protection_placed" for e in audit.events())


@pytest.mark.parametrize(
    "change", ["cost", "price", "fractional", "incomplete", "stale", "identity"]
)
def test_invalid_observation_blocks_without_mutation(tmp_path, change):
    broker = PositionBroker()
    if change == "cost":
        broker.costs = {}
    if change == "price":
        broker.prices["AAPL"] = float("nan")
    if change == "fractional":
        broker.positions["AAPL"] = 2.5
    if change == "incomplete":
        broker.open_complete = False
    if change == "stale":
        broker.observed_at = time.time() - 100
    if change == "identity":
        broker.account = None
    result, _, _, broker = run(tmp_path, broker)
    assert result.blocked
    assert broker.submissions == 0


def test_breached_floor_notifies_without_lowering_stop(tmp_path):
    broker = PositionBroker()
    broker.prices["AAPL"] = 95.01
    notifications = []
    result, store, audit, broker = run(tmp_path, broker, notify=notifications.append)
    assert result.blocked and broker.submissions == 0 and notifications
    assert store.protection_blocked("account-a", "paper")
    assert any(e["type"] == "protection_gap_detected" for e in audit.events())


def test_independent_sell_reserves_shares_and_gap_remains_blocked(tmp_path):
    broker = PositionBroker()
    broker.orders["external"] = BrokerOrder(
        id="external",
        client_order_id="external",
        status="accepted",
        symbol="AAPL",
        side="sell",
        qty=2,
        limit_price=120,
    )
    result, _, _, broker = run(tmp_path, broker)
    assert result.blocked
    assert sum(o.qty for o in broker.orders.values()) == 3
    assert broker.orders["external"].status == "accepted"


def test_held_stop_reserves_but_never_counts_as_active_coverage(tmp_path):
    broker = PositionBroker()
    broker.orders["held"] = BrokerOrder(
        id="held", client_order_id="held", status="held", symbol="AAPL", side="sell", qty=3
    ).model_copy(
        update={
            "order_type": "stop",
            "stop_price": 96,
            "time_in_force": "gtc",
            "protection_active": False,
        }
    )
    assert run(tmp_path, broker)[0].blocked
    assert broker.submissions == 0


def test_disabled_policy_has_no_broker_or_store_mutations(tmp_path):
    config = policy()
    config.protection = None
    result, store, audit, broker = run(tmp_path, config=config)
    assert not result.blocked and broker.submissions == 0 and audit.events() == []
    assert store.list_protections("account-a", "paper") == []


def test_notification_failure_does_not_clear_block(tmp_path):
    broker = PositionBroker()
    broker.costs = {}

    def broken(_):
        raise RuntimeError("offline")

    result, store, _, _ = run(tmp_path, broker, notify=broken)
    assert result.blocked and store.protection_blocked("account-a", "paper")


def test_flat_account_with_outstanding_sell_is_not_declared_safe(tmp_path):
    broker = PositionBroker()
    run(tmp_path, broker)
    broker.positions = {}
    result, _, _, _ = run(tmp_path, broker)
    assert result.blocked
    assert broker.submissions == 1


def test_snapshot_outage_retains_global_block_and_notifies(tmp_path):
    broker = PositionBroker()

    def unavailable():
        raise ConnectionError("unreachable")

    broker.snapshot = unavailable
    notifications = []
    result, store, _, _ = run(tmp_path, broker, notify=notifications.append)
    assert result.blocked and notifications
    assert store.protection_blocked("*", "paper")


@pytest.mark.parametrize("boundary", ["snapshot", "submit", "lookup"])
def test_slow_broker_boundary_never_clears_buy_block_from_old_observation(
    tmp_path, monkeypatch, boundary
):
    clock = [100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    broker = PositionBroker()
    if boundary == "lookup":
        assert not run(tmp_path, broker)[0].blocked
    method = {"snapshot": "snapshot", "submit": "submit_stop", "lookup": "find_order"}[boundary]
    original = getattr(broker, method)

    def delayed(*args):
        result = original(*args)
        clock[0] += 100
        return result

    setattr(broker, method, delayed)
    result, store, _, _ = run(tmp_path, broker)
    assert result.blocked
    assert store.protection_blocked("account-a", "paper")
    assert broker.submissions == (0 if boundary == "snapshot" else 1)
    setattr(broker, method, original)
    assert not run(tmp_path, broker)[0].blocked
    assert broker.submissions == 1
