"""Strict, bounded records shared by research providers and Trade Republic tools."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ResearchKind = Literal[
    "price_history", "news", "fundamental", "company_fact", "filing", "calendar", "coverage_gap",
]
ResearchVintage = Literal["point_in_time", "current_snapshot", "unknown"]
ResearchStatus = Literal["available", "partial", "stale", "unavailable", "invalid"]
EventVerification = Literal["unknown", "unverified", "verified"]


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("research timestamps must include a timezone")
    return value.astimezone(timezone.utc)


class ResearchInstrument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    isin: str = Field(min_length=12, max_length=12, pattern=r"^[A-Z0-9]{12}$")
    exchange_id: str = Field(min_length=1, max_length=32)
    ticker: str | None = Field(default=None, max_length=32)
    name: str | None = Field(default=None, max_length=200)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    data_symbol: str | None = Field(default=None, max_length=64)

    @field_validator("isin", "exchange_id", "ticker", "currency", "data_symbol")
    @classmethod
    def _normalize_identity(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("instrument identity fields cannot be blank")
        return normalized

    @field_validator("currency")
    @classmethod
    def _currency_code(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Z]{3}", value):
            raise ValueError("instrument currency must be a three-letter ISO code")
        return value


class ResearchItem(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    instrument_isin: str | None = Field(default=None, min_length=12, max_length=12,
                                        pattern=r"^[A-Z0-9]{12}$")
    exchange_id: str | None = Field(default=None, min_length=1, max_length=32)
    provider: str = Field(min_length=1, max_length=80)
    source_name: str = Field(min_length=1, max_length=160)
    source_url: str | None = Field(default=None, max_length=1000)
    source_id: str | None = Field(default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    duplicate_group_id: str | None = Field(
        default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$"
    )
    duplicate_source_ids: list[str] = Field(default_factory=list, max_length=100)
    source_tier: int | None = Field(default=None, ge=1, le=3)
    independent_source_count: int | None = Field(default=None, ge=0, le=100)
    event_verification: EventVerification = "unknown"
    retrieved_at: datetime
    observed_at: datetime | None = None
    published_at: datetime | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    requested_from: date | None = None
    requested_to: date | None = None
    kind: ResearchKind
    content: dict[str, Any] = Field(default_factory=dict)
    vintage: ResearchVintage = "unknown"
    status: ResearchStatus = "available"

    @field_validator("instrument_isin", "exchange_id")
    @classmethod
    def _normalize_reference(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("research instrument reference cannot be blank")
        return normalized

    @field_validator("source_url")
    @classmethod
    def _http_url_only(cls, value: str | None) -> str | None:
        if value is not None and not value.strip().lower().startswith(("https://", "http://")):
            raise ValueError("source_url must use http or https")
        return value.strip() if value is not None else None

    @field_validator("duplicate_source_ids")
    @classmethod
    def _valid_duplicate_source_ids(cls, values: list[str]) -> list[str]:
        if any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in values):
            raise ValueError("duplicate_source_ids must contain SHA-256 identifiers")
        return values

    @field_validator("retrieved_at", "observed_at", "published_at", "valid_from", "valid_to")
    @classmethod
    def _normalize_time(cls, value: datetime | None) -> datetime | None:
        return _aware_utc(value) if value is not None else None

    @field_validator("content")
    @classmethod
    def _bounded_json_content(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError):
            raise ValueError("research content must be JSON serializable") from None
        if len(encoded.encode("utf-8")) > 16000:
            raise ValueError("research content exceeds the 16000-byte limit")
        return value

    @field_validator("requested_to")
    @classmethod
    def _valid_request_window(cls, value: date | None, info):
        requested_from = info.data.get("requested_from")
        if value is not None and requested_from is not None and value < requested_from:
            raise ValueError("requested_to cannot be before requested_from")
        return value


class ResearchCoverageGap(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=80)
    source_name: str = Field(min_length=1, max_length=160)
    reason: str = Field(min_length=1, max_length=300)
    requested_from: date | None = None
    requested_to: date | None = None


class ResearchBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instrument: ResearchInstrument
    schema_version: Literal[2] = 2
    decision_time: datetime
    quote: dict[str, Any] | None = None
    history: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    history_included: bool = True
    indicators: dict[str, Any] = Field(default_factory=dict)
    news: list[ResearchItem] = Field(default_factory=list, max_length=100)
    company_context: list[ResearchItem] = Field(default_factory=list, max_length=100)
    coverage_gaps: list[ResearchCoverageGap] = Field(default_factory=list, max_length=100)
    fingerprint: str = Field(min_length=1, max_length=160)

    @field_validator("decision_time")
    @classmethod
    def _normalize_decision_time(cls, value: datetime) -> datetime:
        return _aware_utc(value)


class CandidateResearchResponse(BaseModel):
    """One evidence bundle joined to current account and favorites context."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    decision_time: datetime
    schema_version: Literal[2] = 2
    account_context: dict[str, Any]
    favorites_context: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    portfolio_context_included: bool = True
    candidate: ResearchBundle
    coverage_gaps: list[ResearchCoverageGap] = Field(default_factory=list, max_length=100)
    fingerprint: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")

    @field_validator("decision_time")
    @classmethod
    def _normalize_decision_time(cls, value: datetime) -> datetime:
        return _aware_utc(value)

    @field_validator("account_context", "favorites_context")
    @classmethod
    def _bounded_context(cls, value):
        try:
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError):
            raise ValueError("research account/favorites context must be JSON serializable") from None
        if len(encoded.encode("utf-8")) > 64000:
            raise ValueError("research account/favorites context exceeds the 64000-byte limit")
        return value


__all__ = [
    "CandidateResearchResponse", "ResearchBundle", "ResearchCoverageGap", "ResearchInstrument", "ResearchItem",
    "EventVerification", "ResearchKind", "ResearchStatus", "ResearchVintage",
]
