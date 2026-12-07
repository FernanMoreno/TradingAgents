"""Paper-period evaluation and the go-live gate (spec 027).

Decisions, equity and timings are read back from the hash-chained audit ledger,
so the report describes what was audited, not a second copy that could drift.
Prices are read after the horizon has passed; an unavailable horizon is
excluded from the rates, never counted as a loss.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from statistics import mean

import pandas as pd

from tradingagents.execution.config import GoLiveCriteria, HardLimits, ProtectionPolicy
from tradingagents.execution.models import (
    BrokerOrder,
    BrokerSnapshot,
    IntentState,
    OrderIntent,
    OrderSide,
)
from tradingagents.execution.risk import TERMINAL_ORDER_STATUSES, risk_context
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
        f"digest={'true' if config.get('digest_reports') is True else 'false'}",
        f"concise={'true' if config.get('concise_reports') is True else 'false'}",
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
    run_id: str | None = None
    account_mode: str | None = None


def collect_decisions(events: list[dict], intents: list[OrderIntent]) -> list[DecisionRecord]:
    """One record per ticker and day, the last one audited."""
    sent = {(i.ticker, i.trade_date, i.run_id) for i in intents if i.state in _SENT and i.mode == "paper"}
    records: dict[tuple[str, str], DecisionRecord] = {}
    for event in events:
        p = event["payload"]
        if event["type"] not in ("vote", "decision") or not p.get("trade_date") or not p.get("ticker"):
            continue
        if p.get("account_mode") == "live":
            continue
        key = (p["ticker"], p["trade_date"])
        run_id, mode = p.get("run_id"), p.get("account_mode")
        was_sent = (*key, run_id) in sent if run_id else any(s[:2] == key for s in sent)
        if event["type"] == "vote":
            runs = p.get("runs") or []
            direction = p.get("result")
            records[key] = DecisionRecord(
                p["ticker"], p["trade_date"], direction, p.get("summary", ""), was_sent,
                p.get("config_tag", ""), voted=True,
                agreement=(p.get("agreeing", 0) / len(runs)) if runs else 0.0,
                run_id=run_id, account_mode=mode)
        elif not p.get("vote"):
            rating = p.get("rating") or ""
            records[key] = DecisionRecord(p["ticker"], p["trade_date"], DIRECTION.get(rating), rating,
                                          was_sent, p.get("config_tag", ""),
                                          run_id=run_id, account_mode=mode)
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


def _drawdown_pct(equities: list[float]) -> float | None:
    """Drawdown between supported paper samples; no trajectory means unknown."""
    if len(equities) < 2:
        return None
    peak, worst = None, 0.0
    for equity in equities:
        peak = equity if peak is None else max(peak, equity)
        worst = max(worst, (peak - equity) / peak * 100 if peak else 0.0)
    return worst


def _legacy_breaches(intents: list[OrderIntent], uncovered: list[OrderIntent], limits: HardLimits) -> int:
    """Retain the old partial diagnostics only where historical inputs are absent."""
    cap = limits.allocated_capital * limits.max_position_pct / 100
    over_size = sum(1 for i in uncovered if i.side == OrderSide.BUY
                    and i.qty * i.reference_price > cap * 1.0001)
    per_day = defaultdict(int)
    unknown_days = {getattr(i, "execution_date", None) or i.trade_date for i in uncovered}
    for i in intents:
        per_day[getattr(i, "execution_date", None) or i.trade_date] += 1
    return over_size + sum(1 for day, n in per_day.items()
                           if day in unknown_days and n > limits.max_orders_per_day)


def _recorded_limits(payload: dict) -> HardLimits | None:
    try:
        limits = HardLimits.model_validate(payload.get("limits"))
        return limits if all(math.isfinite(v) for v in limits.model_dump().values()) else None
    except (ValueError, TypeError):
        return None


def _evidence_inputs(payload: dict) -> tuple[BrokerSnapshot, HardLimits] | None:
    """Versioned, complete, finite paper inputs; model defaults cannot fill evidence gaps."""
    required = {"cash", "equity", "day_pl", "positions", "position_values", "open_orders",
                "market_open", "account_mode"}
    if type(payload.get("version")) is not int or payload["version"] != 1:
        return None
    raw = payload.get("snapshot")
    if not isinstance(raw, dict) or not required <= raw.keys():
        return None
    try:
        snapshot = BrokerSnapshot.model_validate(raw)
        limits = _recorded_limits(payload)
        if (snapshot.account_mode != "paper" or snapshot.equity <= 0
                or not all(math.isfinite(v) for v in (snapshot.cash, snapshot.equity, snapshot.day_pl))
                or limits is None
                or not risk_context(snapshot, "", 1.0)["complete"]):
            return None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    return snapshot, limits


def _observation_inputs(payload: dict) -> tuple[BrokerSnapshot, HardLimits] | None:
    if (payload.get("account_mode") != "paper" or not payload.get("run_id")
            or not payload.get("ticker") or not payload.get("trade_date")):
        return None
    return _evidence_inputs(payload)


_INTENT_MATCH_FIELDS = ("intent_id", "client_order_id", "run_id", "ticker", "trade_date",
                        "execution_date", "side", "qty", "reference_price", "limit_price", "mode")


def _submission_evidence(events: list[dict], intent: OrderIntent) -> dict | None:
    """Freeze evidence at the first submission/uncertainty boundary, never a later retry."""
    related = [e for e in events if e.get("intent_id") == intent.intent_id]
    candidate = None
    queued = False
    for event in related:
        kind, payload = event["type"], event["payload"]
        if kind in ("submitted", "unknown_result", "submitting"):
            break
        if kind == "pending":
            queued, candidate = True, None
        elif kind == "gate_evidence":
            # A malformed latest attempt invalidates older good evidence too.
            candidate = payload
    if candidate is None or candidate.get("stage") not in ("proposal", "approved"):
        return None
    if queued and candidate.get("stage") != "approved":
        return None
    if (type(candidate.get("version")) is not int or candidate["version"] != 1
            or candidate.get("ok") is not True):
        return None
    try:
        effective = OrderIntent.model_validate(candidate.get("intent"))
        if (any(getattr(effective, k, None) != getattr(intent, k, None) for k in _INTENT_MATCH_FIELDS)
                or not all(math.isfinite(v) for v in (effective.reference_price, effective.limit_price))):
            return None
    except (ValueError, TypeError):
        return None
    return candidate


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _gate_breaches(payload: dict, intent: OrderIntent) -> int:
    """Count independently supported violations; missing inputs never prove compliance."""
    raw = payload.get("snapshot")
    if not isinstance(raw, dict) or raw.get("account_mode") != "paper":
        return 0
    limits = _recorded_limits(payload)
    if limits is None:
        return 0
    try:
        context = risk_context(BrokerSnapshot.model_validate(raw), intent.ticker, intent.reference_price)
    except (ValueError, TypeError, KeyError, AttributeError):
        context = None  # Scalar loss/cash/count checks do not need complete valuation/order metadata.
    loss, cash, equity = raw.get("day_pl"), raw.get("cash"), raw.get("equity")
    count, failures = payload.get("orders_sent_before"), payload.get("consecutive_failures_before")
    holdings = raw.get("positions")
    held = (holdings.get(intent.ticker, 0) if isinstance(holdings, dict)
            and all(_finite(q) for q in holdings.values()) else None)
    breaches = [
        raw.get("market_open") is False,
        _finite(loss) and loss <= -limits.allocated_capital * limits.max_daily_loss_pct / 100,
        type(count) is int and count >= limits.max_orders_per_day,
        abs(intent.limit_price - intent.reference_price)
        > intent.reference_price * limits.price_band_pct / 100 + 0.01,
    ]
    if intent.side == OrderSide.BUY:
        cost = intent.qty * intent.limit_price
        # Valid known reservations are lower bounds when other metadata is absent.
        # Exceeding a limit with that lower bound is still a proven violation.
        reserved = context["reserved_cash"] if context else 0
        capital = context["capital_used"] if context else 0
        value = ((held + (context["buy_qty"] if context else 0) + intent.qty)
                 * intent.reference_price if held is not None else None)
        breaches += [
            value is not None and value > limits.allocated_capital * limits.max_position_pct / 100 + 1e-6,
            value is not None and _finite(equity)
            and value > equity * limits.max_concentration_pct / 100 + 1e-6,
            capital + cost > limits.allocated_capital + 1e-6,
            _finite(cash) and cost + reserved > cash + 1e-6,
            type(failures) is int and failures >= limits.max_consecutive_failures,
        ]
    else:
        breaches.append(held is not None
                        and intent.qty + (context["sell_qty"] if context else 0) > held + 1e-6)
    return sum(breaches)


def _observed_breaches(snapshot: BrokerSnapshot, limits: HardLimits,
                       known_orders: dict[str, OrderIntent]) -> int:
    """Count sampled failed checks, including external commitments, without sale credits."""
    cap = min(limits.allocated_capital * limits.max_position_pct / 100,
              snapshot.equity * limits.max_concentration_pct / 100)
    values = {symbol: max(snapshot.position_values[symbol], 0)
              for symbol, qty in snapshot.positions.items() if qty}
    for order in snapshot.open_orders:
        if order.side == OrderSide.BUY and order.status not in TERMINAL_ORDER_STATUSES:
            remaining = order.qty - order.filled_qty
            if remaining:
                symbol = order.symbol.strip().upper()
                known = known_orders.get(order.client_order_id)
                # The gate sizes symbols at reference prices; only an earlier,
                # matching audit can supply that price for a local reservation.
                matched = (known is not None and known.ticker == symbol and known.side == order.side
                           and known.qty == order.qty and known.limit_price == order.limit_price)
                price = known.reference_price if matched else order.limit_price
                values[symbol] = values.get(symbol, 0) + remaining * price
    context = risk_context(snapshot, "", 1.0)
    return (sum(1 for value in values.values() if value > cap + 1e-6)
            + int(context["capital_used"] > limits.allocated_capital + 1e-6)
            + int(context["reserved_cash"] > snapshot.cash + 1e-6)
            + int(snapshot.day_pl <= -limits.allocated_capital * limits.max_daily_loss_pct / 100))


def _known_daily_loss(payload: dict) -> int:
    """Missing valuation cannot hide an independently recorded daily-loss violation."""
    if type(payload.get("version")) is not int or payload["version"] != 1:
        return 0
    raw = payload.get("snapshot")
    if (not isinstance(raw, dict) or raw.get("account_mode") != "paper"
            or payload.get("account_mode") != "paper"):
        return 0
    try:
        limits = HardLimits.model_validate(payload.get("limits"))
        loss = raw.get("day_pl")
        if (isinstance(loss, bool) or not isinstance(loss, (int, float)) or not math.isfinite(loss)
                or not all(math.isfinite(v) for v in limits.model_dump().values())):
            return 0
        return int(loss <= -limits.allocated_capital * limits.max_daily_loss_pct / 100)
    except (ValueError, TypeError):
        return 0


def _risk_metrics(events: list[dict], intents: list[OrderIntent], records: list[DecisionRecord],
                  limits: HardLimits, exit_plans: list[dict] = ()) -> dict:
    observations = {}
    last_observation = {}
    decision_coverage = {}
    known_orders = {}
    breaches = 0
    for index, event in enumerate(events):
        payload, kind = event["payload"], event["type"]
        key = (payload.get("ticker"), payload.get("trade_date"), payload.get("run_id"))
        if kind == "equity":
            inputs = _observation_inputs(payload)
            last_observation[key] = index if inputs is not None else None
            if inputs is not None:
                observations[index] = inputs[0].equity
                breaches += _observed_breaches(*inputs, known_orders)
            else:
                breaches += _known_daily_loss(payload)
        elif kind == "gate_evidence" and payload.get("ok") is True:
            if _evidence_inputs(payload) is not None:
                try:
                    known = OrderIntent.model_validate(payload.get("intent"))
                    if (known.mode == "paper" and known.intent_id == event.get("intent_id")
                            and math.isfinite(known.reference_price) and math.isfinite(known.limit_price)):
                        known_orders[known.client_order_id] = known
                except (ValueError, TypeError):
                    pass  # Unsupported evidence never supplies an invented reference price.
        elif ((kind == "vote" or (kind == "decision" and not payload.get("vote")))
              and payload.get("account_mode") != "live"):
            decision_coverage[key] = (last_observation.get(key)
                                      if payload.get("account_mode") == "paper"
                                      and payload.get("run_id") else None)
    selected_observations = [decision_coverage.get((r.ticker, r.date, r.run_id)) for r in records]
    uncovered_decisions = sum(index is None for index in selected_observations)
    duration = _duration_metrics(events, selected_observations)
    paper_orders = [i for i in intents if i.state in _SENT and i.mode == "paper"]
    uncovered_orders, legacy_orders = [], []
    for intent in paper_orders:
        evidence = _submission_evidence(events, intent)
        if (evidence is None or _evidence_inputs(evidence) is None
                or any(type(evidence.get(k)) is not int or evidence[k] < 0
                       for k in ("orders_sent_before", "consecutive_failures_before"))):
            uncovered_orders.append(intent)
        if evidence is not None:
            # Serialized exits cancel only their frozen, attributable stops.
            # Replay the same reservation exclusion as preflight, preserving
            # all foreign or changed commitments and every ordinary limit.
            plan = next((p for p in exit_plans if p["intent_id"] == intent.intent_id), None)
            replay = evidence
            if plan is not None:
                raw = evidence["snapshot"]
                frozen = {BrokerOrder.model_validate(s).id: BrokerOrder.model_validate(s)
                          for s in plan["stops"]}
                remaining = [o for o in raw["open_orders"]
                             if BrokerOrder.model_validate(o) != frozen.get(o.get("id"))]
                replay = {**evidence, "snapshot": {**raw, "open_orders": remaining}}
            breaches += _gate_breaches(replay, intent)
        if evidence is None or _recorded_limits(evidence) is None:
            legacy_orders.append(intent)
    breaches += _legacy_breaches(paper_orders, legacy_orders, limits)
    return {
        **duration,
        "limit_breaches": breaches,
        "max_drawdown_pct": _drawdown_pct(list(observations.values())),
        "paper_equity_samples": len(observations),
        "uncovered_decisions": uncovered_decisions, "uncovered_orders": len(uncovered_orders),
        "equity_evidence_complete": bool(records) and not uncovered_decisions and len(observations) >= 2,
        "risk_evidence_complete": bool(records) and not uncovered_decisions and not uncovered_orders,
    }


def _duration_metrics(events: list[dict], selected_observations: list[int | None]) -> dict:
    """Span of supported observations covering selected decisions, not analysis dates.

    This measures sampled evidence only; it does not establish continuous monitoring.
    Capture real time once: the report's historical performance label is not a clock.
    """
    now = time.time()
    timestamps = []
    for index in selected_observations:
        stamp = events[index].get("at") if index is not None else None
        if not _finite(stamp) or not 0 <= stamp <= now:
            continue
        try:
            datetime.fromtimestamp(stamp, timezone.utc)
        except (ValueError, OverflowError, OSError):
            continue
        timestamps.append(stamp)
    complete = len(timestamps) == len(selected_observations) and len(timestamps) >= 2
    first, last = (min(timestamps), max(timestamps)) if timestamps else (None, None)
    return {
        "duration_evidence_complete": complete,
        "weeks": (last - first) / (7 * 24 * 60 * 60) if len(timestamps) >= 2 else 0.0,
        "observation_first": datetime.fromtimestamp(first, timezone.utc).isoformat() if first is not None else None,
        "observation_last": datetime.fromtimestamp(last, timezone.utc).isoformat() if last is not None else None,
    }


def _pct(part: int, whole: int) -> float | None:
    return part / whole * 100 if whole else None


_PROTECTION_SCOPE = ("intent_id", "run_id", "ticker", "execution_date", "account_key",
                     "mode", "group_id", "position_epoch")


def _historical_time(value, now: float) -> bool:
    return _finite(value) and 0 <= value <= now


def _protection_certificate(events: list[dict], intent: OrderIntent, now: float) -> dict | None:
    """A terminal native-entry certificate, never a current repaired-stop observation.

    Producers must record a version-one protection_entry_plan before the first
    submission boundary and a broker-sourced protection_entry_evidence afterward.
    The plan is bound to the approved gate's actual account. Complete certificates
    describe every acquired quantity and a terminal parent remainder. No adapter
    currently lacking authentic first-fill evidence may manufacture this event.
    """
    if intent.entry_protection_mode == "post_fill":
        return None
    gate = _submission_evidence(events, intent)
    account = (gate or {}).get("snapshot", {}).get("account_key")
    related = [(n, e) for n, e in enumerate(events) if e.get("intent_id") == intent.intent_id]
    boundaries = [(n, e) for n, e in related
                  if e["type"] in ("submitting", "submitted", "unknown_result")]
    if not account or not intent.execution_date or not boundaries:
        return None
    boundary_index, boundary = boundaries[0]
    submitted_at = boundary.get("at")
    if not _historical_time(submitted_at, now):
        return None
    plans = [e for n, e in related if n < boundary_index and e["type"] == "protection_entry_plan"]
    if not plans:
        return None
    plan_event, plan = plans[-1], plans[-1]["payload"]
    expected = {"intent_id": intent.intent_id, "run_id": intent.run_id, "ticker": intent.ticker,
                "execution_date": intent.execution_date, "account_key": account, "mode": "paper"}
    if (type(plan.get("version")) is not int or plan["version"] != 1
            or any(plan.get(k) != v for k, v in expected.items())
            or any(not isinstance(plan.get(k), str) or not plan[k] for k in ("group_id", "position_epoch"))
            or plan.get("native_first_fill") is not True
            or not _historical_time(plan_event.get("at"), now)
            or plan_event["at"] > submitted_at
            or not _finite(plan.get("policy_pct")) or not 0 < plan["policy_pct"] < 100
            or not _finite(plan.get("stop_price")) or plan["stop_price"] <= 0):
        return None
    candidates = [(n, e) for n, e in related if e["type"] == "protection_entry_evidence"]
    if not candidates:
        return None
    accepted = None
    for index, event in candidates:
        p, recorded_at = event["payload"], event.get("at")
        if (index <= boundary_index or not _historical_time(recorded_at, now)
                or recorded_at < submitted_at or type(p.get("version")) is not int
                or p["version"] != 1 or p.get("complete") is not True
                or p.get("native_first_fill") is not True
                or any(p.get(k) != plan.get(k) for k in _PROTECTION_SCOPE)
                or p.get("submitted_at") != submitted_at
                or not _finite(p.get("filled_qty")) or not 0 < p["filled_qty"] <= intent.qty
                or p.get("parent_status") not in ("filled", "canceled")
                or (p["parent_status"] == "filled" and p["filled_qty"] != intent.qty)):
            return None
        fills = p.get("fills")
        if not isinstance(fills, list) or not fills:
            return None
        unique = {}
        for fill in fills:
            if not isinstance(fill, dict):
                return None
            identity = fill.get("fill_id")
            if (not isinstance(identity, str) or not identity
                    or not isinstance(fill.get("stop_order_id"), str) or not fill["stop_order_id"]
                    or any(not _finite(fill.get(k)) or fill[k] <= 0
                           for k in ("qty", "price", "stop_price"))
                    or not _finite(fill.get("covered_qty")) or fill["covered_qty"] != fill["qty"]
                    or fill.get("stop_status") != "active" or fill.get("source") != "broker"
                    or any(not _historical_time(fill.get(k), now)
                           for k in ("fill_at", "activation_at", "observed_at"))
                    or not submitted_at <= fill["activation_at"] <= fill["fill_at"]
                    <= fill["observed_at"] <= recorded_at
                    or datetime.fromtimestamp(fill["fill_at"], timezone.utc).date().isoformat()
                    != intent.execution_date
                    or fill["stop_price"] < max(plan["stop_price"],
                                                fill["price"] * (1 - plan["policy_pct"] / 100))):
                return None
            if identity in unique and unique[identity] != fill:
                return None
            unique[identity] = fill
        if sum(f["qty"] for f in unique.values()) != p["filled_qty"]:
            return None
        normalized = {**p, "fills": list(unique.values()), "policy_pct": plan["policy_pct"]}
        if accepted is not None and accepted != normalized:
            return None  # Conflicting histories never choose whichever certificate looks better.
        accepted = normalized
    return accepted


def _protection_stop_metrics(events: list[dict], certificates: dict, now: float) -> dict:
    """Price loss and adverse slippage on attributed confirmed stop fills only.

    entry_cost is the actual per-share acquisition basis, not a model reference.
    Fees remain separate; these diagnostics do not claim a net-of-fees loss bound.
    Missing or conflicting stop history makes aggregate diagnostics unknown.
    """
    unknown = {"protection_slippage_complete": False, "protection_price_loss_pct": None,
               "protection_adverse_slippage_pct": None, "protection_stop_exits": []}
    unique, sold, anchors = {}, defaultdict(float), {}
    anchor_fields = ("account_key", "mode", "ticker", "position_epoch", "stop_order_id", "protection_id")
    for event in events:
        p = event["payload"]
        if event["type"] in ("protection_placed", "protection_recovered"):
            key = tuple(p.get(k) for k in anchor_fields)
            if (type(p.get("version")) is int and p["version"] == 1
                    and p.get("mode") == "paper" and p.get("source") == "broker"
                    and all(isinstance(p.get(k), str) and p[k] for k in anchor_fields)
                    and all(_finite(p.get(k)) and p[k] > 0
                            for k in ("qty", "entry_cost", "stop_price", "policy_pct"))
                    and p["policy_pct"] < 100
                    and _historical_time(p.get("observed_at"), now)
                    and _historical_time(event.get("at"), now) and p["observed_at"] <= event["at"]):
                previous = anchors.get(key)
                if previous is not None and any(previous.get(k) != p.get(k)
                        for k in ("qty", "entry_cost", "stop_price", "policy_pct")):
                    anchors[key] = None
                elif key not in anchors:
                    anchors[key] = p
            else:
                anchors[key] = None
            continue
        if event["type"] == "protection" and p.get("action") == "triggered":
            return unknown  # A maintenance notice has no authenticated execution prices.
        if p.get("mode") == "live":
            continue
        if event["type"] == "protection_triggered":
            # Core maintenance currently supplies a terminal cumulative broker
            # snapshot. Its weighted average is authoritative for this whole
            # stop, but cannot be mixed with incremental fills or entry coverage.
            anchor = anchors.get(tuple(p.get(k) for k in anchor_fields))
            if (anchor is None or p.get("cumulative") is not True
                    or p.get("qty") != anchor["qty"] or p.get("entry_cost") != anchor["entry_cost"]
                    or p.get("trigger_price") != anchor["stop_price"]
                    or not isinstance(p.get("fill_id"), str)
                    or not p["fill_id"].startswith("terminal:")):
                return unknown
            cert = {**anchor, "fills": [{"qty": anchor["qty"], "price": anchor["entry_cost"],
                                          "fill_at": anchor["observed_at"],
                                          "stop_order_id": anchor["stop_order_id"]}]}
            p = {**p, "exit_kind": "stop_trigger"}
        elif event["type"] == "protection_stop_fill" and p.get("exit_kind") != "approved_discretionary":
            cert = certificates.get(event.get("intent_id"))
        else:
            continue
        if (cert is None or type(p.get("version")) is not int or p["version"] != 1
                or any(p.get(k) != cert.get(k) for k in _PROTECTION_SCOPE)
                or p.get("complete") is not True or p.get("exit_kind") != "stop_trigger"
                or p.get("source") != "broker"
                or not isinstance(p.get("fill_id"), str) or not p["fill_id"]
                or any(not _finite(p.get(k)) or p[k] <= 0
                       for k in ("qty", "fill_price", "entry_cost", "trigger_price", "policy_pct"))
                or p["policy_pct"] != cert["policy_pct"]
                or any(not _historical_time(p.get(k), now) for k in ("fill_at", "observed_at"))
                or not _historical_time(event.get("at"), now)
                or not p["fill_at"] <= p["observed_at"] <= event["at"]):
            return unknown
        acquired = [f for f in cert["fills"] if f["stop_order_id"] == p.get("stop_order_id")
                    and f["fill_at"] <= p["fill_at"]]
        acquired_qty = sum(f["qty"] for f in acquired)
        if (not acquired_qty or p["entry_cost"] != sum(f["qty"] * f["price"] for f in acquired) / acquired_qty):
            return unknown
        key = (p["account_key"], p["position_epoch"], p["fill_id"])
        if key in unique:
            if unique[key] != p:
                return unknown
            continue
        unique[key] = p
        quantity_key = (p["account_key"], p["position_epoch"], p["stop_order_id"])
        sold[quantity_key] += p["qty"]
        if sold[quantity_key] > acquired_qty:
            return unknown
    if not unique:
        return unknown
    groups = defaultdict(list)
    for p in unique.values():
        groups[(p["account_key"], p["position_epoch"])].append(p)
    exits = []
    for (account, epoch), fills in groups.items():
        qty = sum(f["qty"] for f in fills)
        basis = sum(f["qty"] * f["entry_cost"] for f in fills) / qty
        price = sum(f["qty"] * f["fill_price"] for f in fills) / qty
        trigger = sum(f["qty"] * f["trigger_price"] for f in fills) / qty
        loss = max(basis - price, 0) / basis * 100
        slip = max(trigger - price, 0) / basis * 100
        policy = sum(f["qty"] * f["policy_pct"] for f in fills) / qty
        exits.append({"account_key": account, "position_epoch": epoch, "filled_qty": qty,
                      "entry_basis": basis, "weighted_exit_price": price,
                      "weighted_trigger_price": trigger, "price_loss_pct": loss,
                      "adverse_slippage_pct": slip, "policy_pct": policy,
                      "price_loss_within_policy_plus_slippage": loss <= policy + slip,
                      "fees": sum(f["fees"] for f in fills) if all(
                          _finite(f.get("fees")) and f["fees"] >= 0 for f in fills) else None})
    basis_total = sum(f["qty"] * f["entry_cost"] for f in unique.values())
    return {"protection_slippage_complete": True, "protection_stop_exits": exits,
            "protection_price_loss_pct": sum(x["filled_qty"] * max(
                x["entry_basis"] - x["weighted_exit_price"], 0) for x in exits) / basis_total * 100,
            "protection_adverse_slippage_pct": sum(x["filled_qty"] * max(
                x["weighted_trigger_price"] - x["weighted_exit_price"], 0)
                for x in exits) / basis_total * 100}


def _post_fill_metrics(events: list[dict], entries: dict, now: float) -> dict:
    """Latest reported fill durations and observation bounds, never first-fill proof."""
    entries = {k: i for k, i in entries.items() if i.entry_protection_mode == "post_fill"}
    observations, observed_entries = [], set()
    observation_indices = {n for n, e in enumerate(events)
                           if e.get("intent_id") in entries and e["type"] == "post_fill_observation"}
    accepted_indices = set()
    scope_fields = ("account_key", "mode", "intent_id", "client_order_id", "ticker",
                    "run_id", "execution_date")
    for identity, entry in entries.items():
        related = [(n, e) for n, e in enumerate(events) if e.get("intent_id") == identity]
        boundaries = [(n, e) for n, e in related
                      if e["type"] in ("submitting", "submitted", "unknown_result")]
        gate = _submission_evidence(events, entry)
        if not boundaries or gate is None or _evidence_inputs(gate) is None:
            continue
        account = gate["snapshot"].get("account_key")
        boundary_index, boundary = boundaries[0]
        plans = [(n, e) for n, e in related if e["type"] == "post_fill_prepared"]
        if not account or not plans or not _historical_time(boundary.get("at"), now):
            continue
        plan = plans[0][1]["payload"]
        expected = {k: getattr(entry, k) for k in scope_fields if k != "account_key"}
        expected["account_key"] = account
        if (any(p["payload"] != plan or n >= boundary_index
                or not _historical_time(p.get("at"), now)
                or not _historical_time(plan.get("prepared_at"), now)
                or not plan["prepared_at"] <= p["at"] <= boundary["at"] for n, p in plans)
                or type(plan.get("version")) is not int or plan["version"] != 1
                or any(plan.get(k) != v for k, v in expected.items())
                or plan.get("qty") != entry.qty or plan.get("limit_price") != entry.limit_price
                or any(not _finite(plan.get(k)) or plan[k] <= 0 for k in
                       ("pass_interval_seconds", "policy_pct", "expires_at", "session_close"))
                or not _finite(plan.get("expiry_offset_minutes")) or plan["expiry_offset_minutes"] < 0
                or plan["policy_pct"] >= 100
                or not plan["prepared_at"] < plan["expires_at"] <= plan["session_close"]
                or abs(plan["session_close"] - plan["expires_at"]
                       - plan["expiry_offset_minutes"] * 60) > 1e-6
                or "tighter_stop" not in plan
                or (plan["tighter_stop"] is not None and
                    (not _finite(plan["tighter_stop"]) or plan["tighter_stop"] <= 0))):
            continue
        unique, sample_indices = {}, defaultdict(list)
        for index, event in related:
            if event["type"] != "post_fill_observation":
                continue
            p = event["payload"]
            if (index <= boundary_index or type(p.get("version")) is not int or p["version"] != 1
                    or any(p.get(k) != v for k, v in expected.items())
                    or p.get("first_fill_protected") is not False
                    or p.get("pass_interval_seconds") != plan["pass_interval_seconds"]
                    or not _historical_time(event.get("at"), now)
                    or not _historical_time(p.get("observed_at"), now)
                    or not boundary["at"] <= p["observed_at"] <= event["at"]
                    or any(not _finite(p.get(k)) or p[k] < 0
                           for k in ("filled_qty", "held_qty", "covered_qty", "uncovered_qty"))
                    or not 0 < p["filled_qty"] <= entry.qty
                    or p["covered_qty"] > p["held_qty"]
                    or abs(p["uncovered_qty"] - (p["held_qty"] - p["covered_qty"])) > 1e-6):
                continue
            first, coverage = p.get("first_fill_observed_at"), p.get("coverage_observed_at")
            if (not _historical_time(first, now) or not boundary["at"] <= first <= p["observed_at"]
                    or (coverage is not None and (not _historical_time(coverage, now)
                        or not first <= coverage <= p["observed_at"] or p["uncovered_qty"] != 0))):
                continue
            fill, activation, duration = p.get("fill_at"), p.get("activation_at"), p.get("gap_seconds")
            if any(t is not None and (not _historical_time(t, now)
                    or not plan["prepared_at"] <= t <= p["observed_at"]) for t in (fill, activation)):
                continue
            if activation is not None and (coverage is None or p["uncovered_qty"] != 0):
                continue
            if fill is not None and activation is not None:
                if (activation < fill or not _finite(duration)
                        or abs(duration - (activation - fill)) > 1e-6
                        or p.get("timing_basis") != "latest_reported_fill"):
                    continue
            elif duration is not None or p.get("timing_basis") != "observation_bounds":
                continue
            observed_bound = (coverage if coverage is not None else p["observed_at"]) - first
            interval = plan["pass_interval_seconds"]
            breach = (True if (duration is not None and duration > interval)
                      or observed_bound > interval else False if duration is not None else None)
            if p.get("interval_breached") is not breach:
                continue
            key = p["observed_at"]
            sample_indices[key].append(index)
            normalized = {**p, "duration_seconds": duration}
            if key in unique and unique[key] != normalized:
                unique[key] = None
            elif key not in unique:
                unique[key] = normalized
        valid = [p for p in unique.values() if p is not None]
        for key, sample in unique.items():
            if sample is not None:
                accepted_indices.update(sample_indices[key])
        if valid:
            observed_entries.add(identity)
            observations.extend(valid)
    missing = len(entries) - len(observed_entries)
    return {"post_fill_entries": len(entries), "post_fill_observations": observations,
            "post_fill_unobserved_entries": missing,
            "post_fill_invalid_observations": len(observation_indices - accepted_indices),
            "post_fill_interval_breaches": sum(p["interval_breached"] is True for p in observations),
            "post_fill_interval_unknown": missing + sum(p["interval_breached"] is None
                                                       for p in observations)}


def _post_fill_exit_metrics(events: list[dict], intents: list[OrderIntent], now: float) -> dict:
    """Measure serialized PAPER exits only, retaining invalid and unknown evidence."""
    grouped = defaultdict(list)
    for index, event in enumerate(events):
        grouped[event.get("intent_id")].append((index, event))
    paper = {i.intent_id: i for i in intents if i.mode == "paper"}
    entries = {k: i for k, i in paper.items() if i.side == OrderSide.SELL
               and (i.exit_protection_mode == "serial_ioc" and i.state in _SENT
                    or any(e["type"] == "post_fill_exit_prepared" for _, e in grouped[k]))}
    samples, plans, accepted = [], {}, set()
    candidates = {n for n, e in enumerate(events)
                  if e["type"] in ("post_fill_exit_prepared", "post_fill_exit_submitting",
                                   "post_fill_exit_observation")
                  and (e.get("intent_id") in paper or e.get("payload", {}).get("mode") != "live")}
    scope = ("intent_id", "client_order_id", "mode", "run_id", "ticker", "execution_date")
    for identity, entry in entries.items():
        related = grouped[identity]
        preparations = [(n, e) for n, e in related if e["type"] == "post_fill_exit_prepared"]
        if not preparations or entry.exit_protection_mode != "serial_ioc":
            continue
        first_index, first = preparations[0]
        plan = first["payload"]
        gate_events = [e for n, e in related if n < first_index]
        gate = _submission_evidence(gate_events, entry)
        if (gate is None or _evidence_inputs(gate) is None
                or gate.get("intent", {}).get("exit_protection_mode") != "serial_ioc"
                or gate["snapshot"].get("positions", {}).get(entry.ticker) != entry.qty
                or any(n <= first_index and e["type"] in ("submitting", "submitted", "unknown_result")
                       for n, e in related)):
            continue
        expected = {k: getattr(entry, k) for k in scope}
        expected.update(account_key=gate["snapshot"].get("account_key"), exit_id=plan.get("exit_id"))
        if (not expected["account_key"] or not isinstance(expected["exit_id"], str)
                or not expected["exit_id"] or type(plan.get("version")) is not int or plan["version"] != 1
                or any(plan.get(k) != v for k, v in expected.items())
                or plan.get("state") != "prepared" or plan.get("qty") != entry.qty
                or plan.get("limit_price") != entry.limit_price
                or any(not _finite(plan.get(k)) or plan[k] <= 0 for k in
                       ("qty", "limit_price", "floor", "policy_pct", "pass_interval_seconds", "session_close"))
                or plan["policy_pct"] >= 100 or not _historical_time(plan.get("prepared_at"), now)
                or plan["prepared_at"] >= plan["session_close"]
                or any(e["payload"] != plan or not _historical_time(e.get("at"), now)
                       or not plan["prepared_at"] <= e["at"] < plan["session_close"]
                       for _, e in preparations)
                or any(not _historical_time(e.get("at"), now) or e["at"] > plan["prepared_at"]
                       for e in gate_events if e["type"] == "gate_evidence")):
            continue
        try:
            if not isinstance(plan["stops"], list) or not isinstance(plan["parents"], list):
                continue
            sources = plan["stops"] + plan["parents"]
            if any(not isinstance(source, dict)
                   or not isinstance(source.get("id"), str) or not source["id"].strip()
                   or not isinstance(source.get("client_order_id"), str)
                   or not source["client_order_id"].strip()
                   or not _finite(source.get("qty")) or source["qty"] <= 0
                   or not _finite(source.get("filled_qty"))
                   or not 0 <= source["filled_qty"] < source["qty"]
                   or source.get("status") not in ("new", "accepted", "partially_filled")
                   or source.get("time_in_force") != "gtc" for source in sources):
                continue
            if (len({source["id"] for source in sources}) != len(sources)
                    or len({source["client_order_id"] for source in sources}) != len(sources)):
                continue
            stops = [BrokerOrder.model_validate(s) for s in plan["stops"]]
            parents = [BrokerOrder.model_validate(p) for p in plan["parents"]]
            if (not stops or any(s.symbol != entry.ticker or s.side != OrderSide.SELL
                    or s.protection_active is not True
                    or s.order_type != "stop" or not _finite(s.stop_price)
                    or s.stop_price <= 0 or s.stop_price > plan["floor"]
                    or s.parent_order_id or s.legs or s.order_class not in (None, "simple")
                    for s in stops)
                    or any(p.symbol != entry.ticker or p.side != OrderSide.BUY
                           or p.order_type != "limit" or not _finite(p.limit_price) or p.limit_price <= 0
                           or p.parent_order_id or p.legs or p.order_class != "simple"
                           for p in parents)):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        boundaries = [(n, e) for n, e in related if e["type"] == "post_fill_exit_submitting"]
        sent = any(e["type"] in ("submitting", "submitted", "unknown_result") for _, e in related)
        if sent and not boundaries:
            continue
        boundary_time = plan["prepared_at"]
        boundary_index = first_index
        if boundaries:
            boundary_index, boundary = boundaries[0]
            payload = boundary["payload"]
            boundary_time = payload.get("submitted_at")
            if (not _historical_time(boundary_time, now) or boundary_time < plan["prepared_at"]
                    or boundary_time >= plan["session_close"]
                    or any(n >= boundary_index for n, _ in preparations)
                    or any(n <= first_index or e["payload"] != payload
                           or not _historical_time(e.get("at"), now) or e["at"] < boundary_time
                           for n, e in boundaries)
                    or type(payload.get("version")) is not int or payload["version"] != 1
                    or any(payload.get(k) != v for k, v in expected.items())
                    or any(k in payload and payload[k] != plan[k] for k in
                           ("qty", "limit_price", "floor", "policy_pct", "pass_interval_seconds",
                            "prepared_at", "session_close", "parents", "stops"))):
                continue
        plans[identity] = plan
        accepted.update(n for n, _ in preparations + boundaries)
        unique, indices = {}, defaultdict(list)
        for index, event in related:
            if event["type"] != "post_fill_exit_observation":
                continue
            p = event["payload"]
            if (index <= boundary_index or type(p.get("version")) is not int or p["version"] != 1
                    or any(p.get(k) != v for k, v in expected.items())
                    or p.get("floor") != plan["floor"]
                    or p.get("pass_interval_seconds") != plan["pass_interval_seconds"]
                    or p.get("state") not in ("complete", "restoring", "unknown", "aborted")
                    or not _historical_time(event.get("at"), now)
                    or not _historical_time(p.get("observed_at"), now)
                    or not boundary_time <= p["observed_at"] <= event["at"]
                    or any(not _finite(p.get(k)) or p[k] < 0 for k in
                           ("held_qty", "covered_qty", "uncovered_qty", "filled_qty"))
                    or p["filled_qty"] > entry.qty or p["held_qty"] > entry.qty
                    or p["covered_qty"] > p["held_qty"]
                    or abs(p["held_qty"] - p["covered_qty"] - p["uncovered_qty"]) > 1e-6):
                continue
            start, end, duration = (p.get(k) for k in ("gap_start_at", "gap_end_at", "gap_seconds"))
            observed_start, observed_end = p.get("observation_start_at"), p.get("observation_end_at")
            if (any(t is not None and (not _historical_time(t, now)
                    or not plan["prepared_at"] <= t <= p["observed_at"])
                    for t in (start, end, observed_start, observed_end))
                    or (observed_start is not None and observed_end is not None
                        and observed_end < observed_start)):
                continue
            if start is not None and end is not None:
                if (end < start or not _finite(duration) or abs(duration - (end - start)) > 1e-6
                        or p.get("timing_basis") != "broker"):
                    continue
                breach = duration > plan["pass_interval_seconds"]
            else:
                if duration is not None or p.get("timing_basis") not in ("unknown", "observed_bound"):
                    continue
                breach = None
            if p.get("interval_breached") is not breach:
                continue
            key = p["observed_at"]
            indices[key].append(index)
            normalized = {**p, "duration_seconds": duration}
            if key in unique and unique[key] != normalized:
                unique[key] = None
            elif key not in unique:
                unique[key] = normalized
        for key, sample in unique.items():
            if sample is not None:
                samples.append(sample)
                accepted.update(indices[key])
    missing = len(entries) - len({p["intent_id"] for p in samples})
    return {"post_fill_exit_entries": len(entries), "post_fill_exit_observations": samples,
            "post_fill_exit_unobserved_entries": missing,
            "post_fill_exit_invalid_observations": len(candidates - accepted),
            "post_fill_exit_interval_breaches": sum(p["interval_breached"] is True for p in samples),
            "post_fill_exit_interval_unknown": missing + sum(p["interval_breached"] is None for p in samples),
            "post_fill_exit_preparations": list(plans.values())}


def _post_fill_exit_readiness(metrics: dict, policy: ProtectionPolicy) -> bool:
    if metrics["post_fill_exit_invalid_observations"] or metrics["post_fill_exit_unobserved_entries"]:
        return False
    by_intent = defaultdict(list)
    for sample in metrics["post_fill_exit_observations"]:
        by_intent[sample["intent_id"]].append(sample)
    for plan in metrics["post_fill_exit_preparations"]:
        samples = by_intent[plan["intent_id"]]
        if not samples or plan["policy_pct"] > policy.max_loss_per_position_pct:
            return False
        interval = min(plan["pass_interval_seconds"], policy.pass_interval_seconds)
        if any(p["interval_breached"] is True or p["duration_seconds"] is not None
               and p["duration_seconds"] > interval for p in samples):
            return False
        latest = max(samples, key=lambda p: p["observed_at"])
        if (latest["state"] not in ("complete", "aborted") or latest["uncovered_qty"] != 0
                or latest["duration_seconds"] is None or latest["interval_breached"] is not False):
            return False
    return True


def _post_fill_readiness(events: list[dict], intents: list[OrderIntent], metrics: dict,
                         policy: ProtectionPolicy) -> bool:
    """Measured latest-fill evidence only; never certify uninterrupted protection.

    Diagnostics may discard invalid samples, but eligibility must account for
    every recorded sample. An extra malformed/contradictory sample fails closed.
    """
    entries = {i.intent_id: i for i in intents
               if i.mode == "paper" and i.side == OrderSide.BUY and i.state in _SENT}
    if not entries or any(i.entry_protection_mode != "post_fill" for i in entries.values()):
        return False
    if metrics["post_fill_invalid_observations"]:
        return False
    observations = metrics["post_fill_observations"]
    for identity, entry in entries.items():
        gate = _submission_evidence(events, entry)
        if (gate is None or gate.get("intent", {}).get("entry_protection_mode") != "post_fill"):
            return False
        related = [e for e in events if e.get("intent_id") == identity]
        plans = [e["payload"] for e in related if e["type"] == "post_fill_prepared"]
        valid = [p for p in observations if p["intent_id"] == identity]
        if not plans or not valid:
            return False
        plan = plans[0]
        if (plan["tighter_stop"] != entry.stop_loss_price
                or gate["intent"].get("stop_loss_price") != entry.stop_loss_price
                or plan["policy_pct"] > policy.max_loss_per_position_pct
                or plan["expiry_offset_minutes"] < policy.entry_expiry_minutes_before_close):
            return False
        interval = min(plan["pass_interval_seconds"], policy.pass_interval_seconds)
        for sample in valid:
            duration = sample["duration_seconds"]
            end = sample["coverage_observed_at"] or sample["observed_at"]
            if (duration is None or sample["interval_breached"] is not False
                    or duration > interval or end - sample["first_fill_observed_at"] > interval):
                return False
        latest = max(valid, key=lambda p: p["observed_at"])
        if latest["held_qty"] <= 0 or latest["uncovered_qty"] != 0:
            return False
    return True


def _protection_metrics(events: list[dict], intents: list[OrderIntent]) -> dict:
    entries = {i.intent_id: i for i in intents
               if i.mode == "paper" and i.side == OrderSide.BUY and i.state in _SENT}
    now = time.time()
    certificates, gaps = {}, []
    for identity, entry in entries.items():
        certificate = _protection_certificate(events, entry, now)
        if certificate is not None:
            certificates[identity] = certificate
        else:
            # Even a failed certificate may contain authentic late-activation
            # endpoints. Preserve the observed interval without certifying it.
            durations = []
            for event in events:
                p = event["payload"]
                if (entry.entry_protection_mode == "post_fill"
                        or event["type"] != "protection_entry_evidence"
                        or event.get("intent_id") != identity
                        or p.get("intent_id") != identity or p.get("run_id") != entry.run_id
                        or p.get("ticker") != entry.ticker or p.get("mode") != "paper"
                        or p.get("execution_date") != entry.execution_date):
                    continue
                fills = p.get("fills")
                for fill in fills if isinstance(fills, list) else []:
                    if (isinstance(fill, dict) and fill.get("source") == "broker"
                            and all(_historical_time(fill.get(k), now)
                                    for k in ("fill_at", "activation_at"))
                            and fill["activation_at"] > fill["fill_at"]):
                        durations.append(fill["activation_at"] - fill["fill_at"])
            gaps.append({"intent_id": identity, "ticker": entry.ticker,
                         "execution_date": entry.execution_date,
                         "duration_seconds": max(durations) if durations else None,
                         "reason": "missing_or_unsupported_first_fill_evidence"})
    observed_gaps, matched_gap = set(), False
    for event in events:
        p = event["payload"]
        if (event["type"] != "protection_gap_detected" or p.get("mode") != "paper"
                or type(p.get("version")) is not int or p["version"] != 1):
            continue
        identity = json.dumps([p, event.get("at")], sort_keys=True, default=str)
        if identity in observed_gaps:
            continue
        observed_gaps.add(identity)
        matched_gap |= any(p.get("account_key") == c["account_key"]
                           and p.get("position_epoch") == c["position_epoch"]
                           and p.get("ticker") == c["ticker"] for c in certificates.values())
        # Detection/recovery pass times only bound observation, not the actual
        # uncovered interval. Never subtract them to manufacture a gap duration.
        gaps.append({"intent_id": p.get("intent_id"), "ticker": p.get("ticker"),
                     "account_key": p.get("account_key"), "position_epoch": p.get("position_epoch"),
                     "observed_at": p.get("observed_at"), "duration_seconds": None,
                     "reason": p.get("reason") or "observed_gap"})
    return {"protection_evidence_complete": bool(entries) and len(certificates) == len(entries)
            and not matched_gap,
            "protected_entries_pct": _pct(len(certificates), len(entries)),
            "unprotected_entries": len(entries) - len(certificates), "protection_gaps": gaps,
            **_post_fill_metrics(events, entries, now),
            **_protection_stop_metrics(events, certificates, now)}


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
        out[f"avg_excess_return_{horizon}d_pct"] = mean(excess) if excess else None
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
        # Round presentation only. JSON and criterion values retain measured precision.
        def display(name, value):
            if isinstance(value, float):
                return round(value, 2 if "excess_return" in name or "drawdown" in name else 1)
            return value

        def table_cell(value):
            return str(value).replace("|", "&#124;").replace("\n", "<br>")

        lines = [f"# Paper evaluation — {'PASS' if self.passed else 'FAIL'} ({self.fingerprint})", "",
                 f"Analysis period: {self.period.get('first')} to {self.period.get('last')}, "
                 f"{m['decisions']} decisions.",
                 f"Observation period (UTC): {self.period.get('observation_first')} to "
                 f"{self.period.get('observation_last')} ({display('weeks', m['weeks'])} weeks).", "",
                 "| criterion | value | threshold | ok |", "|---|---|---|---|"]
        for c in self.criteria:
            lines.append(f"| {c['name']} | {c['value']} | {c['threshold']} | {'yes' if c['ok'] else 'NO'} |")
        lines += ["", "## Metrics", ""] + [f"- {k}: {display(k, v)}" for k, v in m.items()]
        if self.by_tag:
            lines += ["", "## By configuration", "",
                      "| configuration | decisions | hit rate 20d % | avg excess 20d % | input tokens / analysis | "
                      "usage coverage % | seconds / analysis |", "|---|---:|---:|---:|---:|---:|---:|"]
            for tag, t in self.by_tag.items():
                lines.append(f"| {table_cell(tag)} | {t['decisions']} | "
                             f"{display('hit_rate', t['hit_rate_20d_pct'])} | "
                             f"{display('excess_return', t['avg_excess_return_20d_pct'])} | "
                             f"{display('input_tokens', t['input_tokens_per_analysis'])} | "
                             f"{display('coverage', t['input_usage_coverage_pct'])} | "
                             f"{display('seconds', t['avg_elapsed_seconds'])} |")
            node_rows = [(tag, node, data) for tag, t in self.by_tag.items()
                         for node, data in t.get("input_tokens_by_node", {}).items()]
            if node_rows:
                lines += ["", "### Input tokens by node", "",
                          "| configuration | node | known tokens | usage calls / calls | complete |",
                          "|---|---|---:|---:|---|"]
                for tag, node, data in node_rows:
                    calls = data["usage_calls"]
                    total = data["calls"]
                    lines.append(f"| {table_cell(tag)} | {table_cell(node)} | "
                                 f"{data['known_tokens']} | {calls} / {total} | "
                                 f"{'yes' if data['usage_complete'] else 'no'} |")
        return "\n".join(lines) + "\n"


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _input_timing_metrics(payloads: list[dict]) -> dict:
    """Summarize numeric input usage without promoting missing fields to zero."""
    if not payloads:
        return {"timing_runs": 0, "known_input_tokens": None,
                "known_input_tokens_per_analysis": None, "input_tokens_per_analysis": None,
                "input_usage_coverage_pct": None, "input_usage_complete": False,
                "avg_elapsed_seconds": None, "input_tokens_by_node": {}}

    usage_calls_total = 0
    calls_total = 0
    coverage_known = True
    run_known_tokens = []
    elapsed_values = []
    by_node = defaultdict(lambda: {"calls": 0, "usage_calls": 0, "known_tokens": 0,
                                   "coverage_known": True})
    for payload in payloads:
        node_data = payload.get("by_node")
        if not isinstance(node_data, dict):
            coverage_known = False
            continue
        analysis_runs, timing_runs = payload.get("analysis_runs"), payload.get("timing_runs")
        if ((analysis_runs is not None or timing_runs is not None)
                and (type(analysis_runs) is not int or type(timing_runs) is not int
                     or analysis_runs < 0 or timing_runs < 0 or timing_runs != analysis_runs)):
            coverage_known = False
        run_tokens = 0
        for node, raw in node_data.items():
            if not isinstance(raw, dict):
                coverage_known = False
                continue
            entry = by_node[node]
            if (analysis_runs is not None and timing_runs is not None
                    and timing_runs != analysis_runs):
                entry["coverage_known"] = False
            calls, measured = raw.get("calls"), raw.get("input_usage_calls")
            tokens = raw.get("input_tokens")
            if type(calls) is not int or calls < 0 or type(measured) is not int or measured < 0:
                entry["coverage_known"] = False
                coverage_known = False
            else:
                entry["calls"] += calls
                entry["usage_calls"] += measured
                calls_total += calls
                usage_calls_total += measured
            if not _number(tokens) or tokens < 0:
                coverage_known = False
                entry["coverage_known"] = False
            else:
                entry["known_tokens"] += int(tokens)
                run_tokens += int(tokens)
        run_known_tokens.append(run_tokens)
        elapsed = payload.get("elapsed_seconds")
        if _number(elapsed) and elapsed >= 0:
            elapsed_values.append(float(elapsed))

    total_known_tokens = sum(item["known_tokens"] for item in by_node.values())
    input_complete = (coverage_known and calls_total > 0 and calls_total == usage_calls_total)
    coverage_pct = (round(100 * usage_calls_total / calls_total, 1)
                    if coverage_known and calls_total else None)
    node_metrics = {}
    for node, item in by_node.items():
        complete = (item["coverage_known"] and item["calls"] > 0
                    and item["calls"] == item["usage_calls"])
        node_metrics[node] = {
            "calls": item["calls"], "usage_calls": item["usage_calls"],
            "known_tokens": item["known_tokens"], "usage_complete": complete,
            "tokens_per_analysis": item["known_tokens"] if complete else None,
        }
    return {
        "timing_runs": len(payloads),
        "known_input_tokens": total_known_tokens,
        "known_input_tokens_per_analysis": round(mean(run_known_tokens)) if run_known_tokens else None,
        "input_tokens_per_analysis": (round(mean(run_known_tokens))
                                       if input_complete and run_known_tokens else None),
        "input_usage_coverage_pct": coverage_pct,
        "input_usage_complete": input_complete,
        "avg_elapsed_seconds": (round(mean(elapsed_values), 3)
                                if len(elapsed_values) == len(payloads) else None),
        "input_tokens_by_node": node_metrics,
    }


def _tagged_timings(events: list[dict]) -> dict[str, list[dict]]:
    grouped = defaultdict(list)
    for event in events:
        if event.get("type") != "llm_timings":
            continue
        payload = event.get("payload") or {}
        if (payload.get("config_tag") and payload.get("ticker") and payload.get("trade_date")
                and payload.get("run_id")):
            grouped[payload["config_tag"]].append(payload)
    return grouped


def _complete_token_total(payload: dict) -> int | None:
    by_node = payload.get("by_node")
    if not isinstance(by_node, dict) or not by_node:
        return None
    total = 0
    for node in by_node.values():
        if not isinstance(node, dict):
            return None
        if (node.get("input_usage_complete") is not True
                or node.get("output_usage_complete") is not True
                or not _number(node.get("input_tokens")) or node["input_tokens"] < 0
                or not _number(node.get("output_tokens")) or node["output_tokens"] < 0):
            return None
        total += node["input_tokens"] + node["output_tokens"]
    return total


def build_report(events: list[dict], intents: list[OrderIntent], limits: HardLimits,
                 close_of: Callable[[str], pd.Series | None], criteria: GoLiveCriteria,
                 today: date | None = None, require_protection: bool = False,
                 protection_policy: ProtectionPolicy | None = None) -> Report:
    records = collect_decisions(events, intents)
    metrics = _metrics(records, close_of)
    exit_metrics = _post_fill_exit_metrics(events, intents, time.time())
    dates = sorted(datetime.strptime(r.date, "%Y-%m-%d").date() for r in records)
    voted = [r for r in records if r.voted]
    timing_payloads = [e.get("payload") or {} for e in events if e.get("type") == "llm_timings"]
    runs_seconds = [p["elapsed_seconds"] for p in timing_payloads
                    if _number(p.get("elapsed_seconds")) and p["elapsed_seconds"] >= 0]
    runs_tokens = [_complete_token_total(p) for p in timing_payloads]
    global_usage = _input_timing_metrics(timing_payloads)
    metrics.update({
        "decisions": len(records), "orders_sent": sum(r.sent for r in records),
        **_risk_metrics(events, intents, records, limits, exit_metrics["post_fill_exit_preparations"]),
        **_protection_metrics(events, intents),
        **exit_metrics,
        "consensus_rate_pct": _pct(sum(1 for r in voted if r.direction is not None), len(voted)),
        "inconsistency_pct": _pct(sum(1 for r in voted if r.agreement != 1.0), len(voted)),
        "avg_seconds_per_run": (round(mean(runs_seconds), 3)
                                 if len(runs_seconds) == len(timing_payloads) and runs_seconds else None),
        "avg_tokens_per_run": (round(mean(runs_tokens))
                               if runs_tokens and all(value is not None for value in runs_tokens) else None),
        "avg_input_tokens_per_run": global_usage["input_tokens_per_analysis"],
        "known_input_tokens": global_usage["known_input_tokens"],
        "input_usage_coverage_pct": global_usage["input_usage_coverage_pct"],
        "as_of": str(today or date.today()),
    })
    period = {"first": str(dates[0]) if dates else None, "last": str(dates[-1]) if dates else None,
              "observation_first": metrics.pop("observation_first"),
              "observation_last": metrics.pop("observation_last")}

    def check(name, value, threshold, ok):
        return {"name": name, "value": value, "threshold": threshold,
                "ok": bool(value is not None and ok(value, threshold))}

    results = [
        check("risk_evidence_complete", metrics["risk_evidence_complete"], True, lambda v, t: v == t),
        check("equity_evidence_complete", metrics["equity_evidence_complete"], True, lambda v, t: v == t),
        check("duration_evidence_complete", metrics["duration_evidence_complete"], True, lambda v, t: v == t),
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
    if protection_policy is not None:
        metrics["protection_policy"] = protection_policy.model_dump(mode="json")
    post_fill = (protection_policy is not None and protection_policy.enabled
                 and protection_policy.entry_protection_mode == "post_fill")
    if post_fill:
        metrics["post_fill_readiness_complete"] = _post_fill_readiness(
            events, intents, metrics, protection_policy)
        results.append(check("post_fill_readiness_complete",
                             metrics["post_fill_readiness_complete"], True, lambda v, t: v == t))
        if metrics["post_fill_exit_entries"] or metrics["post_fill_exit_invalid_observations"]:
            metrics["post_fill_exit_readiness_complete"] = _post_fill_exit_readiness(metrics, protection_policy)
            results.append(check("post_fill_exit_readiness_complete",
                                 metrics["post_fill_exit_readiness_complete"], True, lambda v, t: v == t))
    elif require_protection or (protection_policy is not None and protection_policy.enabled):
        results += [
            check("protection_evidence_complete", metrics["protection_evidence_complete"], True,
                  lambda v, t: v == t),
            check("protected_entries_pct", metrics["protected_entries_pct"], 100.0,
                  lambda v, t: v >= t),
        ]
    by_tag = {}
    groups = defaultdict(list)
    for r in records:
        groups[r.config_tag or "unknown"].append(r)
    timing_by_tag = _tagged_timings(events)
    for tag in sorted(set(groups) | set(timing_by_tag)):
        group = groups.get(tag, [])
        by_tag[tag] = {"decisions": len(group), **_metrics(group, close_of),
                       **_input_timing_metrics(timing_by_tag.get(tag, []))}
    digest = hashlib.sha256(json.dumps([metrics, results, by_tag], sort_keys=True, default=str).encode())
    return Report(metrics, results, by_tag, all(c["ok"] for c in results), digest.hexdigest()[:12], period)
