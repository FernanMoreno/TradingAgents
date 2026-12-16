"""Spike harness: compare position-sizing variants on one decision log (research only).

This is analysis tooling for specs/improves/004. It imports no production
module and changes none; the "fixed table" variant re-implements the formula
of ``execution/intents.py`` so it can be compared on the same footing.

Usage:
    python scripts/sizing_spike.py --decisions decisions.csv --bars-dir bars/ \
        --window 2025-01-01:2025-06-30 --window 2025-07-01:2025-12-31 --cost-bps 10

Replay mode runs the variants through the production sizing and gate (spec 043) on
proxy SMA decisions; ``--cost-bps`` is the cost per fill there:
    python scripts/sizing_spike.py --bars-dir bars/ --replay AAPL MSFT --sma 20:50 \
        --window 2022-01-03:2023-12-29 --window 2024-01-02:2026-12-08 --cost-bps 20

``decisions.csv`` has ``ticker,date,rating``; ``bars/<TICKER>.csv`` has
``timestamp,open,high,low,close,volume`` (daily). A decision dated D is sized
from bars up to D and fills at the next bar's open with an adverse cost.
"""

from __future__ import annotations

import argparse
import csv
import math
import statistics
import sys
from pathlib import Path

Bar = tuple  # (date, open, high, low, close)


def atr(bars: list[Bar], window: int = 14) -> float | None:
    """Mean true range of the last ``window`` bars, or None without enough history."""
    if len(bars) < window + 1:
        return None
    ranges = []
    for previous, bar in zip(bars[-window - 1:-1], bars[-window:], strict=True):
        _, _, high, low, _ = bar
        prior_close = previous[4]
        ranges.append(max(high - low, abs(high - prior_close), abs(low - prior_close)))
    return sum(ranges) / window


def size_fixed_table(equity: float, price: float, *, max_position_pct: float, weight: float) -> int:
    """Production rule: cap * weight, whole shares (no held-share offset here)."""
    return max(0, math.floor(equity * max_position_pct / 100 * weight / price))


def size_risk_fraction(equity: float, price: float, *, atr_value: float | None, risk_pct: float,
                       atr_multiple: float, max_position_pct: float) -> int:
    """Risk ``risk_pct`` of equity on a stop ``atr_multiple`` ATRs away; never above the cap."""
    if atr_value is None or atr_value <= 0:
        return 0
    by_risk = math.floor(equity * risk_pct / 100 / (atr_multiple * atr_value))
    by_cap = math.floor(equity * max_position_pct / 100 / price)
    return max(0, min(by_risk, by_cap))


def size_inverse_vol(equity: float, price: float, *, vol_pct: float, target_vol_pct: float,
                     max_position_pct: float) -> int:
    """Shrink the capped position when volatility exceeds the target; never grow it."""
    if vol_pct <= 0:
        return 0
    weight = min(1.0, target_vol_pct / vol_pct)
    return max(0, math.floor(equity * max_position_pct / 100 * weight / price))


def rounding_report(prices: dict[str, float], *, capital: float, max_position_pct: float,
                    weight: float) -> dict[str, dict]:
    """Whole-share effect per ticker: zero shares, and how much of the cap stays unused."""
    cap = capital * max_position_pct / 100 * weight
    report = {}
    for ticker, price in sorted(prices.items()):
        qty = max(0, math.floor(cap / price))
        report[ticker] = {
            "price": price, "qty": qty, "zero_shares": qty == 0,
            "unused_cap_pct": round((cap - qty * price) / cap * 100, 2) if cap > 0 else 100.0,
        }
    return report


def _volatility_pct(history: list[Bar], window: int = 20) -> float:
    closes = [bar[4] for bar in history[-window - 1:]]
    if len(closes) < 3:
        return 0.0
    returns = [b / a - 1 for a, b in zip(closes, closes[1:], strict=False)]
    return statistics.pstdev(returns) * 100


def run_variant(decisions: list[tuple], bars: dict[str, list[Bar]], sizer, *, initial_cash: float,
                cost_bps: float, start: str | None = None, end: str | None = None) -> dict:
    """Trade ``decisions`` with ``sizer(ctx) -> target shares``; Sell closes the position."""
    cost = cost_bps / 10_000
    dates = sorted({bar[0] for series in bars.values() for bar in series
                    if (start is None or bar[0] >= start) and (end is None or bar[0] <= end)})
    by_date = {(t, d): r for t, d, r in decisions
               if (start is None or d >= start) and (end is None or d <= end)}
    index = {t: {bar[0]: i for i, bar in enumerate(series)} for t, series in bars.items()}
    cash, held, traded, trades = initial_cash, {}, 0.0, 0
    equity_curve = []
    pending = []  # (ticker, side, qty, fill_date)
    for date in dates:
        for ticker, series in sorted(bars.items()):
            position = index[ticker].get(date)
            if position is None:
                continue
            for order in [o for o in pending if o[0] == ticker and o[3] <= date]:
                _, side, qty, _ = order
                open_price = series[position][1]
                price = open_price * (1 + cost) if side == "buy" else open_price * (1 - cost)
                qty = min(qty, held.get(ticker, 0)) if side == "sell" else qty
                if side == "buy":
                    qty = min(qty, math.floor(cash / price))
                if qty > 0:
                    cash += -qty * price if side == "buy" else qty * price
                    held[ticker] = held.get(ticker, 0) + (qty if side == "buy" else -qty)
                    traded += qty * price
                    trades += 1
                pending.remove(order)
            rating = by_date.get((ticker, date))
            if rating is None or position + 1 >= len(series):
                continue
            next_date = series[position + 1][0]
            if rating == "Sell":
                if held.get(ticker, 0) > 0:
                    pending.append((ticker, "sell", held[ticker], next_date))
            elif rating in {"Buy", "Overweight"}:
                marks = sum(held.get(t, 0) * s[index[t][date]][4] for t, s in bars.items()
                            if date in index[t])
                ctx = {"ticker": ticker, "date": date, "history": series[:position + 1],
                       "price": series[position][4], "equity": cash + marks,
                       "held": held.get(ticker, 0), "rating": rating}
                extra = sizer(ctx) - held.get(ticker, 0)
                if extra > 0:
                    pending.append((ticker, "buy", extra, next_date))
        marks = sum(held.get(t, 0) * s[index[t][date]][4] for t, s in bars.items() if date in index[t])
        equity_curve.append(cash + marks)
    if not equity_curve:
        return {"decisions": len(by_date), "trades": 0, "net_return_pct": 0.0,
                "max_drawdown_pct": 0.0, "volatility_pct": 0.0, "turnover": 0.0}
    peak, drawdown = initial_cash, 0.0
    for value in equity_curve:
        peak = max(peak, value)
        drawdown = max(drawdown, (peak - value) / peak * 100)
    returns = [b / a - 1 for a, b in zip(equity_curve, equity_curve[1:], strict=False) if a > 0]
    vol = statistics.pstdev(returns) * math.sqrt(252) * 100 if len(returns) > 1 else 0.0
    return {
        "decisions": len(by_date), "trades": trades,
        "net_return_pct": (equity_curve[-1] / initial_cash - 1) * 100,
        "max_drawdown_pct": drawdown, "volatility_pct": vol, "turnover": traded / initial_cash,
    }


def compare(decisions: list[tuple], bars: dict[str, list[Bar]], sizers: dict, *, windows: list[tuple],
            initial_cash: float, cost_bps: float) -> list[dict]:
    rows = []
    for start, end in windows:
        for name, sizer in sizers.items():
            result = run_variant(decisions, bars, sizer, initial_cash=initial_cash,
                                 cost_bps=cost_bps, start=start, end=end)
            rows.append({"variant": name, "window": f"{start}..{end}", **result})
    return rows


def markdown_table(rows: list[dict], extra: tuple = ()) -> str:
    header = ["variant", "window", "decisions", "trades", "net_return_pct", "max_drawdown_pct",
              "volatility_pct", "turnover", *extra]
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    for row in rows:
        cells = [f"{row[key]:.2f}" if isinstance(row[key], float) else str(row[key]) for key in header]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


# --- replay mode: variants through the production sizing and gate (spec 043) ---------------

PROXY_LABEL = ("Decisions are a deterministic SMA-crossover proxy, not the agent's ratings. "
               "Results compare sizing variants on equal footing and are not evidence of a live edge.")


def proxy_decisions(rows: dict[str, list[dict]], *, fast: int, slow: int) -> list[tuple]:
    """Buy on a fast-over-slow cross up, Sell on a cross down; none before ``slow`` bars of history."""
    decisions = []
    for ticker, series in sorted(rows.items()):
        closes = [float(r["close"]) for r in series]
        for i in range(slow, len(closes)):
            prev_fast = sum(closes[i - fast:i]) / fast
            prev_slow = sum(closes[i - slow:i]) / slow
            cur_fast = sum(closes[i - fast + 1:i + 1]) / fast
            cur_slow = sum(closes[i - slow + 1:i + 1]) / slow
            if prev_fast <= prev_slow and cur_fast > cur_slow:
                decisions.append((ticker, series[i]["timestamp"][:10], "Buy"))
            elif prev_fast >= prev_slow and cur_fast < cur_slow:
                decisions.append((ticker, series[i]["timestamp"][:10], "Sell"))
    return decisions


def sizer_table():
    """Baseline: no sizer, the production table size stands."""
    return None


def sizer_risk(*, risk_pct: float, atr_window: int, atr_multiple: float, max_position_pct: float = 10.0):
    def size(ctx):
        return size_risk_fraction(ctx["equity"], ctx["price"], atr_value=atr(ctx["history"], atr_window),
                                  risk_pct=risk_pct, atr_multiple=atr_multiple,
                                  max_position_pct=max_position_pct)
    return size


def sizer_inverse_vol(*, target_vol_pct: float, max_position_pct: float = 10.0):
    def size(ctx):
        return size_inverse_vol(ctx["equity"], ctx["price"], vol_pct=_volatility_pct(ctx["history"]),
                                target_vol_pct=target_vol_pct, max_position_pct=max_position_pct)
    return size


def replay_compare(rows: dict[str, list[dict]], decisions: list[tuple], sizers: dict, *,
                   windows: list[tuple], workdir: Path, cost_bps: float, initial_cash: float,
                   max_position_pct: float = 10.0) -> list[dict]:
    """Run each sizing variant per window through ``tradingagents.replay`` (production gate)."""
    import json

    from tradingagents.replay import run_replay
    from tradingagents.simulation import read_report

    fill_model = {"version": 1, "commission_fixed": 0, "commission_bps": cost_bps / 2,
                  "spread_bps": 0, "slippage_bps": cost_bps / 2, "max_participation_pct": 1,
                  "max_wait_bars": 3}
    execution = {
        "limits": {"allocated_capital": initial_cash, "max_position_pct": max_position_pct,
                   "max_concentration_pct": 25, "max_daily_loss_pct": 100, "max_orders_per_day": 1000,
                   "price_band_pct": 1, "max_consecutive_failures": 3},
        "universe": sorted(rows), "sizing_mode": "table",
        "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5},
        "evidence": {"enabled": False},
    }
    out = []
    for w_index, (start, end) in enumerate(windows):
        for name, sizer in sizers.items():
            base = Path(workdir) / f"w{w_index}-{name}"
            base.mkdir(parents=True, exist_ok=True)
            for ticker, series in rows.items():
                with (base / f"{ticker}.csv").open("w", encoding="utf-8", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
                    for r in series:
                        if r["timestamp"][:10] <= end:
                            writer.writerow([r["timestamp"], r["open"], r["high"], r["low"],
                                             r["close"], r["volume"]])
            chosen = [d for d in decisions if start <= d[1] <= end]
            (base / "decisions.jsonl").write_text(
                "\n".join(json.dumps({"ticker": t, "date": d, "rating": rt}) for t, d, rt in chosen) + "\n",
                encoding="utf-8")
            scenario = {
                "schema_version": 1, "name": f"sizing-{name}", "currency": "USD",
                "initial_cash": initial_cash,
                "instruments": {t: {"candles": f"{t}.csv", "currency": "USD"} for t in rows},
                "strategy": {"type": "decision_log", "decision_log": "decisions.jsonl",
                             "execution_limits": execution},
                "fill_model": fill_model,
            }
            (base / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")
            run_dir = run_replay(base / "scenario.json", output_root=base / "out", run_id="spike",
                                 sizer=sizer)
            report = read_report(run_dir)
            metrics = report["metrics"]
            with (run_dir / "fills.csv").open(encoding="utf-8") as handle:
                traded = sum(float(row["gross"]) for row in csv.DictReader(handle))
            with (run_dir / "portfolio.csv").open(encoding="utf-8") as handle:
                equity = [float(row["equity"]) for row in csv.DictReader(handle)][1:]
            moves = [b / a - 1 for a, b in zip(equity, equity[1:], strict=False) if a > 0]
            vol = statistics.pstdev(moves) * math.sqrt(252) * 100 if len(moves) > 1 else 0.0
            out.append({
                "variant": name, "window": f"{start}..{end}",
                "decisions": report["replay"]["decisions_loaded"],
                "trades": metrics["orders_filled"], "orders_filled": metrics["orders_filled"],
                "gate_rejected": metrics["gate_rejected_orders"],
                "sized_to_zero": report["replay"]["orders_sized_to_zero"],
                "net_return_pct": float(metrics["total_return_pct"]),
                "max_drawdown_pct": float(metrics["max_drawdown_pct"]),
                "volatility_pct": vol, "turnover": traded / initial_cash,
                "total_fees": float(metrics["total_fees"]),
            })
    return out


def _read_rows(directory: Path, symbols: list[str]) -> dict[str, list[dict]]:
    rows = {}
    for symbol in symbols:
        matches = sorted(directory.glob(f"{symbol}_1d_*.csv")) or sorted(directory.glob(f"{symbol}.csv"))
        if not matches:
            raise SystemExit(f"no bars for {symbol} in {directory}")
        with matches[0].open(encoding="utf-8", newline="") as handle:
            rows[symbol] = list(csv.DictReader(handle))
    return rows


def _read_bars(directory: Path) -> dict[str, list[Bar]]:
    bars = {}
    for path in sorted(directory.glob("*.csv")):
        with path.open(encoding="utf-8", newline="") as handle:
            bars[path.stem.upper()] = [
                (row["timestamp"][:10], float(row["open"]), float(row["high"]),
                 float(row["low"]), float(row["close"])) for row in csv.DictReader(handle)]
    return bars


def _default_sizers(args) -> dict:
    cap, weight = args.max_position_pct, args.weight

    def table(ctx):
        return size_fixed_table(ctx["equity"], ctx["price"], max_position_pct=cap, weight=weight)

    def risk(ctx):
        return size_risk_fraction(ctx["equity"], ctx["price"], atr_value=atr(ctx["history"], args.atr_window),
                                  risk_pct=args.risk_pct, atr_multiple=args.atr_multiple,
                                  max_position_pct=cap)

    def inverse(ctx):
        return size_inverse_vol(ctx["equity"], ctx["price"], vol_pct=_volatility_pct(ctx["history"]),
                                target_vol_pct=args.target_vol_pct, max_position_pct=cap)

    return {"fixed_table": table, "risk_fraction_atr": risk, "inverse_volatility": inverse}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--decisions", type=Path)
    parser.add_argument("--bars-dir", type=Path, required=True)
    parser.add_argument("--replay", nargs="+", metavar="TICKER",
                        help="run variants through the production gate on proxy SMA decisions")
    parser.add_argument("--sma", default="20:50", help="proxy SMA FAST:SLOW (replay mode)")
    parser.add_argument("--workdir", type=Path, help="scratch directory for replay scenarios")
    parser.add_argument("--window", action="append", required=True, help="START:END (YYYY-MM-DD)")
    parser.add_argument("--initial-cash", type=float, default=10000.0)
    parser.add_argument("--cost-bps", type=float, default=10.0)
    parser.add_argument("--max-position-pct", type=float, default=10.0)
    parser.add_argument("--weight", type=float, default=1.0)
    parser.add_argument("--risk-pct", type=float, default=1.0)
    parser.add_argument("--atr-window", type=int, default=14)
    parser.add_argument("--atr-multiple", type=float, default=2.0)
    parser.add_argument("--target-vol-pct", type=float, default=1.5)
    args = parser.parse_args(argv)
    if args.replay:
        import tempfile

        rows = _read_rows(args.bars_dir, [t.upper() for t in args.replay])
        fast, slow = (int(x) for x in args.sma.split(":"))
        decisions = proxy_decisions(rows, fast=fast, slow=slow)
        sizers = {
            "fixed_table": sizer_table(),
            "risk_fraction_atr": sizer_risk(risk_pct=args.risk_pct, atr_window=args.atr_window,
                                            atr_multiple=args.atr_multiple,
                                            max_position_pct=args.max_position_pct),
            "inverse_volatility": sizer_inverse_vol(target_vol_pct=args.target_vol_pct,
                                                    max_position_pct=args.max_position_pct),
        }
        windows = [tuple(item.split(":", 1)) for item in args.window]
        with tempfile.TemporaryDirectory() as scratch:
            result = replay_compare(rows, decisions, sizers, windows=windows,
                                    workdir=args.workdir or Path(scratch), cost_bps=args.cost_bps,
                                    initial_cash=args.initial_cash, max_position_pct=args.max_position_pct)
        print(markdown_table(result, extra=("orders_filled", "gate_rejected", "sized_to_zero", "total_fees")))
        print(f"\n{PROXY_LABEL}\nProxy decisions: {len(decisions)} over {len(rows)} instruments. "
              f"Costs: {args.cost_bps} bps per fill (half commission, half slippage).")
        return 0
    if args.decisions is None:
        parser.error("--decisions is required unless --replay is used")
    with args.decisions.open(encoding="utf-8", newline="") as handle:
        decisions = [(r["ticker"].upper(), r["date"], r["rating"]) for r in csv.DictReader(handle)]
    bars = _read_bars(args.bars_dir)
    windows = [tuple(item.split(":", 1)) for item in args.window]
    rows = compare(decisions, bars, _default_sizers(args), windows=windows,
                   initial_cash=args.initial_cash, cost_bps=args.cost_bps)
    print(markdown_table(rows))
    print(f"\nDecisions in file: {len(decisions)}. Costs: {args.cost_bps} bps per side. "
          "Small samples do not support a recommendation.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
