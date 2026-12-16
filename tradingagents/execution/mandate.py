"""Owner-controlled, expiring authority for external operator sessions."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class MandateListing(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    isin: str = Field(pattern=r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
    exchange_id: str = Field(pattern=r"^[A-Z0-9]{2,8}$")
    currency: str = Field(pattern=r"^[A-Z]{3}$")


class MandatePlaybook(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    isin: str = Field(pattern=r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
    exchange_id: str = Field(pattern=r"^[A-Z0-9]{2,8}$")
    decision_id: str = Field(default="", max_length=80)
    side: Literal["buy", "sell"] = "buy"
    entry_low: float = Field(gt=0, allow_inf_nan=False)
    entry_high: float = Field(gt=0, allow_inf_nan=False)
    invalidation_price: float = Field(gt=0, allow_inf_nan=False)
    stop_buffer: float = Field(ge=0, allow_inf_nan=False)
    max_quantity: int = Field(gt=0, le=100_000, strict=True)
    max_notional: float = Field(gt=0, allow_inf_nan=False)
    expires_at: datetime

    @field_validator("expires_at")
    @classmethod
    def _utc_expiry(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("playbook expiry must include a timezone")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def _ordered_bounds(self):
        if self.entry_low > self.entry_high:
            raise ValueError("playbook entry_low must not exceed entry_high")
        if self.decision_id and self.side == "buy" and self.invalidation_price >= self.entry_low:
            raise ValueError("buy playbook invalidation must be below its entry zone")
        if self.decision_id and self.side == "sell" and self.invalidation_price <= self.entry_high:
            raise ValueError("sell playbook invalidation must be above its entry zone")
        return self


class AgentMandate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mandate_id: str = Field(min_length=8, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    environment: Literal["live", "paper", "shadow", "blind"]
    account_scope: str = Field(min_length=1, max_length=160)
    universe: list[MandateListing] = Field(min_length=1, max_length=100)
    tier: Literal["analyze", "stage", "live_auto_bounded"] = "stage"
    max_orders_per_session: int = Field(ge=0, le=100, strict=True)
    max_notional_per_session: float = Field(ge=0, allow_inf_nan=False)
    valid_from: datetime
    valid_until: datetime
    max_wait_seconds: float = Field(gt=0, le=20, allow_inf_nan=False)
    max_session_minutes: int = Field(gt=0, le=720, strict=True)
    playbook: list[MandatePlaybook] = Field(default_factory=list, max_length=100)
    owner_confirmed: bool = True
    state: Literal["active", "revoked"] = "active"
    revision: int = Field(default=1, ge=1, strict=True)

    @field_validator("valid_from", "valid_until")
    @classmethod
    def _utc_times(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("mandate validity must include a timezone")
        return value.astimezone(timezone.utc)

    @field_validator("universe")
    @classmethod
    def _unique_listings(cls, listings: list[MandateListing]) -> list[MandateListing]:
        keys = [(item.isin, item.exchange_id) for item in listings]
        if len(set(keys)) != len(keys):
            raise ValueError("mandate universe contains a duplicate listing")
        return listings

    @model_validator(mode="after")
    def _coherent_authority(self):
        if self.valid_until <= self.valid_from:
            raise ValueError("mandate validity end must follow its start")
        universe = {(item.isin, item.exchange_id) for item in self.universe}
        if any((item.isin, item.exchange_id) not in universe for item in self.playbook):
            raise ValueError("mandate playbook listing must be inside the exact universe")
        if not self.owner_confirmed:
            raise ValueError("only owner-confirmed mandates may be stored")
        if self.environment != "live" and self.tier == "live_auto_bounded":
            raise ValueError("live_auto_bounded tier requires a live mandate")
        return self

    def is_active(self, now: datetime | None = None) -> bool:
        instant = now or datetime.now(timezone.utc)
        instant = instant.astimezone(timezone.utc)
        return self.state == "active" and self.valid_from <= instant < self.valid_until

    def fingerprint(self) -> str:
        payload = self.model_dump(mode="json")
        return hashlib.sha256(json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")).hexdigest()


def canonical_request_fingerprint(payload: dict) -> str:
    if not isinstance(payload, dict):
        raise ValueError("mandate request payload must be an object")
    normalized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def mandate_request_key(
    environment: str, account_scope: str, mandate_id: str, operation: str, client_request_id: str,
) -> str:
    identity = json.dumps(
        [environment, account_scope, mandate_id, operation, client_request_id],
        separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()
