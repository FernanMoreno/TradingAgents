"""Shared helpers for invoking an agent with structured output and a graceful fallback.

The Portfolio Manager, Trader, and Research Manager all follow the same
canonical pattern:

1. At agent creation, wrap the LLM with ``with_structured_output(Schema)``
   so the model returns a typed Pydantic instance. If the provider does
   not support structured output (rare; mostly older Ollama models), the
   wrap is skipped and the agent uses free-text generation instead.
2. At invocation, run the structured call and render the result back to
   markdown. If a non-terminal structured call fails (for example, malformed
   JSON from a weak model), fall back to a plain ``llm.invoke``. Provider
   errors explicitly marked terminal stop instead, so a quota or
   authentication error is never retried as free text.

Centralising the pattern here keeps the agent factories small and ensures
all three agents log the same warnings when fallback fires.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

# Schema-only structured output binds exactly one tool (the schema itself), so a
# model that reaches for a search tool emits an unknown tool call and the whole
# structured attempt is discarded for a free-text retry. Agents on this path
# state the constraint explicitly rather than relying on the binding alone
# (#1130).
NO_EXTERNAL_TOOLS = (
    "Use only the evidence provided in this prompt. Do not call external tools "
    "or search the web; if something is missing, say so explicitly."
)


_fallbacks: ContextVar[dict | None] = ContextVar("tradingagents_structured_fallbacks", default=None)

_FENCED = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


@contextmanager
def structured_fallback_scope():
    """Count free-text fallbacks per agent inside the block (names and counts only)."""
    counts: dict[str, int] = {}
    token = _fallbacks.set(counts)
    try:
        yield counts
    finally:
        _fallbacks.reset(token)


def _record_fallback(agent_name: str) -> None:
    counts = _fallbacks.get()
    if counts is not None:
        counts[agent_name] = counts.get(agent_name, 0) + 1


def salvage(schema: type[T] | None, reply: Any) -> T | None:
    """A ``schema`` instance from JSON found in a plain reply, or None.

    Tries the whole text, fenced ```json blocks, then the widest ``{...}`` span.
    Only a candidate that validates against the schema counts: missing or
    malformed fields are never filled in.
    """
    if not (isinstance(schema, type) and issubclass(schema, BaseModel)) or reply is None:
        return None
    text = getattr(reply, "content", reply)
    if not isinstance(text, str):
        return None
    candidates = [text.strip(), *_FENCED.findall(text)]
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            return schema.model_validate_json(candidate)
        except (ValidationError, ValueError):
            continue
    return None


class StructuredCall:
    """A structured-output runnable that can recover a model from the raw reply.

    With ``raw`` the runnable returns LangChain's ``include_raw`` dict; when the
    model answered in text instead of calling the schema tool, JSON in that text
    is validated against the schema before the call is treated as a miss.
    """

    def __init__(self, runnable: Any, schema: type[BaseModel], raw: bool):
        self.runnable, self.schema, self.raw = runnable, schema, raw

    def invoke(self, prompt: Any) -> Any:
        out = self.runnable.invoke(prompt)
        if not self.raw or not isinstance(out, dict) or "raw" not in out:
            return out
        parsed = out.get("parsed") or salvage(self.schema, out.get("raw"))
        if parsed is None:
            raise ValueError(f"structured output unparseable: {out.get('parsing_error')}")
        return parsed


def bind_structured(llm: Any, schema: type[T], agent_name: str) -> Any | None:
    """Bind ``schema`` as structured output, or return ``None`` if unsupported.

    Asks for the raw reply too (``include_raw``) so a plain-text answer holding
    valid JSON is not thrown away; adapters without ``include_raw`` bind as
    before. Logs a warning when binding fails so the user understands the agent
    will use free-text generation for every call instead of one-shot fallback.
    """
    try:
        try:
            return StructuredCall(llm.with_structured_output(schema, include_raw=True), schema, True)
        except (NotImplementedError, TypeError):
            return StructuredCall(llm.with_structured_output(schema), schema, False)
    except (NotImplementedError, AttributeError) as exc:
        logger.warning(
            "%s: provider does not support with_structured_output (%s); "
            "falling back to free-text generation",
            agent_name, exc,
        )
        return None


def invoke_structured_or_freetext(
    structured_llm: Any | None,
    plain_llm: Any,
    prompt: Any,
    render: Callable[[T], str],
    agent_name: str,
) -> str:
    """Run the structured call and render to markdown; fall back to free-text on any failure.

    ``prompt`` is whatever the underlying LLM accepts (a string for chat
    invocations, a list of message dicts for chat models that take that
    shape). The same value is forwarded to the free-text path so the
    fallback sees the same input the structured call did.
    """
    return invoke_structured_with_result(structured_llm, plain_llm, prompt, render, agent_name)[0]


def invoke_structured_with_result(
    structured_llm: Any | None,
    plain_llm: Any,
    prompt: Any,
    render: Callable[[T], str],
    agent_name: str,
) -> tuple[str, T | None]:
    """Like ``invoke_structured_or_freetext``, also returning the parsed model.

    The model is ``None`` whenever the free-text fallback produced the text, so
    callers that act on the decision never have to parse rendered markdown.
    """
    if structured_llm is not None:
        try:
            result = structured_llm.invoke(prompt)
            if result is None:
                # A thinking model can answer in plain text instead of calling
                # the tool, leaving the parser with nothing to return. Treat it
                # as a structured miss and fall back, with a clear reason.
                raise ValueError("structured output returned no parsed result")
            return render(result), result
        except Exception as exc:
            if getattr(exc, "is_terminal_provider_error", False):
                raise
            logger.warning(
                "%s: structured-output invocation failed (%s); retrying once as free text",
                agent_name, exc,
            )
            _record_fallback(agent_name)

    response = plain_llm.invoke(prompt)
    # The retry may still carry the decision as JSON; keep it structured if so.
    schema = structured_llm.schema if isinstance(structured_llm, StructuredCall) else None
    model = salvage(schema, response)
    if model is not None:
        return render(model), model
    return response.content, None
