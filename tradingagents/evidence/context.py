"""The quarantine extractor active for the run in progress.

A graph binds its extractor for the length of a run; the news tools it calls
read it from here. LangGraph carries the context into tool calls, the same way
``dataflows.config.run_config`` scopes the vendor config.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

_active: ContextVar = ContextVar("tradingagents_quarantine_extractor", default=None)


def active_extractor():
    """The extractor for the current run, or None when quarantine is off."""
    return _active.get()


@contextmanager
def quarantine_scope(extractor):
    """Route news through ``extractor`` inside the block; ``None`` keeps it off."""
    token = _active.set(extractor)
    try:
        yield
    finally:
        _active.reset(token)
