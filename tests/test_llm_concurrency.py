"""LLM concurrency limit and transient 429 retries (spec 018)."""

import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

from tradingagents.llm_clients import concurrency
from tradingagents.llm_clients.concurrency import (
    call_with_limits,
    configure_limit,
    transient_retry_after,
)


class _Response:
    def __init__(self, status, headers):
        self.status_code = status
        self.headers = headers


class _HTTPError(Exception):
    def __init__(self, status=429, headers=None):
        super().__init__(f"HTTP {status}")
        self.status_code = status
        self.response = _Response(status, headers or {})


@pytest.fixture(autouse=True)
def fresh_limits(monkeypatch):
    monkeypatch.setattr(concurrency, "_semaphores", {})


# --- transient_retry_after ------------------------------------------------------------


@pytest.mark.unit
def test_short_numeric_retry_after_is_transient():
    assert transient_retry_after(_HTTPError(headers={"Retry-After": "2"})) == 2.0


@pytest.mark.unit
def test_http_date_retry_after_is_read():
    when = datetime.now(timezone.utc) + timedelta(seconds=5)
    wait = transient_retry_after(_HTTPError(headers={"retry-after": format_datetime(when, usegmt=True)}))
    assert wait is not None and 0 <= wait <= 6


@pytest.mark.unit
@pytest.mark.parametrize("headers", [{}, {"Retry-After": "3600"}, {"Retry-After": "soon"}])
def test_missing_long_or_bad_retry_after_is_terminal(headers):
    assert transient_retry_after(_HTTPError(headers=headers)) is None


@pytest.mark.unit
def test_non_429_is_never_transient():
    assert transient_retry_after(_HTTPError(status=500, headers={"Retry-After": "1"})) is None


@pytest.mark.unit
def test_the_cause_chain_is_inspected():
    try:
        try:
            raise _HTTPError(headers={"Retry-After": "1"})
        except _HTTPError as raw:
            raise RuntimeError("classified") from raw
    except RuntimeError as classified:
        assert transient_retry_after(classified) == 1.0


# --- call_with_limits -------------------------------------------------------------------


@pytest.mark.unit
def test_concurrent_calls_never_exceed_the_limit():
    configure_limit("p", 2)
    active, peak, lock = [0], [0], threading.Lock()

    def call():
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return "ok"

    threads = [threading.Thread(target=call_with_limits, args=("p", call)) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 2


@pytest.mark.unit
def test_transient_429_is_retried_and_succeeds():
    attempts, sleeps = [], []

    def call():
        attempts.append(1)
        if len(attempts) == 1:
            raise _HTTPError(headers={"Retry-After": "1"})
        return "ok"

    assert call_with_limits("p", call, sleep=sleeps.append) == "ok"
    assert len(attempts) == 2 and len(sleeps) == 1 and 1.0 <= sleeps[0] < 2.0


@pytest.mark.unit
def test_terminal_429_is_raised_on_the_first_attempt():
    attempts = []

    def call():
        attempts.append(1)
        raise _HTTPError()

    with pytest.raises(_HTTPError):
        call_with_limits("p", call, sleep=lambda s: None)
    assert len(attempts) == 1


@pytest.mark.unit
def test_retries_are_bounded():
    attempts = []

    def call():
        attempts.append(1)
        raise _HTTPError(headers={"Retry-After": "1"})

    with pytest.raises(_HTTPError):
        call_with_limits("p", call, retries=3, sleep=lambda s: None)
    assert len(attempts) == 4


@pytest.mark.unit
def test_sleeping_retry_does_not_hold_a_slot():
    configure_limit("p", 1)
    other_ran = threading.Event()

    def sleep(_seconds):
        worker = threading.Thread(target=call_with_limits, args=("p", other_ran.set))
        worker.start()
        worker.join(timeout=1)

    attempts = []

    def call():
        attempts.append(1)
        if len(attempts) == 1:
            raise _HTTPError(headers={"Retry-After": "1"})
        return "ok"

    assert call_with_limits("p", call, sleep=sleep) == "ok"
    assert other_ran.is_set()


# --- OpenCode Go client -------------------------------------------------------------------


def _go_chat():
    from tradingagents.llm_clients.opencode_go_client import OpenCodeGoChatOpenAI

    return OpenCodeGoChatOpenAI(model="glm-5.3-flash", api_key="test-key",
                                base_url="https://opencode.ai/zen/go/v1", max_retries=0)


@pytest.mark.unit
def test_go_client_retries_a_transient_429(monkeypatch):
    from tradingagents.llm_clients.openai_client import NormalizedChatOpenAI

    attempts = []

    def fake_invoke(self, input, config=None, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise _HTTPError(headers={"Retry-After": "1"})
        return "answer"

    monkeypatch.setattr(NormalizedChatOpenAI, "invoke", fake_invoke)
    monkeypatch.setattr(concurrency.time, "sleep", lambda s: None)
    assert _go_chat().invoke("hi") == "answer"
    assert len(attempts) == 2


@pytest.mark.unit
def test_go_client_keeps_quota_errors_terminal(monkeypatch):
    from tradingagents.llm_clients.openai_client import NormalizedChatOpenAI
    from tradingagents.llm_clients.opencode_go_client import OpenCodeGoQuotaError

    attempts = []

    def fake_invoke(self, input, config=None, **kwargs):
        attempts.append(1)
        raise _HTTPError()

    monkeypatch.setattr(NormalizedChatOpenAI, "invoke", fake_invoke)
    with pytest.raises(OpenCodeGoQuotaError):
        _go_chat().invoke("hi")
    assert len(attempts) == 1


@pytest.mark.unit
def test_go_client_gives_up_as_quota_error_after_retries(monkeypatch):
    from tradingagents.llm_clients.openai_client import NormalizedChatOpenAI
    from tradingagents.llm_clients.opencode_go_client import OpenCodeGoQuotaError

    def fake_invoke(self, input, config=None, **kwargs):
        raise _HTTPError(headers={"Retry-After": "1"})

    monkeypatch.setattr(NormalizedChatOpenAI, "invoke", fake_invoke)
    monkeypatch.setattr(concurrency.time, "sleep", lambda s: None)
    with pytest.raises(OpenCodeGoQuotaError):
        _go_chat().invoke("hi")


# --- configuration ------------------------------------------------------------------------


@pytest.mark.unit
def test_config_limit_reaches_the_opencode_go_semaphore(monkeypatch):
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    graph = TradingAgentsGraph.__new__(TradingAgentsGraph)
    graph.config = {"llm_provider": "opencode_go", "llm_max_concurrency": 3,
                    "opencode_go_session_id": "s"}
    graph._get_provider_kwargs()
    assert concurrency.provider_slot("opencode_go")._initial_value == 3


@pytest.mark.unit
def test_default_limit_is_four_and_env_overrides(monkeypatch):
    import importlib

    from tradingagents import default_config

    assert default_config.DEFAULT_CONFIG["llm_max_concurrency"] == 4
    monkeypatch.setenv("TRADINGAGENTS_LLM_MAX_CONCURRENCY", "2")
    try:
        assert importlib.reload(default_config).DEFAULT_CONFIG["llm_max_concurrency"] == 2
    finally:
        monkeypatch.delenv("TRADINGAGENTS_LLM_MAX_CONCURRENCY")
        importlib.reload(default_config)
