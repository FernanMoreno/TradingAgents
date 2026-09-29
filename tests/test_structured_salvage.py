"""Salvaging structured output from plain replies (spec 012)."""

import pytest
from langchain_core.messages import AIMessage
from pydantic import BaseModel

from tradingagents.agents.utils import structured as st


class _Decision(BaseModel):
    """A test decision."""

    rating: str
    size: int


def _render(model):
    return f"**Rating**: {model.rating}"


class _LLM:
    """Records calls; the structured runnable returns LangChain's include_raw shape."""

    def __init__(self, raw_text, plain_text="no json here", parsed=None, reject_raw=False):
        self.raw_text, self.plain_text, self.parsed = raw_text, plain_text, parsed
        self.reject_raw, self.calls, self.bound_with_raw = reject_raw, 0, None

    def with_structured_output(self, schema, include_raw=False, **kw):
        if include_raw and self.reject_raw:
            raise NotImplementedError("no include_raw")
        self.bound_with_raw = include_raw
        outer = self

        class Runnable:
            def invoke(self, prompt):
                outer.calls += 1
                if include_raw:
                    return {"raw": AIMessage(content=outer.raw_text), "parsed": outer.parsed,
                            "parsing_error": None}
                if outer.parsed is None:
                    raise ValueError("no tool call")
                return outer.parsed
        return Runnable()

    def invoke(self, prompt):
        self.calls += 1
        return AIMessage(content=self.plain_text)


def _run(llm):
    bound = st.bind_structured(llm, _Decision, "Trader")
    return st.invoke_structured_with_result(bound, llm, "prompt", _render, "Trader")


@pytest.mark.unit
def test_json_in_the_first_reply_is_used_without_a_retry():
    llm = _LLM('Here you go:\n```json\n{"rating": "Buy", "size": 5}\n```')
    text, model = _run(llm)
    assert model == _Decision(rating="Buy", size=5) and text == "**Rating**: Buy"
    assert llm.calls == 1


@pytest.mark.unit
def test_bare_json_object_in_prose_is_used():
    llm = _LLM('I decide {"rating": "Sell", "size": 2} after review.')
    assert _run(llm)[1] == _Decision(rating="Sell", size=2)


@pytest.mark.unit
@pytest.mark.parametrize("raw", ['{"rating": "Buy"}', '{"rating": "Buy", "size": "many"}', "no json"])
def test_invalid_or_partial_json_retries_as_today(raw):
    llm = _LLM(raw)
    text, model = _run(llm)
    assert model is None and text == "no json here" and llm.calls == 2


@pytest.mark.unit
def test_the_free_text_retry_is_salvaged_too():
    llm = _LLM("thinking...", plain_text='{"rating": "Hold", "size": 0}')
    text, model = _run(llm)
    assert model == _Decision(rating="Hold", size=0) and text == "**Rating**: Hold"
    assert llm.calls == 2


@pytest.mark.unit
def test_parsed_result_is_used_directly():
    llm = _LLM("", parsed=_Decision(rating="Buy", size=1))
    assert _run(llm)[1] == _Decision(rating="Buy", size=1) and llm.calls == 1


@pytest.mark.unit
def test_terminal_errors_are_not_retried():
    class Quota(RuntimeError):
        is_terminal_provider_error = True

    class Terminal(_LLM):
        def with_structured_output(self, schema, include_raw=False, **kw):
            class Runnable:
                def invoke(self, prompt):
                    raise Quota("quota")
            return Runnable()

    llm = Terminal("")
    with pytest.raises(Quota):
        _run(llm)
    assert llm.calls == 0


@pytest.mark.unit
def test_llm_without_include_raw_is_bound_as_before():
    llm = _LLM("", parsed=_Decision(rating="Buy", size=3), reject_raw=True)
    assert _run(llm)[1] == _Decision(rating="Buy", size=3)
    assert llm.bound_with_raw is False


@pytest.mark.unit
def test_legacy_runnables_returning_models_still_work():
    """Mocks and adapters that ignore include_raw return the model itself."""
    class Legacy(_LLM):
        def with_structured_output(self, schema, include_raw=False, **kw):
            outer = self

            class Runnable:
                def invoke(self, prompt):
                    outer.calls += 1
                    return _Decision(rating="Buy", size=4)
            return Runnable()

    assert _run(Legacy(""))[1] == _Decision(rating="Buy", size=4)


# --- fallback counts ------------------------------------------------------------------------


@pytest.mark.unit
def test_fallbacks_are_counted_per_agent_in_scope():
    with st.structured_fallback_scope() as counts:
        _run(_LLM("no json"))
        _run(_LLM("no json"))
        _run(_LLM('{"rating": "Buy", "size": 1}'))
    assert counts == {"Trader": 2}
    _run(_LLM("no json"))   # outside a scope nothing is recorded
    assert counts == {"Trader": 2}


@pytest.mark.unit
def test_runner_audits_fallback_counts(tmp_path):
    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.broker.fake import FakeBroker
    from tradingagents.execution.config import ExecutionConfig
    from tradingagents.execution.runner import run_ticker
    from tradingagents.execution.store import ExecutionStore

    class Graph:
        last_structured_fallbacks = {"Portfolio Manager": 1}

        def propagate(self, ticker, trade_date, portfolio=None):
            return {"final_decision_structured": None}, "Hold"

    config = ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 1e4, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": ["AAPL"], "sizing_mode": "table", "rating_weights": {"Buy": 1.0},
        "vote_runs": 1, "vote_quorum": 1})
    store = ExecutionStore(tmp_path / "s.db")
    audit = AuditLog(store)
    run_ticker(Graph(), "AAPL", "2026-09-28", config, FakeBroker(cash=1e4, equity=1e4), store, audit,
               run_id="r", reference_price=lambda t: 100.0)
    [event] = [e for e in audit.events() if e["type"] == "structured_fallbacks"]
    assert event["payload"] == {"ticker": "AAPL", "by_agent": {"Portfolio Manager": 1}}
