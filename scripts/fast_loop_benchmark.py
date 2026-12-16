"""Measure local quote-to-evaluation latency without a broker or order path."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.fast_loop import FastLoopEvaluator
from tradingagents.execution.mandate import AgentMandate
from tradingagents.execution.store import ExecutionStore


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration-seconds", type=float, default=60)
    parser.add_argument("--updates-per-second", type=int, default=100)
    parser.add_argument("--instruments", type=int, default=10)
    return parser.parse_args()


def _mandate(instruments: int) -> AgentMandate:
    now = datetime.now(timezone.utc)
    universe = []
    playbook = []
    for index in range(1, instruments + 1):
        isin = f"US{index:09d}{index % 10}"
        universe.append({"isin": isin, "exchange_id": "LSX", "currency": "EUR"})
        playbook.append({
            "isin": isin,
            "exchange_id": "LSX",
            "decision_id": f"benchmark-{index}",
            "side": "buy",
            "entry_low": 1000,
            "entry_high": 1100,
            "invalidation_price": 900,
            "stop_buffer": 1,
            "max_quantity": 1,
            "max_notional": 1000,
            "expires_at": now + timedelta(hours=1),
        })
    return AgentMandate.model_validate({
        "mandate_id": "mandate-fast-loop-benchmark",
        "environment": "paper",
        "account_scope": "paper:fast-loop-benchmark",
        "universe": universe,
        "tier": "stage",
        "max_orders_per_session": 0,
        "max_notional_per_session": 0,
        "valid_from": now - timedelta(seconds=1),
        "valid_until": now + timedelta(hours=1),
        "max_wait_seconds": 10,
        "max_session_minutes": 60,
        "playbook": playbook,
    })


async def _run(duration: float, rate: int, instruments: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="tr-fast-loop-benchmark-") as temporary:
        store = ExecutionStore(Path(temporary) / "benchmark.db")
        mandate = _mandate(instruments)
        store.save_agent_mandate(mandate)

        def unexpected_action(**_request):
            raise AssertionError("benchmark must never submit or stage an order")

        evaluator = FastLoopEvaluator(
            store=store,
            audit=AuditLog(store),
            mandate=mandate,
            action=unexpected_action,
        )
        stop = threading.Event()
        worker = asyncio.create_task(evaluator.run(stop))
        started = time.monotonic()
        interval = 1 / rate
        due = started
        frames = 0
        while time.monotonic() - started < duration:
            index = frames % instruments
            listing = mandate.universe[index]
            evaluator.on_quote({
                "isin": listing.isin,
                "exchange_id": listing.exchange_id,
                "currency": listing.currency,
                "bid": 99.9,
                "ask": 100.1,
                "last": 100,
                "observed_at": time.time(),
                "market_open": True,
            })
            frames += 1
            due += interval
            await asyncio.sleep(max(0, due - time.monotonic()))
        stop.set()
        await worker
        await evaluator.close()
        return {
            "duration_seconds": round(time.monotonic() - started, 3),
            "target_updates_per_second": rate,
            "instruments": instruments,
            "frames_received": frames,
            "counters": evaluator.counters,
            "latency_ms": evaluator.latency_summary(),
            "broker_or_model_calls": 0,
        }


def main() -> None:
    args = _arguments()
    if (args.duration_seconds <= 0 or args.updates_per_second <= 0
            or not 1 <= args.instruments <= 100):
        raise SystemExit("duration/rate must be positive; instruments must be 1..100")
    print(json.dumps(
        asyncio.run(_run(args.duration_seconds, args.updates_per_second, args.instruments)),
        sort_keys=True,
    ))


if __name__ == "__main__":
    main()
