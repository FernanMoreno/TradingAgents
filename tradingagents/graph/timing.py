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
        """Totals per node: calls, seconds, input and output tokens."""
        by_node: dict[str, dict] = {}
        with self._lock:
            calls = list(self.calls)
        for call in calls:
            entry = by_node.setdefault(str(call["node"]), {"calls": 0, "seconds": 0.0,
                                                           "input_tokens": 0, "output_tokens": 0})
            entry["calls"] += 1
            entry["seconds"] = round(entry["seconds"] + call["seconds"], 3)
            entry["input_tokens"] += call.get("input_tokens") or 0
            entry["output_tokens"] += call.get("output_tokens") or 0
        return by_node
