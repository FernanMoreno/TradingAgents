"""Load a recorded decision log (JSONL or CSV) for the gate replay."""

from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

from tradingagents.simulation import SimulationError

RATINGS = frozenset({"Buy", "Overweight", "Hold", "Underweight", "Sell"})
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,19}$")


@dataclass(frozen=True)
class Decision:
    ticker: str
    date: str
    rating: str
    stop_loss: float | None = None
    position_sizing: str | None = None

    def trader(self) -> dict | None:
        """The optional trader proposal in the shape ``build_intent`` reads."""
        proposal = {}
        if self.stop_loss is not None:
            proposal["stop_loss"] = self.stop_loss
        if self.position_sizing:
            proposal["position_sizing"] = self.position_sizing
        return proposal or None


def _parse(raw: dict, line: int) -> Decision:
    def fail(message: str):
        raise SimulationError(f"decision log line {line}: {message}")

    ticker = str(raw.get("ticker") or "").strip().upper()
    if not _SYMBOL.fullmatch(ticker):
        fail("ticker is missing or invalid")
    date = str(raw.get("date") or "").strip()
    if not _DATE.fullmatch(date):
        fail("date must be YYYY-MM-DD")
    rating = str(raw.get("rating") or "").strip()
    if rating not in RATINGS:
        fail(f"rating must be one of {', '.join(sorted(RATINGS))}")
    stop = raw.get("stop_loss")
    if stop in (None, ""):
        stop = None
    else:
        try:
            stop = float(stop)
        except (TypeError, ValueError):
            fail("stop_loss must be a number")
        if isinstance(raw.get("stop_loss"), bool) or not math.isfinite(stop) or stop <= 0:
            fail("stop_loss must be a positive number")
    sizing = raw.get("position_sizing")
    sizing = str(sizing).strip() if sizing not in (None, "") else None
    return Decision(ticker, date, rating, stop, sizing)


def load_decisions(path: str | Path) -> list[Decision]:
    """Parse and validate every row; duplicates of (ticker, date) are refused."""
    source = Path(path)
    suffix = source.suffix.lower()
    if suffix not in {".jsonl", ".csv"}:
        raise SimulationError("decision log must be a jsonl or csv file")
    try:
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SimulationError(f"cannot read decision log: {exc}") from None
    rows: list[tuple[int, dict]] = []
    if suffix == ".csv":
        for number, row in enumerate(csv.DictReader(text.splitlines()), start=2):
            rows.append((number, row))
    else:
        for number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                raise SimulationError(f"decision log line {number}: not valid JSON") from None
            if not isinstance(row, dict):
                raise SimulationError(f"decision log line {number}: expected an object")
            rows.append((number, row))
    decisions: list[Decision] = []
    seen: set[tuple[str, str]] = set()
    for number, row in rows:
        decision = _parse(row, number)
        key = (decision.ticker, decision.date)
        if key in seen:
            raise SimulationError(
                f"decision log line {number}: duplicate decision for {decision.ticker} on {decision.date}")
        seen.add(key)
        decisions.append(decision)
    return decisions
