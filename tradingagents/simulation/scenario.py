"""Strict, local-only scenario and OHLCV parsing for offline simulations."""

from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


class SimulationError(ValueError):
    """The scenario or its local input data is invalid."""


@dataclass(frozen=True)
class Candle:
    timestamp: str
    when: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


@dataclass(frozen=True)
class Instrument:
    symbol: str
    currency: str
    candles_path: Path
    candles: tuple[Candle, ...]
    favorite: bool
    signals_path: Path | None
    signals: dict[str, tuple[str, int | None]]
    isin: str | None = None
    exchange_id: str | None = None
    ticker: str | None = None
    name: str | None = None
    asset_type: str | None = None
    data_symbol: str | None = None


@dataclass(frozen=True)
class ResearchRecord:
    """One local, timestamped research item; article text remains untrusted."""

    kind: str
    provider: str
    source_name: str | None
    instrument_isin: str | None
    exchange_id: str | None
    query: str | None
    published_at: datetime | None
    observed_at: datetime | None
    retrieved_at: datetime | None
    title: str | None
    summary: str | None
    url: str | None
    vintage: str
    payload: Any


@dataclass(frozen=True)
class Scenario:
    path: Path
    name: str
    currency: str
    initial_cash: Decimal
    initial_positions: dict[str, int]
    initial_prices: dict[str, Decimal]
    instruments: dict[str, Instrument]
    strategy: dict[str, Any]
    fill_model: dict[str, Any]
    faults: dict[str, Any]
    decision_context: dict[str, int]
    fingerprint: str
    data_sources: tuple[dict[str, Any], ...]
    research: tuple[ResearchRecord, ...]


_SYMBOL = re.compile(r"^[A-Z0-9.^=-]{1,32}$")
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_REQUIRED_CANDLES = {"timestamp", "open", "high", "low", "close", "volume"}
_TR_IDENTITY_REQUIRED = {"isin", "exchange_id", "ticker", "name", "asset_type"}
_TR_IDENTITY_ALLOWED = _TR_IDENTITY_REQUIRED | {"data_symbol"}
_ASSET_TYPES = {"stock", "fund", "derivative", "crypto", "bond"}


def _object(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SimulationError(f"{where} must be a JSON object")
    return value


def _keys(value: dict[str, Any], *, allowed: set[str], required: set[str], where: str) -> None:
    missing = required - value.keys()
    extra = value.keys() - allowed
    if missing:
        raise SimulationError(f"{where} is missing: {', '.join(sorted(missing))}")
    if extra:
        raise SimulationError(f"unsupported {where} field(s): {', '.join(sorted(extra))}")


def _decimal(value: Any, where: str, *, minimum: Decimal | None = None) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise SimulationError(f"{where} must be a finite number")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise SimulationError(f"{where} must be a finite number") from None
    if not result.is_finite() or (minimum is not None and result < minimum):
        requirement = f" and >= {minimum}" if minimum is not None else ""
        raise SimulationError(f"{where} must be finite{requirement}")
    return result


def _integer(value: Any, where: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise SimulationError(f"{where} must be an integer >= {minimum}")
    return value


def _timestamp(value: str, where: str) -> tuple[str, datetime]:
    raw = value.strip()
    if not raw:
        raise SimulationError(f"{where} timestamp is empty")
    try:
        if _DATE_ONLY.fullmatch(raw):
            parsed_date = date.fromisoformat(raw)
            return raw, datetime.combine(parsed_date, datetime.min.time(), timezone.utc)
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise SimulationError(f"{where} has invalid ISO timestamp {raw!r}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    normalized = parsed.isoformat().replace("+00:00", "Z")
    return normalized, parsed


def _local_file(root: Path, raw: Any, where: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise SimulationError(f"{where} must name a local file")
    value = raw.strip()
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
        raise SimulationError(f"{where} must be a local file; URLs are not supported")
    candidate = (root / value).resolve()
    if not candidate.is_relative_to(root):
        raise SimulationError(f"{where} must stay inside the scenario directory")
    if not candidate.is_file():
        raise SimulationError(f"{where} file does not exist: {value}")
    return candidate


def _read_candles(path: Path, symbol: str) -> tuple[Candle, ...]:
    rows: list[Candle] = []
    prior: datetime | None = None
    try:
        handle = path.open("r", encoding="utf-8-sig", newline="")
    except OSError as exc:
        raise SimulationError(f"cannot read {symbol} candles: {exc}") from None
    with handle:
        reader = csv.DictReader(handle)
        fields = {field.strip().lower() for field in (reader.fieldnames or [])}
        if not fields >= _REQUIRED_CANDLES:
            missing = _REQUIRED_CANDLES - fields
            raise SimulationError(f"{symbol} candle CSV is missing columns: {', '.join(sorted(missing))}")
        for line_no, row in enumerate(reader, start=2):
            normalized_row = {str(key).strip().lower(): value for key, value in row.items() if key}
            where = f"{symbol} candles line {line_no}"
            raw_timestamp = normalized_row.get("timestamp")
            if not isinstance(raw_timestamp, str):
                raise SimulationError(f"{where} has no timestamp")
            timestamp, when = _timestamp(raw_timestamp, where)
            if prior is not None and when <= prior:
                raise SimulationError(f"{where} timestamps must be strictly increasing and unique")
            prior = when
            values = {
                name: _decimal(normalized_row.get(name), f"{where} {name}", minimum=Decimal("0"))
                for name in ("open", "high", "low", "close")
            }
            if any(values[name] == 0 for name in values):
                raise SimulationError(f"{where} OHLC prices must be greater than zero")
            if values["high"] < max(values["open"], values["close"], values["low"]):
                raise SimulationError(f"{where} high is below another OHLC price")
            if values["low"] > min(values["open"], values["close"], values["high"]):
                raise SimulationError(f"{where} low is above another OHLC price")
            volume = _decimal(normalized_row.get("volume"), f"{where} volume", minimum=Decimal("0"))
            if volume != volume.to_integral_value():
                raise SimulationError(f"{where} volume must be a whole number")
            rows.append(Candle(timestamp=timestamp, when=when, volume=int(volume), **values))
    if not rows:
        raise SimulationError(f"{symbol} candle CSV is empty")
    return tuple(rows)


def _read_signals(path: Path, symbol: str, candles: tuple[Candle, ...]) -> dict[str, tuple[str, int | None]]:
    result: dict[str, tuple[str, int | None]] = {}
    valid_timestamps = {candle.timestamp for candle in candles}
    prior: datetime | None = None
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = {field.strip().lower() for field in (reader.fieldnames or [])}
        if not {"timestamp", "action"} <= fields:
            raise SimulationError(f"{symbol} signal CSV needs timestamp and action columns")
        for line_no, row in enumerate(reader, start=2):
            normalized_row = {str(key).strip().lower(): value for key, value in row.items() if key}
            where = f"{symbol} signals line {line_no}"
            raw_timestamp = normalized_row.get("timestamp")
            if not isinstance(raw_timestamp, str):
                raise SimulationError(f"{where} has no timestamp")
            timestamp, when = _timestamp(raw_timestamp, where)
            if prior is not None and when <= prior:
                raise SimulationError(f"{where} timestamps must be strictly increasing and unique")
            prior = when
            if timestamp not in valid_timestamps:
                raise SimulationError(f"{where} timestamp is not present in the candle file")
            if timestamp in result:
                raise SimulationError(f"{where} duplicates a signal timestamp")
            action = str(normalized_row.get("action") or "").strip().lower()
            if action not in {"buy", "sell", "hold"}:
                raise SimulationError(f"{where} action must be buy, sell, or hold")
            quantity_raw = normalized_row.get("quantity")
            quantity = None
            if quantity_raw not in (None, ""):
                try:
                    quantity_number = Decimal(str(quantity_raw))
                except InvalidOperation:
                    raise SimulationError(f"{where} quantity must be a positive whole number") from None
                if (not quantity_number.is_finite() or quantity_number <= 0
                        or quantity_number != quantity_number.to_integral_value()):
                    raise SimulationError(f"{where} quantity must be a positive whole number")
                quantity = int(quantity_number)
            result[timestamp] = (action, quantity)
    return result


def _read_research(raw: Any) -> tuple[ResearchRecord, ...]:
    if raw is None:
        return ()
    container = _object(raw, "research")
    _keys(container, allowed={"items"}, required={"items"}, where="research")
    items = container["items"]
    if not isinstance(items, list) or len(items) > 5000:
        raise SimulationError("research.items must be a list with at most 5000 records")

    allowed = {
        "kind", "provider", "source_name", "instrument_isin", "exchange_id", "query",
        "published_at", "observed_at", "retrieved_at", "title", "summary",
        "url", "vintage", "payload",
    }
    kinds = {"news", "filing", "fundamental", "macro", "coverage_gap"}
    vintages = {"point_in_time", "current_snapshot", "unknown"}
    result: list[ResearchRecord] = []

    def parse_time(item: dict[str, Any], key: str, index: int) -> datetime | None:
        value = item.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise SimulationError(f"research.items[{index}].{key} must be an ISO timestamp")
        return _timestamp(value, f"research.items[{index}].{key}")[1]

    for index, value in enumerate(items):
        where = f"research.items[{index}]"
        item = _object(value, where)
        _keys(item, allowed=allowed, required={"kind", "provider"}, where=where)
        kind = item["kind"]
        provider = item["provider"]
        if kind not in kinds or not isinstance(provider, str) or not provider.strip():
            raise SimulationError(f"{where} needs a supported kind and non-empty provider")
        vintage = item.get("vintage", "unknown")
        if vintage not in vintages:
            raise SimulationError(f"{where}.vintage is unsupported")
        normalized: dict[str, str | None] = {}
        for key in ("source_name", "instrument_isin", "exchange_id", "query", "title", "summary", "url"):
            field = item.get(key)
            if field is not None and not isinstance(field, str):
                raise SimulationError(f"{where}.{key} must be text")
            if isinstance(field, str) and len(field) > 6000:
                raise SimulationError(f"{where}.{key} exceeds 6000 characters")
            normalized[key] = field
        payload = item.get("payload")
        if payload is not None and not isinstance(payload, (dict, list, str, int, float, bool)):
            raise SimulationError(f"{where}.payload must be JSON data")
        try:
            payload_size = len(json.dumps(payload, ensure_ascii=False)) if payload is not None else 0
        except (TypeError, ValueError, RecursionError):
            raise SimulationError(f"{where}.payload must be bounded JSON data") from None
        if payload_size > 6000:
            raise SimulationError(f"{where}.payload exceeds 6000 characters")
        published_at = parse_time(item, "published_at", index)
        observed_at = parse_time(item, "observed_at", index)
        retrieved_at = parse_time(item, "retrieved_at", index)
        if kind in {"news", "filing"} and (published_at is None or not normalized["title"]):
            raise SimulationError(f"{where} news and filings need a title and publication time")
        if kind == "fundamental" and observed_at is None:
            raise SimulationError(f"{where} fundamentals need observed_at")
        result.append(ResearchRecord(
            kind=kind,
            provider=provider.strip(),
            source_name=normalized["source_name"].strip() if normalized["source_name"] else None,
            instrument_isin=normalized["instrument_isin"].upper()
            if normalized["instrument_isin"] else None,
            exchange_id=normalized["exchange_id"].upper() if normalized["exchange_id"] else None,
            query=normalized["query"],
            published_at=published_at,
            observed_at=observed_at,
            retrieved_at=retrieved_at,
            title=normalized["title"],
            summary=normalized["summary"],
            url=normalized["url"],
            vintage=vintage,
            payload=payload,
        ))
    return tuple(result)


def load_scenario(scenario_path: str | Path) -> Scenario:
    path = Path(scenario_path).expanduser().resolve()
    if not path.is_file():
        raise SimulationError(f"scenario file does not exist: {path}")
    try:
        raw_bytes = path.read_bytes()
        config = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SimulationError(f"cannot read scenario JSON: {exc}") from None
    config = _object(config, "scenario")
    _keys(
        config,
        allowed={"schema_version", "name", "currency", "initial_cash", "initial_positions",
                 "initial_prices", "instruments", "strategy", "fill_model", "faults", "research",
                 "decision_context"},
        required={"schema_version", "name", "currency", "initial_cash", "instruments",
                  "strategy", "fill_model"},
        where="scenario",
    )
    if type(config["schema_version"]) is not int or config["schema_version"] != 1:
        raise SimulationError("schema_version must equal 1")
    name = config["name"]
    if not isinstance(name, str) or not name.strip():
        raise SimulationError("scenario name must be a non-empty string")
    currency = config["currency"]
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise SimulationError("currency must be a three-letter uppercase code")
    initial_cash = _decimal(config["initial_cash"], "initial_cash", minimum=Decimal("0"))

    positions_raw = _object(config.get("initial_positions", {}), "initial_positions")
    initial_positions: dict[str, int] = {}
    for symbol, quantity in positions_raw.items():
        canonical = str(symbol).strip().upper()
        if not _SYMBOL.fullmatch(canonical):
            raise SimulationError(f"invalid initial position symbol: {symbol!r}")
        if canonical in initial_positions:
            raise SimulationError(f"duplicate initial position symbol after normalization: {canonical}")
        initial_positions[canonical] = _integer(quantity, f"initial_positions.{canonical}")
    prices_raw = _object(config.get("initial_prices", {}), "initial_prices")
    initial_prices: dict[str, Decimal] = {}
    for symbol, price in prices_raw.items():
        canonical = str(symbol).strip().upper()
        if not _SYMBOL.fullmatch(canonical):
            raise SimulationError(f"invalid initial price symbol: {symbol!r}")
        if canonical in initial_prices:
            raise SimulationError(f"duplicate initial price symbol after normalization: {canonical}")
        initial_prices[canonical] = _decimal(price, f"initial_prices.{canonical}", minimum=Decimal("0.00000001"))
    missing_marks = [symbol for symbol, qty in initial_positions.items() if qty and symbol not in initial_prices]
    if missing_marks:
        raise SimulationError(f"initial_prices are required for held positions: {', '.join(sorted(missing_marks))}")

    strategy = _object(config["strategy"], "strategy")
    _keys(
        strategy,
        allowed={"type", "fast_window", "slow_window", "quantity", "order_type", "limit_offset_bps",
                 "decision_log", "execution_limits"},
        required={"type"},
        where="strategy",
    )
    strategy = dict(strategy)
    strategy_type = strategy["type"]
    if not isinstance(strategy_type, str):
        raise SimulationError("strategy.type must be a string")
    if strategy_type not in {"sma_crossover", "signals_csv", "decision_log"}:
        raise SimulationError("strategy.type must be sma_crossover, signals_csv or decision_log")
    replay_keys = {"decision_log", "execution_limits"} & strategy.keys()
    if strategy_type != "decision_log" and replay_keys:
        raise SimulationError(
            f"strategy.{sorted(replay_keys)[0]} requires strategy.type=decision_log")
    if strategy_type == "decision_log":
        # Orders come from the production intent builder; quantity is never configured.
        if "quantity" in strategy:
            raise SimulationError("strategy.quantity is not used by decision_log")
        strategy["quantity"] = 1
        if "decision_log" not in strategy or "execution_limits" not in strategy:
            raise SimulationError("decision_log strategy needs decision_log and execution_limits")
        _object(strategy["execution_limits"], "strategy.execution_limits")
        strategy["order_type"] = "limit"
    elif "quantity" not in strategy:
        raise SimulationError("strategy.quantity is required")
    strategy["quantity"] = _integer(strategy["quantity"], "strategy.quantity", minimum=1)
    strategy["order_type"] = strategy.get("order_type", "market")
    if not isinstance(strategy["order_type"], str) or strategy["order_type"] not in {"market", "limit"}:
        raise SimulationError("strategy.order_type must be market or limit")
    strategy["limit_offset_bps"] = _integer(strategy.get("limit_offset_bps", 0), "strategy.limit_offset_bps")
    if strategy["limit_offset_bps"] >= 10_000:
        raise SimulationError("strategy.limit_offset_bps must be below 10000")
    if strategy_type == "decision_log" and strategy["limit_offset_bps"]:
        raise SimulationError("strategy.limit_offset_bps is not used by decision_log")
    if strategy_type == "sma_crossover":
        strategy["fast_window"] = _integer(strategy.get("fast_window"), "strategy.fast_window", minimum=1)
        strategy["slow_window"] = _integer(strategy.get("slow_window"), "strategy.slow_window", minimum=2)
        if strategy["fast_window"] >= strategy["slow_window"]:
            raise SimulationError("strategy.fast_window must be less than strategy.slow_window")

    fill_model = _object(config["fill_model"], "fill_model")
    _keys(
        fill_model,
        allowed={"version", "commission_fixed", "commission_bps", "spread_bps", "slippage_bps",
                 "max_participation_pct", "max_wait_bars"},
        required={"version", "commission_fixed", "commission_bps", "spread_bps", "slippage_bps",
                  "max_participation_pct", "max_wait_bars"},
        where="fill_model",
    )
    fill_model = dict(fill_model)
    if type(fill_model["version"]) is not int or fill_model["version"] != 1:
        raise SimulationError("fill_model.version must equal 1")
    fill_model["commission_fixed"] = _decimal(fill_model["commission_fixed"], "fill_model.commission_fixed", minimum=Decimal("0"))
    for key in ("commission_bps", "spread_bps", "slippage_bps"):
        fill_model[key] = _decimal(fill_model[key], f"fill_model.{key}", minimum=Decimal("0"))
    if fill_model["slippage_bps"] >= Decimal("10000"):
        raise SimulationError("fill_model.slippage_bps must be below 10000")
    participation = _decimal(fill_model["max_participation_pct"], "fill_model.max_participation_pct", minimum=Decimal("0.00000001"))
    if participation > 1:
        raise SimulationError("fill_model.max_participation_pct must be <= 1")
    fill_model["max_participation_pct"] = participation
    fill_model["max_wait_bars"] = _integer(fill_model["max_wait_bars"], "fill_model.max_wait_bars", minimum=1)

    faults_raw = _object(config.get("faults", {}), "faults")
    _keys(
        faults_raw,
        allowed={"reject_order_numbers", "unknown_result_order_numbers", "stale_candle_timestamps"},
        required=set(),
        where="faults",
    )
    faults = {
        "reject_order_numbers": faults_raw.get("reject_order_numbers", []),
        "unknown_result_order_numbers": faults_raw.get("unknown_result_order_numbers", []),
        "stale_candle_timestamps": faults_raw.get("stale_candle_timestamps", []),
    }
    for key in ("reject_order_numbers", "unknown_result_order_numbers"):
        values = faults[key]
        if not isinstance(values, list):
            raise SimulationError(f"faults.{key} must be a list of positive integers")
        converted = [_integer(item, f"faults.{key}[]", minimum=1) for item in values]
        if len(converted) != len(set(converted)):
            raise SimulationError(f"faults.{key} cannot contain duplicates")
        faults[key] = converted
    if not isinstance(faults["stale_candle_timestamps"], list):
        raise SimulationError("faults.stale_candle_timestamps must be a list")
    normalized_stale = []
    for item in faults["stale_candle_timestamps"]:
        if not isinstance(item, str):
            raise SimulationError("faults.stale_candle_timestamps values must be ISO timestamps")
        normalized_stale.append(_timestamp(item, "faults.stale_candle_timestamps")[0])
    if len(normalized_stale) != len(set(normalized_stale)):
        raise SimulationError("faults.stale_candle_timestamps cannot contain duplicates")
    faults["stale_candle_timestamps"] = normalized_stale
    context_raw = _object(config.get("decision_context", {}), "decision_context")
    _keys(
        context_raw,
        allowed={"max_records", "max_serialized_bytes", "stale_after_days"},
        required=set(),
        where="decision_context",
    )
    decision_context = {
        "max_records": _integer(context_raw.get("max_records", 12), "decision_context.max_records"),
        "max_serialized_bytes": _integer(
            context_raw.get("max_serialized_bytes", 12000), "decision_context.max_serialized_bytes",
            minimum=256,
        ),
        "stale_after_days": _integer(
            context_raw.get("stale_after_days", 90), "decision_context.stale_after_days", minimum=1
        ),
    }
    if decision_context["max_records"] > 50:
        raise SimulationError("decision_context.max_records must be <= 50")
    if decision_context["max_serialized_bytes"] > 65536:
        raise SimulationError("decision_context.max_serialized_bytes must be <= 65536")
    if decision_context["stale_after_days"] > 3650:
        raise SimulationError("decision_context.stale_after_days must be <= 3650")
    research = _read_research(config.get("research"))

    root = path.parent.resolve()
    decisions_sha256 = None
    if strategy_type == "decision_log":
        log_path = _local_file(root, strategy["decision_log"], "strategy.decision_log")
        decisions_sha256 = hashlib.sha256(log_path.read_bytes()).hexdigest()
        strategy["decision_log"] = str(log_path)
    instruments_raw = _object(config["instruments"], "instruments")
    if not instruments_raw:
        raise SimulationError("scenario must include at least one instrument")
    instruments: dict[str, Instrument] = {}
    sources: list[dict[str, Any]] = []
    digest_inputs: list[dict[str, str]] = []
    for raw_symbol, raw_instrument in instruments_raw.items():
        symbol = str(raw_symbol).strip().upper()
        if not _SYMBOL.fullmatch(symbol):
            raise SimulationError(f"invalid instrument symbol: {raw_symbol!r}")
        if symbol in instruments:
            raise SimulationError(f"duplicate instrument symbol after normalization: {symbol}")
        item = _object(raw_instrument, f"instruments.{symbol}")
        _keys(item, allowed={"candles", "currency", "favorite", "signals", *_TR_IDENTITY_ALLOWED},
              required={"candles", "currency"}, where=f"instruments.{symbol}")
        identity_fields = _TR_IDENTITY_ALLOWED & item.keys()
        identity: dict[str, str | None] = dict.fromkeys(_TR_IDENTITY_ALLOWED)
        if identity_fields:
            missing_identity = _TR_IDENTITY_REQUIRED - identity_fields
            if missing_identity:
                raise SimulationError(
                    f"instruments.{symbol} has partial Trade Republic identity metadata; "
                    f"missing {', '.join(sorted(missing_identity))}"
                )
            for field in _TR_IDENTITY_ALLOWED:
                if field not in item:
                    continue
                value = item[field]
                if not isinstance(value, str) or not value.strip():
                    raise SimulationError(f"instruments.{symbol}.{field} must be a non-empty string")
                identity[field] = value.strip()
            identity["isin"] = identity["isin"].upper()
            identity["exchange_id"] = identity["exchange_id"].upper()
            identity["ticker"] = identity["ticker"].upper()
            identity["asset_type"] = identity["asset_type"].lower()
            if identity["asset_type"] not in _ASSET_TYPES:
                raise SimulationError(
                    f"instruments.{symbol}.asset_type must be one of {', '.join(sorted(_ASSET_TYPES))}"
                )
            if identity["data_symbol"] is not None:
                identity["data_symbol"] = identity["data_symbol"].upper()
        instrument_currency = item["currency"]
        if not isinstance(instrument_currency, str) or not re.fullmatch(r"[A-Z]{3}", instrument_currency):
            raise SimulationError(f"instruments.{symbol}.currency must be a three-letter uppercase code")
        if instrument_currency != currency:
            raise SimulationError(
                f"instruments.{symbol} uses {instrument_currency}; currency conversion is not supported "
                f"(portfolio currency is {currency})"
            )
        candles_path = _local_file(root, item["candles"], f"instruments.{symbol}.candles")
        candles = _read_candles(candles_path, symbol)
        favorite = item.get("favorite", False)
        if not isinstance(favorite, bool):
            raise SimulationError(f"instruments.{symbol}.favorite must be boolean")
        signals_path = None
        signals: dict[str, tuple[str, int | None]] = {}
        if "signals" in item:
            if strategy_type != "signals_csv":
                raise SimulationError(f"instruments.{symbol}.signals requires strategy.type=signals_csv")
            signals_path = _local_file(root, item["signals"], f"instruments.{symbol}.signals")
            signals = _read_signals(signals_path, symbol, candles)
        elif strategy_type == "signals_csv":
            raise SimulationError(f"instruments.{symbol}.signals is required for signals_csv strategy")
        instruments[symbol] = Instrument(
            symbol=symbol, currency=instrument_currency, candles_path=candles_path,
            candles=candles, favorite=favorite,
            signals_path=signals_path, signals=signals,
            isin=identity["isin"], exchange_id=identity["exchange_id"],
            ticker=identity["ticker"], name=identity["name"],
            asset_type=identity["asset_type"], data_symbol=identity["data_symbol"],
        )
        candle_bytes = candles_path.read_bytes()
        candle_hash = hashlib.sha256(candle_bytes).hexdigest()
        source: dict[str, Any] = {
            "symbol": symbol,
            "currency": instrument_currency,
            "file": candles_path.relative_to(root).as_posix(),
            "sha256": candle_hash,
            "rows": len(candles),
            "first_timestamp": candles[0].timestamp,
            "last_timestamp": candles[-1].timestamp,
            "price_basis": "local OHLCV; provider/adjustment basis not asserted",
        }
        digest_input = {"symbol": symbol, "candles_sha256": candle_hash}
        digest_inputs.append(digest_input)
        metadata_path = candles_path.with_suffix(".metadata.json")
        if metadata_path.is_file():
            try:
                metadata_bytes = metadata_path.read_bytes()
                metadata = json.loads(metadata_bytes.decode("utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                raise SimulationError(f"invalid data provenance sidecar for {symbol}") from None
            if not isinstance(metadata, dict) or metadata.get("sha256") != candle_hash:
                raise SimulationError(f"data provenance hash does not match CSV for {symbol}")
            if "interval" in metadata and (
                not isinstance(metadata["interval"], str) or not metadata["interval"].strip()
            ):
                raise SimulationError(f"invalid interval in data provenance sidecar for {symbol}")
            data_currency = metadata.get("currency")
            if data_currency is not None and data_currency != instrument_currency:
                raise SimulationError(
                    f"{symbol} scenario currency {instrument_currency} does not match fetched data currency "
                    f"{data_currency}"
                )
            source["provider"] = metadata.get("provider", "unknown")
            source["price_basis"] = metadata.get("price_basis", source["price_basis"])
            source["data_metadata"] = metadata
            digest_input["metadata_sha256"] = hashlib.sha256(metadata_bytes).hexdigest()
        sources.append(source)
        if signals_path is not None:
            signals_hash = hashlib.sha256(signals_path.read_bytes()).hexdigest()
            digest_input["signals_sha256"] = signals_hash
            source["signals_sha256"] = signals_hash

    unknown_positions = set(initial_positions) - set(instruments)
    if unknown_positions:
        raise SimulationError(f"initial positions lack instrument candle data: {', '.join(sorted(unknown_positions))}")
    unknown_prices = set(initial_prices) - set(instruments)
    if unknown_prices:
        raise SimulationError(f"initial price lacks instrument data: {', '.join(sorted(unknown_prices))}")

    if decisions_sha256 is not None:
        digest_inputs.append({"decision_log_sha256": decisions_sha256})
    canonical = json.dumps(
        {"config": config, "data": digest_inputs}, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    fingerprint = hashlib.sha256(canonical).hexdigest()
    return Scenario(
        path=path, name=name.strip(), currency=currency, initial_cash=initial_cash,
        initial_positions=initial_positions, initial_prices=initial_prices,
        instruments=instruments, strategy=strategy, fill_model=fill_model, faults=faults,
        decision_context=decision_context,
        fingerprint=fingerprint, data_sources=tuple(sources), research=research,
    )


def validate_scenario(scenario_path: str | Path) -> dict[str, Any]:
    """Load and validate all scenario files without starting a simulation."""
    scenario = load_scenario(scenario_path)
    return {
        "valid": True,
        "scenario": scenario.name,
        "fingerprint": scenario.fingerprint,
        "currency": scenario.currency,
        "initial_cash": float(scenario.initial_cash),
        "research_items": len(scenario.research),
        "instruments": [
            {"symbol": source["symbol"], "currency": source["currency"],
             "favorite": scenario.instruments[source["symbol"]].favorite,
             "rows": source["rows"], "first_timestamp": source["first_timestamp"],
             "last_timestamp": source["last_timestamp"], "sha256": source["sha256"]}
            for source in scenario.data_sources
        ],
    }
