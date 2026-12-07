"""Approved supervisor memory stays scoped, reviewable, and separate from facts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tradingagents.supervisor.memory import (
    ApprovedMemoryEntry,
    ObservedFact,
    attach_memory_context,
    build_proposal_template,
)
from tradingagents.supervisor.models import ObservationSource, SupervisorSnapshot
from tradingagents.supervisor.store import SupervisorStore

_NOW = datetime(2026, 10, 7, 8, 0, tzinfo=timezone.utc)
_ACCOUNT = "0123456789abcdef"


def _entry(
    *,
    memory_ref="a" * 32,
    scope="paper",
    scope_ref=_ACCOUNT,
    content="The operator prefers a short morning report.",
    provenance_ref="operator/session-2026-10-07",
    approved_at=None,
    review_at=None,
    expires_at=None,
):
    return ApprovedMemoryEntry(
        memory_ref=memory_ref,
        kind="decision",
        scope=scope,
        scope_ref=scope_ref,
        content=content,
        provenance_ref=provenance_ref,
        approved_by="operator",
        approved_at=approved_at or _NOW,
        review_at=review_at or _NOW + timedelta(days=7),
        expires_at=expires_at or _NOW + timedelta(days=30),
    )


def test_memory_requires_valid_scope_provenance_and_review_window():
    with pytest.raises(ValueError, match="memory_scope_invalid"):
        _entry(scope="paper", scope_ref=None)
    with pytest.raises(ValueError, match="memory_provenance_invalid"):
        _entry(provenance_ref="../../.env")
    with pytest.raises(ValueError, match="memory_review_window_invalid"):
        _entry(review_at=_NOW - timedelta(seconds=1))


def test_store_returns_only_unexpired_memory_for_matching_scope(tmp_path):
    store = SupervisorStore(tmp_path / "supervisor.db")
    matching = _entry()
    project = _entry(memory_ref="b" * 32, scope="project", scope_ref=None)
    other_account = _entry(memory_ref="c" * 32, scope_ref="f" * 16)
    review_due = _entry(
        memory_ref="d" * 32,
        approved_at=_NOW - timedelta(days=1),
        review_at=_NOW,
    )
    expired = _entry(
        memory_ref="e" * 32,
        approved_at=_NOW - timedelta(days=2),
        review_at=_NOW - timedelta(days=1),
        expires_at=_NOW,
    )
    for entry in (matching, project, other_account, review_due, expired):
        store.approve_memory(entry)

    recalled = store.read_approved_memory(mode="paper", account_ref=_ACCOUNT, now=_NOW)

    assert {entry.memory_ref for entry in recalled} == {matching.memory_ref, project.memory_ref}
    live_recalled = store.read_approved_memory(mode="live", account_ref=_ACCOUNT, now=_NOW)
    assert {entry.memory_ref for entry in live_recalled} == {project.memory_ref}


def test_memory_recall_is_not_current_evidence_or_permission():
    memory = _entry(content="A previous note says the watch was healthy.")
    fact = ObservedFact(
        source_ref="execution_state",
        observed_at=_NOW,
        code="stale_watch_state",
        value="unknown",
    )

    proposal = build_proposal_template(
        current_facts=[fact],
        remembered_context=[memory],
        hypotheses=["The data source may have stopped refreshing."],
        uncertainties=["Current watch status is unknown."],
    )

    assert proposal.current_facts == [fact]
    assert proposal.remembered_context == [memory]
    assert proposal.current_facts_take_precedence is True
    assert proposal.permission_grant is False
    assert proposal.hypotheses and proposal.uncertainties


def test_memory_is_attached_only_to_a_current_bound_snapshot():
    stale_snapshot = SupervisorSnapshot(
        generated_at=_NOW,
        mode="paper",
        account_scope="unknown",
        sources=[
            ObservationSource(
                name="execution_store",
                reference="execution_state",
                freshness="unknown",
            )
        ],
        audit_integrity="unknown",
    )

    attached = attach_memory_context(stale_snapshot, [_entry()], now=_NOW)

    assert attached.memory_context is None
    assert attached.sources == stale_snapshot.sources
