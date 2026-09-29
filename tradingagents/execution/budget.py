"""Time and quota budget for one execution run (spec 031). No LLM is used here.

The first paper run took 2.5 hours, ended after the close and lost 5 of 9
analyses to overload and network errors. This module plans which tickers can
finish before the close, holds back new work when the provider is failing, and
stops on quota errors.
"""

from __future__ import annotations

import math
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median

from tradingagents.execution.config import ExecutionConfig, RunBudget

QUOTA_ERROR = "OpenCodeGoQuotaError"
_MIN_SAMPLES = 3


@dataclass
class Plan:
    order: list[str]
    skipped: list[tuple[str, str]] = field(default_factory=list)


def plan_run(tickers: list[str], held: set[str], now: float, deadline: float | None,
             per_ticker_seconds: float, workers: int) -> Plan:
    """Held positions first, then the configured order; drop what cannot finish before the deadline."""
    ordered = [t for t in tickers if t in held] + [t for t in tickers if t not in held]
    if deadline is None:
        return Plan(ordered)
    order, skipped = [], []
    for ticker in ordered:
        finish = now + math.ceil((len(order) + 1) / max(1, workers)) * per_ticker_seconds
        if finish <= deadline:
            order.append(ticker)
        else:
            skipped.append((ticker, "no_time"))
    return Plan(order, skipped)


def estimate_ticker_seconds(events: list[dict], default: float) -> float:
    """Median over past votes of the slowest run: what one ticker takes with runs in parallel."""
    slowest = [max(r["seconds"] for r in e["payload"]["runs"] if r.get("seconds") is not None)
               for e in events if e["type"] == "vote" and e["payload"].get("runs")
               and any(r.get("seconds") is not None for r in e["payload"]["runs"])]
    return float(median(slowest)) if slowest else float(default)


class RunGovernor:
    """Admits tickers while there is time, quota and provider health for them."""

    def __init__(self, deadline: float | None, workers: int, budget: RunBudget,
                 analyses_today: int = 0, runs_per_ticker: int = 1,
                 clock: Callable[[], float] = time.time):
        self.deadline, self.workers, self.budget = deadline, max(1, workers), budget
        self.analyses_today, self.runs_per_ticker, self._clock = analyses_today, runs_per_ticker, clock
        self._active, self._quota = 0, False
        self._samples: list[tuple[float, bool]] = []
        self._cond = threading.Condition()

    def limit(self) -> int:
        with self._cond:
            return self._limit_locked()

    def _limit_locked(self) -> int:
        cutoff = self._clock() - self.budget.failure_window_minutes * 60
        recent = [ok for at, ok in self._samples if at >= cutoff]
        if len(recent) >= _MIN_SAMPLES and (1 - sum(recent) / len(recent)) > self.budget.failure_rate_threshold:
            return max(1, self.workers - 1)
        return self.workers

    def _stop_reason(self, runs: int) -> str | None:
        if self._quota:
            return "quota"
        if self.deadline is not None and self._clock() >= self.deadline:
            return "deadline"
        cap = self.budget.max_analyses_per_day
        if cap is not None and self.analyses_today + runs > cap:
            return "daily_cap"
        return None

    def enter(self, ticker: str, runs: int | None = None) -> str | None:
        """Wait for a slot; a skip reason if the run must not start this ticker."""
        runs = runs if runs is not None else self.runs_per_ticker
        with self._cond:
            while True:
                reason = self._stop_reason(runs)
                if reason:
                    return reason
                if self._active < self._limit_locked():
                    self._active += 1
                    self.analyses_today += runs
                    return None
                self._cond.wait(timeout=0.2)

    def leave(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()

    def observe(self, error: str | None) -> None:
        """Record the result of one analysis: ``None`` for success, else the error class name."""
        with self._cond:
            self._samples.append((self._clock(), error is None))
            if error == QUOTA_ERROR:
                self._quota = True
            self._cond.notify_all()


def usage_by_day(events: list[dict]) -> list[dict]:
    """Analyses, minutes, tokens and failures per local day, from the audit ledger."""
    days: dict[str, dict] = defaultdict(lambda: {"analyses": 0, "minutes": 0.0, "tokens": 0, "failures": 0})
    for e in events:
        day = days[datetime.fromtimestamp(e["at"]).strftime("%Y-%m-%d")]
        p = e["payload"]
        if e["type"] == "analysis_started":
            day["analyses"] += 1
        elif e["type"] == "llm_timings":
            nodes = p.get("by_node", {}).values()
            day["minutes"] = round(day["minutes"] + sum(n["seconds"] for n in nodes) / 60, 1)
            day["tokens"] += sum(n["input_tokens"] + n["output_tokens"] for n in nodes)
        elif e["type"] == "ticker_error":
            day["failures"] += 1
        elif e["type"] == "vote":
            day["failures"] += sum(1 for r in p.get("runs", []) if r.get("error"))
    return [{"date": d, **v} for d, v in sorted(days.items())]


def project(config: ExecutionConfig, per_ticker_seconds: float, workers: int) -> dict:
    """What one run of the configured universe costs: tickers, analyses and wall minutes."""
    tickers = len(config.universe)
    return {"tickers": tickers, "analyses": tickers * config.vote_runs,
            "minutes": round(math.ceil(tickers / max(1, workers)) * per_ticker_seconds / 60, 1)}
