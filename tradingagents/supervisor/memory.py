"""Operator-approved contextual memory and evidence-separated proposal templates."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tradingagents.supervisor.models import (
    MemoryContextEntry,
    ObservationSource,
    SupervisorSnapshot,
)

ApprovedMemoryEntry = MemoryContextEntry


class ObservedFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_ref: str = Field(min_length=1, max_length=80)
    observed_at: datetime
    code: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    value: str = Field(min_length=1, max_length=500)

    @field_validator("observed_at")
    @classmethod
    def require_aware_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("observed_fact_timestamp_must_be_aware")
        return value


class ProposalTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    current_facts: list[ObservedFact] = Field(default_factory=list, max_length=50)
    remembered_context: list[MemoryContextEntry] = Field(default_factory=list, max_length=20)
    hypotheses: list[str] = Field(default_factory=list, max_length=10)
    uncertainties: list[str] = Field(default_factory=list, max_length=10)
    impact: list[str] = Field(default_factory=list, max_length=10)
    next_check: str = Field(min_length=1, max_length=500)
    current_facts_take_precedence: Literal[True] = True
    permission_grant: Literal[False] = False


def build_proposal_template(
    *,
    current_facts: list[ObservedFact],
    remembered_context: list[MemoryContextEntry],
    hypotheses: list[str] | None = None,
    uncertainties: list[str] | None = None,
    impact: list[str] | None = None,
    next_check: str = "Refresh the authorized TAI snapshot before deciding.",
) -> ProposalTemplate:
    """Keep live observations, remembered decisions, and hypotheses in separate fields."""
    return ProposalTemplate(
        current_facts=current_facts,
        remembered_context=remembered_context,
        hypotheses=hypotheses or [],
        uncertainties=uncertainties or [],
        impact=impact or [],
        next_check=next_check,
    )


def attach_memory_context(
    snapshot: SupervisorSnapshot,
    entries: list[MemoryContextEntry],
    *,
    now: datetime | None = None,
) -> SupervisorSnapshot:
    """Attach only reviewed entries matching one fresh, bound paper/live snapshot."""
    observed = now or snapshot.generated_at
    if observed.tzinfo is None:
        raise ValueError("timestamp_must_be_aware")
    execution_source = next(
        (source for source in snapshot.sources if source.name == "execution_store"), None
    )
    usable = (
        snapshot.account_scope == "bound"
        and snapshot.account_ref is not None
        and snapshot.audit_integrity == "valid"
        and snapshot.watch_summary is not None
        and execution_source is not None
        and execution_source.freshness == "fresh"
    )
    if not usable:
        return snapshot.model_copy(update={"memory_context": None})

    eligible = [
        entry
        for entry in entries
        if entry.approved_at <= observed
        and entry.review_at > observed
        and entry.expires_at > observed
        and (
            entry.scope == "project"
            or (entry.scope == snapshot.mode and entry.scope_ref == snapshot.account_ref)
        )
    ]
    eligible.sort(key=lambda entry: (entry.approved_at, entry.memory_ref))
    eligible = eligible[-20:]
    if not eligible:
        return snapshot.model_copy(update={"memory_context": None})
    sources = [source for source in snapshot.sources if source.name != "supervisor_memory"]
    sources.append(
        ObservationSource(
            name="supervisor_memory",
            reference="approved_context",
            observed_at=observed,
            freshness="fresh",
        )
    )
    return snapshot.model_copy(update={"sources": sources, "memory_context": eligible})
