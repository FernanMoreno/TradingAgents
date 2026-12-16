"""Operator configuration for execution.

Hard limits have no defaults: a missing or invalid value disables execution
instead of trading under a guessed limit.
"""

from __future__ import annotations

from datetime import date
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
    # Optional hard brake: new buys stop once equity falls this far below its
    # recorded peak. Required when go_live is configured (see ExecutionConfig).
    max_drawdown_pct: float | None = Field(default=None, gt=0, le=100, allow_inf_nan=False)
    # Optional cap on the capital held in one operator-declared group of tickers
    # (``ExecutionConfig.groups``), as a percentage of allocated capital.
    max_group_pct: float | None = Field(default=None, gt=0, le=100, allow_inf_nan=False)
    # Optional cap on one buy as a percentage of the instrument's average daily
    # volume over ``adv_window_days`` completed sessions (spec 045).
    max_adv_participation_pct: float | None = Field(default=None, gt=0, le=100, allow_inf_nan=False)
    adv_window_days: int = Field(default=20, ge=1, le=250)
    # Optional cap on capital in one non-base instrument currency (declared in
    # ``ExecutionConfig.currencies``), as a percentage of allocated capital (spec 047).
    max_currency_pct: float | None = Field(default=None, gt=0, le=100, allow_inf_nan=False)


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


class DecisionContextPolicy(BaseModel):
    """Owner-controlled limits for prior decision records returned to an agent."""

    model_config = ConfigDict(extra="forbid", strict=True)

    max_records: int = Field(default=12, ge=0, le=50)
    max_serialized_bytes: int = Field(default=12000, ge=256, le=65536)
    stale_after_days: int = Field(default=90, ge=1, le=3650)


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
    # Spec 039: how the hit-rate and excess-return criteria are judged. Defaults
    # are the strict choice: a lower confidence bound, measured from the next
    # session's open. ``min_evaluated_20d`` falls back to ``min_decisions``.
    confidence_level: float = Field(default=0.90, ge=0.5, lt=1)
    min_evaluated_20d: int | None = Field(default=None, ge=0)
    entry_basis: Literal["next_open", "decision_close"] = "next_open"


class EvaluationCosts(BaseModel):
    """Round-trip trading cost assumed when judging paper decisions (spec 039)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    round_trip_bps: float = Field(ge=0, le=10000)


class EventReviewPolicy(BaseModel):
    """Deterministic events that become scoped external-client review requests."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    enabled: bool = False
    gap_threshold_pct: float = Field(default=4.0, gt=0, le=100)
    cooldown_hours: float = Field(default=4.0, gt=0, le=24 * 30)


class EventReanalysisPolicy(EventReviewPolicy):
    """Read-compatible legacy setting; it no longer starts model analysis."""

    max_triggered_reanalyses_per_day: int = Field(default=3, ge=1)


class ProtectionPolicy(BaseModel):
    """Explicit safety bounds for broker-resident position protection."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    enabled: bool
    entry_protection_mode: Literal["native_first_fill", "post_fill"] = "native_first_fill"
    max_loss_per_position_pct: float | None = Field(default=None, gt=0, lt=100, strict=True)
    pass_interval_seconds: float | None = Field(default=None, gt=0, strict=True)
    confirmation_timeout_seconds: float | None = Field(default=None, gt=0, strict=True)
    entry_expiry_minutes_before_close: float | None = Field(default=None, ge=0, le=390, strict=True)

    @model_validator(mode="after")
    def _explicit_enabled_bounds(self):
        if self.enabled:
            for name in ("max_loss_per_position_pct", "pass_interval_seconds",
                         "confirmation_timeout_seconds", "entry_expiry_minutes_before_close"):
                if getattr(self, name) is None:
                    raise ValueError(f"protection.{name} is required when protection is enabled")
            if self.confirmation_timeout_seconds > self.pass_interval_seconds:
                raise ValueError("protection confirmation timeout must fit the pass interval")
        return self


class WatchPolicy(BaseModel):
    """Explicit opt-in controls for the deterministic execution watch."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    enabled: bool = False
    interval_seconds: float = Field(default=300, gt=0)
    max_loss_per_position_pct: float = Field(default=8, gt=0, le=100)
    position_action: Literal["notify", "block", "close"] = "block"
    max_quote_age_seconds: float | None = Field(default=None, gt=0)
    provider_timeout_seconds: float | None = Field(default=None, gt=0)
    failure_notification_threshold: int | None = Field(default=None, ge=1)
    spy_drop_pct: float | None = Field(default=None, gt=0, le=100)
    vix_high: float | None = Field(default=None, gt=0)
    review_events: EventReviewPolicy | None = None
    event_reanalysis: EventReanalysisPolicy | None = None

    @model_validator(mode="after")
    def _migrate_legacy_event_setting(self):
        if self.review_events is None and self.event_reanalysis is not None:
            self.review_events = EventReviewPolicy(
                enabled=self.event_reanalysis.enabled,
                gap_threshold_pct=self.event_reanalysis.gap_threshold_pct,
                cooldown_hours=self.event_reanalysis.cooldown_hours,
            )
        return self

    @property
    def review_event_policy(self) -> EventReviewPolicy | None:
        return self.review_events

    @model_validator(mode="after")
    def _explicit_enabled_bounds(self):
        if self.enabled:
            for name in ("max_quote_age_seconds", "provider_timeout_seconds",
                         "failure_notification_threshold"):
                if getattr(self, name) is None:
                    raise ValueError(f"watch.{name} is required when watch is enabled")
        return self


class EarningsBlackout(BaseModel):
    """Keep new buys away from a scheduled earnings release (spec 046).

    ``dates`` are the operator's confirmed release dates. ``use_yahoo`` adds Yahoo's
    next date, which is a projection until close to the release, so only dates within
    ``days_before`` count.
    """

    model_config = ConfigDict(extra="forbid")

    days_before: int = Field(default=3, ge=0, le=30)
    days_after: int = Field(default=0, ge=0, le=30)
    action: Literal["block", "reduce"] = "block"
    fraction: float = Field(default=0.5, gt=0, lt=1)
    dates: dict[str, list[date]] = Field(default_factory=dict)
    use_yahoo: bool = False

    @field_validator("dates")
    @classmethod
    def _normalize_dates(cls, value: dict[str, list[date]]) -> dict[str, list[date]]:
        return {ticker.strip().upper(): sorted(set(days)) for ticker, days in value.items()
                if ticker and ticker.strip()}


class ExecutionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limits: HardLimits
    universe: list[str] = Field(min_length=1)
    sizing_mode: Literal["table", "llm_clipped"]
    rating_weights: dict[RatingKey, float]
    evidence: EvidencePolicy = Field(default_factory=EvidencePolicy)
    decision_context: DecisionContextPolicy = Field(default_factory=DecisionContextPolicy)
    # First of two independent switches for real money; the other is the
    # TRADINGAGENTS_LIVE_CONFIRM phrase checked by the CLI at start-up.
    allow_live: bool = False
    # Paper-period thresholds for live trading; absent means live stays refused.
    go_live: GoLiveCriteria | None = None
    # Optional cost assumption for paper evaluation; None means costs are not modeled.
    evaluation_costs: EvaluationCosts | None = None
    # None preserves historical paper research; it never qualifies live protection.
    protection: ProtectionPolicy | None = None
    # None or disabled keeps deployments on the existing execution behavior.
    watch: WatchPolicy | None = None
    # Operator-declared groups of tickers that move together (spec 044). Groups are
    # asserted, not computed: a wrong grouping gives a false sense of safety.
    groups: dict[str, list[str]] = Field(default_factory=dict)
    # Fallback instrument currency per ticker (spec 047), used only when the broker has
    # not reported one (a ticker not held yet). The broker's value wins over this map.
    currencies: dict[str, str] = Field(default_factory=dict)
    # None keeps the gate unchanged. Unknown dates never block (spec 046).
    earnings_blackout: EarningsBlackout | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_retired_graph_settings(cls, value):
        if not isinstance(value, dict):
            return value
        retired = sorted({
            "budget", "checkpoint_enabled", "concurrency", "debate_mode",
            "max_tokens", "parallel_analysts", "portfolio_manager_llm",
            "research_manager_llm", "vote_quorum", "vote_runs",
        } & value.keys())
        if retired:
            names = ", ".join(retired)
            raise ValueError(
                f"retired graph settings: {names}. Remove these keys; external MCP clients "
                "now provide decisions and the daemon owns scheduling."
            )
        return value

    @model_validator(mode="after")
    def _validate_account_and_strategy_bounds(self):
        if self.go_live is not None and self.limits.max_drawdown_pct is None:
            raise ValueError("limits.max_drawdown_pct is required when go_live is configured")
        if self.go_live is not None and self.groups and self.limits.max_group_pct is None:
            raise ValueError("limits.max_group_pct is required when go_live is configured with groups")
        seen: dict[str, str] = {}
        for name, members in self.groups.items():
            for ticker in members:
                if ticker not in self.universe:
                    raise ValueError(f"groups.{name}: {ticker} is not in the universe")
                if ticker in seen:
                    raise ValueError(f"{ticker} is in two groups: {seen[ticker]} and {name}")
                seen[ticker] = name
        for ticker in self.currencies:
            if ticker not in self.universe:
                raise ValueError(f"currencies: {ticker} is not in the universe")
        if self.earnings_blackout is not None:
            for ticker in self.earnings_blackout.dates:
                if ticker not in self.universe:
                    raise ValueError(f"earnings_blackout.dates: {ticker} is not in the universe")
        event_policy = self.watch.review_event_policy if self.watch else None
        if event_policy and event_policy.enabled and not self.watch.enabled:
            raise ValueError("watch must be enabled when review events are enabled")
        return self

    @field_validator("universe")
    @classmethod
    def _normalize_universe(cls, value: list[str]) -> list[str]:
        symbols = [s.strip().upper() for s in value if s and s.strip()]
        if not symbols:
            raise ValueError("universe must list at least one symbol")
        return symbols

    @field_validator("groups")
    @classmethod
    def _normalize_groups(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        groups = {}
        for name, members in value.items():
            if not name.strip():
                raise ValueError("a group needs a name")
            tickers = [t.strip().upper() for t in members if t and t.strip()]
            if not tickers:
                raise ValueError(f"group {name} lists no tickers")
            groups[name.strip()] = tickers
        return groups

    @field_validator("currencies")
    @classmethod
    def _normalize_currencies(cls, value: dict[str, str]) -> dict[str, str]:
        out = {}
        for ticker, code in value.items():
            symbol, ccy = ticker.strip().upper(), str(code).strip().upper()
            if not symbol or len(ccy) != 3 or not ccy.isalpha():
                raise ValueError(f"currencies.{ticker}: use a 3-letter currency code")
            out[symbol] = ccy
        return out

    def group_of(self, ticker: str) -> str | None:
        symbol = ticker.strip().upper()
        return next((name for name, members in self.groups.items() if symbol in members), None)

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
