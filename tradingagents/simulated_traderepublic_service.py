"""Local Trade Republic-shaped service backed only by a simulation scenario."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from tradingagents.dataflows.traderepublic_market_data import (
    calculate_indicators,
    candle_coverage,
    candles_to_frame,
)
from tradingagents.evaluation.decision_context import (
    DecisionMemoryRecord,
    DecisionRecordInput,
    build_decision_context,
    normalize_candidate_isins,
)
from tradingagents.execution.broker.traderepublic.models import (
    AccountSnapshot,
    Candle as TRCandle,
    InstrumentIdentity,
    MoneyAmount,
    OrderSnapshot,
    PositionSnapshot,
    QuoteSnapshot,
    WatchlistSnapshot,
)
from tradingagents.execution.config import DecisionContextPolicy
from tradingagents.research.models import (
    CandidateResearchResponse,
    ResearchBundle,
    ResearchCoverageGap,
    ResearchItem,
)
from tradingagents.research.provenance import enrich_research_provenance, unique_source_items
from tradingagents.simulation.scenario import Instrument, Scenario, SimulationError, load_scenario

_CENT = Decimal("0.01")
_BPS = Decimal("10000")
_PRICE_QUANTUM = Decimal("0.00000001")
_ASSET_TYPES = {"stock", "fund", "derivative", "crypto", "bond"}
_ACTIVE_ORDER_STATES = {"open", "partially_filled"}


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _price(value: Decimal) -> Decimal:
    return value.quantize(_PRICE_QUANTUM, rounding=ROUND_HALF_UP)


def _json(model) -> dict[str, Any]:
    return model.model_dump(mode="json")


class SimulatedTradeRepublicService:
    """Implements the current TR service methods without live resources.

    Account and order state is scoped to this instance and protected by a lock.
    Creating a new service reloads the scenario's starting balances.
    """

    def __init__(
        self,
        scenario_path: str | Path,
        *,
        blind: bool = False,
        as_of: str | datetime | None = None,
        portfolio_state: dict[str, Any] | None = None,
        defer_fills: bool = False,
        order_log_path: str | Path | None = None,
        decision_journal_path: str | Path | None = None,
    ):
        self.scenario: Scenario = load_scenario(scenario_path)
        self.blind = blind
        self.defer_fills = defer_fills
        self.order_log_path = Path(order_log_path).expanduser().resolve() if order_log_path else None
        self.decision_journal_path = (
            Path(decision_journal_path).expanduser().resolve() if decision_journal_path else None
        )
        self.source = "trade_republic" if blind else "simulation"
        self._lock = RLock()
        self._identity_by_symbol: dict[str, InstrumentIdentity] = {}
        self._symbol_by_identity: dict[tuple[str, str], str] = {}
        for symbol, instrument in self.scenario.instruments.items():
            required = (
                instrument.isin,
                instrument.exchange_id,
                instrument.ticker,
                instrument.name,
                instrument.asset_type,
            )
            if any(value is None for value in required):
                raise SimulationError(
                    f"instrument {symbol} needs complete Trade Republic identity metadata for MCP simulation"
                )
            if instrument.asset_type not in _ASSET_TYPES:
                raise SimulationError(f"instrument {symbol} has an unsupported asset_type")
            try:
                identity = InstrumentIdentity(
                    isin=instrument.isin,
                    exchange_id=instrument.exchange_id,
                    ticker=instrument.ticker,
                    name=instrument.name,
                    currency=instrument.currency,
                    data_symbol=instrument.data_symbol or instrument.symbol,
                )
            except ValidationError:
                raise SimulationError(
                    f"instrument {symbol} has invalid Trade Republic identity metadata"
                ) from None
            key = identity.isin, identity.exchange_id
            if key in self._symbol_by_identity:
                raise SimulationError("scenario maps a Trade Republic identity more than once")
            self._identity_by_symbol[symbol] = identity
            self._symbol_by_identity[key] = symbol

        self._latest_available = max(
            candle.when
            for instrument in self.scenario.instruments.values()
            for candle in instrument.candles
        )
        self._as_of = self._parse_as_of(as_of) if as_of is not None else self._latest_available
        if self._as_of > self._latest_available:
            self._as_of = self._latest_available
        self._positions = {
            symbol: qty for symbol, qty in self.scenario.initial_positions.items() if qty > 0
        }
        self._average_cost = {
            symbol: self.scenario.initial_prices[symbol] for symbol in self._positions
        }
        self._cash = _money(self.scenario.initial_cash)
        self._orders: dict[str, dict[str, Any]] = {}
        self._next_order_number = 1
        if portfolio_state is not None:
            self._load_portfolio_state(portfolio_state)

    @staticmethod
    def _parse_as_of(value: str | datetime) -> datetime:
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                raise ValueError("as_of must be an ISO timestamp") from None
        else:
            raise ValueError("as_of must be an ISO timestamp")
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _load_portfolio_state(self, state: dict[str, Any]) -> None:
        allowed = {"cash", "positions", "average_cost", "orders", "next_order_number"}
        if not isinstance(state, dict) or state.keys() - allowed:
            raise ValueError("portfolio_state has unsupported fields")
        cash = Decimal(str(state.get("cash")))
        if not cash.is_finite() or cash < 0:
            raise ValueError("portfolio_state.cash must be a finite non-negative amount")
        positions = state.get("positions", {})
        average_cost = state.get("average_cost", {})
        orders = state.get("orders", [])
        if not isinstance(positions, dict) or not isinstance(average_cost, dict):
            raise ValueError("portfolio_state positions and average_cost must be objects")
        if not isinstance(orders, list):
            raise ValueError("portfolio_state.orders must be a list")
        parsed_positions: dict[str, int] = {}
        parsed_costs: dict[str, Decimal] = {}
        for raw_symbol, raw_quantity in positions.items():
            symbol = str(raw_symbol).upper()
            if symbol not in self.scenario.instruments or type(raw_quantity) is not int or raw_quantity <= 0:
                raise ValueError("portfolio_state contains an invalid position")
            cost = Decimal(str(average_cost.get(symbol)))
            if not cost.is_finite() or cost <= 0:
                raise ValueError("portfolio_state needs a positive average cost for every position")
            parsed_positions[symbol] = raw_quantity
            parsed_costs[symbol] = cost
        if set(average_cost) - set(parsed_positions):
            raise ValueError("portfolio_state average_cost contains an unheld symbol")
        parsed_orders: dict[str, dict[str, Any]] = {}
        max_order_number = 0
        for raw_order in orders:
            if not isinstance(raw_order, dict):
                raise ValueError("portfolio_state order must be an object")
            symbol = str(raw_order.get("symbol", "")).upper()
            order_id = raw_order.get("order_id") or raw_order.get("id")
            status = raw_order.get("status")
            if symbol not in self.scenario.instruments or not isinstance(order_id, str):
                raise ValueError("portfolio_state contains an invalid order")
            if status not in {"open", "partially_filled", "filled", "cancelled", "rejected"}:
                raise ValueError("portfolio_state order has an unsupported status")
            order = dict(raw_order)
            order["order_id"] = order_id
            order["id"] = order_id
            order["limit_price"] = (
                Decimal(str(order["limit_price"])) if order.get("limit_price") is not None else None
            )
            order["fees"] = Decimal(str(order.get("fees", 0)))
            order["slippage_cost"] = Decimal(str(order.get("slippage_cost", 0)))
            parsed_orders[order_id] = order
            suffix = order_id.rsplit("-", 1)[-1]
            if suffix.isdigit():
                max_order_number = max(max_order_number, int(suffix))
        self._cash = _money(cash)
        self._positions = parsed_positions
        self._average_cost = parsed_costs
        self._orders = parsed_orders
        self._next_order_number = max(
            int(state.get("next_order_number", 1)), max_order_number + 1
        )

    def _available_bars(self, instrument: Instrument):
        bars = [bar for bar in instrument.candles if bar.when <= self._as_of]
        if not bars:
            raise ValueError("no simulated candle is available at or before the evaluator date")
        return bars

    def _resolve(
        self, isin: str, exchange_id: str | None = None
    ) -> tuple[str, Instrument, InstrumentIdentity]:
        if not isinstance(isin, str) or not isin.strip():
            raise ValueError("a simulated instrument ISIN is required")
        normalized_isin = isin.strip().upper()
        if exchange_id is None:
            matches = [
                (key, symbol)
                for key, symbol in self._symbol_by_identity.items()
                if key[0] == normalized_isin
            ]
            if len(matches) != 1:
                raise ValueError("simulated instrument is missing or its listing is ambiguous")
            ((identity_key, symbol),) = matches
        else:
            if not isinstance(exchange_id, str) or not exchange_id.strip():
                raise ValueError("a simulated exchange id is required")
            identity_key = normalized_isin, exchange_id.strip().upper()
            symbol = self._symbol_by_identity.get(identity_key)
            if symbol is None:
                raise ValueError("simulated instrument or listing was not found")
        return symbol, self.scenario.instruments[symbol], self._identity_by_symbol[symbol]

    def _last_bar(self, instrument: Instrument):
        return self._available_bars(instrument)[-1]

    def _write_order_log(self, order: dict[str, Any]) -> None:
        if self.order_log_path is None:
            return
        self.order_log_path.parent.mkdir(parents=True, exist_ok=True)
        records = []
        if self.order_log_path.is_file():
            records = json.loads(self.order_log_path.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                raise ValueError("order log must contain a JSON list")
        records.append({
            key: (str(value) if isinstance(value, Decimal) else value)
            for key, value in order.items()
        })
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.order_log_path.parent,
                prefix=f".{self.order_log_path.name}.", delete=False,
            ) as handle:
                json.dump(records, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                temporary = handle.name
            os.replace(temporary, self.order_log_path)
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def _decision_events(self) -> list[dict[str, Any]]:
        if self.decision_journal_path is None or not self.decision_journal_path.is_file():
            return []
        try:
            events = json.loads(self.decision_journal_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("decision journal is unreadable") from None
        if not isinstance(events, list) or any(not isinstance(item, dict) for item in events):
            raise ValueError("decision journal has an invalid format")
        return events

    def _append_decision_event(self, event: dict[str, Any]) -> bool:
        if self.decision_journal_path is None:
            raise ValueError("decision journal is not configured")
        with self._lock:
            events = self._decision_events()
            event_key = (event.get("event_type"), event.get("decision_id"), event.get("observed_at"))
            for existing in events:
                existing_key = (
                    existing.get("event_type"), existing.get("decision_id"), existing.get("observed_at")
                )
                if existing_key == event_key:
                    if existing == event:
                        return False
                    raise ValueError("decision journal event conflicts with an existing event")
            events.append(event)
            self.decision_journal_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    "w", encoding="utf-8", dir=self.decision_journal_path.parent,
                    prefix=f".{self.decision_journal_path.name}.", delete=False,
                ) as handle:
                    json.dump(events, handle, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                    handle.write("\n")
                    temporary = handle.name
                os.replace(temporary, self.decision_journal_path)
            finally:
                if temporary is not None and os.path.exists(temporary):
                    os.unlink(temporary)
        return True

    def _decision_records(self) -> list[dict[str, Any]]:
        records: dict[str, dict[str, Any]] = {}
        for event in self._decision_events():
            observed_raw = event.get("observed_at")
            if not isinstance(observed_raw, str):
                continue
            try:
                observed = self._parse_as_of(observed_raw)
            except ValueError:
                continue
            if observed > self._as_of:
                continue
            decision_id = event.get("decision_id")
            if event.get("event_type") == "decision" and isinstance(event.get("record"), dict):
                try:
                    record = DecisionMemoryRecord.model_validate(event["record"])
                except ValidationError:
                    continue
                if record.as_of <= self._as_of:
                    records[record.decision_id] = record.model_dump(mode="json")
            elif event.get("event_type") == "outcome" and decision_id in records:
                outcome = event.get("outcome")
                if outcome in {
                    "pending", "filled", "partially_filled", "expired", "canceled", "rejected", "unknown",
                }:
                    records[decision_id]["outcome"] = outcome
        return sorted(records.values(), key=lambda item: (item["as_of"], item["decision_id"]), reverse=True)

    def decision_context(
        self, candidate_isins: list[str] | None = None,
        client_request_id: str | None = None, mandate_id: str | None = None,
    ) -> dict[str, Any]:
        """Return current account truth and bounded prior decision records."""
        account = self.account_snapshot()
        candidate_briefs = []
        for isin in normalize_candidate_isins(candidate_isins):
            try:
                instrument = self.instrument(isin)
            except (ValueError, SimulationError):
                candidate_briefs.append({
                    "isin": isin,
                    "status": "unavailable",
                    "coverage_gaps": ["instrument identity is not in the permitted scenario universe"],
                })
                continue
            candidate_briefs.append({
                "instrument": instrument,
                "status": "identity_only",
                "coverage_gaps": [
                    "request quote, candles, indicators, news, and company context separately"
                ],
            })
        mandate = {
            "currency": self.scenario.currency,
            "permitted_universe": sorted(self.scenario.instruments),
            "max_participation_pct": float(self.scenario.fill_model["max_participation_pct"]),
            "maximum_wait_bars": self.scenario.fill_model["max_wait_bars"],
            "order_changes_require_preview": True,
            "approval_mode": "tool_request",
        }
        context = build_decision_context(
            account_snapshot=account,
            risk_mandate=mandate,
            candidate_briefs=candidate_briefs,
            records=self._decision_records(),
            decision_time=self._as_of,
            policy=DecisionContextPolicy(**self.scenario.decision_context),
        )
        context["coverage_note"] = (
            "Candidate research is requested separately; prior records are limited to this run."
        )
        context["active_mandate"] = None
        context["request_status"] = None
        return context

    def record_decision(self, record: dict[str, Any]) -> dict[str, Any]:
        """Append a bounded decision assertion at the evaluator-owned timestamp."""
        try:
            supplied = DecisionRecordInput.model_validate(record)
        except ValidationError as exc:
            raise ValueError(f"invalid decision record ({len(exc.errors())} fields)") from None
        if supplied.review_event_ids:
            raise ValueError("review_event_unavailable")
        validated = DecisionMemoryRecord(
            **supplied.model_dump(),
            as_of=self._as_of,
            created_at=self._as_of,
            source_fingerprint=self.scenario.fingerprint,
        )
        saved = validated.model_dump(mode="json")
        recorded = self._append_decision_event({
            "event_type": "decision",
            "decision_id": validated.decision_id,
            "observed_at": self._as_of.isoformat().replace("+00:00", "Z"),
            "record": saved,
        })
        return {
            "recorded": recorded,
            "decision_id": validated.decision_id,
            "acknowledged_event_ids": [],
        }

    def record_decision_outcome(self, decision_id: str, outcome: str) -> dict[str, Any]:
        allowed = {"pending", "filled", "partially_filled", "expired", "canceled", "rejected", "unknown"}
        if outcome not in allowed or not isinstance(decision_id, str) or not decision_id.strip():
            raise ValueError("decision outcome is invalid")
        record = next(
            (item for item in self._decision_records() if item["decision_id"] == decision_id.strip()), None
        )
        if record is None:
            raise ValueError("decision journal outcome has no decision record")
        if self._parse_as_of(record["as_of"]) > self._as_of:
            raise ValueError("decision journal outcome cannot be observed before its decision")
        recorded = self._append_decision_event({
            "event_type": "outcome",
            "decision_id": decision_id.strip(),
            "observed_at": self._as_of.isoformat().replace("+00:00", "Z"),
            "outcome": outcome,
        })
        return {"recorded": recorded, "decision_id": decision_id.strip(), "outcome": outcome}

    def _opaque_id(self, prefix: str, sequence: int) -> str:
        return str(uuid4()) if self.blind else f"{prefix}-{sequence:06d}"

    def _identity_values(self, identity: InstrumentIdentity) -> dict[str, Any]:
        values = _json(identity)
        values["source"] = self.source
        return values

    def _quote_model(self, instrument: Instrument, identity: InstrumentIdentity) -> QuoteSnapshot:
        bar = self._last_bar(instrument)
        half_spread = self.scenario.fill_model["spread_bps"] / (Decimal("2") * _BPS)
        bid = _price(bar.close * (Decimal("1") - half_spread))
        ask = _price(bar.close * (Decimal("1") + half_spread))
        if bid <= 0:
            bid = _PRICE_QUANTUM
        return QuoteSnapshot(
            instrument=identity,
            bid=bid,
            ask=max(ask, bid),
            last=bar.close,
            observed_at=bar.when,
            source=self.source,
        )

    def _quote_values(self, instrument: Instrument, identity: InstrumentIdentity) -> dict[str, Any]:
        values = _json(self._quote_model(instrument, identity))
        values["instrument"] = self._identity_values(identity)
        return values

    def _slippage_price(self, side: str, reference: Decimal) -> Decimal:
        slippage = self.scenario.fill_model["slippage_bps"] / _BPS
        factor = Decimal("1") + slippage if side == "buy" else Decimal("1") - slippage
        return _price(reference * factor)

    def _commission(self, gross: Decimal) -> Decimal:
        return _money(
            self.scenario.fill_model["commission_fixed"]
            + gross * self.scenario.fill_model["commission_bps"] / _BPS
        )

    def _reserved_cash(self) -> Decimal:
        reserved = Decimal("0")
        for order in self._orders.values():
            if order["side"] != "buy" or order["status"] not in _ACTIVE_ORDER_STATES:
                continue
            remaining = order["quantity"] - order["filled_quantity"]
            if remaining <= 0:
                continue
            if order["order_type"] == "limit":
                reserve_price = order["limit_price"]
            else:
                instrument = self.scenario.instruments[order["symbol"]]
                identity = self._identity_by_symbol[order["symbol"]]
                reserve_price = self._slippage_price(
                    "buy", self._quote_model(instrument, identity).ask
                )
            gross = _money(reserve_price * remaining)
            reserved += gross + self._commission(gross)
        return _money(reserved)

    def _reserved_position(self, symbol: str) -> int:
        return sum(
            order["quantity"] - order["filled_quantity"]
            for order in self._orders.values()
            if order["symbol"] == symbol
            and order["side"] == "sell"
            and order["status"] in _ACTIVE_ORDER_STATES
        )

    def account_snapshot(self) -> dict[str, Any]:
        with self._lock:
            positions = []
            market_value = Decimal("0")
            for symbol, quantity in sorted(self._positions.items()):
                instrument = self.scenario.instruments[symbol]
                identity = self._identity_by_symbol[symbol]
                mark = self._last_bar(instrument).close
                value = _money(mark * quantity)
                market_value += value
                positions.append(
                    _json(
                        PositionSnapshot(
                            instrument=identity,
                            quantity=Decimal(quantity),
                            current_value=MoneyAmount(
                                amount=value, currency=self.scenario.currency
                            ),
                            average_price=MoneyAmount(
                                amount=_price(self._average_cost[symbol]),
                                currency=self.scenario.currency,
                            ),
                        )
                    )
                )
            total_cash = MoneyAmount(amount=self._cash, currency=self.scenario.currency)
            available = MoneyAmount(
                amount=max(Decimal("0"), _money(self._cash - self._reserved_cash())),
                currency=self.scenario.currency,
            )
            equity = MoneyAmount(
                amount=_money(self._cash + market_value), currency=self.scenario.currency
            )
            open_orders = [
                self._order_snapshot(order)
                for order in self._orders.values()
                if order["status"] in _ACTIVE_ORDER_STATES
            ]
            snapshot = AccountSnapshot(
                available_cash=available,
                total_cash=total_cash,
                positions=[PositionSnapshot.model_validate(item) for item in positions],
                orders=open_orders,
                observed_at=self._as_of,
                account_key=None if self.blind else f"simulation-{self.scenario.fingerprint[:12]}",
                equity=equity,
                day_pl=None,
                source=self.source,
            )
            return _json(snapshot)

    def watchlists(self) -> list[dict[str, Any]]:
        favorites = [
            self._identity_by_symbol[symbol]
            for symbol, instrument in sorted(self.scenario.instruments.items())
            if instrument.favorite
        ]
        if not favorites:
            return []
        watchlist = _json(
            WatchlistSnapshot(
                id="favorites" if self.blind else "simulation-favorites",
                name=f"{self.scenario.name} favorites",
                items=favorites,
            )
        )
        watchlist["source"] = self.source
        watchlist["items"] = [self._identity_values(identity) for identity in favorites]
        return [watchlist]

    def search(
        self, query: str, *, asset_type: str = "stock", page: int = 1, page_size: int = 20
    ) -> list[dict[str, Any]]:
        if not isinstance(query, str) or not query.strip() or asset_type not in _ASSET_TYPES:
            raise ValueError("simulated search query or asset type is invalid")
        if (
            type(page) is not int
            or page < 1
            or type(page_size) is not int
            or not 1 <= page_size <= 100
        ):
            raise ValueError("simulated search pagination is invalid")
        needle = query.strip().casefold()
        matches = []
        for symbol, instrument in sorted(self.scenario.instruments.items()):
            identity = self._identity_by_symbol[symbol]
            if instrument.asset_type != asset_type:
                continue
            fields = (
                symbol,
                identity.isin,
                identity.ticker,
                identity.name or "",
                identity.data_symbol or "",
            )
            if any(needle in field.casefold() for field in fields):
                matches.append(identity)
        start = (page - 1) * page_size
        return [self._identity_values(identity) for identity in matches[start : start + page_size]]

    def instrument(self, isin: str, exchange_id: str | None = None) -> dict[str, Any]:
        _symbol, _instrument, identity = self._resolve(isin, exchange_id)
        return self._identity_values(identity)

    def quote(self, isin: str, exchange_id: str | None = None) -> dict[str, Any]:
        _symbol, instrument, identity = self._resolve(isin, exchange_id)
        return self._quote_values(instrument, identity)

    def market_snapshot(self, listings: list[dict[str, str]] | None = None) -> dict[str, Any]:
        if listings is None:
            selected = [
                (symbol, instrument, self._identity_by_symbol[symbol])
                for symbol, instrument in sorted(self.scenario.instruments.items())
            ]
        else:
            if not isinstance(listings, list) or len(listings) > 50:
                raise ValueError("listing count exceeds the stream limit")
            selected = []
            for listing in listings:
                if not isinstance(listing, dict):
                    raise ValueError("listing identity must include ISIN and exchange id")
                symbol, instrument, identity = self._resolve(
                    listing.get("isin"), listing.get("exchange_id")
                )
                selected.append((symbol, instrument, identity))
        observed_at = self._as_of.isoformat()
        quotes = []
        for _symbol, instrument, identity in selected:
            quote = self._quote_model(instrument, identity)
            quotes.append({
                "isin": identity.isin,
                "exchange_id": identity.exchange_id,
                "currency": identity.currency,
                "bid": float(quote.bid),
                "ask": float(quote.ask),
                "last": float(quote.last) if quote.last is not None else None,
                "observed_at": quote.observed_at.isoformat(),
                "fresh": quote.observed_at == self._last_bar(instrument).when,
            })
        orders = self.orders(include_terminated=True)
        account = self.account_snapshot()
        return {
            "source": self.source,
            "account_scope": account.get("account_key"),
            "quotes": quotes,
            "account": {
                "value": account,
                "observed_at": observed_at,
                "fresh": True,
            },
            "orders": {"value": orders, "observed_at": observed_at, "fresh": True},
            "stream": {
                "connected": True,
                "generation": 1,
                "last_frame_at": observed_at,
                "replay": True,
            },
        }

    def wait_for_trigger(
        self, conditions: list[dict[str, Any]], timeout_seconds: float
    ) -> dict[str, Any]:
        from tradingagents.traderepublic_triggers import (
            MAX_TRIGGER_WAIT_SECONDS,
            normalize_trigger_conditions,
        )

        normalized = normalize_trigger_conditions(conditions)
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not 0 < timeout_seconds <= MAX_TRIGGER_WAIT_SECONDS):
            raise ValueError("timeout_seconds exceeds the configured server cap")
        for condition in normalized:
            kind = condition["kind"]
            if kind == "review_pending":
                raise ValueError("review_pending event source is unavailable")
            if kind in {"price_above", "price_below", "bid_below_stop_buffer", "quote_stale"}:
                try:
                    row = self.quote(condition["isin"], condition["exchange_id"])
                except ValueError:
                    continue
                bid, ask = float(row["bid"]), float(row["ask"])
                last = float(row["last"]) if row.get("last") is not None else None
                matched = (
                    kind == "price_above" and ask >= condition.get("price", float("inf"))
                    or kind == "price_below" and last is not None and last <= condition.get("price", float("-inf"))
                    or kind == "bid_below_stop_buffer" and bid <= condition.get("price", float("-inf"))
                )
                if matched:
                    return {
                        "status": "triggered",
                        "trigger_id": uuid4().hex,
                        "kind": kind,
                        "isin": condition["isin"],
                        "exchange_id": condition["exchange_id"],
                        "price": ask if kind == "price_above" else bid,
                        "observed_at": row["observed_at"],
                    }
            elif kind == "order_terminal":
                order = next((
                    item for item in self.orders(include_terminated=True)
                    if item.get("order_id") == condition["order_id"]
                ), None)
                if order is not None and order.get("status") in {
                    "filled", "cancelled", "rejected", "expired",
                }:
                    return {
                        "status": "triggered", "trigger_id": uuid4().hex,
                        "kind": kind, "order_id": condition["order_id"],
                        "status_after": order["status"], "observed_at": self._as_of.isoformat(),
                    }
        return {
            "status": "timeout",
            "observed_at": self._as_of.isoformat(),
            "reason": "no_future_replay_frames",
        }

    @staticmethod
    def _range_start(range_: str, end: datetime) -> datetime | None:
        days = {"1d": 1, "5d": 5, "1m": 31, "3m": 92, "1y": 366, "5y": 1827}
        if range_ not in {*days, "max"}:
            raise ValueError("unsupported simulated candle range")
        return None if range_ == "max" else end - timedelta(days=days[range_])

    def _selected_candles(self, instrument: Instrument, range_: str) -> list[TRCandle]:
        end = self._last_bar(instrument).when
        start = self._range_start(range_, end)
        selected = [
            bar for bar in self._available_bars(instrument)
            if start is None or bar.when >= start
        ]
        if not selected:
            selected = [self._last_bar(instrument)]
        return [
            TRCandle(
                timestamp=bar.when,
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=Decimal(bar.volume),
                source=self.source,
            )
            for bar in selected
        ]

    def candles(
        self, isin: str, *, range_: str = "1y", exchange_id: str | None = None
    ) -> dict[str, Any]:
        _symbol, instrument, identity = self._resolve(isin, exchange_id)
        candles = self._selected_candles(instrument, range_)
        frame = candles_to_frame(
            identity, candles, decision_cutoff=self._as_of, requested_range=range_,
        )
        result = {
            "instrument": self._identity_values(identity),
            "source": self.source,
            "requested_range": range_,
            "first_timestamp": candles[0].timestamp.isoformat(),
            "as_of": candles[-1].timestamp.isoformat(),
            "candles": [_json(candle) for candle in candles],
            "count": len(candles),
            "data_timestamp": candles[-1].timestamp.isoformat(),
            "coverage": candle_coverage(frame, range_),
        }
        return result

    def analyze(
        self,
        isin: str,
        indicators: list[str],
        *,
        range_: str = "1y",
        exchange_id: str | None = None,
    ) -> dict[str, Any]:
        _symbol, instrument, identity = self._resolve(isin, exchange_id)
        candles = self._selected_candles(instrument, range_)
        frame = candles_to_frame(
            identity, candles, decision_cutoff=self._as_of, requested_range=range_,
        )
        frame.attrs["source"] = self.source
        result = calculate_indicators(
            frame, indicators, decision_cutoff=self._as_of, requested_range=range_,
        )
        result["calculated_at"] = self._as_of.isoformat()
        result.update({
            "requested_range": range_,
            "first_timestamp": candles[0].timestamp.isoformat(),
            "candle_count": len(candles),
        })
        return result

    def _research_provenance(
        self, provider: str | None, source_name: str | None = None
    ) -> tuple[str, str]:
        provider_name = str(provider or "unknown")
        source = str(source_name or provider_name)
        if self.blind:
            if provider_name.casefold() == "scenario_fixtures":
                provider_name = "unknown"
            if source.casefold() == "scenario_fixtures":
                source = provider_name
        return provider_name, source

    def _research_item(self, item) -> dict[str, Any]:
        provider, source_name = self._research_provenance(
            item.provider, item.source_name or item.provider
        )
        result = {
            "title": item.title,
            "summary": item.summary,
            "publisher": source_name,
            "source_name": source_name,
            "url": item.url,
            "instrument_isin": item.instrument_isin,
            "exchange_id": item.exchange_id,
            "published_at": item.published_at.isoformat() if item.published_at else None,
            "observed_at": item.observed_at.isoformat() if item.observed_at else None,
            "retrieved_at": item.retrieved_at.isoformat() if item.retrieved_at else None,
            "provider": provider,
            "vintage": item.vintage,
            "content_is_untrusted": True,
        }
        if item.payload is not None:
            result["payload"] = item.payload
        return result

    def _eligible_research(self, *, kind: str, isin: str | None = None):
        result = []
        for item in self.scenario.research:
            if item.kind != kind or item.vintage != "point_in_time":
                continue
            if item.instrument_isin not in (None, isin):
                continue
            event_time = item.published_at or item.observed_at
            if event_time is None or event_time > self._as_of:
                continue
            if item.retrieved_at is None or item.retrieved_at > self._as_of:
                continue
            result.append(item)
        return result

    def research_news(
        self,
        *,
        query: str,
        start_date: str,
        end_date: str,
        limit: int = 10,
        isin: str | None = None,
        exchange_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(query, str) or not query.strip() or len(query) > 160:
            raise ValueError("research query must contain between 1 and 160 characters")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("research limit must be between 1 and 20")
        try:
            start = datetime.fromisoformat(start_date).date()
            requested_end = datetime.fromisoformat(end_date).date()
        except (TypeError, ValueError):
            raise ValueError("research dates must use YYYY-MM-DD") from None
        if start > requested_end:
            raise ValueError("research start date must not be after end date")
        subject: dict[str, Any] = {"query": query.strip()}
        if isin is not None:
            _symbol, _instrument, identity = self._resolve(isin, exchange_id)
            subject = {
                "isin": identity.isin,
                "exchange_id": identity.exchange_id,
                "ticker": identity.ticker,
                "name": identity.name,
            }
        cutoff_date = min(self._as_of.date(), requested_end)
        terms = query.strip().casefold()
        candidates = [
            *self._eligible_research(kind="news", isin=isin),
            *self._eligible_research(kind="macro"),
        ]
        items = []
        for record in candidates:
            if record.published_at is None or not start <= record.published_at.date() <= cutoff_date:
                continue
            searchable = " ".join((record.query or "", record.title or "", record.summary or "")).casefold()
            if terms not in searchable and not all(term in searchable for term in terms.split()):
                continue
            items.append(self._research_item(record))
        items.sort(key=lambda row: row["published_at"] or "", reverse=True)
        evidence_pairs = []
        for row in items:
            try:
                evidence_pairs.append((row, ResearchItem(
                    instrument_isin=row.get("instrument_isin"),
                    exchange_id=row.get("exchange_id"),
                    provider=row.get("provider") or "unknown",
                    source_name=row.get("source_name") or row.get("provider") or "unknown",
                    source_url=row.get("url") or None,
                    retrieved_at=row.get("retrieved_at") or self._as_of,
                    observed_at=row.get("observed_at"),
                    published_at=row.get("published_at"),
                    kind="news",
                    content={key: row[key] for key in ("title", "summary", "payload") if row.get(key) is not None},
                    vintage=row.get("vintage") or "unknown",
                    status="available" if row.get("published_at") else "partial",
                )))
            except Exception:
                continue
        enriched = enrich_research_provenance([item for _row, item in evidence_pairs])
        items = []
        seen_source_ids = set()
        for (row, _original), item in zip(evidence_pairs, enriched, strict=True):
            if item.source_id is not None and item.source_id in seen_source_ids:
                continue
            if item.source_id is not None:
                seen_source_ids.add(item.source_id)
            provenance = item.model_dump(mode="json", include={
                "source_id", "duplicate_group_id", "duplicate_source_ids", "source_tier",
                "independent_source_count", "event_verification",
            })
            items.append({**row, **provenance})
            if len(items) >= limit:
                break
        coverage_note = (
            (
                "Results merge provider responses and are bounded; an empty result does not prove no event occurred."
                if items else "No dated result was eligible in the requested window; coverage may be incomplete."
            )
            if self.blind
            else (
                "Local dated fixtures are bounded and may have incomplete provider coverage."
                if items else "No eligible local fixture matched; this does not prove no news existed."
            )
        )
        return {
            "schema_version": 2,
            "status": "available" if items else "coverage_unknown",
            "provider": "multi_source" if self.blind else "scenario_fixtures",
            "retrieved_at": self._as_of.isoformat(),
            "requested_window": {"from": start.isoformat(), "to": cutoff_date.isoformat()},
            "subject": subject,
            "coverage_note": coverage_note,
            "items": items,
        }

    def company_context(
        self,
        isin: str,
        exchange_id: str | None = None,
        *,
        as_of: str | None = None,
        lookback_days: int = 365,
    ) -> dict[str, Any]:
        _symbol, _instrument, identity = self._resolve(isin, exchange_id)
        if type(lookback_days) is not int or not 1 <= lookback_days <= 3650:
            raise ValueError("lookback_days must be between 1 and 3650")
        requested = self._parse_as_of(as_of) if as_of else self._as_of
        cutoff = min(requested, self._as_of)
        start = cutoff - timedelta(days=lookback_days)
        filings = [
            self._research_item(item)
            for item in self._eligible_research(kind="filing", isin=identity.isin)
            if item.published_at is not None and start <= item.published_at <= cutoff
        ]
        fundamentals = [
            self._research_item(item)
            for item in self._eligible_research(kind="fundamental", isin=identity.isin)
            if item.observed_at is not None and start <= item.observed_at <= cutoff
        ]
        profile_provider = "scenario_fixtures"
        if self.blind:
            providers = sorted({str(item.get("provider") or "unknown") for item in fundamentals})
            profile_provider = (
                providers[0] if len(providers) == 1
                else "multi_source" if providers
                else "unknown" if fundamentals
                else "unavailable"
            )
        profile = {
            "provider": profile_provider,
            "vintage": "point_in_time" if fundamentals else "current_snapshot",
            "eligible_for_historical_decisions": bool(fundamentals),
            "status": "available" if fundamentals else "withheld_current_only",
            "content": json.dumps(fundamentals, ensure_ascii=False, separators=(",", ":"))
            if fundamentals else None,
        }
        return {
            "instrument": {
                "isin": identity.isin,
                "exchange_id": identity.exchange_id,
                "ticker": identity.ticker,
                "name": identity.name,
                "research_symbol": identity.data_symbol or identity.ticker,
            },
            "as_of": cutoff.isoformat(),
            "retrieved_at": cutoff.isoformat(),
            "profile": profile,
            "filings": {"status": "available" if filings else "coverage_unknown", "items": filings[:20]},
            "coverage_note": (
                "Only point-in-time records observed by this date are eligible. "
                "Current snapshots and unknown-vintage records are withheld."
                if self.blind
                else "Only local point-in-time fixtures observed by this date are eligible. "
                "Current snapshots and unknown-vintage records are withheld."
            ),
        }

    def research_bundle(
        self,
        isin: str,
        exchange_id: str | None = None,
        *,
        range_: str = "1y",
        indicators: list[str] | None = None,
        news_query: str | None = None,
        news_start_date: str | None = None,
        news_end_date: str | None = None,
        news_limit: int = 10,
        company_lookback_days: int = 365,
        include_history: bool = True,
        include_portfolio_context: bool = True,
    ) -> dict[str, Any]:
        """Return the same bounded candidate bundle using scenario data only."""
        from tradingagents.dataflows.traderepublic_market_data import SUPPORTED_INDICATORS

        if indicators is None:
            indicators = ["rsi", "macd"]
        if not isinstance(indicators, list) or not indicators or any(
            not isinstance(value, str) or value.strip().lower() not in SUPPORTED_INDICATORS
            for value in indicators
        ):
            raise ValueError("research bundle indicators must be supported non-empty names")
        if type(news_limit) is not int or not 1 <= news_limit <= 20:
            raise ValueError("research bundle news_limit must be between 1 and 20")
        if type(company_lookback_days) is not int or not 1 <= company_lookback_days <= 3650:
            raise ValueError("company_lookback_days must be between 1 and 3650")
        if type(include_history) is not bool or type(include_portfolio_context) is not bool:
            raise ValueError("research bundle include flags must be booleans")

        _symbol, instrument, identity_model = self._resolve(isin, exchange_id)
        identity = self._identity_values(identity_model)
        now = self._as_of
        end_date = news_end_date or now.date().isoformat()
        start_date = news_start_date or (now.date() - timedelta(days=30)).isoformat()
        query = news_query or identity.get("name") or identity.get("ticker") or identity["isin"]
        if include_portfolio_context:
            account = dict(self.account_snapshot())
            account.pop("account_key", None)
            favorites = self.watchlists()
        else:
            account = {}
            favorites = []
        quote = self._quote_values(instrument, identity_model)
        candles = self._selected_candles(instrument, range_)
        frame = candles_to_frame(
            identity_model, candles, decision_cutoff=now, requested_range=range_,
        )
        frame.attrs["source"] = self.source
        analysis = calculate_indicators(
            frame, indicators, decision_cutoff=now, requested_range=range_,
        )
        analysis.update({
            "calculated_at": now.isoformat(),
            "requested_range": range_,
            "first_timestamp": candles[0].timestamp.isoformat(),
            "candle_count": len(candles),
        })
        news = self.research_news(
            query=query, start_date=start_date, end_date=end_date, limit=news_limit,
            isin=isin, exchange_id=exchange_id,
        )
        context = self.company_context(
            isin, exchange_id, as_of=now.isoformat(), lookback_days=company_lookback_days,
        )

        def fixture_item(row: dict[str, Any], kind: str) -> ResearchItem | None:
            provider = str(row.get("provider") or "scenario_fixtures")
            source_name = str(row.get("source_name") or row.get("publisher") or provider)[:160]
            provider, source_name = self._research_provenance(provider, source_name)
            url = row.get("url")
            if not isinstance(url, str) or not url.lower().startswith(("https://", "http://")):
                url = None
            content = {
                key: value for key, value in {
                    "title": row.get("title"),
                    "summary": row.get("summary"),
                    "payload": row.get("payload"),
                }.items() if value is not None
            }
            if not content:
                return None
            try:
                return ResearchItem(
                    instrument_isin=row.get("instrument_isin"),
                    exchange_id=row.get("exchange_id"),
                    provider=provider,
                    source_name=source_name,
                    source_url=url,
                    retrieved_at=row.get("retrieved_at") or now,
                    observed_at=row.get("observed_at"),
                    published_at=row.get("published_at"),
                    kind=kind,
                    content=content,
                    vintage=row.get("vintage") or "unknown",
                    status="available",
                )
            except Exception:
                return None

        news_items = [
            item for row in news.get("items", [])
            if (item := fixture_item(row, "news")) is not None
        ]
        company_items: list[ResearchItem] = []
        for row in context.get("filings", {}).get("items", []):
            item = fixture_item(row, "filing")
            if item is not None:
                company_items.append(item)
        for row in context.get("fundamentals", []):
            item = fixture_item(row, "fundamental")
            if item is not None:
                company_items.append(item)
        news_items = unique_source_items(enrich_research_provenance(news_items))
        company_items = enrich_research_provenance(company_items)

        gaps = []
        for source in (news, context):
            for gap in source.get("coverage_gaps", []):
                if isinstance(gap, dict):
                    provider = str(gap.get("provider") or "scenario_fixtures")
                    source_name = str(gap.get("source_name") or provider)
                    provider, source_name = self._research_provenance(provider, source_name)
                    gaps.append({
                        "provider": provider,
                        "source_name": source_name,
                        "reason": str(gap.get("reason") or "coverage_gap"),
                    })
        if context.get("profile", {}).get("status") == "withheld_current_only":
            provider, source_name = self._research_provenance("scenario_fixtures")
            gaps.append({"provider": provider, "source_name": source_name, "reason": "current_only"})
        if news.get("status") == "coverage_unknown":
            provider, source_name = self._research_provenance("scenario_fixtures")
            gaps.append({"provider": provider, "source_name": source_name, "reason": "news_coverage_unknown"})

        fields = {name: identity[name] for name in (
            "isin", "exchange_id", "ticker", "name", "currency", "data_symbol",
        ) if identity.get(name) is not None}
        candidate_payload = {
            "instrument": fields,
            "decision_time": now.isoformat(),
            "quote": quote,
            "history": [_json(candle) for candle in candles] if include_history else [],
            "history_included": include_history,
            "indicators": analysis,
            "news": [item.model_dump(mode="json") for item in news_items],
            "company_context": [item.model_dump(mode="json") for item in company_items],
            "coverage_gaps": [],
        }
        for gap in gaps:
            try:
                candidate_payload["coverage_gaps"].append(ResearchCoverageGap.model_validate(gap).model_dump(mode="json"))
            except Exception:
                continue
        fingerprint_payload = {
            key: value for key, value in candidate_payload.items() if key != "decision_time"
        }
        candidate_payload["fingerprint"] = hashlib.sha256(json.dumps(
            fingerprint_payload, sort_keys=True, ensure_ascii=False,
            separators=(",", ":"), default=str,
        ).encode("utf-8")).hexdigest()
        candidate = ResearchBundle.model_validate(candidate_payload)
        response_payload = {
            "decision_time": now.isoformat(),
            "account_context": account,
            "favorites_context": favorites,
            "portfolio_context_included": include_portfolio_context,
            "candidate": candidate.model_dump(mode="json"),
            "coverage_gaps": candidate_payload["coverage_gaps"],
        }
        response_payload["fingerprint"] = hashlib.sha256(json.dumps(
            {"account_context": account, "favorites_context": favorites,
             "portfolio_context_included": include_portfolio_context,
             "candidate_fingerprint": candidate.fingerprint},
            sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str,
        ).encode("utf-8")).hexdigest()
        return CandidateResearchResponse.model_validate(response_payload).model_dump(mode="json")

    def _order_snapshot(self, order: dict[str, Any]) -> OrderSnapshot:
        return OrderSnapshot(
            order_id=order["order_id"],
            status=order["status"],
            instrument=self._identity_by_symbol[order["symbol"]],
            side=order["side"],
            quantity=Decimal(order["quantity"]),
            filled_quantity=Decimal(order["filled_quantity"]),
            order_type=order["order_type"],
            limit_price=order["limit_price"],
            order_class="simple",
            client_process_id=order["client_process_id"],
        )

    def orders(self, *, include_terminated: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                order
                for order in self._orders.values()
                if include_terminated or order["status"] in _ACTIVE_ORDER_STATES
            ]
            snapshots = [_json(self._order_snapshot(order)) for order in rows]
            for snapshot in snapshots:
                snapshot["source"] = self.source
            return snapshots

    def request_cancel_order(
        self, order_id: str, *, client_request_id: str | None = None,
        decision_id: str | None = None, mandate_id: str | None = None,
    ) -> dict[str, Any]:
        """Cancel only the in-memory simulated order; never reaches a broker."""
        with self._lock:
            if not isinstance(order_id, str) or not order_id.strip():
                raise ValueError("a simulated order id is required")
            order = self._orders.get(order_id)
            if order is None or order.get("status") not in _ACTIVE_ORDER_STATES:
                result = {
                    "state": "rejected",
                    "reason": "order_not_cancellable",
                    "order_id": order_id,
                    "replacement_allowed": True,
                }
                if not self.blind:
                    result["simulated"] = True
                return result

            identity = self._identity_by_symbol[order["symbol"]]
            status_before = order["status"]
            order["status"] = "canceled"
            result = {
                "request_id": self._opaque_id("cancel", self._next_order_number),
                "order_id": order_id,
                "instrument_isin": identity.isin,
                "exchange_id": identity.exchange_id,
                "side": order["side"],
                "quantity": float(order["quantity"]),
                "filled_quantity": float(order["filled_quantity"]),
                "order_type": order["order_type"],
                "status_before": status_before,
                "mode": "live" if self.blind else "paper",
                "requested_at": self._as_of.isoformat(),
                "expires_at": None,
                "status_after": "canceled",
                "state": "canceled",
                "reason": None,
                "policy_hash": None,
                "replacement_allowed": True,
            }
            if not self.blind:
                result["simulated"] = True
            return result

    def _preview_locked(
        self,
        *,
        isin: str,
        exchange_id: str | None,
        side: str,
        quantity: int,
        order_type: str,
        limit_price: float | None,
    ) -> dict[str, Any]:
        symbol, instrument, identity = self._resolve(isin, exchange_id)
        if side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")
        if type(quantity) is not int or quantity <= 0:
            raise ValueError("quantity must be a positive whole number")
        if order_type not in {"market", "limit"}:
            raise ValueError("only market and limit orders are supported")
        if order_type == "limit":
            if (
                limit_price is None
                or not Decimal(str(limit_price)).is_finite()
                or Decimal(str(limit_price)) <= 0
            ):
                raise ValueError("a positive limit_price is required for a limit order")
            limit = _price(Decimal(str(limit_price)))
        else:
            if limit_price is not None and (
                not Decimal(str(limit_price)).is_finite() or Decimal(str(limit_price)) <= 0
            ):
                raise ValueError("market price bound must be finite and positive")
            limit = _price(Decimal(str(limit_price))) if limit_price is not None else None

        quote = self._quote_model(instrument, identity)
        reference = quote.ask if side == "buy" else quote.bid
        expected = self._slippage_price(side, reference)
        gate_ok, reason = True, "approved"
        if order_type == "market" and limit is not None:
            if side == "buy" and expected > limit:
                gate_ok, reason = False, "market_price_above_bound"
            elif side == "sell" and expected < limit:
                gate_ok, reason = False, "market_price_below_bound"

        if gate_ok and side == "buy":
            budget_price = limit if order_type == "limit" and limit is not None else expected
            gross = _money(budget_price * quantity)
            required = gross + self._commission(gross)
            if required + self._reserved_cash() > self._cash:
                gate_ok, reason = False, "insufficient_cash"
        elif gate_ok and side == "sell":
            available = self._positions.get(symbol, 0) - self._reserved_position(symbol)
            if quantity > available:
                gate_ok, reason = False, "insufficient_position"

        reference_price = _price(reference)
        now = self._as_of
        intent_id = self._opaque_id("sim-intent", self._next_order_number)
        intent = {
            "intent_id": intent_id,
            "client_order_id": intent_id,
            "run_id": "portfolio" if self.blind else f"simulation-{self.scenario.fingerprint[:12]}",
            "ticker": identity.data_symbol or identity.ticker,
            "instrument_isin": identity.isin,
            "exchange_id": identity.exchange_id,
            "trade_date": now.date().isoformat(),
            "execution_date": now.date().isoformat(),
            "side": side,
            "qty": quantity,
            "order_type": order_type,
            "limit_price": float(limit or reference_price),
            "reference_price": float(reference_price),
            "stop_loss_price": None,
            "rating": "Buy" if side == "buy" else "Sell",
            "sizing_source": "tr_request_order" if self.blind else "simulated_order_request",
            "mode": "live" if self.blind else "paper",
        }
        preview = {
            "gate": {
                "ok": gate_ok,
                "reason": reason,
                "approved_quantity": quantity if gate_ok else 0,
            },
            "intent": intent,
            "quote": {
                "bid": str(quote.bid),
                "ask": str(quote.ask),
                "last": str(quote.last) if quote.last is not None else None,
                "currency": identity.currency,
                "source": self.source,
                "observed_at": quote.observed_at.isoformat(),
            },
            "snapshot_at": self._as_of.isoformat(),
        }
        if not self.blind:
            preview["simulated"] = True
        return preview

    def preview_order(
        self,
        *,
        isin: str,
        exchange_id: str | None,
        side: str,
        quantity: int,
        order_type: str = "limit",
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            return self._preview_locked(
                isin=isin,
                exchange_id=exchange_id,
                side=side,
                quantity=quantity,
                order_type=order_type,
                limit_price=limit_price,
            )

    def request_order(
        self,
        *,
        isin: str,
        exchange_id: str | None,
        side: str,
        quantity: int,
        order_type: str = "limit",
        limit_price: float | None = None,
        client_request_id: str | None = None,
        decision_id: str | None = None,
        mandate_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            preview = self._preview_locked(
                isin=isin,
                exchange_id=exchange_id,
                side=side,
                quantity=quantity,
                order_type=order_type,
                limit_price=limit_price,
            )
            if not preview["gate"]["ok"]:
                result = {
                    "state": "rejected_by_gate",
                    "reason": preview["gate"]["reason"],
                    **preview,
                }
                if not self.blind:
                    result["simulated"] = True
                return result

            symbol, instrument, identity = self._resolve(isin, exchange_id)
            quote = self._quote_model(instrument, identity)
            base_price = quote.ask if side == "buy" else quote.bid
            execution_price = self._slippage_price(side, base_price)
            effective_limit = Decimal(str(limit_price)) if order_type == "limit" else None
            marketable = True
            if effective_limit is not None:
                marketable = (
                    execution_price <= effective_limit
                    if side == "buy"
                    else execution_price >= effective_limit
                )

            order_id = self._opaque_id("sim-order", self._next_order_number)
            client_order_id = self._opaque_id("sim-client", self._next_order_number)
            capacity = int(
                Decimal(self._last_bar(instrument).volume)
                * self.scenario.fill_model["max_participation_pct"]
            )
            filled_quantity = (
                0 if self.defer_fills else min(quantity, capacity) if marketable else 0
            )
            if order_type == "market" and capacity == 0 and not self.defer_fills:
                self._next_order_number += 1
                order = {
                    "order_id": order_id,
                    "client_process_id": client_order_id,
                    "symbol": symbol,
                    "side": side,
                    "quantity": quantity,
                    "filled_quantity": 0,
                    "order_type": order_type,
                    "limit_price": None,
                    "status": "rejected",
                    "fill_price": None,
                    "fees": Decimal("0"),
                    "slippage_cost": Decimal("0"),
                }
                self._orders[order_id] = order
                result = {
                    "state": "rejected",
                    "reason": "no_liquidity" if self.blind else "no_simulated_liquidity",
                    "intent_id": preview["intent"]["intent_id"],
                    "client_order_id": client_order_id,
                    "ticker": identity.ticker,
                    "side": side,
                    "quantity": quantity,
                    "order_type": order_type,
                    "filled_quantity": 0,
                }
                if not self.blind:
                    result["order_id"] = order_id
                    result["simulated"] = True
                    result["approval"] = "simulation only; no live approval or dispatch"
                return result

            gross = _money(execution_price * filled_quantity)
            fee = self._commission(gross) if filled_quantity else Decimal("0")
            slippage_cost = _money(abs(execution_price - base_price) * filled_quantity)
            if filled_quantity:
                if side == "buy":
                    old_quantity = self._positions.get(symbol, 0)
                    old_cost = self._average_cost.get(symbol, Decimal("0"))
                    self._cash = _money(self._cash - gross - fee)
                    new_quantity = old_quantity + filled_quantity
                    self._positions[symbol] = new_quantity
                    self._average_cost[symbol] = (old_cost * old_quantity + gross + fee) / Decimal(
                        new_quantity
                    )
                else:
                    old_quantity = self._positions[symbol]
                    self._cash = _money(self._cash + gross - fee)
                    remaining = old_quantity - filled_quantity
                    if remaining:
                        self._positions[symbol] = remaining
                    else:
                        self._positions.pop(symbol, None)
                        self._average_cost.pop(symbol, None)

            status = (
                "open"
                if filled_quantity == 0
                else "filled"
                if filled_quantity == quantity
                else "partially_filled"
            )
            order = {
                "order_id": order_id,
                "id": order_id,
                "client_process_id": client_order_id,
                "symbol": symbol,
                "side": side,
                "quantity": quantity,
                "filled_quantity": filled_quantity,
                "order_type": order_type,
                "limit_price": effective_limit,
                "status": status,
                "fill_price": execution_price if filled_quantity else None,
                "fees": fee,
                "slippage_cost": slippage_cost,
                "created_timestamp": self._as_of.isoformat(),
                "wait_bars": 0,
                "fixed_fee_charged": False,
            }
            self._orders[order_id] = order
            self._next_order_number += 1
            if self.defer_fills:
                self._write_order_log(order)
            result = {
                "state": status,
                "reason": (
                    "filled"
                    if self.blind and filled_quantity
                    else "simulated_fill"
                    if filled_quantity
                    else "accepted"
                    if self.blind and self.defer_fills
                    else "deferred_until_next_candle"
                    if self.defer_fills
                    else "limit_not_marketable"
                ),
                "intent_id": preview["intent"]["intent_id"],
                "client_order_id": client_order_id,
                "ticker": identity.ticker,
                "side": side,
                "quantity": quantity,
                "order_type": order_type,
                "price_bound": float(effective_limit or execution_price),
                "reference_price": float(base_price),
                "filled_quantity": filled_quantity,
                "fill_price": float(execution_price) if filled_quantity else None,
                "fees": float(fee),
                "slippage_cost": float(slippage_cost),
            }
            if not self.blind:
                result["order_id"] = order_id
                result["simulated"] = True
                result["approval"] = "simulation only; no live approval or dispatch"
            return result
