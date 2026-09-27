"""Per-provider cap on concurrent LLM calls, with retries for short rate limits.

Concurrent tickers can fire many calls at once. A bounded semaphore per
provider keeps that below what the provider tolerates. A 429 is retried only
when the provider asks for a short wait (``Retry-After`` of at most 30 s);
anything else, including usage-window limits, stays a terminal error so no
requests are spent against an exhausted quota.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import TypeVar

T = TypeVar("T")

DEFAULT_LIMIT = 4
MAX_TRANSIENT_WAIT = 30.0

_semaphores: dict[str, threading.BoundedSemaphore] = {}
_lock = threading.Lock()


def configure_limit(provider: str, limit: int) -> None:
    """Set the provider's cap; calls already holding a slot keep theirs."""
    limit = max(1, int(limit))
    with _lock:
        current = _semaphores.get(provider)
        if current is None or current._initial_value != limit:
            _semaphores[provider] = threading.BoundedSemaphore(limit)


def provider_slot(provider: str) -> threading.BoundedSemaphore:
    with _lock:
        if provider not in _semaphores:
            _semaphores[provider] = threading.BoundedSemaphore(DEFAULT_LIMIT)
        return _semaphores[provider]


def _parse_retry_after(value) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _status_and_headers(error: BaseException):
    status = getattr(error, "status_code", None)
    response = getattr(error, "response", None)
    if not isinstance(status, int):
        status = getattr(response, "status_code", None)
    headers = getattr(response, "headers", None) or {}
    return status, headers


def transient_retry_after(error: BaseException, max_wait: float = MAX_TRANSIENT_WAIT) -> float | None:
    """Seconds to wait when ``error`` (or its cause) is a short 429, else None."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        status, headers = _status_and_headers(error)
        if status == 429:
            raw = next((v for k, v in dict(headers).items() if str(k).lower() == "retry-after"), None)
            wait = _parse_retry_after(raw)
            return wait if wait is not None and wait <= max_wait else None
        error = error.__cause__
    return None


def is_timeout(error: BaseException) -> bool:
    """True when ``error`` or its cause is a request timeout (a stalled response)."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, TimeoutError) or type(error).__name__ in {
                "APITimeoutError", "ReadTimeout", "WriteTimeout", "ConnectTimeout",
                "PoolTimeout", "TimeoutException"}:
            return True
        error = error.__cause__
    return False


def call_with_limits(provider: str, call: Callable[[], T], *, retries: int = 3,
                     sleep: Callable[[float], None] | None = None) -> T:
    """Run ``call`` inside the provider's slot, retrying short 429s up to ``retries`` times.

    A timed-out call (a stalled response) is retried once. Waits happen outside
    the slot so a backing-off call never blocks others.
    """
    pause = sleep or time.sleep
    attempt = 0
    timeout_retried = False
    while True:
        with provider_slot(provider):
            try:
                return call()
            except Exception as error:
                if is_timeout(error) and not timeout_retried:
                    timeout_retried = True
                    wait = None
                else:
                    wait = transient_retry_after(error)
                    if wait is None or attempt >= retries:
                        raise
        if wait is None:
            continue  # timeout: retry at once, outside the slot we just released
        attempt += 1
        pause(wait + random.uniform(0, 0.5))
