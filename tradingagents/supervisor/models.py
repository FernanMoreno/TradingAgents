"""Validated, bounded data contracts for supervisor snapshots."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tradingagents.supervisor import SCHEMA_VERSION

_ACCOUNT_REF = re.compile(r"^[0-9a-f]{16}$")
_PROVENANCE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:#-]{0,119}$")


class ObservationSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: Literal["execution_store", "project_specs", "supervisor_memory"]
    reference: str = Field(min_length=1, max_length=80)
    observed_at: datetime | None = None
    freshness: Literal["fresh", "stale", "unknown", "invalid"]

    @field_validator("observed_at")
    @classmethod
    def normalize_observed_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("observed_at must include a timezone")
        return value.astimezone(timezone.utc)


class WatchSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["healthy", "degraded"]
    last_pass_at: datetime
    data_age_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    consecutive_failures: int = Field(ge=0)
    active_conditions: dict[Literal["ticker_loss", "market_spy_drop", "market_vix_high"], int] = (
        Field(default_factory=dict)
    )


class ProjectProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    spec_id: str = Field(pattern=r"^\d{3}$")
    progress_basis: Literal["declaration_only"] = "declaration_only"
    spec_present: bool
    plan_present: bool
    tasks_present: bool
    checked_tasks: int = Field(ge=0)
    open_tasks: int = Field(ge=0)
    references: list[str] = Field(default_factory=list, max_length=3)


class MemoryContextEntry(BaseModel):
    """Operator-approved context, explicitly advisory and never current evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    memory_ref: str = Field(pattern=r"^[0-9a-f]{32}$")
    kind: Literal["decision", "pending"]
    scope: Literal["project", "paper", "live"]
    scope_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    content: str = Field(min_length=1, max_length=2000)
    provenance_ref: str = Field(min_length=1, max_length=120)
    approved_by: Literal["operator"] = "operator"
    approved_at: datetime
    review_at: datetime
    expires_at: datetime
    advisory_only: Literal[True] = True

    @field_validator("provenance_ref")
    @classmethod
    def validate_provenance_ref(cls, value: str) -> str:
        if (
            _PROVENANCE_REF.fullmatch(value) is None
            or "://" in value
            or any(part in {"", ".", ".."} for part in value.split("/"))
        ):
            raise ValueError("memory_provenance_invalid")
        return value

    @field_validator("approved_at", "review_at", "expires_at")
    @classmethod
    def normalize_memory_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("memory_timestamp_must_be_aware")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def validate_scope_and_review_window(self) -> MemoryContextEntry:
        if (self.scope == "project" and self.scope_ref is not None) or (
            self.scope in {"paper", "live"}
            and (self.scope_ref is None or _ACCOUNT_REF.fullmatch(self.scope_ref) is None)
        ):
            raise ValueError("memory_scope_invalid")
        if not self.approved_at < self.review_at < self.expires_at:
            raise ValueError("memory_review_window_invalid")
        return self


class SupervisorSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[SCHEMA_VERSION] = SCHEMA_VERSION
    generated_at: datetime
    mode: Literal["paper", "live"]
    account_ref: str | None = None
    account_scope: Literal["bound", "unknown", "ambiguous"]
    sources: list[ObservationSource] = Field(min_length=1, max_length=3)
    audit_integrity: Literal["valid", "invalid", "unknown"]
    audit_invalid_seq: int | None = Field(default=None, ge=1)
    execution_summary: None = None
    watch_summary: WatchSummary | None = None
    project_progress: list[ProjectProgress] | None = None
    memory_context: list[MemoryContextEntry] | None = Field(default=None, max_length=20)
    warnings: list[
        Literal[
            "account_scope_unavailable",
            "ambiguous_account_scope",
            "audit_integrity_invalid",
            "execution_account_scope_unbound",
            "execution_store_unavailable",
            "project_status_unavailable",
            "stale_project_status",
            "stale_watch_state",
            "watch_timestamp_invalid",
        ]
    ] = Field(default_factory=list)

    @field_validator("generated_at")
    @classmethod
    def normalize_generated_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("generated_at must include a timezone")
        return value.astimezone(timezone.utc)
