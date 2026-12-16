"""The deterministic watch must enforce daily risk without constructing an LLM."""

import time
from contextlib import contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from tradingagents.execution.approval import ApprovalPolicy
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.config import ExecutionConfig, WatchPolicy
from tradingagents.execution.gate import evaluate
from tradingagents.execution.models import (
    BrokerSnapshot,
    EquityMarketMark,
    IntentState,
    MarketDataSnapshot,
    OrderIntent,
    OrderSide,
    VixMarketMark,
)
from tradingagents.execution.store import ExecutionStore
from tradingagents.execution.watch import run_watch_pass

NOW = datetime(2026, 10, 7, 15, 0, tzinfo=timezone.utc).timestamp()


def _config(**overrides):
    data = {
        "limits": {
            "allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
            "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
            "max_consecutive_failures": 3,
        },
        "universe": ["AAPL"], "sizing_mode": "table",
        "rating_weights": {"Buy": 1, "Overweight": 0.5, "Underweight": 0.5},
        "watch": {"enabled": True, "max_quote_age_seconds": 60,
                  "provider_timeout_seconds": 3, "failure_notification_threshold": 2},
    }
    data.update(overrides)
    return ExecutionConfig.model_validate(data)


def _snapshot(**overrides):
    values = {
        "cash": 10000, "equity": 10000, "day_pl": 0, "positions": {},
        "position_values": {}, "open_orders": [], "market_open": True,
        "account_mode": "paper", "account_key": "account-a", "observed_at": NOW - 1,
    }
    values.update(overrides)
    return BrokerSnapshot(**values)


def _mark(symbol="AAPL", bid=91.9, *, observed_at=NOW - 1, previous_close=None):
    return EquityMarketMark(symbol=symbol, bid=bid, ask=bid + 0.1,
                            observed_at=observed_at, previous_close=previous_close,
                            source="trade_republic")


class _Broker:
    mode = "paper"
    account_key = "account-a"

    def __init__(self, snapshots=None, error=None):
        self.snapshots = list(snapshots or [_snapshot()])
        self.error = error
        self.calls = 0

    def snapshot(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        if len(self.snapshots) > 1:
            return self.snapshots.pop(0)
        return self.snapshots[0]


class _MarketData:
    def __init__(self, quotes=None, vix=None, errors=None):
        self.calls = []
        self.quotes = dict(quotes or {})
        self.vix = vix
        self.errors = dict(errors or {})

    def fetch(self, symbols, **kwargs):
        self.calls.append((list(symbols), kwargs))
        return MarketDataSnapshot(quotes={symbol: self.quotes[symbol]
                                          for symbol in symbols if symbol in self.quotes},
                                  vix=self.vix if kwargs.get("include_vix") else None,
                                  errors=self.errors)


class _LockCheckingStore(ExecutionStore):
    def __init__(self, path):
        super().__init__(path)
        self.lock_held = False
        self.lock_timeouts = []

    @contextmanager
    def execution_lock(self, timeout=None):
        self.lock_timeouts.append(timeout)
        with super().execution_lock(timeout=timeout):
            self.lock_held = True
            try:
                yield
            finally:
                self.lock_held = False

    def activate_kill_switch(self, reason, activated_by="operator"):
        assert self.lock_held, "daily loss must activate the kill switch under the shared lock"
        return super().activate_kill_switch(reason, activated_by=activated_by)


@pytest.mark.unit
def test_closed_market_records_idle_without_quotes_or_risk_state(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    markets = _MarketData()
    broker = _Broker([_snapshot(market_open=False)])

    result = run_watch_pass(_config(), broker, markets, store, audit, now=NOW)

    assert result.status == "idle" and result.reason == "market_closed"
    assert broker.calls == 1 and markets.calls == []
    assert store.watch_state("account-a", "paper") is None


@pytest.mark.unit
def test_market_closing_before_locked_daily_loss_check_leaves_risk_state_untouched(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    markets = _MarketData()
    broker = _Broker([_snapshot(day_pl=-500), _snapshot(day_pl=-500, market_open=False)])

    result = run_watch_pass(_config(), broker, markets, store, audit, now=NOW)

    assert result.status == "idle" and result.reason == "market_closed"
    assert broker.calls == 2 and markets.calls == []
    assert not store.kill_switch().active
    assert store.active_watch_conditions("account-a", "paper", "2026-10-07") == []
    assert store.watch_state("account-a", "paper") is None
    assert any(event["type"] == "watch_idle" and event["payload"]["reason"] == "market_closed"
               for event in audit.events())
    assert [event["type"] for event in audit.events()] == ["watch_idle"]


@pytest.mark.unit
def test_daily_loss_rereads_under_lock_activates_existing_switch_and_notifies_once(tmp_path):
    store = _LockCheckingStore(tmp_path / "state.db")
    audit = AuditLog(store)
    markets = _MarketData()
    broker = _Broker([_snapshot(), _snapshot(day_pl=-201)])
    notifications = []

    result = run_watch_pass(_config(), broker, markets, store, audit,
                            notify=notifications.append, now=NOW)

    switch = store.kill_switch()
    assert result.status == "blocked" and result.reason == "daily_loss_limit"
    assert switch.active and switch.activated_by == "daily_loss"
    assert broker.calls == 2 and markets.calls == []
    assert len(store.lock_timeouts) == 1 and 0 < store.lock_timeouts[0] <= 3
    assert len(notifications) == 1
    event = next(event for event in audit.events() if event["type"] == "watch_daily_loss_triggered")
    assert event["payload"]["day_pl"] == -201
    assert event["payload"]["threshold"] == -200


@pytest.mark.unit
def test_daily_loss_notification_retries_after_delivery_error(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _Broker([_snapshot(day_pl=-201)])
    notifications = []

    def notify(message):
        notifications.append(message)
        if len(notifications) == 1:
            raise RuntimeError("telegram unavailable")

    run_watch_pass(_config(), broker, _MarketData(), store, audit, notify=notify, now=NOW)
    action = store.watch_action_for("account-a", "paper", "2026-10-07", "__ACCOUNT__", "notify")
    assert action["status"] == "notification_failed"

    run_watch_pass(_config(), broker, _MarketData(), store, audit,
                   notify=notify, now=NOW + 1)

    action = store.watch_action_for("account-a", "paper", "2026-10-07", "__ACCOUNT__", "notify")
    assert len(notifications) == 2 and action["status"] == "notified"
    assert store.kill_switch().active


@pytest.mark.parametrize(("ticker", "action_type", "body"), [
    ("__ACCOUNT__", "notify", {"kind": "daily_loss", "day_pl": -201, "threshold": -200}),
    ("AAPL", "block", {"ticker": "AAPL", "quantity": 1, "bid": 90,
                         "average_entry_price": 100, "loss_pct": -10}),
])
@pytest.mark.unit
def test_closed_market_retries_pending_notifications_from_prior_session(
        tmp_path, ticker, action_type, body):
    from tradingagents.execution.watch import _watch_action_id

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    prior_session = "2026-10-06"
    action_id = _watch_action_id("account-a", "paper", prior_session, ticker, action_type)
    assert store.reserve_watch_action(
        "account-a", "paper", prior_session, ticker, action_type, action_id, body,
    )
    assert store.update_watch_action(action_id, "reserved", "notification_failed")
    notifications = []
    markets = _MarketData()

    result = run_watch_pass(_config(), _Broker([_snapshot(market_open=False)]), markets, store, audit,
                            notify=notifications.append, now=NOW)

    action = store.watch_action(action_id)
    assert result.status == "idle" and result.reason == "market_closed"
    assert markets.calls == []
    assert len(notifications) == 1 and action["status"] == "notified"
    assert store.active_watch_conditions("account-a", "paper", "2026-10-07") == []


@pytest.mark.unit
def test_repeated_broker_failures_notify_at_threshold_once_then_success_resets(tmp_path, monkeypatch):
    import builtins

    original_import = builtins.__import__

    def deny_model_runtime(name, *args, **kwargs):
        if name.startswith(("tradingagents.graph", "tradingagents.agents", "tradingagents.llm_clients")):
            pytest.fail(f"watch pass imported retired model runtime: {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny_model_runtime)
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    markets = _MarketData()
    broker = _Broker(error=ConnectionError("vendor unavailable"))
    notifications = []
    cfg = _config()

    first = run_watch_pass(cfg, broker, markets, store, audit,
                           notify=notifications.append, now=NOW)
    second = run_watch_pass(cfg, broker, markets, store, audit,
                            notify=notifications.append, now=NOW + 1)
    third = run_watch_pass(cfg, broker, markets, store, audit,
                           notify=notifications.append, now=NOW + 2)

    assert [first.status, second.status, third.status] == ["failure"] * 3
    assert len(notifications) == 1
    state = store.watch_state("account-a", "paper")
    assert state["consecutive_failures"] == 3
    assert state["notified_failures"] == 2
    assert sum(event["type"] == "watch_failure_notified" for event in audit.events()) == 1

    broker.error = None
    broker.snapshots = [_snapshot()]
    recovered = run_watch_pass(cfg, broker, markets, store, audit,
                               notify=notifications.append, now=NOW + 3)

    assert recovered.status == "ok"
    assert store.watch_state("account-a", "paper")["consecutive_failures"] == 0
    assert len(notifications) == 1
    assert any(event["type"] == "watch_recovered" for event in audit.events())


@pytest.mark.unit
def test_repeated_market_data_failures_reach_notification_threshold(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _Broker([_snapshot(positions={"AAPL": 1},
                                position_avg_prices={"AAPL": 100})])

    class BrokenMarketData:
        def fetch(self, symbols, **kwargs):
            raise RuntimeError("provider unavailable")

    notifications = []
    outcomes = [run_watch_pass(_config(), broker, BrokenMarketData(), store, audit,
                               notify=notifications.append, now=NOW + index)
                for index in range(3)]

    assert [item.status for item in outcomes] == ["failure"] * 3
    state = store.watch_state("account-a", "paper")
    assert state["consecutive_failures"] == 3
    assert state["notified_failures"] == 2
    assert len(notifications) == 1
    assert sum(event["type"] == "watch_failure_notified" for event in audit.events()) == 1


@pytest.mark.unit
def test_successful_recovery_emits_one_recovery_event(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    store.record_watch_failure("account-a", "paper", NOW - 1, "market_data_failed")
    broker = _Broker([_snapshot(positions={"AAPL": 1},
                                position_avg_prices={"AAPL": 100})])

    result = run_watch_pass(_config(), broker, _MarketData({"AAPL": _mark(bid=100)}),
                            store, audit, now=NOW)

    assert result.status == "ok"
    assert store.watch_state("account-a", "paper")["consecutive_failures"] == 0
    assert sum(event["type"] == "watch_recovered" for event in audit.events()) == 1


@pytest.mark.unit
def test_stale_broker_snapshot_is_audited_and_cannot_trigger_daily_loss(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _Broker([_snapshot(day_pl=-500, observed_at=NOW - 61)])

    result = run_watch_pass(_config(), broker, _MarketData(), store, audit, now=NOW)

    assert result.status == "failure" and result.reason == "stale_broker_snapshot"
    assert not store.kill_switch().active
    assert broker.calls == 1
    assert any(event["type"] == "watch_skipped" and
               event["payload"].get("reason") == "stale_broker_snapshot"
               for event in audit.events())


@pytest.mark.unit
def test_failure_notification_retries_after_notifier_error(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _Broker(error=ConnectionError("vendor unavailable"))
    notification_calls = []

    def notify(message):
        notification_calls.append(message)
        if len(notification_calls) == 1:
            raise RuntimeError("telegram unavailable")

    cfg = _config()
    for offset in range(3):
        run_watch_pass(cfg, broker, _MarketData(), store, audit,
                       notify=notify, now=NOW + offset)

    state = store.watch_state("account-a", "paper")
    events = audit.events()
    assert len(notification_calls) == 2
    assert state["notified_failures"] == 2
    assert sum(event["type"] == "watch_notification_failed" for event in events) == 1
    assert sum(event["type"] == "watch_failure_notified" for event in events) == 1


@pytest.mark.unit
def test_snapshot_calls_obey_provider_timeout_and_release_shared_lock(tmp_path):
    class SlowSecondSnapshot(_Broker):
        def snapshot(self):
            self.calls += 1
            if self.calls == 2:
                time.sleep(0.2)
            return _snapshot()

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = SlowSecondSnapshot([_snapshot()])
    cfg = _config(watch={"enabled": True, "max_quote_age_seconds": 60,
                         "provider_timeout_seconds": 0.02,
                         "failure_notification_threshold": 2})
    started = time.monotonic()

    result = run_watch_pass(cfg, broker, _MarketData(), store, audit, now=NOW)

    assert result.status == "failure" and result.reason == "broker_snapshot_timeout"
    assert time.monotonic() - started < 0.15
    with store.execution_lock(timeout=0.05):
        pass


@pytest.mark.unit
def test_unidentified_broker_failures_use_a_stable_nonsecret_scope(tmp_path):
    class ScopedBroker(_Broker):
        account_key = None
        watch_scope_key = "credential:sha256:abc123"

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = ScopedBroker(error=ConnectionError("offline"))

    run_watch_pass(_config(), broker, _MarketData(), store, audit, now=NOW)

    assert store.watch_state("credential:sha256:abc123", "paper")["consecutive_failures"] == 1
    assert store.watch_state("unresolved:paper", "paper") is None


@pytest.mark.unit
def test_fresh_bid_breach_blocks_ticker_notifies_and_persists_for_session(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _Broker([_snapshot(positions={"AAPL": 10}, position_avg_prices={"AAPL": 100})])
    quote = _mark(bid=91.9)
    markets = _MarketData({"AAPL": quote})
    notifications = []

    result = run_watch_pass(_config(), broker, markets, store, audit,
                            notify=notifications.append, now=NOW)

    assert result.status == "blocked" and result.reason == "position_loss"
    condition = store.watch_condition("account-a", "paper", "ticker_loss:AAPL")
    assert condition["active"] and condition["session_date"] == "2026-10-07"
    action = store.watch_action_for("account-a", "paper", "2026-10-07", "AAPL", "block")
    assert action["status"] == "notified" and action["body"]["loss_pct"] == pytest.approx(-8.1)
    assert len(notifications) == 1
    event = next(event for event in audit.events() if event["type"] == "watch_position_triggered")
    assert event["payload"]["bid"] == 91.9
    assert event["payload"]["average_entry_price"] == 100

    # A later recovery quote does not clear the session block or notify twice.
    run_watch_pass(_config(), _Broker([_snapshot(positions={"AAPL": 10},
                                                   position_avg_prices={"AAPL": 100})]),
                   _MarketData({"AAPL": _mark(bid=95)}), store, audit,
                   notify=notifications.append, now=NOW + 30)
    assert store.active_watch_conditions("account-a", "paper", "2026-10-07", "AAPL")
    assert len(notifications) == 1

    buy = OrderIntent(
        intent_id="buy-after-watch", client_order_id="ta-buy-after-watch", run_id="r",
        ticker="AAPL", trade_date="2026-10-07", execution_date="2026-10-07",
        side=OrderSide.BUY, qty=1, limit_price=100, reference_price=100,
        rating="Buy", sizing_source="table", mode="paper",
    )
    sell = buy.model_copy(update={"intent_id": "sell-after-watch",
                                 "client_order_id": "ta-sell-after-watch",
                                 "side": OrderSide.SELL})
    snapshot = _snapshot(positions={"AAPL": 10}, position_avg_prices={"AAPL": 100})
    assert evaluate(buy, snapshot, _config(), store).reason == "watch_ticker_block"
    assert evaluate(sell, snapshot, _config(), store).ok


@pytest.mark.parametrize(("positions", "basis", "reason"), [
    ({"AAPL": 10}, {}, "average_entry_missing"),
    ({"AAPL": 1.5}, {"AAPL": 100}, "fractional_position"),
    ({"AAPL": -2}, {"AAPL": 100}, "short_position"),
])
@pytest.mark.unit
def test_incomplete_fractional_and_short_positions_are_skipped(tmp_path, positions, basis, reason):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _Broker([_snapshot(positions=positions, position_avg_prices=basis)])

    run_watch_pass(_config(), broker, _MarketData({"AAPL": _mark()}), store, audit, now=NOW)

    assert not store.watch_action_for("account-a", "paper", "2026-10-07", "AAPL", "block")
    assert any(event["type"] == "watch_position_skipped"
               and event["payload"]["reason"] == reason for event in audit.events())


@pytest.mark.unit
def test_stale_position_quote_is_audited_without_triggering_action(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _Broker([_snapshot(positions={"AAPL": 10}, position_avg_prices={"AAPL": 100})])

    run_watch_pass(_config(), broker, _MarketData({"AAPL": _mark(bid=50, observed_at=NOW - 61)}),
                   store, audit, now=NOW)

    assert not store.watch_condition("account-a", "paper", "ticker_loss:AAPL")
    assert any(event["type"] == "watch_position_skipped"
               and event["payload"]["reason"] == "stale_quote" for event in audit.events())


@pytest.mark.unit
def test_notify_only_action_does_not_persist_a_ticker_block(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    config = _config(watch={"enabled": True, "max_quote_age_seconds": 60,
                            "provider_timeout_seconds": 3, "failure_notification_threshold": 2,
                            "position_action": "notify"})
    broker = _Broker([_snapshot(positions={"AAPL": 10}, position_avg_prices={"AAPL": 100})])
    notifications = []

    run_watch_pass(config, broker, _MarketData({"AAPL": _mark()}), store, audit,
                   notify=notifications.append, now=NOW)

    action = store.watch_action_for("account-a", "paper", "2026-10-07", "AAPL", "notify")
    assert action["status"] == "notified" and len(notifications) == 1
    assert store.watch_condition("account-a", "paper", "ticker_loss:AAPL") is None


@pytest.mark.unit
def test_position_notification_retries_after_delivery_error_and_recovery(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _Broker([_snapshot(positions={"AAPL": 10}, position_avg_prices={"AAPL": 100})])
    notifications = []

    def notify(message):
        notifications.append(message)
        if len(notifications) == 1:
            raise RuntimeError("telegram unavailable")

    run_watch_pass(_config(), broker, _MarketData({"AAPL": _mark()}), store, audit,
                   notify=notify, now=NOW)
    assert store.watch_action_for("account-a", "paper", "2026-10-07", "AAPL", "block")["status"] \
        == "notification_failed"

    run_watch_pass(_config(), _Broker([_snapshot(positions={"AAPL": 10},
                                                  position_avg_prices={"AAPL": 100})]),
                   _MarketData({"AAPL": _mark(bid=95, observed_at=NOW + 29)}),
                   store, audit, notify=notify, now=NOW + 30)

    assert len(notifications) == 2
    assert store.watch_action_for("account-a", "paper", "2026-10-07", "AAPL", "block")["status"] \
        == "notified"
    assert store.active_watch_conditions("account-a", "paper", "2026-10-07", "AAPL")


@pytest.mark.unit
def test_position_alert_is_sent_after_shared_execution_lock_is_released(tmp_path):
    store = _LockCheckingStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _Broker([_snapshot(positions={"AAPL": 10}, position_avg_prices={"AAPL": 100})])
    notifications = []

    def notify(message):
        assert not store.lock_held
        notifications.append(message)

    result = run_watch_pass(_config(), broker, _MarketData({"AAPL": _mark()}), store, audit,
                            notify=notify, now=NOW)

    assert result.status == "blocked" and notifications


@pytest.mark.unit
def test_live_close_approval_alert_is_deferred_until_after_execution_lock(tmp_path):
    from contextlib import contextmanager

    from tests.test_post_fill_exit_execution import setup_exit

    store, broker, config, audit, _ = setup_exit(tmp_path, mode="live")
    held = {"value": False}
    original_lock = store.execution_lock

    @contextmanager
    def observed_lock(timeout=None):
        with original_lock(timeout=timeout):
            held["value"] = True
            try:
                yield
            finally:
                held["value"] = False

    store.execution_lock = observed_lock
    now = time.time()
    config = config.model_copy(update={"watch": WatchPolicy(
        enabled=True, max_quote_age_seconds=60, provider_timeout_seconds=3,
        failure_notification_threshold=2, position_action="close")})
    notifications = []

    def notify(message):
        assert not held["value"]
        notifications.append(message)

    run_watch_pass(config, broker, _MarketData({"AAPL": _mark(bid=91.9, observed_at=now - 1)}),
                   store, audit, notify=notify, approval=ApprovalPolicy(mode="auto"),
                   live_enabled=True)

    pending = store.list_by_state(IntentState.PENDING_APPROVAL)
    assert len(pending) == 1 and notifications


@pytest.mark.unit
def test_live_close_approval_alert_retries_after_delivery_failure(tmp_path):
    from zoneinfo import ZoneInfo

    from tests.test_post_fill_exit_execution import setup_exit

    store, broker, config, audit, _ = setup_exit(tmp_path, mode="live")
    now = time.time()
    config = config.model_copy(update={"watch": WatchPolicy(
        enabled=True, max_quote_age_seconds=60, provider_timeout_seconds=3,
        failure_notification_threshold=2, position_action="close")})
    notifications = []

    def notify(message):
        notifications.append(message)
        if len(notifications) == 1:
            raise RuntimeError("telegram unavailable")

    markets = _MarketData({"AAPL": _mark(bid=91.9, observed_at=now - 1)})
    run_watch_pass(config, broker, markets, store, audit, notify=notify,
                   approval=ApprovalPolicy(mode="auto"), live_enabled=True)

    store = ExecutionStore(tmp_path / "exit.db")
    audit = AuditLog(store)
    session_date = datetime.fromtimestamp(now, ZoneInfo(broker.session_timezone)).date().isoformat()
    action = store.watch_action_for(broker.account_key, "live", session_date, "AAPL", "close")
    assert action["status"] == "pending_approval"
    assert action["body"]["notification_status"] == "notification_failed"

    run_watch_pass(config, broker, markets, store, audit, notify=notify,
                   approval=ApprovalPolicy(mode="auto"), live_enabled=True)

    action = store.watch_action_for(broker.account_key, "live", session_date, "AAPL", "close")
    assert len(notifications) == 2
    assert action["status"] == "pending_approval"
    assert action["body"]["notification_status"] == "notified"


@pytest.mark.unit
def test_live_close_approval_alert_is_suppressed_after_intent_is_decided(tmp_path):
    from zoneinfo import ZoneInfo

    from tests.test_post_fill_exit_execution import setup_exit

    store, broker, config, audit, _ = setup_exit(tmp_path, mode="live")
    now = time.time()
    config = config.model_copy(update={"watch": WatchPolicy(
        enabled=True, max_quote_age_seconds=60, provider_timeout_seconds=3,
        failure_notification_threshold=2, position_action="close")})
    notifications = []

    def notify(message):
        notifications.append(message)
        if len(notifications) == 1:
            raise RuntimeError("telegram unavailable")

    markets = _MarketData({"AAPL": _mark(bid=91.9, observed_at=now - 1)})
    run_watch_pass(config, broker, markets, store, audit, notify=notify,
                   approval=ApprovalPolicy(mode="auto"), live_enabled=True)
    session_date = datetime.fromtimestamp(now, ZoneInfo(broker.session_timezone)).date().isoformat()
    action = store.watch_action_for(broker.account_key, "live", session_date, "AAPL", "close")

    assert store.decide(action["intent_id"], "approve", channel="cli", actor="operator")[0]
    run_watch_pass(config, broker, markets, store, audit, notify=notify,
                   approval=ApprovalPolicy(mode="auto"), live_enabled=True)

    action = store.watch_action_for(broker.account_key, "live", session_date, "AAPL", "close")
    assert len(notifications) == 1
    assert action["body"]["notification_status"] == "superseded"


@pytest.mark.unit
def test_slow_notification_heartbeat_prevents_second_daemon_from_reclaiming(tmp_path, monkeypatch):
    import threading

    import tradingagents.execution.watch as watch

    monkeypatch.setattr(watch, "_WATCH_NOTIFICATION_CLAIM_TTL", 0.1)
    monkeypatch.setattr(watch, "_WATCH_NOTIFICATION_HEARTBEAT", 0.01)
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    assert store.reserve_watch_action(
        "account-a", "paper", "2026-10-07", "AAPL", "notify", "slow-alert",
        {"loss_pct": -10, "bid": 90, "average_entry_price": 100},
    )
    started, release = threading.Event(), threading.Event()
    sent = []

    def slow_notifier(message):
        sent.append(("first", message))
        started.set()
        assert release.wait(2)

    sender = threading.Thread(
        target=watch._notify_pending_position_actions,
        args=(store, audit, "account-a", "paper", "2026-10-07", slow_notifier, time.time()),
    )
    sender.start()
    assert started.wait(2)
    time.sleep(0.25)
    watch._notify_pending_position_actions(
        store, audit, "account-a", "paper", "2026-10-07",
        lambda message: sent.append(("second", message)), time.time(),
    )
    release.set()
    sender.join(timeout=2)

    assert not sender.is_alive()
    assert [owner for owner, _ in sent] == ["first"]
    assert store.watch_action("slow-alert")["body"]["notification_status"] == "notified"


@pytest.mark.unit
def test_notification_recovery_uses_delivery_time_after_slow_broker_read(tmp_path, monkeypatch):
    import tradingagents.execution.watch as watch

    monkeypatch.setattr(watch, "_WATCH_NOTIFICATION_CLAIM_TTL", 0.1)
    store = ExecutionStore(tmp_path / "state.db")
    assert store.reserve_watch_action(
        "account-a", "paper", "2026-10-07", "AAPL", "notify", "old-sending-alert",
        {"loss_pct": -10, "bid": 90, "average_entry_price": 100},
    )
    assert store.claim_watch_notification(
        "old-sending-alert", now=NOW, recovery_after_seconds=0.1,
    )
    broker = _Broker([_snapshot(market_open=False, observed_at=NOW - 1)])
    original_snapshot = broker.snapshot

    def slow_snapshot():
        time.sleep(0.15)
        return original_snapshot()

    broker.snapshot = slow_snapshot
    notifications = []

    run_watch_pass(_config(), broker, _MarketData(), store, AuditLog(store),
                   notify=notifications.append, now=NOW)

    assert len(notifications) == 1
    assert store.watch_action("old-sending-alert")["body"]["notification_status"] == "notified"


@pytest.mark.unit
def test_each_alert_claim_uses_fresh_time_after_a_previous_slow_send(tmp_path, monkeypatch):
    import threading

    import tradingagents.execution.watch as watch

    monkeypatch.setattr(watch, "_WATCH_NOTIFICATION_CLAIM_TTL", 0.1)
    monkeypatch.setattr(watch, "_WATCH_NOTIFICATION_HEARTBEAT", 0.01)
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    for ticker, action_id in (("AAPL", "slow-first"), ("MSFT", "second-alert")):
        assert store.reserve_watch_action(
            "account-a", "paper", "2026-10-07", ticker, "notify", action_id,
            {"loss_pct": -10, "bid": 90, "average_entry_price": 100},
        )
    second_started, release_second = threading.Event(), threading.Event()
    sent = []

    def first_daemon(message):
        sent.append(("first", message))
        if "AAPL" in message:
            time.sleep(0.25)
        elif "MSFT" in message:
            second_started.set()
            assert release_second.wait(2)

    sender = threading.Thread(
        target=watch._notify_pending_position_actions,
        args=(store, audit, "account-a", "paper", "2026-10-07", first_daemon, time.time()),
    )
    sender.start()
    assert second_started.wait(2)
    watch._notify_pending_position_actions(
        store, audit, "account-a", "paper", "2026-10-07",
        lambda message: sent.append(("second", message)), time.time(),
    )
    release_second.set()
    sender.join(timeout=2)

    assert not sender.is_alive()
    assert [owner for owner, message in sent if "MSFT" in message] == ["first"]
    assert store.watch_action("second-alert")["body"]["notification_status"] == "notified"


@pytest.mark.unit
def test_restart_recovers_live_close_alert_if_intent_was_queued_before_notice_persisted(tmp_path):
    from zoneinfo import ZoneInfo

    from tests.test_post_fill_exit_execution import setup_exit
    from tradingagents.execution.watch import _close_intent

    store, broker, config, audit, _ = setup_exit(tmp_path, mode="live")
    now = time.time()
    session_date = datetime.fromtimestamp(now, ZoneInfo(broker.session_timezone)).date().isoformat()
    config = config.model_copy(update={"watch": WatchPolicy(
        enabled=True, max_quote_age_seconds=60, provider_timeout_seconds=3,
        failure_notification_threshold=2, position_action="close")})
    details = {
        "ticker": "AAPL", "quantity": 10, "bid": 91.9,
        "average_entry_price": 100.0, "loss_pct": -8.1,
        "threshold_pct": 8.0, "quote_at": now - 1, "quote_age_seconds": 1.0,
    }
    assert store.reserve_watch_action(broker.account_key, "live", session_date, "AAPL", "close",
                                     "interrupted-close", details)
    pending = _close_intent(
        broker.account_key, "live", session_date, "AAPL", 10, 91.9,
        instrument=broker.snapshot().position_instruments["AAPL"],
    ).model_copy(
        update={"state": IntentState.PENDING_APPROVAL, "approval_reason": "live_account",
                "expires_at": now + 3600, "nonce": "1234"})
    store.insert_intent(pending)
    notifications = []

    result = run_watch_pass(config, broker,
                            _MarketData({"AAPL": _mark(bid=91.9, observed_at=now - 1)}),
                            store, audit, notify=notifications.append,
                            approval=ApprovalPolicy(mode="auto"), live_enabled=True)

    action = store.watch_action("interrupted-close")
    assert len(notifications) == 1, (result, action, [event["type"] for event in audit.events()])
    assert "queued for approval (live_account)" in notifications[0]
    assert action["body"]["notification_status"] == "notified"


@pytest.mark.unit
def test_live_close_alert_recovers_when_pending_audit_write_fails(tmp_path):
    from zoneinfo import ZoneInfo

    from tests.test_post_fill_exit_execution import setup_exit

    store, broker, config, audit, _ = setup_exit(tmp_path, mode="live")
    now = time.time()
    config = config.model_copy(update={"watch": WatchPolicy(
        enabled=True, max_quote_age_seconds=60, provider_timeout_seconds=3,
        failure_notification_threshold=2, position_action="close")})
    original_append = audit.append

    def fail_pending_event(event_type, *args, **kwargs):
        if event_type == "pending":
            raise RuntimeError("audit temporarily unavailable")
        return original_append(event_type, *args, **kwargs)

    audit.append = fail_pending_event
    notifications = []

    run_watch_pass(config, broker, _MarketData({"AAPL": _mark(bid=91.9, observed_at=now - 1)}),
                   store, audit, notify=notifications.append,
                   approval=ApprovalPolicy(mode="auto"), live_enabled=True)

    session_date = datetime.fromtimestamp(now, ZoneInfo(broker.session_timezone)).date().isoformat()
    action = store.watch_action_for(broker.account_key, "live", session_date, "AAPL", "close")
    assert store.list_by_state(IntentState.PENDING_APPROVAL)
    assert action["status"] == "pending_approval"
    assert action["body"]["notification_status"] == "notified"
    assert len(notifications) == 1


@pytest.mark.unit
def test_close_action_uses_full_position_and_existing_post_fill_stop_coordinator(tmp_path):
    from tests.test_post_fill_exit_execution import setup_exit

    store, broker, config, audit, _ = setup_exit(tmp_path)
    now = time.time()
    watch = WatchPolicy(enabled=True, max_quote_age_seconds=60, provider_timeout_seconds=3,
                        failure_notification_threshold=2, position_action="close")
    config = config.model_copy(update={"watch": watch})
    markets = _MarketData({"AAPL": _mark(bid=91.9, observed_at=now - 1)})

    result = run_watch_pass(config, broker, markets, store, audit,
                            approval=ApprovalPolicy(mode="auto"), live_enabled=False)

    assert result.status == "blocked" and result.reason == "position_loss"
    close_orders = [order for order in broker.orders.values()
                    if order.side is not None and order.side.value == "sell"
                    and order.time_in_force == "ioc"]
    assert len(close_orders) == 1 and close_orders[0].qty == 10
    assert any(order.order_type == "stop" and order.status == "accepted"
               for order in broker.snapshot().open_orders)
    action = store.watch_action_for(broker.account_key, "paper",
                                    datetime.fromtimestamp(now, ZoneInfo(broker.session_timezone)).date().isoformat(),
                                    "AAPL", "close")
    assert action["status"] == "submitted"

    run_watch_pass(config, broker, markets, store, audit,
                   approval=ApprovalPolicy(mode="auto"), live_enabled=False)
    assert len([order for order in broker.orders.values()
                if order.time_in_force == "ioc" and order.side.value == "sell"]) == 1


@pytest.mark.unit
def test_live_close_remains_pending_for_human_approval(tmp_path):
    from tests.test_post_fill_exit_execution import setup_exit

    store, broker, config, audit, _ = setup_exit(tmp_path, mode="live")
    now = time.time()
    config = config.model_copy(update={"watch": WatchPolicy(
        enabled=True, max_quote_age_seconds=60, provider_timeout_seconds=3,
        failure_notification_threshold=2, position_action="close")})

    run_watch_pass(config, broker,
                   _MarketData({"AAPL": _mark(bid=91.9, observed_at=now - 1)}),
                   store, audit, approval=ApprovalPolicy(mode="auto"), live_enabled=True)

    pending = store.list_by_state(IntentState.PENDING_APPROVAL)
    assert len(pending) == 1 and pending[0].side.value == "sell" and pending[0].qty == 10
    assert not [order for order in broker.orders.values() if order.time_in_force == "ioc"]


@pytest.mark.unit
def test_close_action_cannot_bypass_daily_kill_switch(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = FakeBroker(cash=10000, equity=10000, positions={"AAPL": 10},
                        position_avg_prices={"AAPL": 100}, account_key="account-a")
    config = _config(watch={"enabled": True, "max_quote_age_seconds": 60,
                            "provider_timeout_seconds": 3, "failure_notification_threshold": 2,
                            "position_action": "close"})
    store.activate_kill_switch("operator stop", activated_by="operator")
    now = time.time()

    run_watch_pass(config, broker, _MarketData({"AAPL": _mark(bid=91.9, observed_at=now - 1)}),
                   store, audit)

    assert broker.orders == {}
    assert any(event["type"] == "watch_close_refused"
               and event["payload"]["reason"] == "kill_switch" for event in audit.events())


@pytest.mark.unit
def test_reserved_close_resumes_after_restart_with_fresh_quote(tmp_path):
    from zoneinfo import ZoneInfo

    from tradingagents.execution.watch import _watch_action_id

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = FakeBroker(cash=10000, equity=11000, positions={"AAPL": 10},
                        position_avg_prices={"AAPL": 100}, account_key="account-a")
    config = _config(watch={"enabled": True, "max_quote_age_seconds": 60,
                            "provider_timeout_seconds": 3, "failure_notification_threshold": 2,
                            "position_action": "close"})
    now = time.time()
    session_date = datetime.fromtimestamp(now, ZoneInfo(broker.session_timezone)).date().isoformat()
    action_id = _watch_action_id("account-a", "paper", session_date, "AAPL", "close")
    assert store.reserve_watch_action(
        "account-a", "paper", session_date, "AAPL", "close", action_id,
        {"ticker": "AAPL", "quantity": 10, "bid": 91.9, "loss_pct": -8.1},
    )

    result = run_watch_pass(config, broker,
                            _MarketData({"AAPL": _mark(bid=95, observed_at=now - 1)}),
                            store, audit, approval=ApprovalPolicy(mode="auto"))

    action = store.watch_action_for("account-a", "paper", session_date, "AAPL", "close")
    assert action["status"] == "submitted"
    assert len(broker.orders) == 1 and next(iter(broker.orders.values())).qty == 10
    assert result.status == "blocked" and result.reason == "position_loss"


@pytest.mark.unit
def test_spy_and_vix_conditions_block_buys_independently_until_each_clears(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    config = _config(watch={"enabled": True, "max_quote_age_seconds": 60,
                            "provider_timeout_seconds": 3, "failure_notification_threshold": 2,
                            "spy_drop_pct": 2, "vix_high": 30})
    buy = OrderIntent(
        intent_id="market-guard-buy", client_order_id="ta-market-guard-buy", run_id="r",
        ticker="AAPL", trade_date="2026-10-07", execution_date="2026-10-07",
        side=OrderSide.BUY, qty=1, limit_price=100, reference_price=100,
        rating="Buy", sizing_source="table", mode="paper",
    )
    fresh_spy = _mark("SPY", bid=97.9, previous_close=100)
    hot_vix = VixMarketMark(value=30.1, observed_at=NOW - 1)

    run_watch_pass(config, _Broker([_snapshot()]), _MarketData({"SPY": fresh_spy}, hot_vix),
                   store, audit, now=NOW)
    active = store.active_watch_conditions("account-a", "paper", "2026-10-07")
    assert {row["condition_key"] for row in active} == {"market:spy_drop", "market:vix_high"}
    assert evaluate(buy, _snapshot(), config, store).reason == "watch_market_block"

    recovered_spy = _mark("SPY", bid=99, previous_close=100)
    still_hot_vix = VixMarketMark(value=34, observed_at=NOW + 1)
    run_watch_pass(config, _Broker([_snapshot()]),
                   _MarketData({"SPY": recovered_spy}, still_hot_vix), store, audit, now=NOW + 2)
    active = store.active_watch_conditions("account-a", "paper", "2026-10-07")
    assert {row["condition_key"] for row in active} == {"market:vix_high"}
    assert evaluate(buy, _snapshot(observed_at=NOW + 2), config, store).reason == "watch_market_block"

    calm_vix = VixMarketMark(value=25, observed_at=NOW + 3)
    run_watch_pass(config, _Broker([_snapshot()]),
                   _MarketData({"SPY": recovered_spy.model_copy(update={"observed_at": NOW + 3})},
                               calm_vix), store, audit, now=NOW + 4)
    assert store.active_watch_conditions("account-a", "paper", "2026-10-07") == []
    assert evaluate(buy, _snapshot(observed_at=NOW + 4), config, store,
                    apply_evidence=False).ok
    transitions = [event for event in audit.events() if event["type"] == "watch_market_condition"]
    assert sum(event["payload"]["active"] for event in transitions) == 2
    assert sum(not event["payload"]["active"] for event in transitions) == 2


@pytest.mark.unit
def test_market_thresholds_are_strict_at_exact_boundary(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    config = _config(watch={"enabled": True, "max_quote_age_seconds": 60,
                            "provider_timeout_seconds": 3, "failure_notification_threshold": 2,
                            "spy_drop_pct": 2, "vix_high": 30})
    markets = _MarketData({"SPY": _mark("SPY", bid=98, previous_close=100)},
                          VixMarketMark(value=30, observed_at=NOW - 1))

    result = run_watch_pass(config, _Broker([_snapshot()]), markets,
                            store, audit, now=NOW)

    assert result.status == "ok"
    assert store.active_watch_conditions("account-a", "paper", "2026-10-07") == []


@pytest.mark.unit
def test_stale_position_quote_does_not_hide_another_fresh_breached_position(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    broker = _Broker([_snapshot(positions={"AAPL": 1, "MSFT": 1},
                                position_avg_prices={"AAPL": 100, "MSFT": 100})])
    config = _config(watch={"enabled": True, "max_loss_per_position_pct": 8,
                            "max_quote_age_seconds": 60, "provider_timeout_seconds": 3,
                            "failure_notification_threshold": 2})
    markets = _MarketData({
        "AAPL": _mark("AAPL", bid=80, observed_at=NOW - 120),
        "MSFT": _mark("MSFT", bid=90),
    }, errors={"AAPL": "stale"})

    result = run_watch_pass(config, broker, markets, store, audit, now=NOW)

    assert result.status == "blocked" and result.reason == "position_loss"
    skipped = [event["payload"] for event in audit.events()
               if event["type"] == "watch_position_skipped"]
    assert any(row["ticker"] == "AAPL" and row["reason"] == "stale_quote" for row in skipped)
    assert any(event["type"] == "watch_position_triggered"
               and event["payload"]["ticker"] == "MSFT" for event in audit.events())


@pytest.mark.unit
def test_vix_data_error_does_not_hide_fresh_spy_market_condition(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    config = _config(watch={"enabled": True, "max_quote_age_seconds": 60,
                            "provider_timeout_seconds": 3, "failure_notification_threshold": 2,
                            "spy_drop_pct": 2, "vix_high": 30})
    markets = _MarketData({"SPY": _mark("SPY", bid=97.9, previous_close=100)},
                          errors={"^VIX": "unavailable"})

    result = run_watch_pass(config, _Broker([_snapshot()]), markets,
                            store, audit, now=NOW)

    assert result.status == "blocked" and result.reason == "market_condition"
    active = store.active_watch_conditions("account-a", "paper", "2026-10-07")
    assert {row["condition_key"] for row in active} == {"market:spy_drop"}
    assert any(event["type"] == "watch_skipped"
               and event["payload"]["condition"] == "market:vix_high"
               and event["payload"]["reason"] == "vix_quote_unavailable"
               for event in audit.events())


@pytest.mark.parametrize(("quote_at", "reason"), [
    (NOW - 61, "stale_market_quote"),
    (NOW + 3, "future_market_quote"),
])
@pytest.mark.unit
def test_stale_or_future_spy_observation_cannot_clear_market_block(tmp_path, quote_at, reason):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    config = _config(watch={"enabled": True, "max_quote_age_seconds": 60,
                            "provider_timeout_seconds": 3, "failure_notification_threshold": 2,
                            "spy_drop_pct": 2})
    run_watch_pass(config, _Broker([_snapshot()]),
                   _MarketData({"SPY": _mark("SPY", bid=97.9, previous_close=100)}),
                   store, audit, now=NOW)
    stale_recovery = _mark("SPY", bid=100, observed_at=quote_at, previous_close=100)

    run_watch_pass(config, _Broker([_snapshot()]), _MarketData({"SPY": stale_recovery}),
                   store, audit, now=NOW + 1)

    assert store.active_watch_conditions("account-a", "paper", "2026-10-07")
    assert any(event["type"] == "watch_skipped"
               and event["payload"]["reason"] == reason
               for event in audit.events())


@pytest.mark.unit
def test_unconfigured_market_thresholds_create_no_conditions_or_requests(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    markets = _MarketData({"SPY": _mark("SPY", bid=80, previous_close=100)},
                          VixMarketMark(value=80, observed_at=NOW - 1))

    result = run_watch_pass(_config(), _Broker([_snapshot()]), markets,
                            store, audit, now=NOW)

    assert result.status == "ok"
    assert markets.calls == []
    assert store.active_watch_conditions("account-a", "paper", "2026-10-07") == []
