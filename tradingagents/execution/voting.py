"""Majority vote across independent analyses of one ticker (spec 026).

The same inputs can yield opposite ratings from one run to the next, so an
order is proposed only when a strict majority of the completed runs agrees on
a direction. Research on multi-agent debate finds that voting over
independent answers explains most of what debate is credited with.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

DIRECTION = {"Buy": "buy", "Overweight": "buy", "Hold": "neutral",
             "Underweight": "sell", "Sell": "sell"}


@dataclass
class Vote:
    ratings: list[str | None]
    result: str | None               # "buy", "sell", "neutral" or None (no order)
    agreeing: int = 0
    reason: str | None = None        # "no_quorum" or "no_consensus" when result is None
    directions: list[str | None] = field(default_factory=list)

    @property
    def completed(self) -> int:
        return sum(d is not None for d in self.directions)

    @property
    def agreement(self) -> float:
        return self.agreeing / len(self.ratings) if self.ratings else 0.0


def tally(ratings: list[str | None], quorum: int) -> Vote:
    """Vote over run ratings; ``None`` (or an unknown rating) is a failed run with no vote."""
    directions = [DIRECTION.get(r) if r else None for r in ratings]
    completed = [d for d in directions if d is not None]
    if len(completed) < quorum:
        return Vote(ratings, None, reason="no_quorum", directions=directions)
    direction, count = Counter(completed).most_common(1)[0]
    if count * 2 <= len(completed):
        return Vote(ratings, None, reason="no_consensus", directions=directions)
    return Vote(ratings, direction, agreeing=count, directions=directions)


def summary(vote: Vote) -> str:
    """``"2/3 agree (Sell, Sell, Overweight)"``; failed runs show as ``-``."""
    return f"{vote.agreeing}/{len(vote.ratings)} agree ({', '.join(r or '-' for r in vote.ratings)})"
