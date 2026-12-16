"""Confidence intervals for the go-live criteria (spec 039).

Pure, deterministic and dependency-free: a point estimate on a handful of paper
decisions says little, so the criteria compare the interval's lower bound.
All values are percentages for hit rates; mean intervals keep the input unit.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist

MIN_OBSERVATIONS = 5


@dataclass(frozen=True)
class Interval:
    """A two-sided interval at ``confidence_level``; bounds are None with a ``reason`` when unavailable."""

    n: int
    point: float | None
    low: float | None
    high: float | None
    confidence_level: float
    reason: str | None = None


def _unavailable(n: int, point: float | None, confidence: float, reason: str) -> Interval:
    return Interval(n=n, point=point, low=None, high=None, confidence_level=confidence, reason=reason)


def wilson_interval(hits: int, n: int, confidence: float) -> Interval:
    """Wilson score interval for a hit rate, in percent."""
    if n < MIN_OBSERVATIONS:
        point = hits / n * 100 if n else None
        return _unavailable(n, point, confidence, f"fewer than {MIN_OBSERVATIONS} evaluated decisions")
    z = NormalDist().inv_cdf(1 - (1 - confidence) / 2)
    p = hits / n
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return Interval(n=n, point=p * 100, low=max(0.0, center - half) * 100,
                    high=min(1.0, center + half) * 100, confidence_level=confidence)


def _t_quantile(probability: float, degrees: int) -> float:
    """Student-t quantile by the Cornish-Fisher expansion about the normal quantile.

    Accurate to about 0.005 for 4 or more degrees of freedom, which is all the
    interval needs (at least five observations).
    """
    z = NormalDist().inv_cdf(probability)
    nu = float(degrees)
    g1 = (z**3 + z) / 4
    g2 = (5 * z**5 + 16 * z**3 + 3 * z) / 96
    g3 = (3 * z**7 + 19 * z**5 + 17 * z**3 - 15 * z) / 384
    return z + g1 / nu + g2 / nu**2 + g3 / nu**3


def mean_interval(values: list[float], confidence: float) -> Interval:
    """t-based interval for a mean; unavailable for tiny samples, zero variance or bad input."""
    n = len(values)
    if any(not math.isfinite(v) for v in values):
        return _unavailable(n, None, confidence, "non-finite observation")
    if n < MIN_OBSERVATIONS:
        point = sum(values) / n if n else None
        return _unavailable(n, point, confidence, f"fewer than {MIN_OBSERVATIONS} evaluated decisions")
    mean = sum(values) / n
    variance = sum((v - mean) ** 2 for v in values) / (n - 1)
    if variance == 0:
        return _unavailable(n, mean, confidence, "zero variance in the observations")
    half = _t_quantile(1 - (1 - confidence) / 2, n - 1) * math.sqrt(variance / n)
    return Interval(n=n, point=mean, low=mean - half, high=mean + half, confidence_level=confidence)
