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
from collections import Counter, defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from statistics import mean

import pandas as pd

from tradingagents.dataflows.symbol_utils import resolve_benchmark
from tradingagents.execution.config import (
    EvaluationCosts,
    GoLiveCriteria,
    HardLimits,
    ProtectionPolicy,
)
from tradingagents.execution.evaluation_stats import mean_interval, wilson_interval
from tradingagents.execution.models import (
    BrokerOrder,
    BrokerSnapshot,
    IntentState,
    OrderIntent,
    OrderSide,
)
from tradingagents.execution.ratings import DIRECTION
from tradingagents.execution.risk import TERMINAL_ORDER_STATUSES, risk_context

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
    decision_id: str | None = None
    account_key: str | None = None
    instrument_isin: str | None = None
    exchange_id: str | None = None
    instrument_currency: str | None = None
    benchmark: str | None = None
    observed_at: float | None = None
    audit_seq: int | None = None
    join_ambiguity: str | None = None


def collect_decisions(events: list[dict], intents: list[OrderIntent], *,
                      available_as_of: float | None = None) -> list[DecisionRecord]:
    """Keep every audited intraday decision; daily collapse belongs to projection."""
    intent_by_id = {i.intent_id: i for i in intents}
    sent = {(i.ticker, i.trade_date, i.run_id) for i in intents
            if i.state in _SENT and i.mode == "paper"}
    sent_intent_ids = {
        event.get("intent_id") for event in events
        if event.get("type") in {"submitting", "submitted", "unknown_result"}
        and isinstance(event.get("intent_id"), str)
        and (available_as_of is None or _audit_timestamp(event.get("at")) is None
             or _audit_timestamp(event.get("at")) <= available_as_of)
    }
    counts: Counter[str] = Counter()
    records: list[DecisionRecord] = []
    for event in sorted(events, key=_audit_order):
        event_at = _audit_timestamp(event.get("at"))
        if available_as_of is not None and event_at is not None and event_at > available_as_of:
            continue
        p = event["payload"]
        if event["type"] not in ("vote", "decision") or not p.get("trade_date") or not p.get("ticker"):
            continue
        run_id = p.get("run_id")
        linked = _decision_intents(event, p, intents, intent_by_id)
        modes = {item.mode for item in linked}
        event_mode = p.get("account_mode") or p.get("mode")
        mode_values = modes | ({event_mode} if event_mode else set())
        mode = event_mode
        if mode is None and len(modes) == 1:
            mode = next(iter(modes))
        account_key = p.get("account_key")
        account_keys = _decision_account_keys(event, linked, events)
        if account_key is not None:
            account_keys.add(account_key)
        if account_key is None and len(account_keys) == 1:
            account_key = next(iter(account_keys))
        identity = _decision_identity(p, linked)
        ambiguity = ("incompatible_mode" if len(mode_values) > 1 else
                     "incompatible_account" if len(account_keys) > 1 else
                     "listing_collision" if identity[3] else None)
        decision_id = p.get("decision_id")
        if not isinstance(decision_id, str) or not decision_id:
            seq = event.get("seq")
            decision_id = f"audit:{seq}" if type(seq) is int else None
        if decision_id is None:
            canonical = json.dumps(p, sort_keys=True, default=str, separators=(",", ":"))
            digest = hashlib.sha256(canonical.encode()).hexdigest()[:16]
            counts[digest] += 1
            decision_id = f"legacy:{digest}:{counts[digest]}"
        was_sent = any(
            item.mode == "paper" and (
                item.intent_id in sent_intent_ids or
                (available_as_of is None and item.state in _SENT)
            ) for item in linked
        )
        if not was_sent and available_as_of is None:
            was_sent = ((p["ticker"], p["trade_date"], run_id) in sent
                        if run_id else any(s[:2] == (p["ticker"], p["trade_date"]) for s in sent))
        observed_at = _audit_timestamp(event.get("at"))
        seq = event.get("seq") if type(event.get("seq")) is int else None
        if event["type"] == "vote":
            runs = p.get("runs") or []
            direction = p.get("result")
            records.append(DecisionRecord(
                p["ticker"], p["trade_date"], direction, p.get("summary", ""), was_sent,
                p.get("config_tag", ""), voted=True,
                agreement=(p.get("agreeing", 0) / len(runs)) if runs else 0.0,
                run_id=run_id, account_mode=mode, decision_id=decision_id,
                account_key=account_key, instrument_isin=identity[0], exchange_id=identity[1],
                instrument_currency=identity[2], benchmark=_decision_benchmark(p),
                observed_at=observed_at, audit_seq=seq, join_ambiguity=ambiguity))
        elif not p.get("vote"):
            rating = p.get("rating") or ""
            records.append(DecisionRecord(p["ticker"], p["trade_date"], DIRECTION.get(rating), rating,
                                           was_sent, p.get("config_tag", ""), run_id=run_id,
                                           account_mode=mode, decision_id=decision_id,
                                           account_key=account_key, instrument_isin=identity[0],
                                           exchange_id=identity[1], instrument_currency=identity[2],
                                           benchmark=_decision_benchmark(p), observed_at=observed_at,
                                           audit_seq=seq, join_ambiguity=ambiguity))
    return records


def _audit_order(event: dict) -> tuple[int, float, str, str]:
    seq = event.get("seq")
    p = event.get("payload") or {}
    return (seq if type(seq) is int else -1, _audit_timestamp(event.get("at")) or 0.0,
            str(p.get("run_id") or ""), str(p.get("decision_id") or ""))


def _audit_timestamp(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.timestamp()
    return None


def _decision_intents(event: dict, payload: dict, intents: list[OrderIntent], by_id: dict) -> list[OrderIntent]:
    intent_id = event.get("intent_id") or payload.get("intent_id")
    if isinstance(intent_id, str) and intent_id in by_id:
        return [by_id[intent_id]]
    decision_id = payload.get("decision_id")
    if decision_id:
        linked = [i for i in intents if i.decision_id == decision_id]
        if linked:
            return linked
    run_id = payload.get("run_id")
    if not run_id:
        return []
    candidates = [i for i in intents if i.run_id == run_id and i.ticker == payload.get("ticker")
                  and i.trade_date == payload.get("trade_date")]
    mode = payload.get("account_mode") or payload.get("mode")
    if mode is not None:
        return [item for item in candidates if item.mode == mode]
    return candidates


def _decision_account_keys(event: dict, linked: list[OrderIntent], events: list[dict]) -> set[str]:
    ids = {item.intent_id for item in linked}
    keys: set[str] = set()
    for candidate in events:
        if candidate.get("intent_id") not in ids:
            continue
        payload = candidate.get("payload") or {}
        key = payload.get("account_key") or (payload.get("snapshot") or {}).get("account_key")
        if isinstance(key, str) and key:
            keys.add(key)
    payload = event.get("payload") or {}
    key = payload.get("account_key")
    if isinstance(key, str) and key:
        keys.add(key)
    return keys


def _decision_identity(payload: dict, linked: list[OrderIntent]
                       ) -> tuple[str | None, str | None, str | None, bool]:
    values = (
        payload.get("instrument_isin") or payload.get("isin"),
        payload.get("exchange_id"),
        payload.get("instrument_currency") or payload.get("currency"),
    )
    fields = tuple(
        ({values[index]} if values[index] else set()) |
        {getattr(item, name) for item in linked if getattr(item, name)}
        for index, name in enumerate(("instrument_isin", "exchange_id", "instrument_currency"))
    )
    ambiguous = any(len(field) > 1 for field in fields)
    identity = tuple(next(iter(field)) if len(field) == 1 else None for field in fields)
    return (*identity, ambiguous)


def _decision_benchmark(payload: dict) -> str | None:
    value = payload.get("benchmark") or payload.get("benchmark_ticker")
    return value.strip().upper() if isinstance(value, str) and value.strip() else None


def project_daily_decisions(
    records: list[DecisionRecord], *, decision_cutoff: date | None = None,
    available_as_of: float | None = None,
) -> dict[str, list]:
    """Version-1 go-live projection; preserve raw records and explain excluded joins."""
    grouped: dict[tuple[str, str], list[DecisionRecord]] = defaultdict(list)
    excluded: list[dict[str, str]] = []
    for record in records:
        if decision_cutoff is not None and record.date > decision_cutoff.isoformat():
            excluded.append({"decision_id": record.decision_id or "", "reason": "after_decision_cutoff"})
            continue
        if (available_as_of is not None and record.observed_at is not None
                and record.observed_at > available_as_of):
            excluded.append({"decision_id": record.decision_id or "", "reason": "not_yet_available"})
            continue
        if record.account_mode == "live" or record.account_mode == "shadow":
            excluded.append({"decision_id": record.decision_id or "", "reason": "non_paper_mode"})
            continue
        grouped[(record.ticker, record.date)].append(record)

    projected: list[DecisionRecord] = []
    for key in sorted(grouped):
        candidates = grouped[key]
        ambiguous = next((r.join_ambiguity for r in candidates if r.join_ambiguity), None)
        for label, attr in (("account", "account_key"), ("mode", "account_mode"),
                            ("listing", None), ("benchmark", "benchmark")):
            if attr is None:
                identities = {(r.instrument_isin, r.exchange_id, r.instrument_currency)
                              for r in candidates}
                if len(identities) > 1:
                    ambiguous = "listing_collision"
                    break
            elif len({getattr(r, attr) for r in candidates}) > 1:
                ambiguous = f"incompatible_{label}"
                break
        if ambiguous is not None:
            excluded.extend({"decision_id": r.decision_id or "", "reason": ambiguous}
                            for r in candidates)
            continue
        last = max(candidates, key=_decision_order)
        projected.append(last)
        excluded.extend({"decision_id": r.decision_id or "", "reason": "superseded_by_daily_projection"}
                        for r in candidates if r is not last)
    projected.sort(key=lambda r: (r.date, r.ticker, _decision_order(r)))
    excluded.sort(key=lambda row: (row["decision_id"], row["reason"]))
    return {"records": projected, "excluded": excluded}


def _decision_order(record: DecisionRecord) -> tuple[int, float, str, str]:
    return (record.audit_seq if record.audit_seq is not None else -1,
            record.observed_at if record.observed_at is not None else 0.0,
            record.run_id or "", record.decision_id or "")


def outcome(series: pd.Series | None, day: str, horizon: int) -> float | None:
    """Return over ``horizon`` trading days after ``day``; None when not yet observable."""
    if series is None or len(series) == 0:
        return None
    start = series.index.searchsorted(pd.Timestamp(day), side="right") - 1
    if start < 0 or start + horizon >= len(series):
        return None
    return float(series.iloc[start + horizon] / series.iloc[start] - 1)


def outcome_detail(close: pd.Series | None, open_: pd.Series | None, day: str, horizon: int,
                   basis: str) -> tuple[float | None, str | None]:
    """(return, None) over the horizon, or (None, reason) when it cannot be measured.

    ``decision_close`` enters at the close of the decision date, a price no order can
    get. ``next_open`` enters at the open of the first session after it and exits at
    the same close, so the two differ by exactly the overnight gap.
    """
    if close is None or len(close) == 0:
        return None, "no_price_series"
    start = close.index.searchsorted(pd.Timestamp(day), side="right") - 1
    if start < 0:
        return None, "no_price_history"
    if basis == "decision_close":
        if start + horizon >= len(close):
            return None, "horizon_not_reached"
        return float(close.iloc[start + horizon] / close.iloc[start] - 1), None
    if open_ is None or len(open_) == 0:
        return None, "no_open_series"
    if start + 1 >= len(close):
        return None, "no_next_session"
    if start + horizon >= len(close):
        return None, "horizon_not_reached"
    entry = open_.get(close.index[start + 1])
    if entry is None or not math.isfinite(float(entry)) or float(entry) <= 0:
        return None, "no_open_series"
    return float(close.iloc[start + horizon] / float(entry) - 1), None


def _directional(direction: str | None, ret: float | None, base: float | None, cost: float = 0.0):
    """(hit, excess) of a buy or sell decision net of ``cost``, or (None, None) when not measurable."""
    if direction not in ("buy", "sell") or ret is None or base is None:
        return None, None
    sign = 1 if direction == "buy" else -1
    return sign * ret - cost > 0, sign * (ret - base) - cost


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
        values = [v for v in limits.model_dump().values() if v is not None]  # optional limits
        return limits if all(math.isfinite(v) for v in values) else None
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
                or not all(math.isfinite(v) for v in limits.model_dump().values() if v is not None)):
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


def _metrics(records: list[DecisionRecord], close_of: Callable[[str], pd.Series | None],
             open_of: Callable[[str], pd.Series | None] | None = None, *,
             entry_basis: str = "next_open", benchmark_of: Callable[[str], str] | None = None,
             cost: float = 0.0, confidence: float = 0.90):
    """Hit rate and excess return, with intervals, at each horizon for a set of decisions."""
    out = {}
    closes: dict[str, pd.Series | None] = {}
    opens: dict[str, pd.Series | None] = {}
    benchmark_of = benchmark_of or (lambda _ticker: BENCHMARK)

    def close_series(symbol):
        if symbol not in closes:
            closes[symbol] = close_of(symbol)
        return closes[symbol]

    def open_series(symbol):
        if symbol not in opens:
            opens[symbol] = open_of(symbol) if open_of is not None else None
        return opens[symbol]

    directional = [r for r in records if r.direction in ("buy", "sell")]
    out["benchmarks"] = {r.ticker: benchmark_of(r.ticker) for r in directional}
    for horizon in HORIZONS:
        hits, excess, skipped = [], [], Counter()
        for r in directional:
            ret, why = outcome_detail(close_series(r.ticker), open_series(r.ticker), r.date,
                                      horizon, entry_basis)
            if ret is None:
                skipped[why] += 1
                continue
            bench = benchmark_of(r.ticker)
            base, _ = outcome_detail(close_series(bench), open_series(bench), r.date, horizon,
                                     entry_basis)
            if base is None:
                skipped["no_benchmark_series"] += 1
                continue
            hit, ex = _directional(r.direction, ret, base, cost)
            hits.append(hit)
            excess.append(ex * 100)
        hit_interval = wilson_interval(sum(hits), len(hits), confidence)
        excess_interval = mean_interval(excess, confidence)
        out[f"hit_rate_{horizon}d_pct"] = _pct(sum(hits), len(hits))
        out[f"hit_rate_{horizon}d_ci_low_pct"] = hit_interval.low
        out[f"hit_rate_{horizon}d_ci_high_pct"] = hit_interval.high
        out[f"avg_excess_return_{horizon}d_pct"] = mean(excess) if excess else None
        out[f"avg_excess_return_{horizon}d_ci_low_pct"] = excess_interval.low
        out[f"avg_excess_return_{horizon}d_ci_high_pct"] = excess_interval.high
        out[f"evaluated_{horizon}d"] = len(hits)
        out[f"non_evaluable_{horizon}d"] = dict(sorted(skipped.items()))
        out[f"interval_reason_{horizon}d"] = hit_interval.reason or excess_interval.reason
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
        title = "Paper + shadow evaluation" if m.get("evidence_scope") == "paper_plus_shadow" else "Paper evaluation"
        # Round presentation only. JSON and criterion values retain measured precision.
        def display(name, value):
            if isinstance(value, float):
                return round(value, 2 if "excess_return" in name or "drawdown" in name else 1)
            return value

        def table_cell(value):
            return str(value).replace("|", "&#124;").replace("\n", "<br>")

        lines = [f"# {title} — {'PASS' if self.passed else 'FAIL'} ({self.fingerprint})", "",
                 f"Analysis period: {self.period.get('first')} to {self.period.get('last')}, "
                 f"{m['decisions']} decisions.",
                 f"Observation period (UTC): {self.period.get('observation_first')} to "
                 f"{self.period.get('observation_last')} ({display('weeks', m['weeks'])} weeks).", "",
                 f"Evidence: criteria use the lower confidence bound ({m['confidence_level']:.0%} interval); "
                 f"entry basis {m['entry_basis']} ({m['entry_basis_note']}); "
                 + (f"round-trip costs {m['round_trip_bps']:g} bps." if m["costs_modeled"]
                    else "costs not modeled."),
                 "" if m["evidence_sufficient"] else "Insufficient evidence: the sample or its lower "
                 "confidence bound does not support the thresholds.", "",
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


def _evidence_criteria(metrics: dict, criteria: GoLiveCriteria, only: tuple[str, ...] | None = None):
    """The criteria judged on interval lower bounds and the evaluable sample size (spec 039).

    An unavailable bound is None, which never passes, so a thin or degenerate
    sample cannot unlock live trading.
    """
    minimum = criteria.min_evaluated_20d if criteria.min_evaluated_20d is not None else criteria.min_decisions
    rows = [
        ("min_evaluated_20d", metrics["evaluated_20d"], minimum),
        ("min_hit_rate_20d_pct", metrics["hit_rate_20d_ci_low_pct"], criteria.min_hit_rate_20d_pct),
        ("min_avg_excess_return_pct", metrics["avg_excess_return_20d_ci_low_pct"],
         criteria.min_avg_excess_return_pct),
    ]
    return [{"name": name, "value": value, "threshold": threshold,
             "ok": bool(value is not None and value >= threshold)}
            for name, value, threshold in rows if only is None or name in only]


def build_report(events: list[dict], intents: list[OrderIntent], limits: HardLimits,
                 close_of: Callable[[str], pd.Series | None], criteria: GoLiveCriteria,
                 today: date | None = None, require_protection: bool = False,
                 protection_policy: ProtectionPolicy | None = None,
                 open_of: Callable[[str], pd.Series | None] | None = None,
                 costs: EvaluationCosts | None = None, benchmark_ticker: str | None = None,
                 benchmark_map: dict[str, str] | None = None,
                 available_as_of: float | None = None) -> Report:
    has_explicit_availability_cutoff = available_as_of is not None
    if available_as_of is None:
        available_as_of = time.time()
    if (isinstance(available_as_of, bool) or not isinstance(available_as_of, (int, float))
            or not math.isfinite(available_as_of) or available_as_of < 0):
        raise ValueError("available_as_of must be a finite UTC timestamp")
    decision_cutoff = today or date.today()
    cutoff_events = []
    for event in events:
        observed_at = _audit_timestamp(event.get("at"))
        if observed_at is not None and observed_at > available_as_of:
            continue
        event_date = (event.get("payload") or {}).get("trade_date")
        if isinstance(event_date, str) and event_date > decision_cutoff.isoformat():
            continue
        cutoff_events.append(event)
    reported_availability = available_as_of if has_explicit_availability_cutoff else max(
        (stamp for event in cutoff_events if (stamp := _audit_timestamp(event.get("at"))) is not None),
        default=None,
    )
    intraday_records = collect_decisions(cutoff_events, intents, available_as_of=available_as_of)
    projection = project_daily_decisions(
        intraday_records, decision_cutoff=decision_cutoff, available_as_of=available_as_of,
    )
    records = projection["records"]
    projection_conflicts = [
        row for row in projection["excluded"]
        if row["reason"] in {
            "incompatible_account", "incompatible_mode", "listing_collision",
            "incompatible_benchmark",
        }
    ]

    price_cutoff = pd.Timestamp(decision_cutoff)
    clipped_prices: dict[tuple[str, str], pd.Series | None] = {}

    def price_series(kind: str, getter, symbol: str):
        key = (kind, symbol)
        if key not in clipped_prices:
            raw = getter(symbol) if getter is not None else None
            if raw is None or len(raw) == 0:
                clipped_prices[key] = raw
            else:
                values = pd.to_numeric(raw, errors="coerce")
                index = pd.DatetimeIndex(pd.to_datetime(values.index, errors="coerce"))
                if index.tz is not None:
                    index = index.tz_localize(None)
                mask = index <= price_cutoff
                clipped = values.loc[mask]
                clipped.index = index[mask]
                clipped_prices[key] = clipped
        return clipped_prices[key]

    def close_at_cutoff(symbol: str):
        return price_series("close", close_of, symbol)

    def open_at_cutoff(symbol: str):
        return price_series("open", open_of, symbol)

    round_trip_bps = costs.round_trip_bps if costs is not None else 0.0
    mapping = benchmark_map if benchmark_map is not None else {"": BENCHMARK}
    evidence = {
        "open_of": open_at_cutoff, "entry_basis": criteria.entry_basis,
        "benchmark_of": lambda ticker: resolve_benchmark(ticker, benchmark_ticker, mapping),
        "cost": round_trip_bps / 10000, "confidence": criteria.confidence_level,
    }
    metrics = _metrics(records, close_at_cutoff, **evidence)
    metrics.update({
        "entry_basis": criteria.entry_basis,
        "entry_basis_note": ("optimistic: enters at the decision-date close, which no order can get"
                             if criteria.entry_basis == "decision_close"
                             else "enters at the open of the first session after the decision"),
        "confidence_level": criteria.confidence_level,
        "costs_modeled": costs is not None, "round_trip_bps": round_trip_bps,
    })
    exit_metrics = _post_fill_exit_metrics(cutoff_events, intents, available_as_of)
    dates = sorted(datetime.strptime(r.date, "%Y-%m-%d").date() for r in records)
    voted = [r for r in records if r.voted]
    timing_payloads = [e.get("payload") or {} for e in events if e.get("type") == "llm_timings"]
    runs_seconds = [p["elapsed_seconds"] for p in timing_payloads
                    if _number(p.get("elapsed_seconds")) and p["elapsed_seconds"] >= 0]
    runs_tokens = [_complete_token_total(p) for p in timing_payloads]
    global_usage = _input_timing_metrics(timing_payloads)
    metrics.update({
        "decisions": len(records), "orders_sent": sum(r.sent for r in records),
        "intraday_decisions": len(intraday_records),
        "daily_projection_entries": len(records),
        "daily_projection_excluded": projection["excluded"],
        "daily_projection_conflicts": projection_conflicts,
        "daily_projection_unambiguous": not projection_conflicts,
        "daily_projection_version": 1,
        "available_as_of": (
            datetime.fromtimestamp(reported_availability, timezone.utc)
            .isoformat().replace("+00:00", "Z")
            if reported_availability is not None else None
        ),
        "evidence_sufficient": all(row["ok"] for row in _evidence_criteria(metrics, criteria)),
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
        check("daily_projection_unambiguous", metrics["daily_projection_unambiguous"], True,
              lambda v, t: v == t),
        check("min_weeks", metrics["weeks"], criteria.min_weeks, lambda v, t: v >= t),
        check("min_decisions", metrics["decisions"], criteria.min_decisions, lambda v, t: v >= t),
        *_evidence_criteria(metrics, criteria, only=("min_evaluated_20d", "min_hit_rate_20d_pct")),
        check("max_drawdown_pct", metrics["max_drawdown_pct"], criteria.max_drawdown_pct,
              lambda v, t: v <= t),
        *_evidence_criteria(metrics, criteria, only=("min_avg_excess_return_pct",)),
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
    timing_by_tag = _tagged_timings(cutoff_events)
    for tag in sorted(set(groups) | set(timing_by_tag)):
        group = groups.get(tag, [])
        by_tag[tag] = {"decisions": len(group), **_metrics(group, close_at_cutoff, **evidence),
                       **_input_timing_metrics(timing_by_tag.get(tag, []))}
    digest = hashlib.sha256(json.dumps([metrics, results, by_tag], sort_keys=True, default=str).encode())
    return Report(metrics, results, by_tag, all(c["ok"] for c in results), digest.hexdigest()[:12], period)


def build_shadow_execution_ledger(store, account_key: str, *, since: float = 0) -> dict:
    """Return verified intraday shadow fills, orders, fees, and open remainder.

    This ledger is separate from the daily next-open go-live projection. It is
    labelled shadow and cannot be treated as evidence of live execution.
    """
    if not isinstance(account_key, str) or not account_key.startswith("shadow:"):
        raise ValueError("shadow ledger requires an isolated shadow account key")
    if (isinstance(since, bool) or not isinstance(since, (int, float))
            or not math.isfinite(since) or since < 0):
        raise ValueError("shadow ledger cutoff is invalid")
    with store.read() as conn:
        account = conn.execute(
            "SELECT currency FROM shadow_accounts WHERE account_key=?", (account_key,),
        ).fetchone()
        order_rows = conn.execute(
            "SELECT * FROM shadow_orders WHERE account_key=? ORDER BY rowid", (account_key,),
        ).fetchall()
        position_rows = conn.execute(
            "SELECT * FROM shadow_positions WHERE account_key=? ORDER BY isin,exchange_id",
            (account_key,),
        ).fetchall()
        fill_rows = conn.execute(
            "SELECT * FROM shadow_fills WHERE account_key=? ORDER BY available_at,fill_id",
            (account_key,),
        ).fetchall()
    if account is None:
        raise ValueError("shadow ledger account does not exist")
    all_fills = [json.loads(row["body"]) for row in fill_rows]
    by_order: dict[str, list[dict]] = defaultdict(list)
    for row, fill in zip(fill_rows, all_fills, strict=True):
        if (fill.get("environment") != "shadow" or fill.get("account_key") != account_key
                or fill.get("fill_id") != row["fill_id"]
                or fill.get("order_id") != row["order_id"]
                or fill.get("client_order_id") != row["client_order_id"]
                or fill.get("listing", {}).get("isin") != row["isin"]
                or fill.get("listing", {}).get("exchange_id") != row["exchange_id"]
                or not _finite(fill.get("quantity")) or fill["quantity"] <= 0
                or not _finite(fill.get("price")) or fill["price"] <= 0
                or not _finite(fill.get("fee")) or fill["fee"] < 0
                or not _finite(fill.get("quote_at")) or fill["quote_at"] <= 0
                or not _finite(fill.get("available_at")) or fill["available_at"] < fill["quote_at"]):
            raise ValueError("shadow fill ledger proof is invalid")
        by_order[fill["client_order_id"]].append(fill)
    fills = [fill for fill in all_fills if fill["available_at"] >= float(since)]
    orders = []
    order_by_client: dict[str, dict] = {}
    for row in order_rows:
        body = json.loads(row["body"])
        order = BrokerOrder.model_validate(body.get("order"))
        request = body.get("request")
        if (not isinstance(request, dict) or order.client_order_id != row["client_order_id"]
                or order.id != row["order_id"] or order.status != row["state"]
                or request.get("client_order_id") != order.client_order_id
                or request.get("isin") != order.instrument_isin
                or request.get("exchange_id") != order.exchange_id
                or request.get("currency") != account["currency"]):
            raise ValueError("shadow order ledger proof is invalid")
        related = by_order.get(order.client_order_id, [])
        visible_related = [fill for fill in related if fill["available_at"] >= float(since)]
        verified_filled = sum(float(fill["quantity"]) for fill in related)
        if abs(verified_filled - float(order.filled_qty)) > 1e-8:
            raise ValueError("shadow order fill total does not match the verified ledger")
        quantity = float(order.qty or 0)
        remaining = max(0.0, quantity - verified_filled)
        is_active = order.status in {"new", "accepted", "open", "partially_filled"}
        if (float(body.get("created_at", 0)) < float(since)
                and not visible_related and not is_active):
            continue
        ledger_order = {
            "environment": "shadow",
            "account_key": account_key,
            "ticker": order.symbol,
            "listing": {
                "isin": order.instrument_isin,
                "exchange_id": order.exchange_id,
                "currency": request["currency"],
            },
            "decision_id": request.get("decision_id"),
            "intent_id": request.get("intent_id"),
            "client_order_id": order.client_order_id,
            "order_id": order.id,
            "side": order.side.value if order.side else None,
            "quantity": quantity,
            "verified_filled_quantity": verified_filled,
            "remaining_quantity": remaining,
            "open_remainder": remaining if is_active else 0.0,
            "unresolved_quantity": remaining if order.status == "unknown" else 0.0,
            "cancelled_quantity": remaining if order.status == "canceled" else 0.0,
            "status": order.status,
            "canceled_at": order.canceled_at,
            "fees": float(body.get("fees", 0)),
            "assumptions_version": body.get("assumptions_version"),
            "created_at": body.get("created_at"),
            "fills": visible_related,
        }
        orders.append(ledger_order)
        order_by_client[order.client_order_id] = ledger_order
    portfolio = _shadow_fill_performance(
        all_fills, order_by_client, position_rows, account["currency"],
        complete_history=float(since) == 0,
    )
    return {
        "environment": "shadow",
        "evidence_class": "simulated_execution",
        "account_key": account_key,
        "currency": account["currency"],
        "since": float(since),
        "as_of": time.time(),
        "orders": orders,
        "fills": fills,
        "portfolio": portfolio,
    }


def _shadow_fill_performance(fills: list[dict], orders: dict[str, dict],
                             position_rows: list, currency: str, *,
                             complete_history: bool) -> dict:
    """Rebuild shadow realized and open P&L from verified fills, with fees included."""
    if not complete_history:
        return {
            "status": "partial_history",
            "currency": currency,
            "realized_pnl": None,
            "unrealized_pnl": None,
            "fees": None,
            "open_exposure": None,
            "realized_pnl_by_decision": {},
            "missing_data_reasons": ["opening_fill_history_not_requested"],
        }
    lots: dict[tuple[str, str, str], deque] = defaultdict(deque)
    realized = Decimal("0")
    fees = Decimal("0")
    realized_by_decision: dict[str, Decimal] = defaultdict(Decimal)
    decision_gaps: dict[str, set[str]] = defaultdict(set)
    missing: set[str] = set()
    for fill in sorted(fills, key=lambda row: (row["available_at"], row["fill_id"])):
        order = orders.get(fill["client_order_id"])
        if order is None:
            raise ValueError("shadow fill has no verified order")
        key = (fill["listing"]["isin"], fill["listing"]["exchange_id"], fill["listing"]["currency"])
        quantity, price, fee = (Decimal(str(fill[name])) for name in ("quantity", "price", "fee"))
        fees += fee
        decision_id = fill.get("decision_id")
        if order["side"] == "buy":
            lots[key].append({
                "quantity": quantity,
                "unit_cost": price + fee / quantity,
                "decision_id": decision_id,
            })
            continue
        if order["side"] != "sell":
            raise ValueError("shadow fill order side is invalid")
        remaining = quantity
        cost_basis = Decimal("0")
        while remaining > Decimal("0") and lots[key]:
            lot = lots[key][0]
            consumed = min(remaining, lot["quantity"])
            cost_basis += consumed * lot["unit_cost"]
            lot["quantity"] -= consumed
            remaining -= consumed
            if lot["quantity"] <= Decimal("0"):
                lots[key].popleft()
        if remaining > Decimal("0"):
            missing.add("opening_cost_basis_unavailable")
            if decision_id:
                decision_gaps[decision_id].add("opening_cost_basis_unavailable")
            continue
        profit = quantity * price - fee - cost_basis
        realized += profit
        if decision_id:
            realized_by_decision[decision_id] += profit

    position_by_key = {}
    for row in position_rows:
        body = json.loads(row["body"])
        key = (row["isin"], row["exchange_id"], str(body.get("currency", "")).upper())
        if (body.get("isin") != row["isin"] or body.get("exchange_id") != row["exchange_id"]
                or body.get("currency") != currency or not _finite(body.get("quantity"))
                or body["quantity"] <= 0 or not _finite(body.get("last"))
                or body["last"] <= 0 or not _finite(body.get("quote_at"))):
            raise ValueError("shadow position mark proof is invalid")
        position_by_key[key] = body

    open_exposure = []
    open_exposure_by_decision: dict[str, list[dict]] = defaultdict(list)
    unrealized = Decimal("0")
    for key, listing_lots in sorted(lots.items()):
        quantity = sum((lot["quantity"] for lot in listing_lots), Decimal("0"))
        if quantity <= Decimal("0"):
            continue
        position = position_by_key.get(key)
        if position is None or abs(Decimal(str(position["quantity"])) - quantity) > Decimal("0.00000001"):
            missing.add("position_lots_mismatch")
            mark_price = None
            quote_at = None
            market_value = None
            unrealized_pnl = None
        else:
            mark_price = Decimal(str(position["last"]))
            quote_at = float(position["quote_at"])
            market_value = quantity * mark_price
            unrealized_pnl = market_value - sum(
                (lot["quantity"] * lot["unit_cost"] for lot in listing_lots), Decimal("0")
            )
            unrealized += unrealized_pnl
        open_exposure.append({
            "listing": {"isin": key[0], "exchange_id": key[1], "currency": key[2]},
            "quantity": float(quantity),
            "cost_basis": float(sum(
                (lot["quantity"] * lot["unit_cost"] for lot in listing_lots), Decimal("0")
            )),
            "mark_price": float(mark_price) if mark_price is not None else None,
            "mark_at": quote_at,
            "market_value": float(market_value) if market_value is not None else None,
            "unrealized_pnl": float(unrealized_pnl) if unrealized_pnl is not None else None,
        })
        lot_groups: dict[str | None, list[dict]] = defaultdict(list)
        for lot in listing_lots:
            lot_groups[lot["decision_id"]].append(lot)
        for decision_id, owned in lot_groups.items():
            if decision_id is None:
                missing.add("buy_fill_decision_id_missing")
                continue
            owned_quantity = sum((lot["quantity"] for lot in owned), Decimal("0"))
            owned_cost = sum((lot["quantity"] * lot["unit_cost"] for lot in owned), Decimal("0"))
            owned_value = (owned_quantity * mark_price) if mark_price is not None else None
            owned_pnl = owned_value - owned_cost if owned_value is not None else None
            open_exposure_by_decision[decision_id].append({
                "listing": {"isin": key[0], "exchange_id": key[1], "currency": key[2]},
                "quantity": float(owned_quantity),
                "cost_basis": float(owned_cost),
                "mark_price": float(mark_price) if mark_price is not None else None,
                "mark_at": quote_at,
                "market_value": float(owned_value) if owned_value is not None else None,
                "unrealized_pnl": float(owned_pnl) if owned_pnl is not None else None,
            })

    return {
        "status": "complete" if not missing else "partial",
        "currency": currency,
        "realized_pnl": float(realized) if "opening_cost_basis_unavailable" not in missing else None,
        "realized_pnl_by_decision": {
            key: float(value) for key, value in sorted(realized_by_decision.items())
        },
        "unrealized_pnl": float(unrealized) if "position_lots_mismatch" not in missing else None,
        "fees": float(fees),
        "open_exposure": open_exposure,
        "open_exposure_by_decision": dict(sorted(open_exposure_by_decision.items())),
        "missing_data_reasons": sorted(missing | {
            reason for reasons in decision_gaps.values() for reason in reasons
        }),
        "realized_pnl_missing_by_decision": {
            key: sorted(reasons) for key, reasons in sorted(decision_gaps.items())
        },
        "pnl_attribution": "closing_decision",
    }


def build_shadow_decision_results(ledger: dict, decisions: list[dict], *,
                                  available_as_of: datetime | str) -> list[dict]:
    """Join scoped decisions to verified shadow fills and return bounded results."""
    if ledger.get("environment") != "shadow" or ledger.get("evidence_class") != "simulated_execution":
        raise ValueError("decision results require a verified shadow ledger")
    if not isinstance(ledger.get("account_key"), str) or not ledger["account_key"].startswith("shadow:"):
        raise ValueError("decision results require an isolated shadow account")
    if isinstance(available_as_of, datetime):
        instant = available_as_of
    elif isinstance(available_as_of, str):
        try:
            instant = datetime.fromisoformat(available_as_of.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("decision result cutoff is invalid") from None
    else:
        raise ValueError("decision result cutoff is invalid")
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("decision result cutoff must include a timezone")
    instant = instant.astimezone(timezone.utc)
    available_text = instant.isoformat().replace("+00:00", "Z")
    portfolio = ledger.get("portfolio") or {}
    outputs = []
    for decision in decisions:
        decision_id = decision.get("decision_id")
        if not isinstance(decision_id, str) or not decision_id:
            continue
        listings = {
            (item.get("isin"), item.get("exchange_id"))
            for item in decision.get("instruments", []) if isinstance(item, dict)
        }
        orders = [row for row in ledger.get("orders", []) if row.get("decision_id") == decision_id]
        fills = [row for row in ledger.get("fills", []) if row.get("decision_id") == decision_id]
        mismatch = any(
            (row.get("listing", {}).get("isin"), row.get("listing", {}).get("exchange_id"))
            not in listings for row in orders
        )
        mismatch |= any(
            (row.get("listing", {}).get("isin"), row.get("listing", {}).get("exchange_id"))
            not in listings for row in fills
        )
        gaps = []
        if mismatch:
            gaps.append("decision_listing_does_not_match_execution")
            orders, fills = [], []
        filled_quantity = sum(float(row.get("verified_filled_quantity") or 0) for row in orders)
        open_quantity = sum(float(row.get("open_remainder") or 0) for row in orders)
        unresolved_quantity = sum(float(row.get("unresolved_quantity") or 0) for row in orders)
        cancelled_quantity = sum(float(row.get("cancelled_quantity") or 0) for row in orders)
        if unresolved_quantity > 0:
            status = "unresolved"
        elif filled_quantity > 0 and (open_quantity > 0 or cancelled_quantity > 0):
            status = "partially_filled"
        elif filled_quantity > 0:
            status = "filled"
        elif open_quantity > 0:
            status = "open"
        elif orders:
            status = "unfilled"
        else:
            status = "no_verified_order"
            gaps.append("no_verified_execution_for_decision")
        currencies = {row.get("listing", {}).get("currency") for row in orders if row.get("listing", {}).get("currency")}
        currencies |= {row.get("listing", {}).get("currency") for row in fills if row.get("listing", {}).get("currency")}
        currency = next(iter(currencies)) if len(currencies) == 1 else None
        if len(currencies) > 1:
            gaps.append("instrument_currency_collision")
        if currency is None:
            gaps.append("instrument_currency_unavailable")
        realized_gaps = (portfolio.get("realized_pnl_missing_by_decision") or {}).get(decision_id, [])
        gaps.extend(realized_gaps)
        realized = (portfolio.get("realized_pnl_by_decision") or {}).get(decision_id, 0.0)
        if realized_gaps:
            realized = None
        open_exposure = (portfolio.get("open_exposure_by_decision") or {}).get(decision_id, [])
        fees = sum(float(row.get("fee") or 0) for row in fills)
        all_fill_ids = sorted({row["fill_id"] for row in fills if isinstance(row.get("fill_id"), str)})
        fill_ids = all_fill_ids[:50]
        if len(all_fill_ids) > len(fill_ids):
            gaps.append("fill_id_list_truncated")
        order_ids = sorted({row["order_id"] for row in orders if isinstance(row.get("order_id"), str)})
        if not decision.get("instruments"):
            gaps.append("decision_listing_missing")
        tickers = {row.get("ticker") for row in orders if isinstance(row.get("ticker"), str) and row["ticker"]}
        ticker = next(iter(tickers)) if len(tickers) == 1 else None
        if ticker is not None:
            from tradingagents.default_config import DEFAULT_CONFIG

            benchmark = resolve_benchmark(
                ticker, DEFAULT_CONFIG.get("benchmark_ticker"), DEFAULT_CONFIG.get("benchmark_map", {}),
            )
        else:
            benchmark = BENCHMARK
            gaps.append("benchmark_ticker_unavailable")
        result = {
            "schema_version": 1,
            "decision_id": decision_id,
            "decision_as_of": decision.get("as_of"),
            "available_as_of": available_text,
            "environment": "shadow",
            "ticker": ticker,
            "benchmark": benchmark,
            "execution_status": status,
            "orders": [{
                "order_id": row["order_id"],
                "status": row["status"],
                "requested_quantity": row["quantity"],
                "verified_filled_quantity": row["verified_filled_quantity"],
                "open_quantity": row["open_remainder"],
                "unresolved_quantity": row["unresolved_quantity"],
                "listing": row["listing"],
            } for row in orders],
            "fill_ids": fill_ids,
            "order_ids": order_ids,
            "filled_quantity": filled_quantity,
            "open_order_quantity": open_quantity,
            "unresolved_quantity": unresolved_quantity,
            "cancelled_quantity": cancelled_quantity,
            "fill_count": len(all_fill_ids),
            "fees": fees,
            "currency": currency,
            "realized_pnl": realized,
            "open_exposure": open_exposure,
            "hypothetical_horizon_returns": {
                "5d": {"return_pct": None, "benchmark": benchmark,
                       "missing_reason": "daily_projection_separate"},
                "20d": {"return_pct": None, "benchmark": benchmark,
                        "missing_reason": "daily_projection_separate"},
            },
            "missing_data_reasons": sorted(set(gaps)),
        }
        fingerprint = hashlib.sha256(json.dumps(
            {key: value for key, value in result.items() if key != "available_as_of"},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")).hexdigest()
        result["source_fingerprint"] = fingerprint
        outputs.append(result)
    return outputs


def store_shadow_decision_results(store, account_key: str, *, limit: int = 100) -> dict:
    """Explicitly persist an idempotent shadow settlement snapshot for journal context."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("decision result limit must be between 1 and 500")
    ledger = build_shadow_execution_ledger(store, account_key, since=0)
    available_as_of = datetime.fromtimestamp(ledger["as_of"], timezone.utc)
    records = store.list_decision_records(
        "account", account_key, "paper", as_of=available_as_of.isoformat(),
    )[:limit]
    results = build_shadow_decision_results(
        ledger, records, available_as_of=available_as_of,
    )
    stored = sum(
        store.save_decision_evaluation_result(
            "account", account_key, "paper", result["decision_id"], result,
        )
        for result in results
    )
    return {
        "schema_version": 1,
        "environment": "shadow",
        "account_key": account_key,
        "available_as_of": available_as_of.isoformat().replace("+00:00", "Z"),
        "stored_results": stored,
        "results": results,
        "portfolio": ledger["portfolio"],
    }
