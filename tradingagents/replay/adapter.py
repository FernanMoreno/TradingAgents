"""Decision hook that routes recorded decisions through the production sizing and gate.

The simulation engine stays free of execution imports: it calls this object
through a small duck-typed interface (``decide``, ``accepted``, ``report``).
Everything that decides an order here is production code (``build_intent`` and
``gate.evaluate``); only the account snapshot is derived from the simulation.
"""

from __future__ import annotations

import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.earnings import ConfigEarnings
from tradingagents.execution.gate import evaluate
from tradingagents.execution.intents import build_intent
from tradingagents.execution.liquidity import mean_volume
from tradingagents.execution.models import BrokerOrder, BrokerSnapshot, IntentState, OrderSide
from tradingagents.execution.store import ExecutionStore
from tradingagents.replay.decisions import Decision, load_decisions
from tradingagents.simulation import SimulationError
from tradingagents.simulation.scenario import Scenario

CONTAMINATION_LABEL = (
    "Recorded decisions may embed model knowledge of the future for older dates, so these "
    "results are exploratory and are not evidence of a live edge."
)
ACCOUNT_KEY = "replay"


def _date(timestamp: str) -> str:
    return timestamp[:10]


class CandleLiquidity:
    """ADV from the scenario's own candles: bars dated before the decision, no network."""

    def __init__(self, scenario: Scenario):
        self._rows = {symbol: [(_date(c.timestamp), float(c.volume)) for c in inst.candles]
                      for symbol, inst in scenario.instruments.items()}

    def adv(self, ticker: str, as_of: str, window_days: int) -> float | None:
        return mean_volume(self._rows.get(ticker, []), as_of, window_days)


class GateReplayDecider:
    def __init__(self, scenario: Scenario, workdir: Path, sizer=None):
        self.sizer = sizer
        self.scenario = scenario
        strategy = scenario.strategy
        try:
            self.config = ExecutionConfig.model_validate(strategy["execution_limits"])
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            raise SimulationError(
                f"strategy.execution_limits is not a valid execution config: {where}: {first['msg']}"
            ) from None
        self.decisions: list[Decision] = load_decisions(strategy["decision_log"])
        self._check_inputs(scenario)
        self.by_key = {(d.ticker, d.date): d for d in self.decisions}
        self.run_id = f"replay-{scenario.fingerprint[:12]}"
        self.store = ExecutionStore(workdir / "replay-gate.db")
        self._seen: set[tuple[str, str]] = set()
        self._last_intent = None
        self.orders_proposed = 0
        self.orders_accepted = 0
        self.orders_cut = 0
        self.orders_sized_to_zero = 0
        self.liquidity = (CandleLiquidity(scenario)
                          if self.config.limits.max_adv_participation_pct is not None else None)
        # Offline and hindsight-free: only the dates written into the scenario's config.
        policy = self.config.earnings_blackout
        self.earnings = ConfigEarnings(policy) if policy is not None else None

    def _check_inputs(self, scenario: Scenario) -> None:
        for decision in self.decisions:
            if decision.ticker not in scenario.instruments:
                raise SimulationError(f"decision log ticker {decision.ticker} is not a scenario instrument")
            if not self.config.in_universe(decision.ticker):
                raise SimulationError(
                    f"decision log ticker {decision.ticker} is outside execution_limits.universe")
        for symbol in {d.ticker for d in self.decisions}:
            dates = [_date(candle.timestamp) for candle in scenario.instruments[symbol].candles]
            if len(dates) != len(set(dates)):
                raise SimulationError(
                    f"{symbol} has more than one bar per date; decision-log replay needs one bar per date")

    def _snapshot(self, account: dict[str, Any]) -> BrokerSnapshot:
        marks = account["marks"]
        positions = {symbol: float(qty) for symbol, qty in account["positions"].items()}
        orders = [
            BrokerOrder(
                id=order["id"], client_order_id=order["id"], status="new", symbol=order["symbol"],
                side=OrderSide(order["side"]), qty=float(order["quantity"]),
                filled_qty=float(order["filled_quantity"]),
                limit_price=float(order["limit_price"]) if order["limit_price"] is not None else None,
                order_type=order["order_type"],
            )
            for order in account["pending"]
        ]
        return BrokerSnapshot(
            cash=float(account["cash"]), equity=float(account["equity"]),
            day_pl=float(account["equity"] - account["previous_equity"]),
            positions=positions,
            position_values={s: float(qty * marks.get(s, Decimal("0")))
                             for s, qty in account["positions"].items()},
            open_orders=orders, market_open=True, account_mode="paper", account_key=ACCOUNT_KEY,
        )

    def decide(self, symbol: str, candle, account: dict[str, Any]) -> dict[str, Any] | None:
        self._last_intent = None
        day = _date(candle.timestamp)
        decision = self.by_key.get((symbol, day))
        if decision is None:
            return None
        self._seen.add((symbol, day))
        snapshot = self._snapshot(account)
        intent = build_intent(
            {"rating": decision.rating}, decision.trader(), symbol, day, self.run_id,
            self.config, snapshot, float(candle.close),
        )
        if intent is None:
            return None
        if self.sizer is not None and intent.side == OrderSide.BUY:
            # A sizer may only shrink the production order; the gate still has the last word.
            held = int(account["positions"].get(symbol, 0))
            history = []
            for bar in self.scenario.instruments[symbol].candles:
                history.append((bar.timestamp, float(bar.open), float(bar.high),
                                float(bar.low), float(bar.close)))
                if bar.timestamp == candle.timestamp:
                    break
            target = self.sizer({"ticker": symbol, "date": day, "price": float(candle.close),
                                 "equity": float(account["equity"]), "held": held,
                                 "history": history, "rating": decision.rating})
            quantity = min(intent.qty, max(0, int(target) - held))
            if quantity <= 0:
                self.orders_sized_to_zero += 1
                return None
            intent = intent.model_copy(update={"qty": quantity})
        self.orders_proposed += 1
        result = evaluate(intent, snapshot, self.config, self.store, liquidity=self.liquidity,
                          earnings=self.earnings)
        action = intent.side.value
        if not result.ok:
            return {"action": action, "rejected": result.reason,
                    "meta": {"rating": decision.rating, "quantity": intent.qty}}
        if result.intent.qty < intent.qty:
            self.orders_cut += 1
        self._last_intent = result.intent.model_copy(update={"execution_date": day})
        return {"action": action, "reason": "gate_accepted", "quantity": result.intent.qty,
                "limit_price": Decimal(str(result.intent.limit_price))}

    def accepted(self, order: dict[str, Any]) -> None:
        """Count the submitted order so the orders-per-day limit sees it."""
        if self._last_intent is None:
            return
        self.store.insert_intent(self._last_intent.model_copy(update={"state": IntentState.SUBMITTED}))
        self.orders_accepted += 1
        self._last_intent = None

    def report(self, scenario: Scenario, portfolio: list[dict[str, Any]], events: list[dict[str, Any]]) -> dict:
        return {
            "decisions_loaded": len(self.decisions),
            "decisions_used": len(self._seen),
            "decisions_without_bar": len(self.decisions) - len(self._seen),
            "orders_proposed": self.orders_proposed,
            "orders_accepted": self.orders_accepted,
            "orders_cut_by_gate": self.orders_cut,
            "orders_sized_to_zero": self.orders_sized_to_zero,
            "sizer_used": self.sizer is not None,
            "contamination_label": CONTAMINATION_LABEL,
            "look_ahead_rule": (
                "A decision dated D uses the close of the bar dated D as reference price and "
                "account state; the order can fill only from the next bar."),
            "gate_notes": (
                "Production sizing and gate run unchanged against a throwaway store. A tripped "
                "kill switch stays active for the rest of the replay, as it would until an operator "
                "turns it off."),
            "buy_and_hold_equal_weight": self._buy_and_hold(scenario, portfolio),
        }

    @staticmethod
    def _buy_and_hold(scenario: Scenario, portfolio: list[dict[str, Any]]) -> dict[str, Any]:
        initial = portfolio[0]["equity"]
        symbols = sorted(scenario.instruments)
        share = initial / Decimal(len(symbols))
        final = Decimal("0")
        for symbol in symbols:
            candles = scenario.instruments[symbol].candles
            final += share / candles[0].close * candles[-1].close
        final = final.quantize(Decimal("0.01"))
        return {
            "initial_equity": initial, "final_equity": final,
            "total_return_pct": (final - initial) / initial * Decimal("100") if initial > 0 else Decimal("0"),
            "assumptions": "equal cash split at each instrument's first close, held to its last close, "
                           "fractional shares, no costs",
            "instruments": symbols,
        }


def make_decider(scenario: Scenario, sizer=None) -> tuple[GateReplayDecider, tempfile.TemporaryDirectory]:
    workdir = tempfile.TemporaryDirectory(prefix="replay-gate-")
    try:
        return GateReplayDecider(scenario, Path(workdir.name), sizer), workdir
    except BaseException:
        workdir.cleanup()
        raise
