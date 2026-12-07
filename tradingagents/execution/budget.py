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
from zoneinfo import ZoneInfo

from tradingagents.execution.config import ExecutionConfig, RunBudget

QUOTA_ERROR = "OpenCodeGoQuotaError"
_MIN_SAMPLES = 3
_NEW_YORK = ZoneInfo("America/New_York")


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


def new_york_session_date(at: float) -> str:
    """The civil date used for market-session analysis accounting."""
    if (isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at)):
        raise ValueError("analysis timestamp must be finite")
    return datetime.fromtimestamp(at, _NEW_YORK).date().isoformat()


def analyses_on_session(events: list[dict], session_date: str) -> int:
    """Count every analysis unit already started in one New York session."""
    return sum(
        1 for event in events
        if event.get("type") == "analysis_started"
        and new_york_session_date(event["at"]) == session_date
    )


def daily_plan_reserve_remaining(events: list[dict], session_date: str,
                                 plan_order: list[str], vote_runs: int,
                                 run_id: str) -> int:
    """Unstarted vote units reserved for the current daily run plan.

    Legacy analysis events without an ``origin`` or ``run_id`` are treated as
    daily starts, conservatively consuming the matching planned ticker's reserve.
    """
    if vote_runs <= 0:
        raise ValueError("vote_runs must be positive")
    tickers = list(dict.fromkeys(t.strip().upper() for t in plan_order if t.strip()))
    started: dict[str, int] = defaultdict(int)
    eligible = set(tickers)
    for event in events:
        if event.get("type") != "analysis_started":
            continue
        if new_york_session_date(event["at"]) != session_date:
            continue
        payload = event.get("payload") or {}
        ticker = str(payload.get("ticker") or "").strip().upper()
        if ticker not in eligible:
            continue
        if payload.get("origin") not in (None, "daily"):
            continue
        if payload.get("run_id") not in (None, run_id):
            continue
        started[ticker] += 1
    return sum(max(0, vote_runs - min(vote_runs, started[ticker])) for ticker in tickers)


def event_budget_decision(*, cap: int, used_analyses: int, vote_runs: int,
                          daily_reserve_remaining: int, event_jobs_started: int,
                          max_event_jobs: int) -> tuple[bool, str | None]:
    """Admit only a full vote set that fits after daily plan reservation."""
    if min(cap, vote_runs, max_event_jobs) <= 0 or min(
            used_analyses, daily_reserve_remaining, event_jobs_started) < 0:
        raise ValueError("analysis budget values are invalid")
    if event_jobs_started >= max_event_jobs:
        return False, "event_job_cap"
    if used_analyses + vote_runs > cap:
        return False, "daily_cap"
    if used_analyses + vote_runs + daily_reserve_remaining > cap:
        return False, "daily_plan_reserved"
    return True, None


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

    def quota_exhausted(self) -> bool:
        """Shared terminal stop checked before starting every admitted analysis."""
        with self._cond:
            return self._quota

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
    """Analyses, minutes, tokens and failures per New York session date."""
    days: dict[str, dict] = defaultdict(lambda: {"analyses": 0, "minutes": 0.0, "tokens": 0, "failures": 0})
    for e in events:
        day = days[new_york_session_date(e["at"])]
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
            day["failures"] += sum(1 for r in p.get("runs", []) if r.get("error") and not r.get("skipped"))
    return [{"date": d, **v} for d, v in sorted(days.items())]


def project(config: ExecutionConfig, per_ticker_seconds: float, workers: int) -> dict:
    """What one run of the configured universe costs: tickers, analyses and wall minutes."""
    tickers = len(config.universe)
    return {"tickers": tickers, "analyses": tickers * config.vote_runs,
            "minutes": round(math.ceil(tickers / max(1, workers)) * per_ticker_seconds / 60, 1)}
