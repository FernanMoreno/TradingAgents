"""Explicit budgets and strict parsing of Hermes usage reports."""

from __future__ import annotations

import json
import os
import stat
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class UsageReportError(ValueError):
    """A usage report cannot prove the complete cost of a Hermes run."""


class BudgetPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = Field(min_length=1, max_length=80)
    model: str = Field(min_length=1, max_length=160)
    max_calls_per_day: int = Field(gt=0, strict=True)
    max_task_calls: int = Field(gt=0, strict=True)
    daily_cost_limit_usd: float = Field(gt=0, allow_inf_nan=False)
    max_task_cost_usd: float = Field(gt=0, allow_inf_nan=False)
    max_task_duration_seconds: int = Field(gt=0, le=3600, strict=True)
    provider_hard_cap_confirmed: bool = False

    @model_validator(mode="after")
    def task_limits_fit_daily_limits(self) -> BudgetPolicy:
        if self.max_task_calls > self.max_calls_per_day:
            raise ValueError("task call reservation exceeds daily call limit")
        if self.max_task_cost_usd > self.daily_cost_limit_usd:
            raise ValueError("task cost reservation exceeds daily cost limit")
        return self

    @property
    def daily_cost_micros(self) -> int:
        return _usd_to_micros(self.daily_cost_limit_usd)

    @property
    def task_cost_micros(self) -> int:
        return _usd_to_micros(self.max_task_cost_usd)


class UsageReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = Field(min_length=1, max_length=80)
    model: str = Field(min_length=1, max_length=160)
    api_calls: int = Field(ge=0, strict=True)
    main_api_calls: int = Field(ge=0, strict=True)
    auxiliary_api_calls: int = Field(ge=0, strict=True)
    estimated_cost_usd: Decimal
    main_cost_usd: Decimal
    auxiliary_cost_usd: Decimal
    input_tokens: int = Field(ge=0, strict=True)
    output_tokens: int = Field(ge=0, strict=True)
    cache_read_tokens: int = Field(ge=0, strict=True)
    cache_write_tokens: int = Field(ge=0, strict=True)
    reasoning_tokens: int = Field(ge=0, strict=True)
    total_tokens: int = Field(ge=0, strict=True)
    outcome: Literal["completed", "failed", "partial", "interrupted"]

    @field_validator("estimated_cost_usd", "main_cost_usd", "auxiliary_cost_usd", mode="before")
    @classmethod
    def validate_cost(cls, value: Any) -> Decimal:
        if isinstance(value, bool):
            raise ValueError("cost must be numeric")
        try:
            cost = Decimal(str(value))
        except (InvalidOperation, ValueError):
            raise ValueError("cost must be numeric") from None
        if not cost.is_finite() or cost < 0:
            raise ValueError("cost must be finite and non-negative")
        return cost


def _usd_to_micros(value: Decimal | float | int) -> int:
    amount = Decimal(str(value)) * Decimal(1_000_000)
    if not amount.is_finite() or amount < 0:
        raise ValueError("cost must be finite and non-negative")
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


def _counter(source: dict[str, Any], key: str) -> int:
    value = source.get(key)
    if type(value) is not int or value < 0:
        raise UsageReportError("usage_report_incomplete")
    return value


def _cost(source: dict[str, Any], key: str) -> Decimal:
    value = source.get(key)
    if isinstance(value, bool) or value is None:
        raise UsageReportError("usage_report_incomplete")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise UsageReportError("usage_report_incomplete") from None
    if not result.is_finite() or result < 0:
        raise UsageReportError("usage_report_incomplete")
    return result


def parse_usage_report(payload: Any) -> UsageReport:
    """Parse complete Hermes totals, including auxiliary model work."""
    if not isinstance(payload, dict):
        raise UsageReportError("usage_report_incomplete")
    provider, model = payload.get("provider"), payload.get("model")
    if not isinstance(provider, str) or not provider.strip() or len(provider) > 80:
        raise UsageReportError("usage_report_incomplete")
    if not isinstance(model, str) or not model.strip() or len(model) > 160:
        raise UsageReportError("usage_report_incomplete")
    auxiliary = payload.get("auxiliary")
    grand = payload.get("total_including_auxiliary")
    if not isinstance(auxiliary, dict) or not isinstance(grand, dict):
        raise UsageReportError("usage_report_incomplete")

    flags = ("completed", "failed", "partial", "interrupted")
    flag_values = [payload.get(flag) for flag in flags]
    if any(type(value) is not bool for value in flag_values) or sum(flag_values) != 1:
        raise UsageReportError("usage_report_incomplete")
    outcome = flags[flag_values.index(True)]

    main_calls = _counter(payload, "api_calls")
    auxiliary_calls = _counter(auxiliary, "api_calls")
    grand_calls = _counter(grand, "api_calls")
    main_cost = _cost(payload, "estimated_cost_usd")
    auxiliary_cost = _cost(auxiliary, "estimated_cost_usd")
    grand_cost = _cost(grand, "estimated_cost_usd")
    main_tokens = _counter(payload, "total_tokens")
    auxiliary_tokens = _counter(auxiliary, "total_tokens")
    grand_tokens = _counter(grand, "total_tokens")

    if (
        grand_calls < main_calls + auxiliary_calls
        or grand_cost < main_cost + auxiliary_cost
        or grand_tokens < main_tokens + auxiliary_tokens
    ):
        raise UsageReportError("usage_report_incomplete")

    token_keys = (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
    )
    tokens = {key: _counter(payload, key) + _counter(auxiliary, key) for key in token_keys}
    return UsageReport(
        provider=provider.strip(),
        model=model.strip(),
        api_calls=grand_calls,
        main_api_calls=main_calls,
        auxiliary_api_calls=auxiliary_calls,
        estimated_cost_usd=grand_cost,
        main_cost_usd=main_cost,
        auxiliary_cost_usd=auxiliary_cost,
        **tokens,
        total_tokens=grand_tokens,
        outcome=outcome,
    )


def read_usage_file(path: str | Path, *, max_bytes: int = 256_000) -> UsageReport:
    """Read one bounded regular file without following a container-created symlink."""
    descriptor: int | None = None
    try:
        if type(max_bytes) is not int or max_bytes < 1 or not hasattr(os, "O_NOFOLLOW"):
            raise UsageReportError("usage_report_incomplete")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > max_bytes:
            raise UsageReportError("usage_report_incomplete")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 16_384))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
        if len(content) > max_bytes:
            raise UsageReportError("usage_report_incomplete")
        payload = json.loads(content.decode("utf-8"))
    except UsageReportError:
        raise
    except json.JSONDecodeError:
        raise UsageReportError("usage_report_incomplete") from None
    except (OSError, UnicodeError, ValueError):
        raise UsageReportError("usage_report_unavailable") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return parse_usage_report(payload)
