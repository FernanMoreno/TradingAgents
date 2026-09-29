"""Operator configuration for execution.

Hard limits have no defaults: a missing or invalid value disables execution
instead of trading under a guessed limit.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class ExecutionDisabled(RuntimeError):
    """Execution cannot run with the current configuration or state."""


class HardLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allocated_capital: float = Field(gt=0)
    max_position_pct: float = Field(gt=0, le=100)
    max_concentration_pct: float = Field(gt=0, le=100)
    max_daily_loss_pct: float = Field(gt=0, le=100)
    max_orders_per_day: int = Field(gt=0)
    price_band_pct: float = Field(gt=0, le=20)
    max_consecutive_failures: int = Field(gt=0)


RatingKey = Literal["Buy", "Overweight", "Underweight"]


class EvidencePolicy(BaseModel):
    """How much news evidence a new position needs (FR-033).

    Unlike hard limits these have defaults, chosen to fail safe: a buy without
    strong evidence is halved.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    weak_action: Literal["reduce", "block"] = "reduce"
    weak_fraction: float = Field(default=0.5, gt=0, le=1)
    min_independent_sources: int = Field(default=2, ge=1)
    market_move_pct: float = Field(default=1.0, ge=0)
    volume_ratio: float = Field(default=1.5, ge=0)
    lookback_days: int = Field(default=7, ge=1, le=30)


class GoLiveCriteria(BaseModel):
    """What the paper period must show before live trading may start (spec 027).

    No defaults: without these thresholds live stays refused. Any hard-limit
    breach during the period fails regardless of them.
    """

    model_config = ConfigDict(extra="forbid")

    min_weeks: float = Field(ge=0)
    min_decisions: int = Field(ge=0)
    min_hit_rate_20d_pct: float = Field(ge=0, le=100)
    max_drawdown_pct: float = Field(ge=0, le=100)
    min_avg_excess_return_pct: float
    max_inconsistency_pct: float = Field(ge=-1, le=100)


class RunBudget(BaseModel):
    """Time and quota limits for one run (spec 031). Defaults never run past the close."""

    model_config = ConfigDict(extra="forbid")

    deadline_minutes_before_close: int = Field(default=45, ge=0, le=390)
    failure_rate_threshold: float = Field(default=0.3, gt=0, le=1)
    failure_window_minutes: int = Field(default=60, ge=1, le=24 * 60)
    max_analyses_per_day: int | None = Field(default=None, ge=1)
    default_ticker_minutes: float = Field(default=30.0, gt=0)


class ExecutionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limits: HardLimits
    universe: list[str] = Field(min_length=1)
    sizing_mode: Literal["table", "llm_clipped"]
    rating_weights: dict[RatingKey, float]
    evidence: EvidencePolicy = Field(default_factory=EvidencePolicy)
    # First of two independent switches for real money; the other is the
    # TRADINGAGENTS_LIVE_CONFIRM phrase checked by the CLI at start-up.
    allow_live: bool = False
    # Tickers analyzed at once. 1 keeps the sequential path; raise it only with
    # an LLM concurrency limit in place, since provider rate limits abort a ticker.
    concurrency: int = Field(default=1, ge=1, le=8)
    # Independent analyses per ticker and the completed runs needed to vote
    # (spec 026): an order needs a strict majority of the completed runs.
    vote_runs: int = Field(default=3, ge=1, le=7)
    vote_quorum: int = Field(default=2, ge=1, le=7)
    # Paper-period thresholds for live trading; absent means live stays refused.
    go_live: GoLiveCriteria | None = None
    budget: RunBudget = Field(default_factory=RunBudget)

    @model_validator(mode="after")
    def _quorum_fits_runs(self):
        if self.vote_quorum > self.vote_runs:
            raise ValueError("vote_quorum cannot exceed vote_runs")
        return self

    @field_validator("universe")
    @classmethod
    def _normalize_universe(cls, value: list[str]) -> list[str]:
        symbols = [s.strip().upper() for s in value if s and s.strip()]
        if not symbols:
            raise ValueError("universe must list at least one symbol")
        return symbols

    @field_validator("rating_weights")
    @classmethod
    def _weights_in_unit_interval(cls, value: dict[str, float]) -> dict[str, float]:
        for rating, weight in value.items():
            if not 0 <= weight <= 1:
                raise ValueError(f"rating weight for {rating} must be within [0, 1]")
        return value

    def in_universe(self, ticker: str) -> bool:
        return ticker.strip().upper() in self.universe


def load_execution_config(path: str | Path) -> ExecutionConfig:
    """Read ``execution.yaml``; any problem raises ``ExecutionDisabled``."""
    try:
        import yaml  # optional extra: tradingagents[execution]
    except ImportError as exc:
        raise ExecutionDisabled('install the execution extra: pip install "tradingagents[execution]"') from exc
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return ExecutionConfig.model_validate(data)
    except (OSError, yaml.YAMLError, ValidationError, TypeError) as exc:
        raise ExecutionDisabled(f"execution config {path} is not usable: {exc}") from exc
