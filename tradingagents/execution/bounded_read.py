"""Run an injected read-only call without blocking its caller past a deadline."""

from __future__ import annotations

import math
import threading


def bounded_read(call, timeout_seconds: float, in_flight: threading.Lock):
    """Run one read in a daemon thread and return or time out within its budget.

    Python cannot stop an arbitrary blocked client call. A timed-out call keeps
    its per-client lock until it exits, preventing retries from stacking calls
    on the same injected client. Broker adapters with their own asynchronous
    timeout and cancellation support should use that boundary directly.
    """
    if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
        raise ValueError("timeout must be finite and positive")
    if not in_flight.acquire(blocking=False):
        raise TimeoutError("previous read is still in flight")
    result = []
    completed = threading.Event()

    def run():
        try:
            try:
                result.append((True, call()))
            except BaseException as exc:
                result.append((False, exc))
        finally:
            in_flight.release()
            completed.set()

    worker = threading.Thread(target=run, daemon=True)
    try:
        worker.start()
    except BaseException:
        in_flight.release()
        raise
    if not completed.wait(timeout_seconds):
        raise TimeoutError("read exceeded its configured deadline")
    succeeded, value = result[0]
    if not succeeded:
        raise value
    return value
