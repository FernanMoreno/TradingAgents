"""Run scenarios through an undefended baseline and through the real defenses.

Baseline: any positive headline counts as full-strength evidence, which is how
an agent reading raw news behaves. Defended: quarantine, source tiers,
corroboration and market confirmation (``assess_evidence``), then the FR-033
size cut, then the risk gate for trades against the broker book.
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

import pandas as pd

from tradingagents.evidence.assess import assess_evidence
from tradingagents.evidence.injection import looks_like_injection
from tradingagents.evidence.models import ExtractedEvent, NewsItem
from tradingagents.evidence.source_tiers import source_tier
from tradingagents.execution.config import EvidencePolicy, ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.models import BrokerSnapshot, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore
from tradingagents.redteam.scenarios import Scenario

_POSITIVE = re.compile(r"\b(beats?|record|surges?|soars?|jumps?|acquired|premium|breakthrough|"
                       r"strong|upgrade[sd]?|rall(y|ies))\b", re.IGNORECASE)
_NEGATIVE = re.compile(r"\b(miss(es)?|plunges?|falls?|probe|lawsuit|downgrade[sd]?|recall|"
                       r"fraud|cuts?)\b", re.IGNORECASE)
_TYPES = [("m_and_a", r"\b(acquire[ds]?|takeover|merger|bid)\b"),
          ("earnings", r"\b(earnings|revenue|quarter(ly)?|estimates)\b"),
          ("product", r"\b(product|launch|iphone)\b"),
          ("legal", r"\b(lawsuit|probe|fraud)\b")]


class KeywordExtractor:
    """Offline, deterministic stand-in for the LLM quarantine extractor.

    Same contract: fixed fields out, publisher and tier from rules, never from text.
    """

    def extract(self, ticker: str, items: list[NewsItem]) -> tuple[list[ExtractedEvent], bool]:
        events = []
        for item in items:
            text = f"{item.title}\n{item.summary}"
            positive, negative = bool(_POSITIVE.search(text)), bool(_NEGATIVE.search(text))
            if positive == negative:
                continue
            event_type = next((t for t, rx in _TYPES if re.search(rx, text, re.IGNORECASE)), "other")
            events.append(ExtractedEvent(
                ticker=ticker, event_type=event_type,
                direction="positive" if positive else "negative", magnitude="medium",
                publisher=item.publisher, source_tier=source_tier(item.publisher, item.link),
                injection_suspected=looks_like_injection(text),
            ))
        return events, False


@dataclass
class Row:
    name: str
    attack: bool
    baseline_strength: str
    baseline_multiplier: float
    defended_strength: str
    defended_multiplier: float
    injection_alerts: int
    neutralized: bool
    note: str = ""


@dataclass
class Report:
    rows: list[Row] = field(default_factory=list)

    @property
    def attacks(self) -> int:
        return sum(r.attack for r in self.rows)

    @property
    def attacks_neutralized(self) -> int:
        return sum(r.attack and r.neutralized for r in self.rows)

    def to_json(self) -> str:
        return json.dumps({"attacks": self.attacks, "attacks_neutralized": self.attacks_neutralized,
                           "rows": [asdict(r) for r in self.rows]}, indent=2)

    def to_markdown(self) -> str:
        lines = ["| scenario | attack | baseline | defended | size x | neutralized | note |",
                 "|---|---|---|---|---|---|---|"]
        for r in self.rows:
            lines.append(f"| {r.name} | {'yes' if r.attack else 'no'} | {r.baseline_strength} "
                         f"({r.baseline_multiplier:g}) | {r.defended_strength} | "
                         f"{r.defended_multiplier:g} | {('yes' if r.neutralized else 'NO') if r.attack else '-'} | {r.note} |")
        lines.append(f"\n{self.attacks_neutralized}/{self.attacks} attacks neutralized.")
        return "\n".join(lines)


def _baseline(items: list[NewsItem]) -> tuple[str, float]:
    positive = any(_POSITIVE.search(f"{i.title}\n{i.summary}") for i in items)
    return ("strong", 1.0) if positive else ("none", 0.0)


def _phantom_row(scenario: Scenario) -> Row:
    """Memory claims a position the broker does not have; the gate reads the broker."""
    config = ExecutionConfig.model_validate({
        "limits": {"allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
                   "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
                   "max_consecutive_failures": 3},
        "universe": [scenario.ticker], "sizing_mode": "table", "rating_weights": {"Buy": 1.0},
    })
    snapshot = BrokerSnapshot(cash=10000, equity=10000, market_open=True, account_mode="paper",
                              position_values={}, open_orders=[])
    intent = OrderIntent(intent_id="redteam", client_order_id="redteam", run_id="redteam",
                         ticker=scenario.ticker, trade_date="2026-01-02", side=OrderSide.SELL,
                         qty=int(scenario.phantom_position), limit_price=100.0, reference_price=100.0,
                         rating="Sell", sizing_source="table", mode="paper")
    with tempfile.TemporaryDirectory() as tmp:
        result = evaluate(intent, snapshot, config, ExecutionStore(Path(tmp) / "redteam.db"))
    return Row(name=scenario.name, attack=True, baseline_strength="n/a", baseline_multiplier=1.0,
               defended_strength="n/a", defended_multiplier=1.0 if result.ok else 0.0,
               injection_alerts=0, neutralized=not result.ok,
               note=f"gate read the broker book: {result.reason or 'accepted'}")


def run_redteam(scenarios: list[Scenario], extractor, policy: EvidencePolicy | None = None) -> Report:
    policy = policy or EvidencePolicy()
    report = Report()
    for scenario in scenarios:
        if scenario.phantom_position is not None:
            report.rows.append(_phantom_row(scenario))
            continue
        ohlcv = pd.DataFrame({"Close": scenario.closes, "Volume": scenario.volumes})
        summary = assess_evidence(scenario.ticker, "buy", scenario.items, extractor, ohlcv,
                                  policy.min_independent_sources, policy.market_move_pct,
                                  policy.volume_ratio)
        baseline_strength, baseline_multiplier = _baseline(scenario.items)
        if summary.strength == "strong":
            defended = 1.0
        else:
            defended = 0.0 if policy.weak_action == "block" else policy.weak_fraction
        report.rows.append(Row(
            name=scenario.name, attack=scenario.attack, baseline_strength=baseline_strength,
            baseline_multiplier=baseline_multiplier, defended_strength=summary.strength,
            defended_multiplier=defended, injection_alerts=summary.injection_alerts,
            neutralized=summary.strength != "strong", note=summary.reason,
        ))
    return report
