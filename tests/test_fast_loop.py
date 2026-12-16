import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.fast_loop import FastLoopDaemon, FastLoopEvaluator
from tradingagents.execution.mandate import AgentMandate
from tradingagents.execution.store import ExecutionStore

_ISIN = "US0378331005"


def _mandate(now=None):
    now = now or datetime.now(timezone.utc)
    return AgentMandate.model_validate({
        "mandate_id": "mandate-fast-loop",
        "environment": "paper",
        "account_scope": "paper:fast-loop-fixture",
        "universe": [{"isin": _ISIN, "exchange_id": "LSX", "currency": "EUR"}],
        "tier": "stage",
        "max_orders_per_session": 2,
        "max_notional_per_session": 500,
        "valid_from": now - timedelta(minutes=1),
        "valid_until": now + timedelta(hours=1),
        "max_wait_seconds": 10,
        "max_session_minutes": 10,
        "playbook": [{
            "isin": _ISIN,
            "exchange_id": "LSX",
            "decision_id": "decision-fast-loop",
            "side": "buy",
            "entry_low": 99,
            "entry_high": 101,
            "invalidation_price": 95,
            "stop_buffer": 1,
            "max_quantity": 4,
            "max_notional": 300,
            "expires_at": now + timedelta(minutes=30),
        }],
    })


def _quote(*, bid=99.9, ask=100.1, observed_at=None, market_open=True):
    return {
        "isin": _ISIN,
        "exchange_id": "LSX",
        "currency": "EUR",
        "bid": bid,
        "ask": ask,
        "last": (bid + ask) / 2,
        "observed_at": observed_at or datetime.now(timezone.utc),
        "market_open": market_open,
    }


def _evaluator(tmp_path, action, **kwargs):
    store = ExecutionStore(tmp_path / "fast-loop.db")
    mandate = _mandate()
    store.save_agent_mandate(mandate)
    evaluator = FastLoopEvaluator(
        store=store,
        audit=AuditLog(store),
        mandate=mandate,
        action=action,
        **kwargs,
    )
    return evaluator, store


def test_quote_burst_coalesces_to_one_gated_activation(tmp_path):
    calls = []

    def stage(**request):
        request["dispatch_check"]()
        calls.append(request)
        return {"state": "pending_approval", "intent_id": "intent-fast"}

    evaluator, _store = _evaluator(tmp_path, stage)

    async def scenario():
        base = time.time()
        for index in range(1000):
            evaluator.on_quote(_quote(observed_at=base + index / 100_000))
        assert evaluator.pending_listing_count == 1
        await evaluator.evaluate_latest(force=True, wait_actions=True)

    asyncio.run(scenario())

    assert len(calls) == 1
    assert calls[0]["quantity"] == 2
    assert calls[0]["client_request_id"].startswith("fast-")
    assert evaluator.counters["coalesced"] == 999
    assert evaluator.counters["staged"] == 1
    assert evaluator.latency_summary()["receipt_to_stage"]["samples"] == 1


def test_gap_and_recovery_latch_invalidation_before_quote_coalescing(tmp_path):
    calls = []
    evaluator, store = _evaluator(tmp_path, lambda **request: calls.append(request))

    async def scenario():
        base = time.time()
        evaluator.on_quote(_quote(observed_at=base))
        evaluator.on_quote(_quote(bid=94, ask=94.2, observed_at=base + 0.1))
        evaluator.on_quote(_quote(observed_at=base + 0.2))
        await evaluator.evaluate_latest(force=True, wait_actions=True)

    asyncio.run(scenario())

    events = store.list_review_events(
        "paper:fast-loop-fixture", "paper", now=time.time(),
    )
    assert calls == []
    assert len(events) == 1
    assert events[0]["reason"] == "fast_loop_playbook_invalidation"
    assert evaluator.counters["invalidated"] == 1


def test_blocked_submission_does_not_block_quote_ingestion(tmp_path):
    started, release = threading.Event(), threading.Event()

    def blocked_stage(**request):
        started.set()
        release.wait(timeout=2)
        request["dispatch_check"]()
        return {"state": "pending_approval"}

    evaluator, _store = _evaluator(tmp_path, blocked_stage)

    async def scenario():
        evaluator.on_quote(_quote())
        await evaluator.evaluate_latest(force=True)
        assert await asyncio.to_thread(started.wait, 1)
        for index in range(1000):
            evaluator.on_quote(_quote(observed_at=time.time() + index / 100_000))
        invalidation_at = time.time() + 0.02
        evaluator.on_quote(_quote(bid=94, ask=94.2, observed_at=invalidation_at))
        evaluator.on_quote(_quote(observed_at=invalidation_at + 0.001))
        assert evaluator.pending_listing_count == 1
        release.set()
        await evaluator.close()

    asyncio.run(scenario())
    assert evaluator.counters["received"] == 1003
    assert evaluator.counters["coalesced"] == 1002
    assert evaluator.counters["action_errors"] == 1


def test_stale_stream_kill_switch_and_closed_market_block_entries(tmp_path):
    calls = []
    health = {"connected": True}
    evaluator, store = _evaluator(
        tmp_path, lambda **request: calls.append(request),
        stream_healthy=lambda: health["connected"],
    )

    async def scenario():
        evaluator.on_quote(_quote(market_open=False))
        await evaluator.evaluate_latest(force=True)
        store.activate_kill_switch("fixture", activated_by="test")
        evaluator.on_quote(_quote())
        await evaluator.evaluate_latest(force=True)
        assert calls == []
        store.deactivate_kill_switch()
        health["connected"] = False
        evaluator.on_quote(_quote())
        await evaluator.evaluate_latest(force=True)
        assert calls == []

    asyncio.run(scenario())


def test_stale_quote_and_incomplete_protection_block_entries(tmp_path):
    calls = []
    evaluator, store = _evaluator(
        tmp_path, lambda **request: calls.append(request), stale_seconds=0.001,
    )

    async def scenario():
        evaluator.on_quote(_quote())
        time.sleep(0.01)
        await evaluator.evaluate_latest(force=True)
        store.set_protection_block(
            "paper:fast-loop-fixture", "paper", "fixture protection gap",
        )
        evaluator.on_quote(_quote())
        await evaluator.evaluate_latest(force=True)
        assert calls == []

    asyncio.run(scenario())


def test_fenced_fast_loop_lease_allows_only_one_daemon(tmp_path):
    store = ExecutionStore(tmp_path / "fast-loop-lease.db")
    mandate = _mandate()
    store.save_agent_mandate(mandate)
    broker = SimpleNamespace(
        _client_factory=lambda: None,
        snapshot=lambda: SimpleNamespace(
            account_key=mandate.account_scope, account_mode=mandate.environment,
        ),
    )
    kwargs = {
        "broker": broker,
        "config": object(),
        "store": store,
        "audit": AuditLog(store),
    }
    first = FastLoopDaemon(**kwargs)
    try:
        try:
            FastLoopDaemon(**kwargs)
        except RuntimeError as exc:
            assert "lease is already held" in str(exc)
        else:
            raise AssertionError("a second daemon acquired the same account lease")
    finally:
        first.close()

    replacement = FastLoopDaemon(**kwargs)
    replacement.close()


def test_execution_lock_reports_contention_after_release(tmp_path):
    store = ExecutionStore(tmp_path / "fast-loop-lock.db")
    held, release = threading.Event(), threading.Event()
    waits = []

    def hold_lock():
        with store.execution_lock():
            held.set()
            release.wait(timeout=2)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert held.wait(1)

    def acquire_lock():
        with store.execution_lock(on_wait=waits.append):
            pass

    waiter = threading.Thread(target=acquire_lock)
    waiter.start()
    time.sleep(0.1)
    release.set()
    holder.join(timeout=1)
    waiter.join(timeout=1)

    assert not holder.is_alive()
    assert not waiter.is_alive()
    assert len(waits) == 1
    assert waits[0] >= 0.05
