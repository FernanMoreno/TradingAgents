"""Validated, bounded decision records and deterministic context selection."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tradingagents.execution.config import DecisionContextPolicy


class DecisionInstrumentReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    isin: str = Field(min_length=12, max_length=12, pattern=r"^[A-Z0-9]{12}$")
    exchange_id: str = Field(min_length=1, max_length=32)

    @field_validator("isin", "exchange_id")
    @classmethod
    def _uppercase_identity(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("instrument identity must not be empty")
        return normalized


class DecisionEvidenceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=80)
    fingerprint: str = Field(min_length=1, max_length=160)
    url: str | None = Field(default=None, max_length=500)
    published_at: datetime | None = None
    observed_at: datetime | None = None

    @field_validator("published_at", "observed_at")
    @classmethod
    def _utc_optional(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class DecisionOrderReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(min_length=1, max_length=128)
    status: str = Field(min_length=1, max_length=40)
    observed_at: datetime

    @field_validator("observed_at")
    @classmethod
    def _utc_observed_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class DecisionMemoryRecord(BaseModel):
    """Compact agent-authored decision metadata; it never stores article bodies."""

    model_config = ConfigDict(extra="forbid")

    decision_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    as_of: datetime
    created_at: datetime
    instruments: list[DecisionInstrumentReference] = Field(default_factory=list, max_length=50)
    action: Literal["buy", "sell", "hold", "no_candidate"]
    thesis_summary: str = Field(min_length=1, max_length=4000)
    invalidation_conditions: list[str] = Field(default_factory=list, max_length=10)
    evidence_refs: list[DecisionEvidenceReference] = Field(default_factory=list, max_length=20)
    order_refs: list[DecisionOrderReference] = Field(default_factory=list, max_length=20)
    review_event_ids: list[str] = Field(default_factory=list, max_length=50)
    outcome: Literal[
        "pending", "filled", "partially_filled", "expired", "canceled", "rejected", "unknown",
        "not_applicable",
    ] = "not_applicable"
    source_fingerprint: str = Field(min_length=1, max_length=160)

    @field_validator("as_of", "created_at")
    @classmethod
    def _utc_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @field_validator("invalidation_conditions")
    @classmethod
    def _bounded_invalidations(cls, values: list[str]) -> list[str]:
        normalized = [value.strip() for value in values]
        if any(not value or len(value) > 300 for value in normalized):
            raise ValueError("invalidation conditions must contain 1-300 characters")
        return normalized


class DecisionRecordInput(BaseModel):
    """Agent-authored fields; timestamps and provenance are server-owned."""

    model_config = ConfigDict(extra="forbid")

    decision_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    instruments: list[DecisionInstrumentReference] = Field(default_factory=list, max_length=50)
    action: Literal["buy", "sell", "hold", "no_candidate"]
    thesis_summary: str = Field(min_length=1, max_length=4000)
    invalidation_conditions: list[str] = Field(default_factory=list, max_length=10)
    evidence_refs: list[DecisionEvidenceReference] = Field(default_factory=list, max_length=20)
    review_event_ids: list[str] = Field(
        default_factory=list,
        max_length=50,
        description=(
            "Event ids from tr_wait_for_trigger that this decision reviewed. "
            "The server acknowledges them atomically with the decision."
        ),
    )
    @field_validator("review_event_ids")
    @classmethod
    def _unique_review_events(cls, values: list[str]) -> list[str]:
        normalized = [value.strip() if isinstance(value, str) else value for value in values]
        if any(not isinstance(value, str) or not value or len(value) > 160 for value in normalized):
            raise ValueError("review event ids must contain 1-160 characters")
        if len(set(normalized)) != len(normalized):
            raise ValueError("review event ids must be unique")
        return normalized

    @model_validator(mode="before")
    @classmethod
    def _join_summary_continuations(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        continuation_keys = sorted(
            (
                key for key in value
                if key.startswith("thesis_summary")
                and key.removeprefix("thesis_summary").isdigit()
                and int(key.removeprefix("thesis_summary")) >= 2
            ),
            key=lambda key: int(key.removeprefix("thesis_summary")),
        )
        if not continuation_keys:
            return value
        normalized = dict(value)
        summary = normalized.get("thesis_summary", "")
        if not isinstance(summary, str):
            raise ValueError("thesis_summary must be text")
        pieces = [summary]
        for key in continuation_keys:
            continuation = normalized.pop(key)
            if not isinstance(continuation, str):
                raise ValueError("thesis summary continuation must be text")
            pieces.append(continuation)
        normalized["thesis_summary"] = "\n".join(piece.strip() for piece in pieces if piece.strip())
        return normalized

    @field_validator("invalidation_conditions")
    @classmethod
    def _bounded_invalidations(cls, values: list[str]) -> list[str]:
        normalized = [value.strip() for value in values]
        if any(not value or len(value) > 300 for value in normalized):
            raise ValueError("invalidation conditions must contain 1-300 characters")
        return normalized


def _time(value: datetime | str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("decision_time must be an ISO timestamp") from None
    if not isinstance(value, datetime):
        raise ValueError("decision_time must be an ISO timestamp")
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _record(value: DecisionMemoryRecord | dict[str, Any]) -> DecisionMemoryRecord:
    return value if isinstance(value, DecisionMemoryRecord) else DecisionMemoryRecord.model_validate(value)


def normalize_candidate_isins(candidate_isins: list[str] | None) -> list[str]:
    """Normalize a bounded candidate list without accepting ambiguous identities."""
    if candidate_isins is None:
        return []
    if not isinstance(candidate_isins, list) or len(candidate_isins) > 20:
        raise ValueError("candidate ISIN list must contain at most 20 values")
    result: list[str] = []
    for candidate in candidate_isins:
        if not isinstance(candidate, str):
            raise ValueError("candidate ISIN values must be strings")
        isin = candidate.strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{12}", isin):
            raise ValueError("candidate ISIN must contain exactly 12 alphanumeric characters")
        if isin not in result:
            result.append(isin)
    return result


def _record_isins(record: DecisionMemoryRecord) -> set[str]:
    return {item.isin for item in record.instruments}


def select_decision_records(
    records: Iterable[DecisionMemoryRecord | dict[str, Any]],
    *,
    decision_time: datetime | str,
    candidate_isins: Iterable[str] = (),
    policy: DecisionContextPolicy | None = None,
    execution_results: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Select recent, relevant records in a deterministic byte/count budget."""
    selected_policy = policy or DecisionContextPolicy()
    now = _time(decision_time)
    candidates = {
        value.strip().upper() for value in candidate_isins
        if isinstance(value, str) and value.strip()
    }
    eligible: list[tuple[DecisionMemoryRecord, bool, bool]] = []
    results_by_id = {}
    for item in execution_results:
        if not isinstance(item, dict) or not isinstance(item.get("decision_id"), str):
            continue
        available = item.get("available_as_of")
        if isinstance(available, str) and _time(available) <= now:
            results_by_id[item["decision_id"]] = item
    future_ids: list[str] = []
    for raw in records:
        record = _record(raw)
        if record.as_of > now:
            future_ids.append(record.decision_id)
            continue
        age = now - record.as_of
        stale = age > timedelta(days=selected_policy.stale_after_days)
        relevant = bool(candidates.intersection(_record_isins(record)))
        eligible.append((record, relevant, stale))
    eligible.sort(key=lambda item: (
        not item[1], item[2], -item[0].as_of.timestamp(), item[0].decision_id
    ))

    picked: list[dict[str, Any]] = []
    omitted_ids = list(future_ids)
    used = 2
    for record, relevant, stale in eligible:
        if len(picked) >= selected_policy.max_records:
            omitted_ids.append(record.decision_id)
            continue
        rendered = {
            **record.model_dump(mode="json"),
            "relevance": "candidate_match" if relevant else "other_candidate",
            "stale": stale,
            "selection_reason": "candidate match" if relevant else "most recent available record",
        }
        execution_result = results_by_id.get(record.decision_id)
        if execution_result is not None:
            rendered["execution_result"] = execution_result
        size = len(json.dumps(
            rendered, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode())
        separator = 1 if picked else 0
        if used + separator + size > selected_policy.max_serialized_bytes:
            omitted_ids.append(record.decision_id)
            continue
        picked.append(rendered)
        used += separator + size

    return {
        "records": picked,
        "omitted_ids": sorted(set(omitted_ids)),
        "context_budget": {
            "max_records": selected_policy.max_records,
            "max_serialized_bytes": selected_policy.max_serialized_bytes,
            "serialized_bytes": used,
            "selected_ids": [item["decision_id"] for item in picked],
        },
    }


def build_decision_context(
    *,
    account_snapshot: dict[str, Any],
    risk_mandate: dict[str, Any],
    candidate_briefs: list[dict[str, Any]],
    records: Iterable[DecisionMemoryRecord | dict[str, Any]],
    decision_time: datetime | str,
    policy: DecisionContextPolicy | None = None,
    execution_results: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Keep current broker/evaluator state authoritative and memory subordinate."""
    selected = select_decision_records(
        records,
        decision_time=decision_time,
        candidate_isins=(
            item.get("isin") or item.get("instrument", {}).get("isin")
            for item in candidate_briefs
            if isinstance(item, dict)
        ),
        policy=policy,
        execution_results=execution_results,
    )
    return {
        "schema_version": 2,
        "decision_time": _time(decision_time).isoformat().replace("+00:00", "Z"),
        "account_snapshot": account_snapshot,
        "risk_mandate": risk_mandate,
        "candidate_briefs": candidate_briefs,
        "prior_records": selected["records"],
        "context_budget": {
            **selected["context_budget"],
            "omitted_ids": selected["omitted_ids"],
        },
    }
