"""Deterministic local portfolio replay with explicit execution assumptions."""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from tradingagents.simulation.scenario import (
    Candle,
    Instrument,
    Scenario,
    SimulationError,
    load_scenario,
)

_CENT = Decimal("0.01")
_BPS = Decimal("10000")
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _out(value: Any) -> Any:
    if isinstance(value, Decimal):
        return round(float(value), 8)
    if isinstance(value, dict):
        return {str(key): _out(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_out(item) for item in value]
    return value


def _utc_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _sma(values: list[Decimal], window: int) -> Decimal:
    return sum(values[-window:], Decimal("0")) / Decimal(window)


def _signal(instrument: Instrument, history: list[Candle], strategy: dict[str, Any]) -> tuple[str | None, str | None, int | None]:
    if strategy["type"] == "signals_csv":
        current = history[-1]
        item = instrument.signals.get(current.timestamp)
        if item is None:
            return None, None, None
        action, quantity = item
        return (None, None, None) if action == "hold" else (action, "recorded_signal", quantity)
    fast = strategy["fast_window"]
    slow = strategy["slow_window"]
    if len(history) < slow + 1:
        return None, None, None
    closes = [candle.close for candle in history]
    previous_fast = _sma(closes[:-1], fast)
    previous_slow = _sma(closes[:-1], slow)
    current_fast = _sma(closes, fast)
    current_slow = _sma(closes, slow)
    if previous_fast <= previous_slow and current_fast > current_slow:
        return "buy", "sma_cross_up", None
    if previous_fast >= previous_slow and current_fast < current_slow:
        return "sell", "sma_cross_down", None
    return None, None, None


def _limit_price(side: str, decision_close: Decimal, offset_bps: int) -> Decimal | None:
    if offset_bps == 0:
        return None
    offset = Decimal(offset_bps) / _BPS
    return decision_close * (Decimal("1") - offset if side == "buy" else Decimal("1") + offset)


def _candidate_price(order: dict[str, Any], candle: Candle, fill_model: dict[str, Any]) -> tuple[Decimal, Decimal] | None:
    side = order["side"]
    limit = order["limit_price"]
    if order["order_type"] == "market":
        base = candle.open
    elif side == "buy":
        if candle.open <= limit:
            base = candle.open
        elif candle.low <= limit:
            base = limit
        else:
            return None
    else:
        if candle.open >= limit:
            base = candle.open
        elif candle.high >= limit:
            base = limit
        else:
            return None
    adverse_bps = fill_model["spread_bps"] / Decimal("2") + fill_model["slippage_bps"]
    factor = adverse_bps / _BPS
    price = base * (Decimal("1") + factor if side == "buy" else Decimal("1") - factor)
    if order["order_type"] == "limit" and ((side == "buy" and price > limit)
                                            or (side == "sell" and price < limit)):
        return None
    return price, base


def _append_event(events: list[dict[str, Any]], event: str, timestamp: str, **fields: Any) -> None:
    record = {"sequence": len(events) + 1, "timestamp": timestamp, "event": event}
    record.update(fields)
    events.append(record)


def _portfolio_row(timestamp: str, cash: Decimal, positions: dict[str, int],
                   avg_cost: dict[str, Decimal], marks: dict[str, Decimal], realized: Decimal) -> dict[str, Any]:
    market_value = sum((Decimal(quantity) * marks.get(symbol, Decimal("0"))
                        for symbol, quantity in positions.items()), Decimal("0"))
    equity = _money(cash + market_value)
    unrealized = sum((Decimal(quantity) * (marks.get(symbol, Decimal("0")) - avg_cost[symbol])
                      for symbol, quantity in positions.items()), Decimal("0"))
    exposure_pct = (market_value / equity * Decimal("100")) if equity > 0 else Decimal("0")
    return {
        "timestamp": timestamp,
        "cash": _money(cash),
        "market_value": _money(market_value),
        "equity": equity,
        "realized_pnl": _money(realized),
        "unrealized_pnl": _money(unrealized),
        "gross_exposure": _money(market_value),
        "exposure_pct": exposure_pct,
        "positions": dict(sorted(positions.items())),
    }


def _execute(scenario: Scenario, decider: Any = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    cash = _money(scenario.initial_cash)
    positions = {symbol: quantity for symbol, quantity in scenario.initial_positions.items() if quantity > 0}
    avg_cost = {symbol: scenario.initial_prices[symbol] for symbol in positions}
    marks = dict(scenario.initial_prices)
    initial_equity = _money(cash + sum(
        (Decimal(quantity) * scenario.initial_prices[symbol] for symbol, quantity in positions.items()),
        Decimal("0"),
    ))
    events: list[dict[str, Any]] = []
    fills: list[dict[str, Any]] = []
    portfolio = [_portfolio_row("START", cash, positions, avg_cost, marks, Decimal("0"))]
    histories: dict[str, list[Candle]] = {symbol: [] for symbol in scenario.instruments}
    pending: dict[str, dict[str, Any]] = {}
    realized = Decimal("0")
    total_fees = Decimal("0")
    total_cost_impact = Decimal("0")
    order_number = 0
    rejected_count = 0
    unknown_count = 0
    stale_count = 0
    instruments_at_time: dict[datetime, list[tuple[str, Candle]]] = {}
    for symbol, instrument in scenario.instruments.items():
        for candle in instrument.candles:
            instruments_at_time.setdefault(candle.when, []).append((symbol, candle))
    stale_timestamps = set(scenario.faults["stale_candle_timestamps"])
    reject_numbers = set(scenario.faults["reject_order_numbers"])
    unknown_numbers = set(scenario.faults["unknown_result_order_numbers"])
    gate_reasons: dict[str, int] = {}
    if scenario.strategy["type"] == "decision_log" and decider is None:
        raise SimulationError("decision_log scenarios run with: tradingagents sim replay <scenario>")
    _append_event(events, "simulation_started", "START", fingerprint=scenario.fingerprint)

    for when in sorted(instruments_at_time):
        bars = sorted(instruments_at_time[when], key=lambda item: item[0])
        for symbol, candle in bars:
            instrument = scenario.instruments[symbol]
            if candle.timestamp in stale_timestamps:
                stale_count += 1
                _append_event(events, "stale_candle_skipped", candle.timestamp, symbol=symbol)
                continue

            order = pending.get(symbol)
            if order is not None:
                order["wait_bars"] += 1
                candidate = _candidate_price(order, candle, scenario.fill_model)
                capacity = int((Decimal(candle.volume) * scenario.fill_model["max_participation_pct"])
                               .to_integral_value(rounding=ROUND_DOWN))
                quantity = min(order["quantity"] - order["filled_quantity"], capacity)
                if candidate is not None and quantity > 0:
                    price, base_price = candidate
                    fee_bps = scenario.fill_model["commission_bps"]
                    fixed_fee = (_money(scenario.fill_model["commission_fixed"])
                                 if not order["fixed_fee_charged"] else Decimal("0"))
                    if order["side"] == "buy":
                        low, high = 0, quantity
                        while low < high:
                            candidate_qty = (low + high + 1) // 2
                            candidate_gross = _money(price * Decimal(candidate_qty))
                            candidate_fee = _money(candidate_gross * fee_bps / _BPS)
                            if cash >= candidate_gross + candidate_fee + fixed_fee:
                                low = candidate_qty
                            else:
                                high = candidate_qty - 1
                        quantity = low
                        if quantity == 0:
                            reason = "insufficient_cash"
                            rejected_count += 1
                            _append_event(events, "order_rejected", candle.timestamp,
                                          order_id=order["id"], symbol=symbol, reason=reason)
                            pending.pop(symbol, None)
                            quantity = 0
                    else:
                        owned = positions.get(symbol, 0)
                        quantity = min(quantity, owned)
                        if quantity == 0:
                            rejected_count += 1
                            _append_event(events, "order_rejected", candle.timestamp,
                                          order_id=order["id"], symbol=symbol, reason="insufficient_position")
                            pending.pop(symbol, None)
                    if quantity > 0:
                        gross = _money(price * Decimal(quantity))
                        variable_fee = _money(gross * fee_bps / _BPS)
                        fee = fixed_fee + variable_fee
                        cost_impact = _money(abs(price - base_price) * Decimal(quantity))
                        if order["side"] == "buy":
                            prior_qty = positions.get(symbol, 0)
                            prior_cost = avg_cost.get(symbol, Decimal("0"))
                            cash = _money(cash - gross - fee)
                            positions[symbol] = prior_qty + quantity
                            avg_cost[symbol] = (prior_cost * prior_qty + gross + fee) / Decimal(prior_qty + quantity)
                        else:
                            prior_cost = avg_cost[symbol]
                            cash = _money(cash + gross - fee)
                            realized += gross - fee - prior_cost * Decimal(quantity)
                            remaining = positions[symbol] - quantity
                            if remaining:
                                positions[symbol] = remaining
                            else:
                                positions.pop(symbol, None)
                                avg_cost.pop(symbol, None)
                        order["filled_quantity"] += quantity
                        order["fixed_fee_charged"] = True
                        total_fees += fee
                        total_cost_impact += cost_impact
                        fill = {
                            "timestamp": candle.timestamp,
                            "order_id": order["id"],
                            "symbol": symbol,
                            "side": order["side"],
                            "quantity": quantity,
                            "price": price,
                            "gross": gross,
                            "fee": fee,
                            "spread_slippage_cost": cost_impact,
                        }
                        fills.append(fill)
                        _append_event(events, "fill", candle.timestamp,
                                      **{key: value for key, value in fill.items() if key != "timestamp"},
                                      filled_total=order["filled_quantity"],
                                      order_quantity=order["quantity"])
                        if order["filled_quantity"] >= order["quantity"]:
                            pending.pop(symbol, None)
                if symbol in pending and order["wait_bars"] >= scenario.fill_model["max_wait_bars"]:
                    pending.pop(symbol, None)
                    _append_event(events, "order_cancelled", candle.timestamp,
                                  order_id=order["id"], symbol=symbol, reason="expired",
                                  filled_quantity=order["filled_quantity"])

            marks[symbol] = candle.close
            histories[symbol].append(candle)
            decided_limit = None
            if decider is None:
                action, reason, signal_quantity = _signal(instrument, histories[symbol], scenario.strategy)
            else:
                value = sum((Decimal(qty) * marks.get(held, Decimal("0"))
                             for held, qty in positions.items()), Decimal("0"))
                account = {
                    "cash": cash, "positions": dict(positions), "marks": dict(marks),
                    "avg_cost": dict(avg_cost), "equity": _money(cash + value),
                    "previous_equity": portfolio[-1]["equity"],
                    "pending": [dict(item) for item in pending.values()],
                    "order_number": order_number,
                }
                outcome = decider.decide(symbol, candle, account)
                if outcome is None:
                    continue
                action, reason = outcome["action"], outcome.get("reason")
                signal_quantity = outcome.get("quantity")
                decided_limit = outcome.get("limit_price")
                if outcome.get("rejected"):
                    gate_reasons[outcome["rejected"]] = gate_reasons.get(outcome["rejected"], 0) + 1
                    _append_event(events, "gate_rejected", candle.timestamp, symbol=symbol,
                                  action=action, reason=outcome["rejected"], **outcome.get("meta", {}))
                    continue
            if action is None:
                continue
            available = positions.get(symbol, 0)
            quantity = signal_quantity or scenario.strategy["quantity"]
            if action == "sell":
                quantity = min(quantity, available)
                if quantity <= 0:
                    _append_event(events, "decision", candle.timestamp, symbol=symbol,
                                  action="sell", reason=reason, outcome="no_position")
                    continue
            _append_event(events, "decision", candle.timestamp, symbol=symbol,
                          action=action, reason=reason, quantity=quantity)
            old_order = pending.get(symbol)
            if old_order is not None:
                if old_order["side"] == action:
                    continue
                pending.pop(symbol, None)
                _append_event(events, "order_cancelled", candle.timestamp,
                              order_id=old_order["id"], symbol=symbol,
                              reason="opposite_signal", filled_quantity=old_order["filled_quantity"])
            order_number += 1
            limit_price = (decided_limit if decided_limit is not None
                           else _limit_price(action, candle.close, scenario.strategy["limit_offset_bps"])
                           if scenario.strategy["order_type"] == "limit" else None)
            order = {
                "id": f"sim-{order_number:06d}",
                "number": order_number,
                "symbol": symbol,
                "side": action,
                "quantity": quantity,
                "filled_quantity": 0,
                "order_type": scenario.strategy["order_type"],
                "limit_price": limit_price,
                "created_timestamp": candle.timestamp,
                "wait_bars": 0,
                "fixed_fee_charged": False,
            }
            _append_event(events, "order_submitted", candle.timestamp,
                          order_id=order["id"], symbol=symbol, side=action, quantity=quantity,
                          order_type=order["order_type"], limit_price=limit_price,
                          reason=reason)
            if decider is not None:
                decider.accepted(order)
            if order_number in reject_numbers:
                rejected_count += 1
                _append_event(events, "order_rejected", candle.timestamp,
                              order_id=order["id"], symbol=symbol, reason="fault_injection")
            elif order_number in unknown_numbers:
                unknown_count += 1
                _append_event(events, "order_unknown", candle.timestamp,
                              order_id=order["id"], symbol=symbol, reason="fault_injection",
                              automatic_retry=False)
            else:
                pending[symbol] = order

        timestamp = _utc_timestamp(when)
        portfolio.append(_portfolio_row(timestamp, cash, positions, avg_cost, marks, realized))

    if instruments_at_time:
        end_timestamp = _utc_timestamp(max(instruments_at_time))
        for symbol, order in list(pending.items()):
            _append_event(events, "order_cancelled", end_timestamp, order_id=order["id"],
                          symbol=symbol, reason="end_of_data", filled_quantity=order["filled_quantity"])
            pending.pop(symbol, None)

    peak = initial_equity
    max_drawdown = Decimal("0")
    max_exposure = Decimal("0")
    for row in portfolio:
        equity = row["equity"]
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * Decimal("100"))
        max_exposure = max(max_exposure, row["exposure_pct"])
    final = portfolio[-1]
    final_positions = dict(sorted(positions.items()))
    total_return = ((final["equity"] - initial_equity) / initial_equity * Decimal("100")
                    if initial_equity > 0 else Decimal("0"))
    orders_filled = len({fill["order_id"] for fill in fills})
    metrics = {
        "initial_equity": initial_equity,
        "final_equity": final["equity"],
        "net_profit": _money(final["equity"] - initial_equity),
        "total_return_pct": total_return,
        "max_drawdown_pct": max_drawdown,
        "realized_pnl": _money(realized),
        "unrealized_pnl": final["unrealized_pnl"],
        "total_fees": _money(total_fees),
        "spread_slippage_cost": _money(total_cost_impact),
        "orders_submitted": order_number,
        "orders_filled": orders_filled,
        "fill_count": len(fills),
        "rejected_orders": rejected_count,
        "unknown_orders": unknown_count,
        "stale_candles_skipped": stale_count,
        "max_exposure_pct": max_exposure,
        "ending_cash": cash,
        "ending_positions": final_positions,
    }
    if decider is not None:
        metrics["gate_rejected_orders"] = sum(gate_reasons.values())
        metrics["gate_rejection_reasons"] = dict(sorted(gate_reasons.items()))
    report = {
        "status": "simulated",
        "label": "Offline portfolio simulation; results are exploratory and do not predict future returns.",
        "scenario": scenario.name,
        "run_id": None,
        "fingerprint": scenario.fingerprint,
        "currency": scenario.currency,
        "data_sources": list(scenario.data_sources),
        "instruments": sorted(scenario.instruments),
        "favorites": sorted(symbol for symbol, instrument in scenario.instruments.items()
                             if instrument.favorite),
        "strategy": scenario.strategy,
        "fill_model": scenario.fill_model,
        "faults": scenario.faults,
        "execution_boundary": {
            "live_broker_used": False,
            "network_used_during_replay": False,
            "execution_store_used": False,
        },
        "replay_assumptions": {
            "decision_time": "candle_close",
            "earliest_fill": "next_eligible_candle",
            "simultaneous_symbol_priority": "ascending_symbol",
            "unknown_order_result": "no_fill_assumed; no_automatic_retry",
            "currency_conversion": "unsupported; all instruments match portfolio currency",
            "corporate_actions": "no separate cash events; use the declared OHLC price basis",
        },
        "metrics": metrics,
    }
    if decider is not None:
        report["execution_boundary"]["production_gate_used"] = True
        report["execution_boundary"]["execution_store_used"] = True  # throwaway store, never real state
        report["replay"] = decider.report(scenario, portfolio, events)
    return events, fills, portfolio, report


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        for record in records:
            handle.write(json.dumps(_out(record), sort_keys=True, separators=(",", ":"), ensure_ascii=False))
            handle.write("\n")


def _write_csv(path: Path, records: list[dict[str, Any]], fieldnames: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for record in records:
            row = _out(record)
            if "positions" in row:
                row["positions"] = json.dumps(row["positions"], sort_keys=True, separators=(",", ":"))
            writer.writerow({name: row.get(name, "") for name in fieldnames})


def run_simulation(scenario_path: str | Path, *, output_root: str | Path | None = None,
                   run_id: str | None = None, decider: Any = None) -> Path:
    """Replay a local scenario and atomically publish a unique simulation run."""
    scenario = load_scenario(scenario_path)
    selected_id = run_id or f"sim-{scenario.fingerprint[:12]}"
    if not _RUN_ID.fullmatch(selected_id) or selected_id in {".", ".."}:
        raise SimulationError("run_id must use 1-80 letters, digits, dot, underscore, or hyphen")
    events, fills, portfolio, report = _execute(scenario, decider)
    report["run_id"] = selected_id
    root = Path(output_root).expanduser().resolve() if output_root is not None else (
        Path.home() / ".tradingagents" / "simulation-runs"
    )
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SimulationError(f"cannot create simulation output root: {exc}") from None
    run_dir = root / selected_id
    if run_dir.exists():
        raise SimulationError(f"simulation run already exists: {run_dir}; choose a different --run-id")
    try:
        temporary = Path(tempfile.mkdtemp(prefix=f".{selected_id}.tmp-", dir=root))
    except OSError as exc:
        raise SimulationError(f"cannot create simulation run directory: {exc}") from None
    try:
        _write_jsonl(temporary / "events.jsonl", events)
        _write_csv(temporary / "fills.csv", fills,
                   ["timestamp", "order_id", "symbol", "side", "quantity", "price", "gross",
                    "fee", "spread_slippage_cost"])
        _write_csv(temporary / "portfolio.csv", portfolio,
                   ["timestamp", "cash", "market_value", "equity", "realized_pnl", "unrealized_pnl",
                    "gross_exposure", "exposure_pct", "positions"])
        (temporary / "report.json").write_text(
            json.dumps(_out(report), sort_keys=True, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, run_dir)
    except OSError as exc:
        shutil.rmtree(temporary, ignore_errors=True)
        raise SimulationError(f"could not write simulation output: {exc}") from None
    return run_dir


def read_report(run_directory: str | Path) -> dict[str, Any]:
    """Read a report from a completed local simulation run."""
    path = Path(run_directory).expanduser().resolve() / "report.json"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SimulationError(f"cannot read simulation report: {exc}") from None
    if not isinstance(report, dict) or report.get("status") != "simulated":
        raise SimulationError("report is not a completed simulation")
    return report
