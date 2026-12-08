"""Frequency-aware return and risk metrics for historical scenario evaluation."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class AnnualizationConvention:
    periods_per_year: float | None
    description: str
    reason: str | None = None


@dataclass(frozen=True)
class AnnualizedRiskMetrics:
    annualized_volatility_pct: float | None
    sharpe_ratio: float | None
    reason: str | None = None


_INTRADAY_MINUTES = {
    "1m": 1,
    "2m": 2,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "1h": 60,
    "90m": 90,
}
_STOCK_LIKE = {"stock", "fund", "bond"}


def annualization_convention(
    intervals: Iterable[str | None], asset_types: Iterable[str]
) -> AnnualizationConvention:
    """Resolve periods/year only when one supported market convention applies.

    Daily and intraday equity bars use 252 trading sessions/year and a 390-minute
    regular session. Daily crypto bars use a 365-day year. Higher-level bars use
    the conventional trading periods/year for their interval.
    """
    interval_values = list(intervals)
    normalized = {
        value.strip().lower()
        for value in interval_values
        if isinstance(value, str) and value.strip()
    }
    if not interval_values or any(value is None or not str(value).strip() for value in interval_values):
        return AnnualizationConvention(None, "unknown interval", "missing interval metadata")
    if len(normalized) != 1:
        return AnnualizationConvention(None, "mixed intervals", "mixed intervals")
    interval = next(iter(normalized))
    if interval == "60m":
        interval = "1h"
    assets = {value.strip().lower() for value in asset_types if isinstance(value, str) and value.strip()}
    if not assets:
        return AnnualizationConvention(
            None, f"interval {interval}", "unsupported interval/asset combination: missing asset type"
        )

    if interval == "1d" and assets == {"crypto"}:
        return AnnualizationConvention(365.0, "1d crypto bars; 365 periods/year")
    if assets <= _STOCK_LIKE:
        if interval in _INTRADAY_MINUTES:
            periods = 252.0 * 390 / _INTRADAY_MINUTES[interval]
            return AnnualizationConvention(
                periods,
                f"{interval} equity bars; 252 sessions/year × 390 minutes/session",
            )
        periods_by_interval = {
            "1d": 252.0,
            "5d": 252.0 / 5,
            "1wk": 52.0,
            "1mo": 12.0,
            "3mo": 4.0,
        }
        if interval in periods_by_interval:
            return AnnualizationConvention(
                periods_by_interval[interval],
                f"{interval} equity bars; {periods_by_interval[interval]:g} periods/year",
            )

    return AnnualizationConvention(
        None,
        f"unsupported interval/asset combination ({interval}, {','.join(sorted(assets))})",
        f"unsupported interval/asset combination: {interval}, {','.join(sorted(assets))}",
    )


def annualized_risk_metrics(
    returns: Iterable[float], periods_per_year: float | None
) -> AnnualizedRiskMetrics:
    values = [float(value) for value in returns]
    if periods_per_year is None or not math.isfinite(periods_per_year) or periods_per_year <= 0:
        return AnnualizedRiskMetrics(None, None, "annualized metrics unavailable: unsupported interval")
    if len(values) < 20:
        return AnnualizedRiskMetrics(None, None, "fewer than 20 return observations")
    if any(not math.isfinite(value) for value in values):
        return AnnualizedRiskMetrics(None, None, "non-finite return observation")
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    volatility = math.sqrt(variance * periods_per_year) * 100
    sharpe = mean / math.sqrt(variance) * math.sqrt(periods_per_year) if variance > 0 else None
    reason = "Sharpe unavailable with zero return variance" if variance == 0 else None
    return AnnualizedRiskMetrics(volatility, sharpe, reason)
