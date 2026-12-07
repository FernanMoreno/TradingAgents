"""Wall time and token counts of every LLM call, attributed to its graph node.

Only numbers and node names are kept, never prompt or response text, so the
result is safe to write to the execution audit.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler


def _usage(response) -> tuple[int | None, int | None]:
    try:
        message = response.generations[0][0].message
        usage = getattr(message, "usage_metadata", None) or {}
        if usage:
            return usage.get("input_tokens"), usage.get("output_tokens")
        response_metadata = getattr(message, "response_metadata", None) or {}
        provider_usage = response_metadata.get("opencode_go_usage")
        if isinstance(provider_usage, dict):
            input_tokens = provider_usage.get("input_tokens")
            output_tokens = provider_usage.get("output_tokens")
            valid_input = input_tokens if type(input_tokens) is int and input_tokens >= 0 else None
            valid_output = output_tokens if type(output_tokens) is int and output_tokens >= 0 else None
            if valid_input is not None or valid_output is not None:
                return valid_input, valid_output
    except (AttributeError, IndexError):
        pass
    token_usage = (getattr(response, "llm_output", None) or {}).get("token_usage") or {}
    return token_usage.get("prompt_tokens"), token_usage.get("completion_tokens")


class NodeTimingCallback(BaseCallbackHandler):
    """Collects one record per LLM call: node, seconds, input and output tokens."""

    def __init__(self):
        self._open: dict[Any, tuple[float, str | None]] = {}
        self._lock = threading.Lock()
        self.calls: list[dict] = []

    def _start(self, run_id, metadata):
        with self._lock:
            self._open[run_id] = (time.perf_counter(), (metadata or {}).get("langgraph_node"))

    def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kwargs):
        self._start(run_id, metadata)

    def on_llm_start(self, serialized, prompts, *, run_id, metadata=None, **kwargs):
        self._start(run_id, metadata)

    def _finish(self, run_id, **fields):
        with self._lock:
            opened = self._open.pop(run_id, None)
            if opened is None:
                return
            started, node = opened
            self.calls.append({"node": node, "seconds": round(time.perf_counter() - started, 3),
                               **fields})

    def on_llm_end(self, response, *, run_id, **kwargs):
        input_tokens, output_tokens = _usage(response)
        self._finish(run_id, input_tokens=input_tokens, output_tokens=output_tokens)

    def on_llm_error(self, error, *, run_id, **kwargs):
        self._finish(run_id, input_tokens=None, output_tokens=None, error=type(error).__name__)

    def summary(self) -> dict[str, dict]:
        """Totals per node with known usage sums and explicit coverage counts."""
        by_node: dict[str, dict] = {}
        with self._lock:
            calls = list(self.calls)
        for call in calls:
            entry = by_node.setdefault(str(call["node"]), {"calls": 0, "seconds": 0.0,
                                                           "input_tokens": 0, "output_tokens": 0,
                                                           "input_usage_calls": 0,
                                                           "output_usage_calls": 0,
                                                           "error_calls": 0})
            entry["calls"] += 1
            entry["seconds"] = round(entry["seconds"] + call["seconds"], 3)
            if call.get("error") is not None:
                entry["error_calls"] += 1
            if call.get("input_tokens") is not None:
                entry["input_tokens"] += call["input_tokens"]
                entry["input_usage_calls"] += 1
            if call.get("output_tokens") is not None:
                entry["output_tokens"] += call["output_tokens"]
                entry["output_usage_calls"] += 1
        for entry in by_node.values():
            entry["input_usage_complete"] = entry["input_usage_calls"] == entry["calls"]
            entry["output_usage_complete"] = entry["output_usage_calls"] == entry["calls"]
        return by_node
