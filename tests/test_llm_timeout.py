"""Bounded LLM calls with one retry on timeout (spec 025)."""

import httpx
import openai
import pytest

from tradingagents.llm_clients import concurrency
from tradingagents.llm_clients.concurrency import call_with_limits, is_timeout


def _graph(**config):
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    graph = TradingAgentsGraph.__new__(TradingAgentsGraph)
    graph.config = {"llm_provider": "opencode_go", "opencode_go_session_id": "s", **config}
    return graph


@pytest.fixture(autouse=True)
def fresh_limits(monkeypatch):
    monkeypatch.setattr(concurrency, "_semaphores", {})


# --- reproduction: the timeout never reached the client ------------------------------------------


@pytest.mark.unit
def test_provider_kwargs_carry_the_configured_timeout():
    assert _graph(llm_timeout=300.0)._get_provider_kwargs()["timeout"] == 300.0


@pytest.mark.unit
def test_default_timeout_is_900_seconds_and_env_overrides(monkeypatch):
    import importlib

    from tradingagents import default_config

    assert default_config.DEFAULT_CONFIG["llm_timeout"] == 900.0
    monkeypatch.setenv("TRADINGAGENTS_LLM_TIMEOUT", "120")
    try:
        assert importlib.reload(default_config).DEFAULT_CONFIG["llm_timeout"] == 120.0
    finally:
        monkeypatch.delenv("TRADINGAGENTS_LLM_TIMEOUT")
        importlib.reload(default_config)


@pytest.mark.unit
def test_go_client_receives_the_timeout(monkeypatch):
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "k")
    from tradingagents.llm_clients import create_llm_client

    kwargs = _graph(llm_timeout=300.0)._get_provider_kwargs()
    llm = create_llm_client(provider="opencode_go", model="glm-5.3-flash", **kwargs).get_llm()
    assert llm.request_timeout == 300.0


# --- timeout detection and retry -------------------------------------------------------------------


def _openai_timeout():
    return openai.APITimeoutError(request=httpx.Request("POST", "https://opencode.ai/zen/go/v1"))


@pytest.mark.unit
@pytest.mark.parametrize("make", [_openai_timeout, lambda: httpx.ReadTimeout("slow"),
                                  lambda: TimeoutError("t")])
def test_timeouts_are_recognised_through_the_cause_chain(make):
    assert is_timeout(make())
    try:
        raise RuntimeError("wrapped") from make()
    except RuntimeError as wrapped:
        assert is_timeout(wrapped)


@pytest.mark.unit
def test_quota_errors_are_not_timeouts():
    class Quota(Exception):
        status_code = 429

    assert not is_timeout(Quota())


@pytest.mark.unit
def test_a_timed_out_call_is_retried_once():
    attempts = []

    def call():
        attempts.append(1)
        if len(attempts) == 1:
            raise _openai_timeout()
        return "ok"

    assert call_with_limits("p", call, sleep=lambda s: None) == "ok"
    assert len(attempts) == 2


@pytest.mark.unit
def test_two_timeouts_in_a_row_raise():
    attempts = []

    def call():
        attempts.append(1)
        raise _openai_timeout()

    with pytest.raises(openai.APITimeoutError):
        call_with_limits("p", call, sleep=lambda s: None)
    assert len(attempts) == 2
