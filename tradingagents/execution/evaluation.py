"""Paper-period evaluation and the go-live gate (spec 027).

Decisions, equity and timings are read back from the hash-chained audit ledger,
so the report describes what was audited, not a second copy that could drift.
Prices are read after the horizon has passed; an unavailable horizon is
excluded from the rates, never counted as a loss.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from statistics import mean

import pandas as pd

from tradingagents.execution.config import GoLiveCriteria, HardLimits
from tradingagents.execution.models import IntentState, OrderIntent, OrderSide
from tradingagents.execution.voting import DIRECTION

HORIZONS = (5, 20)
BENCHMARK = "SPY"
_SENT = {IntentState.SUBMITTING, IntentState.SUBMITTED, IntentState.UNKNOWN}


def config_tag(config: dict | None, votes: int = 1) -> str:
    """The settings that shape a decision, as a short readable key for comparisons."""
    config = config or {}
    return "|".join([
        f"debate={config.get('debate_mode') or 'sequential'}",
        f"analysts={'parallel' if config.get('parallel_analysts') else 'sequential'}",
        f"votes={votes}",
        f"max_tokens={config.get('max_tokens') or 'none'}",
        f"rm={config.get('research_manager_llm') or '-'}",
        f"pm={config.get('portfolio_manager_llm') or '-'}",
    ])


@dataclass
class DecisionRecord:
    ticker: str
    date: str
    direction: str | None            # buy, sell, neutral or None (no decision)
    rating: str
    sent: bool
    config_tag: str
    agreement: float | None = None   # share of runs agreeing, when voted
    voted: bool = False


def collect_decisions(events: list[dict], intents: list[OrderIntent]) -> list[DecisionRecord]:
    """One record per ticker and day, the last one audited."""
    sent = {(i.ticker, i.trade_date) for i in intents if i.state in _SENT}
    records: dict[tuple[str, str], DecisionRecord] = {}
    for event in events:
        p = event["payload"]
        if event["type"] not in ("vote", "decision") or not p.get("trade_date") or not p.get("ticker"):
            continue
        key = (p["ticker"], p["trade_date"])
        if event["type"] == "vote":
            runs = p.get("runs") or []
            direction = p.get("result")
            records[key] = DecisionRecord(
                p["ticker"], p["trade_date"], direction, p.get("summary", ""), key in sent,
                p.get("config_tag", ""), voted=True,
                agreement=(p.get("agreeing", 0) / len(runs)) if runs else 0.0)
        elif not p.get("vote"):
            rating = p.get("rating") or ""
            records[key] = DecisionRecord(p["ticker"], p["trade_date"], DIRECTION.get(rating), rating,
                                          key in sent, p.get("config_tag", ""))
    return list(records.values())


def outcome(series: pd.Series | None, day: str, horizon: int) -> float | None:
    """Return over ``horizon`` trading days after ``day``; None when not yet observable."""
    if series is None or len(series) == 0:
        return None
    start = series.index.searchsorted(pd.Timestamp(day), side="right") - 1
    if start < 0 or start + horizon >= len(series):
        return None
    return float(series.iloc[start + horizon] / series.iloc[start] - 1)


def _directional(direction: str | None, ret: float | None, base: float | None):
    """(hit, excess) of a buy or sell decision, or (None, None) when not measurable."""
    if direction not in ("buy", "sell") or ret is None or base is None:
        return None, None
    sign = 1 if direction == "buy" else -1
    return sign * ret > 0, sign * (ret - base)


def _drawdown_pct(events: list[dict]) -> float:
    peak, worst = None, 0.0
    for event in events:
        if event["type"] != "equity":
            continue
        equity = event["payload"]["equity"]
        peak = equity if peak is None else max(peak, equity)
        worst = max(worst, (peak - equity) / peak * 100 if peak else 0.0)
    return round(worst, 2)


def _breaches(intents: list[OrderIntent], limits: HardLimits) -> int:
    cap = limits.allocated_capital * limits.max_position_pct / 100
    sent = [i for i in intents if i.state in _SENT]
    over_size = sum(1 for i in sent if i.side == OrderSide.BUY and i.qty * i.reference_price > cap * 1.0001)
    per_day = defaultdict(int)
    for i in sent:
        per_day[i.trade_date] += 1
    return over_size + sum(1 for n in per_day.values() if n > limits.max_orders_per_day)


def _pct(part: int, whole: int) -> float | None:
    return round(part / whole * 100, 1) if whole else None


def _metrics(records: list[DecisionRecord], close_of: Callable[[str], pd.Series | None]):
    """Hit rate and excess return at each horizon for a set of decisions."""
    out = {}
    cache: dict[str, pd.Series | None] = {}

    def series(symbol):
        if symbol not in cache:
            cache[symbol] = close_of(symbol)
        return cache[symbol]

    for horizon in HORIZONS:
        hits, excess = [], []
        for r in records:
            hit, ex = _directional(r.direction, outcome(series(r.ticker), r.date, horizon),
                                   outcome(series(BENCHMARK), r.date, horizon))
            if hit is not None:
                hits.append(hit)
                excess.append(ex * 100)
        out[f"hit_rate_{horizon}d_pct"] = _pct(sum(hits), len(hits))
        out[f"avg_excess_return_{horizon}d_pct"] = round(mean(excess), 2) if excess else None
        out[f"evaluated_{horizon}d"] = len(hits)
    return out


@dataclass
class Report:
    metrics: dict
    criteria: list[dict]
    by_tag: dict
    passed: bool
    fingerprint: str
    period: dict = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps({"passed": self.passed, "fingerprint": self.fingerprint,
                           "period": self.period, "metrics": self.metrics,
                           "criteria": self.criteria, "by_config": self.by_tag}, indent=2)

    def to_markdown(self) -> str:
        m = self.metrics
        lines = [f"# Paper evaluation — {'PASS' if self.passed else 'FAIL'} ({self.fingerprint})", "",
                 f"Period: {self.period.get('first')} to {self.period.get('last')} "
                 f"({m['weeks']} weeks), {m['decisions']} decisions.", "",
                 "| criterion | value | threshold | ok |", "|---|---|---|---|"]
        for c in self.criteria:
            lines.append(f"| {c['name']} | {c['value']} | {c['threshold']} | {'yes' if c['ok'] else 'NO'} |")
        lines += ["", "## Metrics", ""] + [f"- {k}: {v}" for k, v in m.items()]
        if self.by_tag:
            lines += ["", "## By configuration", "",
                      "| configuration | decisions | hit rate 20d % | avg excess 20d % |", "|---|---|---|---|"]
            for tag, t in self.by_tag.items():
                lines.append(f"| {tag} | {t['decisions']} | {t['hit_rate_20d_pct']} | "
                             f"{t['avg_excess_return_20d_pct']} |")
        return "\n".join(lines) + "\n"


def build_report(events: list[dict], intents: list[OrderIntent], limits: HardLimits,
                 close_of: Callable[[str], pd.Series | None], criteria: GoLiveCriteria,
                 today: date | None = None) -> Report:
    records = collect_decisions(events, intents)
    metrics = _metrics(records, close_of)
    dates = sorted(datetime.strptime(r.date, "%Y-%m-%d").date() for r in records)
    weeks = round(((dates[-1] - dates[0]).days + 1) / 7, 1) if dates else 0.0
    voted = [r for r in records if r.voted]
    timings = [e["payload"]["by_node"] for e in events if e["type"] == "llm_timings"]
    runs_seconds = [sum(n["seconds"] for n in t.values()) for t in timings]
    runs_tokens = [sum(n["input_tokens"] + n["output_tokens"] for n in t.values()) for t in timings]
    metrics.update({
        "decisions": len(records), "weeks": weeks, "orders_sent": sum(r.sent for r in records),
        "max_drawdown_pct": _drawdown_pct(events), "limit_breaches": _breaches(intents, limits),
        "consensus_rate_pct": _pct(sum(1 for r in voted if r.direction is not None), len(voted)),
        "inconsistency_pct": _pct(sum(1 for r in voted if r.agreement != 1.0), len(voted)),
        "avg_seconds_per_run": round(mean(runs_seconds), 1) if runs_seconds else None,
        "avg_tokens_per_run": round(mean(runs_tokens)) if runs_tokens else None,
        "as_of": str(today or date.today()),
    })

    def check(name, value, threshold, ok):
        return {"name": name, "value": value, "threshold": threshold,
                "ok": bool(value is not None and ok(value, threshold))}

    results = [
        check("min_weeks", metrics["weeks"], criteria.min_weeks, lambda v, t: v >= t),
        check("min_decisions", metrics["decisions"], criteria.min_decisions, lambda v, t: v >= t),
        check("min_hit_rate_20d_pct", metrics["hit_rate_20d_pct"], criteria.min_hit_rate_20d_pct,
              lambda v, t: v >= t),
        check("max_drawdown_pct", metrics["max_drawdown_pct"], criteria.max_drawdown_pct,
              lambda v, t: v <= t),
        check("min_avg_excess_return_pct", metrics["avg_excess_return_20d_pct"],
              criteria.min_avg_excess_return_pct, lambda v, t: v >= t),
        check("max_inconsistency_pct", metrics["inconsistency_pct"], criteria.max_inconsistency_pct,
              lambda v, t: v <= t),
        check("limit_breaches", metrics["limit_breaches"], 0, lambda v, t: v == t),
    ]
    by_tag = {}
    groups = defaultdict(list)
    for r in records:
        groups[r.config_tag or "unknown"].append(r)
    for tag, group in groups.items():
        by_tag[tag] = {"decisions": len(group), **_metrics(group, close_of)}
    digest = hashlib.sha256(json.dumps([metrics, results], sort_keys=True, default=str).encode())
    return Report(metrics, results, by_tag, all(c["ok"] for c in results), digest.hexdigest()[:12],
                  {"first": str(dates[0]) if dates else None, "last": str(dates[-1]) if dates else None})
