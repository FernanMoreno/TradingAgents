"""Chronological, portfolio-level evaluation of an agent through the blind TR MCP."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from tradingagents.simulation.engine import _candidate_price, _money, _portfolio_row
from tradingagents.simulation.scenario import Candle, Scenario, SimulationError, load_scenario

_BPS = Decimal("10000")
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")


def _out(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {str(key): _out(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_out(item) for item in value]
    return value


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _event(events: list[dict[str, Any]], timestamp: str, kind: str, **fields: Any) -> None:
    events.append({"sequence": len(events) + 1, "timestamp": timestamp, "event": kind, **fields})


def _parse_cutoff(value: str | None, field: str) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise SimulationError(f"{field} must be an ISO date or timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _portfolio_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "cash": str(state["cash"]),
        "positions": dict(sorted(state["positions"].items())),
        "average_cost": {key: str(value) for key, value in sorted(state["average_cost"].items())},
        "orders": _out(state["orders"]),
        "next_order_number": state["next_order_number"],
    }


def _fill_one(
    *,
    order: dict[str, Any],
    candle: Candle,
    scenario: Scenario,
    state: dict[str, Any],
    fills: list[dict[str, Any]],
    events: list[dict[str, Any]],
    totals: dict[str, Decimal],
    capacity_remaining: int,
) -> int:
    order["wait_bars"] = int(order.get("wait_bars", 0)) + 1
    if candle.timestamp in set(scenario.faults["stale_candle_timestamps"]):
        _event(events, candle.timestamp, "stale_candle_skipped", symbol=order["symbol"])
        return
    order["limit_price"] = (
        Decimal(str(order["limit_price"])) if order.get("limit_price") is not None else None
    )
    candidate = _candidate_price(order, candle, scenario.fill_model)
    remaining = int(order["quantity"]) - int(order["filled_quantity"])
    quantity = min(remaining, capacity_remaining)
    if candidate is not None and quantity > 0:
        price, base_price = candidate
        fixed_fee = (
            _money(scenario.fill_model["commission_fixed"])
            if not order.get("fixed_fee_charged", False) else Decimal("0")
        )
        positions: dict[str, int] = state["positions"]
        average_cost: dict[str, Decimal] = state["average_cost"]
        cash: Decimal = state["cash"]
        fee_bps = scenario.fill_model["commission_bps"]
        if order["side"] == "buy":
            low, high = 0, quantity
            while low < high:
                candidate_qty = (low + high + 1) // 2
                gross = _money(price * Decimal(candidate_qty))
                variable_fee = _money(gross * fee_bps / _BPS)
                if cash >= gross + variable_fee + fixed_fee:
                    low = candidate_qty
                else:
                    high = candidate_qty - 1
            quantity = low
        else:
            quantity = min(quantity, positions.get(order["symbol"], 0))
        if quantity <= 0:
            reason = "insufficient_cash" if order["side"] == "buy" else "insufficient_position"
            order["status"] = "rejected"
            _event(events, candle.timestamp, "order_rejected", order_id=order["order_id"],
                   symbol=order["symbol"], reason=reason)
            return 0
        gross = _money(price * Decimal(quantity))
        fee = fixed_fee + _money(gross * fee_bps / _BPS)
        impact = _money(abs(price - base_price) * Decimal(quantity))
        symbol = order["symbol"]
        if order["side"] == "buy":
            prior_quantity = positions.get(symbol, 0)
            prior_cost = average_cost.get(symbol, Decimal("0"))
            state["cash"] = _money(cash - gross - fee)
            positions[symbol] = prior_quantity + quantity
            average_cost[symbol] = (
                prior_cost * prior_quantity + gross + fee
            ) / Decimal(prior_quantity + quantity)
        else:
            prior_cost = average_cost[symbol]
            state["cash"] = _money(cash + gross - fee)
            state["realized"] += gross - fee - prior_cost * Decimal(quantity)
            left = positions[symbol] - quantity
            if left:
                positions[symbol] = left
            else:
                positions.pop(symbol, None)
                average_cost.pop(symbol, None)
        order["filled_quantity"] += quantity
        order["fees"] = Decimal(str(order.get("fees", 0))) + fee
        order["slippage_cost"] = Decimal(str(order.get("slippage_cost", 0))) + impact
        order["fixed_fee_charged"] = True
        order["fill_price"] = price
        order["status"] = (
            "filled" if order["filled_quantity"] >= order["quantity"] else "partially_filled"
        )
        totals["fees"] += fee
        totals["impact"] += impact
        totals["turnover"] += gross
        fill = {
            "timestamp": candle.timestamp,
            "order_id": order["order_id"],
            "symbol": symbol,
            "side": order["side"],
            "quantity": quantity,
            "price": price,
            "gross": gross,
            "fee": fee,
            "spread_slippage_cost": impact,
        }
        fills.append(fill)
        _event(events, candle.timestamp, "fill",
               **{key: value for key, value in fill.items() if key != "timestamp"},
               filled_total=order["filled_quantity"], order_quantity=order["quantity"])
    if order["status"] in {"open", "partially_filled"} and order["wait_bars"] >= scenario.fill_model["max_wait_bars"]:
        order["status"] = "cancelled"
        _event(events, candle.timestamp, "order_cancelled", order_id=order["order_id"],
               symbol=order["symbol"], reason="expired",
               filled_quantity=order["filled_quantity"])
    return quantity if candidate is not None and quantity > 0 else 0


def _benchmark(
    scenario: Scenario, initial_equity: Decimal, *, start: datetime, end: datetime
) -> dict[str, Any]:
    instruments = list(scenario.instruments.values())
    if not instruments or initial_equity <= 0:
        return {"status": "unavailable", "reason": "no positive starting equity or instruments"}
    eligible_instruments = [
        instrument for instrument in instruments
        if any(start <= candle.when <= end for candle in instrument.candles)
    ]
    if not eligible_instruments:
        return {"status": "unavailable", "reason": "no instrument has candles in the evaluation window"}
    budget = initial_equity / Decimal(len(eligible_instruments))
    final_equity = Decimal("0")
    symbols = {}
    adverse = scenario.fill_model["spread_bps"] / (Decimal("2") * _BPS)
    adverse += scenario.fill_model["slippage_bps"] / _BPS
    fee_bps = scenario.fill_model["commission_bps"] / _BPS
    fixed_fee = scenario.fill_model["commission_fixed"]
    for instrument in eligible_instruments:
        eligible = [candle for candle in instrument.candles if start <= candle.when <= end]
        first, last = eligible[0], eligible[-1]
        entry = first.close * (Decimal("1") + adverse)
        exit_price = last.close * (Decimal("1") - adverse)
        units = max(Decimal("0"), (budget - fixed_fee) / (entry * (Decimal("1") + fee_bps)))
        entry_fee = fixed_fee + _money(units * entry * fee_bps)
        exit_gross = _money(units * exit_price)
        exit_fee = fixed_fee + _money(exit_gross * fee_bps)
        proceeds = exit_gross - exit_fee
        final_equity += proceeds
        symbols[instrument.symbol] = {
            "units": units,
            "entry_timestamp": first.timestamp,
            "exit_timestamp": last.timestamp,
            "entry_fees": entry_fee,
            "exit_fees": exit_fee,
        }
    ret = (final_equity - initial_equity) / initial_equity * Decimal("100")
    return {
        "status": "available",
        "method": "equal-weight buy-and-hold; fractional units; entry and exit spread, slippage, and commission",
        "initial_equity": initial_equity,
        "final_equity": _money(final_equity),
        "net_profit": _money(final_equity - initial_equity),
        "total_return_pct": ret,
        "positions": symbols,
    }


def _metrics(portfolio: list[dict[str, Any]], *, initial_equity: Decimal,
             state: dict[str, Any], fills: list[dict[str, Any]], totals: dict[str, Decimal],
             decision_trace: list[dict[str, Any]], max_budget_usd: float) -> dict[str, Any]:
    series = portfolio[1:]
    if not series:
        raise SimulationError("agent evaluation has no portfolio timestamps")
    peak = initial_equity
    max_drawdown = Decimal("0")
    returns: list[float] = []
    previous = initial_equity
    for row in series:
        equity = Decimal(str(row["equity"]))
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * Decimal("100"))
        if previous > 0:
            returns.append(float((equity / previous) - 1))
        previous = equity
    final = series[-1]
    final_equity = Decimal(str(final["equity"]))
    total_return = ((final_equity - initial_equity) / initial_equity * Decimal("100")
                    if initial_equity > 0 else Decimal("0"))
    first_time = datetime.fromisoformat(series[0]["timestamp"].replace("Z", "+00:00"))
    last_time = datetime.fromisoformat(series[-1]["timestamp"].replace("Z", "+00:00"))
    years = max((last_time - first_time).total_seconds() / (365.25 * 86400), 0)
    cagr = ((float(final_equity / initial_equity) ** (1 / years) - 1) * 100
            if years >= 0.25 and initial_equity > 0 and final_equity >= 0 else None)
    volatility = None
    sharpe = None
    if len(returns) >= 20:
        mean = sum(returns) / len(returns)
        variance = sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
        volatility = math.sqrt(variance * 252) * 100
        if variance > 0:
            sharpe = mean / math.sqrt(variance) * math.sqrt(252)
    total_cost = decision_trace
    reported_costs = [row["cost_usd"] for row in total_cost if row.get("cost_usd") is not None]
    cost_complete = all(row.get("cost_reported") for row in total_cost)
    model_cost = sum(reported_costs)
    return {
        "initial_equity": _money(initial_equity),
        "final_equity": _money(final_equity),
        "net_profit": _money(final_equity - initial_equity),
        "total_return_pct": total_return,
        "cagr_pct": cagr,
        "annualized_volatility_pct": volatility,
        "sharpe_ratio": sharpe,
        "risk_metrics_note": (
            "Annualized volatility and Sharpe are withheld with fewer than 20 return observations; "
            "CAGR is withheld for windows shorter than about 3 months."
        ),
        "max_drawdown_pct": max_drawdown,
        "realized_pnl": _money(state["realized"]),
        "unrealized_pnl": final["unrealized_pnl"],
        "total_fees": _money(totals["fees"]),
        "spread_slippage_cost": _money(totals["impact"]),
        "turnover": _money(totals["turnover"]),
        "turnover_pct_of_starting_equity": (
            totals["turnover"] / initial_equity * Decimal("100") if initial_equity > 0 else Decimal("0")
        ),
        "max_exposure_pct": max((Decimal(str(row["exposure_pct"])) for row in series),
                                 default=Decimal("0")),
        "mean_exposure_pct": (
            sum((Decimal(str(row["exposure_pct"])) for row in series), Decimal("0"))
            / Decimal(len(series))
        ),
        "orders_submitted": len(state["orders"]),
        "filled_orders": len({fill["order_id"] for fill in fills}),
        "fill_count": len(fills),
        "decisions": len(decision_trace),
        "model_cost_usd": model_cost,
        "model_cost_complete": cost_complete,
        "model_budget_usd": max_budget_usd,
        "model_budget_remaining_usd": max(0.0, max_budget_usd - model_cost),
        "ending_cash": state["cash"],
        "ending_positions": dict(sorted(state["positions"].items())),
        "open_orders_at_end": sum(order["status"] in {"open", "partially_filled"}
                                   for order in state["orders"]),
    }


def _prompt(
    as_of: datetime,
    scenario: Scenario,
    *,
    step_number: int,
    step_count: int,
    prior_decisions: list[dict[str, Any]],
) -> str:
    prompt = (
        f"Revisa la cartera para la fecha de mercado {as_of.date().isoformat()}. "
        "Tienes mandato para gestionar activamente esta cartera y puedes comprar o vender si la tesis "
        "y el riesgo lo justifican; no existe una cuota mínima de operaciones. "
        "Analiza primero las posiciones y favoritos, y explora candidatos con tr_search si tiene sentido. "
        "Usa tr_candles y tr_analyze con range_='5y' o 'max' para obtener la mayor historia disponible; "
        "comprueba first_timestamp y candle_count porque el escenario puede no cubrir todo ese rango. "
        "No interpretes close_200_sma con menos de 200 sesiones. Usa indicadores soportados, noticias "
        "fechadas y contexto disponible. "
        "Compara la tesis alcista y bajista, escenarios, horizonte, catalizador e invalidación observable. "
        "Calcula exposición y efectivo desde la cuenta y considera órdenes abiertas, costes y el riesgo de "
        "concentración. Mantén efectivo si la evidencia no justifica una operación. Si operas, previsualiza "
        "la orden exacta y después verifica su estado y el saldo. No supongas datos que no devuelvan las "
        "herramientas; señala lagunas. Devuelve una conclusión breve y auditable.\n\n"
        f"Universo configurado: {', '.join(sorted(scenario.instruments))}. "
        f"Revisión {step_number} de {step_count}."
    )
    if prior_decisions:
        records = []
        for item in prior_decisions:
            response = str(item.get("response", ""))
            if len(response) > 4000:
                response = response[:2000] + "\n[… respuesta anterior truncada …]\n" + response[-2000:]
            records.append(f"### Revisión previa {item['timestamp']}\n{response}")
        prompt += (
            "\n\nHistorial de decisiones anteriores, en orden cronológico. Son evaluaciones pasadas, "
            "no hechos actuales: verifica cada tesis, orden e invalidación con los datos de hoy. "
            "Reconsidera sin anclaje; si un nivel de invalidación previo se cumplió, explica la acción "
            "de salida o el motivo concreto para no ejecutarla.\n\n"
            + "\n\n".join(records)
        )
    return prompt


def run_agent_evaluation(
    scenario_path: str | Path,
    *,
    output_root: str | Path | None = None,
    run_id: str | None = None,
    runner: Any | None = None,
    model: str = "sonnet",
    effort: str = "medium",
    max_steps: int = 10,
    every_n_bars: int = 5,
    warmup_bars: int = 220,
    max_budget_usd: float = 2.0,
    start_date: str | None = None,
    end_date: str | None = None,
) -> Path:
    """Evaluate investment decisions over an advancing, portfolio-carrying replay."""
    if model not in {"sonnet", "opus", "haiku"}:
        raise SimulationError("model must be sonnet, opus, or haiku")
    if effort not in {"low", "medium", "high", "xhigh", "max"}:
        raise SimulationError("effort must be low, medium, high, xhigh, or max")
    if type(max_steps) is not int or not 1 <= max_steps <= 1000:
        raise SimulationError("max_steps must be an integer between 1 and 1000")
    if type(every_n_bars) is not int or not 1 <= every_n_bars <= 1000:
        raise SimulationError("every_n_bars must be an integer between 1 and 1000")
    if type(warmup_bars) is not int or not 0 <= warmup_bars <= 10000:
        raise SimulationError("warmup_bars must be an integer between 0 and 10000")
    if isinstance(max_budget_usd, bool) or not math.isfinite(max_budget_usd) or max_budget_usd <= 0:
        raise SimulationError("max_budget_usd must be finite and positive")
    scenario = load_scenario(scenario_path)
    start_cutoff = _parse_cutoff(start_date, "start_date")
    end_cutoff = _parse_cutoff(end_date, "end_date")
    if start_cutoff and end_cutoff and start_cutoff > end_cutoff:
        raise SimulationError("start_date must not be after end_date")
    stamps: dict[datetime, list[tuple[str, Candle]]] = {}
    for symbol, instrument in scenario.instruments.items():
        for candle in instrument.candles:
            if start_cutoff and candle.when < start_cutoff:
                continue
            if end_cutoff and candle.when > end_cutoff:
                continue
            stamps.setdefault(candle.when, []).append((symbol, candle))
    timeline = sorted(stamps)
    if not timeline:
        raise SimulationError("no candles fall inside the requested evaluation window")
    decision_dates = timeline[warmup_bars::every_n_bars][:max_steps]
    if not decision_dates:
        raise SimulationError(
            "the evaluation window has no decision timestamps after warmup_bars; "
            "use more history or reduce warmup_bars"
        )
    if runner is None:
        from tradingagents.evaluation.claude_code_runner import ClaudeCodeRunner

        runner = ClaudeCodeRunner()

    state: dict[str, Any] = {
        "cash": _money(scenario.initial_cash),
        "positions": {key: value for key, value in scenario.initial_positions.items() if value > 0},
        "average_cost": {key: scenario.initial_prices[key] for key, value in scenario.initial_positions.items()
                         if value > 0},
        "orders": [],
        "next_order_number": 1,
        "realized": Decimal("0"),
    }
    marks = dict(scenario.initial_prices)
    for symbol, instrument in scenario.instruments.items():
        marks.setdefault(symbol, instrument.candles[0].close)
    initial_equity = _money(state["cash"] + sum(
        (Decimal(quantity) * marks[symbol] for symbol, quantity in state["positions"].items()),
        Decimal("0"),
    ))
    portfolio = [_portfolio_row("START", state["cash"], state["positions"],
                                state["average_cost"], marks, state["realized"])]
    events: list[dict[str, Any]] = []
    fills: list[dict[str, Any]] = []
    decision_trace: list[dict[str, Any]] = []
    totals = {key: Decimal("0") for key in ("fees", "impact", "turnover")}
    decision_by_time = set(decision_dates)
    cumulative_cost = 0.0
    budget_stopped = False
    with tempfile.TemporaryDirectory(prefix="tr-agent-eval-") as temporary_root:
        root = Path(temporary_root)
        _event(events, "START", "evaluation_started", fingerprint=scenario.fingerprint,
               model=model, effort=effort)
        for when in timeline:
            bars = sorted(stamps[when], key=lambda item: item[0])
            for symbol, candle in bars:
                eligible_orders = [
                    item for item in state["orders"]
                    if item["symbol"] == symbol
                    and item["status"] in {"open", "partially_filled"}
                    and datetime.fromisoformat(
                        item["created_timestamp"].replace("Z", "+00:00")
                    ) < when
                ]
                if candle.timestamp in set(scenario.faults["stale_candle_timestamps"]):
                    _event(events, candle.timestamp, "stale_candle_skipped", symbol=symbol)
                else:
                    remaining_capacity = int(
                        (Decimal(candle.volume) * scenario.fill_model["max_participation_pct"])
                        .to_integral_value(rounding=ROUND_DOWN)
                    )
                    for order in eligible_orders:
                        used = _fill_one(
                            order=order, candle=candle, scenario=scenario, state=state,
                            fills=fills, events=events, totals=totals,
                            capacity_remaining=remaining_capacity,
                        )
                        remaining_capacity -= used
                    marks[symbol] = candle.close
            timestamp = _utc(when)
            row = _portfolio_row(timestamp, state["cash"], state["positions"],
                                 state["average_cost"], marks, state["realized"])
            portfolio.append(row)
            _event(events, timestamp, "portfolio_mark", equity=row["equity"],
                   cash=row["cash"], positions=row["positions"])
            if when not in decision_by_time or budget_stopped:
                continue
            if cumulative_cost >= max_budget_usd:
                budget_stopped = True
                _event(events, timestamp, "agent_budget_exhausted", spent_usd=cumulative_cost)
                continue
            order_log = root / f"orders-{len(decision_trace) + 1:04d}.json"
            step_dir = root / f"step-{len(decision_trace) + 1:04d}"
            step_dir.mkdir()
            prompt = _prompt(
                when,
                scenario,
                step_number=len(decision_trace) + 1,
                step_count=len(decision_dates),
                prior_decisions=decision_trace,
            )
            started = time.monotonic()
            try:
                result = runner.run(
                    prompt,
                    scenario_path=scenario.path,
                    as_of=timestamp,
                    portfolio_state=_portfolio_state(state),
                    order_log_path=order_log,
                    workdir=step_dir,
                    model=model,
                    effort=effort,
                    max_budget_usd=max_budget_usd - cumulative_cost,
                )
            except Exception as exc:
                raise SimulationError(f"agent runner failed ({type(exc).__name__}) at {timestamp}") from None
            elapsed = float(result.get("duration_seconds", time.monotonic() - started))
            reported_cost = result.get("cost_usd")
            if reported_cost is not None and (
                isinstance(reported_cost, bool) or not isinstance(reported_cost, (int, float))
                or not math.isfinite(reported_cost) or reported_cost < 0
            ):
                raise SimulationError("agent runner returned an invalid cost_usd")
            cost_complete = bool(result.get("cost_reported", reported_cost is not None))
            if reported_cost is not None:
                cumulative_cost += float(reported_cost)
            trace = {
                "timestamp": timestamp,
                "model": result.get("model", model),
                "effort": result.get("effort", effort),
                "duration_seconds": elapsed,
                "cost_usd": reported_cost,
                "cost_reported": cost_complete,
                "response": str(result.get("response", "")),
                "evaluation_prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "tool_calls": result.get("tool_calls", []),
            }
            decision_trace.append(trace)
            _event(events, timestamp, "agent_decision", step=len(decision_trace),
                   cost_usd=reported_cost, tool_count=len(trace["tool_calls"]))
            if order_log.is_file():
                try:
                    submitted = json.loads(order_log.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    raise SimulationError("agent order log is invalid") from None
                if not isinstance(submitted, list):
                    raise SimulationError("agent order log must contain a list")
                for item in submitted:
                    if not isinstance(item, dict) or item.get("status") not in {"open", "partially_filled"}:
                        raise SimulationError("agent order log contains an invalid order")
                    if item.get("order_id") in {order.get("order_id") for order in state["orders"]}:
                        raise SimulationError("agent order log duplicated an order id")
                    item["id"] = item.get("id") or item["order_id"]
                    item["limit_price"] = (
                        Decimal(str(item["limit_price"])) if item.get("limit_price") is not None else None
                    )
                    item["fees"] = Decimal(str(item.get("fees", 0)))
                    item["slippage_cost"] = Decimal(str(item.get("slippage_cost", 0)))
                    state["orders"].append(item)
                    _event(events, timestamp, "order_submitted", order_id=item["order_id"],
                           symbol=item["symbol"], side=item["side"], quantity=item["quantity"],
                           order_type=item["order_type"])
            if not cost_complete:
                budget_stopped = True
                _event(events, timestamp, "agent_budget_unknown", reason="model_cost_not_reported")
            elif cumulative_cost > max_budget_usd + 0.000001:
                budget_stopped = True
                _event(events, timestamp, "agent_budget_exceeded", spent_usd=cumulative_cost)

    last_timestamp = _utc(timeline[-1])
    for order in state["orders"]:
        if order["status"] in {"open", "partially_filled"}:
            order["status"] = "cancelled"
            _event(events, last_timestamp, "order_cancelled", order_id=order["order_id"],
                   symbol=order["symbol"], reason="end_of_data",
                   filled_quantity=order["filled_quantity"])
    final_row = _portfolio_row(last_timestamp, state["cash"], state["positions"],
                               state["average_cost"], marks, state["realized"])
    if portfolio[-1]["timestamp"] == last_timestamp:
        portfolio[-1] = final_row
    else:
        portfolio.append(final_row)

    metrics = _metrics(portfolio, initial_equity=initial_equity, state=state,
                       fills=fills, totals=totals, decision_trace=decision_trace,
                       max_budget_usd=max_budget_usd)
    cash_baseline = {
        "status": "available",
        "final_equity": initial_equity,
        "net_profit": Decimal("0"),
        "total_return_pct": Decimal("0"),
        "method": "hold starting equity in cash",
    }
    benchmark = _benchmark(scenario, initial_equity, start=timeline[0], end=timeline[-1])
    operator_path = Path(__file__).resolve().parents[2] / ".claude" / "agents" / "traderepublic_operator.md"
    try:
        prompt_hash = hashlib.sha256(operator_path.read_bytes()).hexdigest()
    except OSError:
        prompt_hash = None
    report = {
        "status": "simulated_agent_evaluation",
        "label": "Blind, local historical agent evaluation. Results are exploratory and do not predict future returns.",
        "agent_awareness": "blind MCP interface; evaluator-only simulation label",
        "scenario": scenario.name,
        "run_id": run_id,
        "fingerprint": scenario.fingerprint,
        "currency": scenario.currency,
        "window": {"from": _utc(timeline[0]), "to": last_timestamp},
        "data_sources": list(scenario.data_sources),
        "research_fixtures": {
            "count": len(scenario.research),
            "point_in_time_count": sum(item.vintage == "point_in_time" for item in scenario.research),
        },
        "universe": sorted(scenario.instruments),
        "favorites": sorted(symbol for symbol, item in scenario.instruments.items() if item.favorite),
        "model": {"name": model, "effort": effort,
                  "operator_instructions_sha256": prompt_hash,
                  "max_steps": max_steps,
                  "every_n_bars": every_n_bars, "warmup_bars": warmup_bars,
                  "max_budget_usd": max_budget_usd},
        "fill_model": scenario.fill_model,
        "execution_boundary": {
            "live_broker_used": False,
            "network_used_during_replay": False,
            "live_credentials_passed_to_runner": False,
            "agent_builtin_tools_enabled": False,
            "only_mcp_server": "local scenario-backed trade_republic",
        },
        "replay_assumptions": {
            "decision_time": "after the latest candle close at each evaluation step",
            "earliest_fill": "next eligible candle after order submission",
            "timestamp_order": "ascending timestamp, then ascending symbol",
            "point_in_time_research": "only point_in_time records published/observed and retrieved by the evaluator date",
            "current_snapshots": "withheld from historical decisions",
            "currency_conversion": "unsupported",
        },
        "metrics": metrics,
        "baselines": {"cash": cash_baseline, "equal_weight_buy_and_hold": benchmark},
        "orders": [
            {key: value for key, value in order.items() if key != "payload"}
            for order in state["orders"]
        ],
        "tool_trace_file": "decision_trace.json",
    }
    selected_id = run_id or f"agent-{scenario.fingerprint[:10]}-{uuid4().hex[:8]}"
    if not _RUN_ID.fullmatch(selected_id) or selected_id in {".", ".."}:
        raise SimulationError("run_id must use 1-80 letters, digits, dot, underscore, or hyphen")
    report["run_id"] = selected_id
    output_dir = Path(output_root).expanduser().resolve() if output_root else (
        Path.home() / ".tradingagents" / "simulation-runs"
    )
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SimulationError(f"cannot create evaluation output root ({type(exc).__name__})") from None
    destination = output_dir / selected_id
    if destination.exists():
        raise SimulationError(f"evaluation run already exists: {destination}")
    temporary = Path(tempfile.mkdtemp(prefix=f".{selected_id}.tmp-", dir=output_dir))
    try:
        (temporary / "report.json").write_text(
            json.dumps(_out(report), sort_keys=True, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (temporary / "decision_trace.json").write_text(
            json.dumps(_out(decision_trace), sort_keys=True, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        with (temporary / "events.jsonl").open("w", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(_out(event), sort_keys=True, ensure_ascii=False) + "\n")
        _write_csv(temporary / "fills.csv", fills,
                   ["timestamp", "order_id", "symbol", "side", "quantity", "price", "gross",
                    "fee", "spread_slippage_cost"])
        _write_csv(temporary / "portfolio.csv", portfolio,
                   ["timestamp", "cash", "market_value", "equity", "realized_pnl", "unrealized_pnl",
                    "gross_exposure", "exposure_pct", "positions"])
        os.replace(temporary, destination)
    except OSError as exc:
        shutil.rmtree(temporary, ignore_errors=True)
        raise SimulationError(f"could not write evaluation output ({type(exc).__name__})") from None
    return destination


def _write_csv(path: Path, records: list[dict[str, Any]], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for record in records:
            row = _out(record)
            if "positions" in row:
                row["positions"] = json.dumps(row["positions"], sort_keys=True, separators=(",", ":"))
            writer.writerow({field: row.get(field, "") for field in fields})


def read_agent_evaluation(run_directory: str | Path) -> dict[str, Any]:
    """Read a completed blind agent evaluation report."""
    report_path = Path(run_directory).expanduser().resolve() / "report.json"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SimulationError(f"cannot read agent evaluation report ({type(exc).__name__})") from None
    if not isinstance(report, dict) or report.get("status") != "simulated_agent_evaluation":
        raise SimulationError("report is not a completed blind agent evaluation")
    return report
