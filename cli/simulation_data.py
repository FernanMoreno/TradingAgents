"""Explicit historical-data download adapter; never imported by the replay engine."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from tradingagents.simulation.scenario import SimulationError

_SYMBOL = re.compile(r"^[A-Za-z0-9.^=-]{1,32}$")
_INTERVALS = {"1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h", "1d", "5d", "1wk", "1mo", "3mo"}
_COLUMNS = ("Open", "High", "Low", "Close", "Volume")


def _download_yahoo(*, symbol: str, start: str, end: str, interval: str, auto_adjust: bool):
    """Import the network library only when the explicit fetch command is used."""
    try:
        import yfinance as yf
    except ImportError as exc:
        raise SimulationError("historical download requires yfinance; install the project dependencies") from exc
    return yf.download(
        tickers=symbol,
        start=start,
        end=end,
        interval=interval,
        auto_adjust=auto_adjust,
        actions=False,
        progress=False,
        threads=False,
        group_by="column",
        multi_level_index=False,
    )


def _column_name(columns, requested: str):
    for column in columns:
        parts = column if isinstance(column, tuple) else (column,)
        if any(str(part).strip().lower() == requested.lower() for part in parts):
            return column
    return None


def _row_value(row, column):
    if column is None:
        return None
    return row[column]


def _finite_number(value: Any, where: str) -> float:
    if value is None:
        raise ValueError(f"missing {where}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"invalid {where}") from None
    if not math.isfinite(number):
        raise ValueError(f"non-finite {where}")
    return number


def _timestamp_for_index(index_value: Any) -> str:
    if hasattr(index_value, "to_pydatetime"):
        index_value = index_value.to_pydatetime()
    if isinstance(index_value, date) and not isinstance(index_value, datetime):
        return index_value.isoformat()
    if not isinstance(index_value, datetime):
        try:
            index_value = datetime.fromisoformat(str(index_value).replace("Z", "+00:00"))
        except ValueError:
            raise SimulationError(f"provider returned an invalid timestamp: {index_value!r}") from None
    if index_value.tzinfo is None:
        index_value = index_value.replace(tzinfo=timezone.utc)
    return index_value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def fetch_history(
    symbols: list[str],
    *,
    start: str,
    end: str,
    interval: str = "1d",
    currency: str,
    output_dir: str | Path,
    downloader: Callable[..., Any] | None = None,
) -> dict[str, Path]:
    """Fetch adjusted Yahoo OHLCV and persist immutable CSV plus provenance.

    This function is called by ``sim fetch`` only. The replay engine never calls it.
    ``end`` follows yfinance's exclusive end-date convention.
    """
    try:
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
    except (TypeError, ValueError):
        raise SimulationError("start and end must be dates in YYYY-MM-DD format") from None
    if start_date >= end_date:
        raise SimulationError("start must be earlier than end")
    if interval not in _INTERVALS:
        raise SimulationError(f"unsupported interval: {interval}")
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise SimulationError("currency must be a three-letter uppercase code")
    normalized_symbols = []
    for raw_symbol in symbols:
        symbol = str(raw_symbol).strip().upper()
        if not _SYMBOL.fullmatch(symbol):
            raise SimulationError(f"invalid symbol: {raw_symbol!r}")
        if symbol not in normalized_symbols:
            normalized_symbols.append(symbol)
    if not normalized_symbols:
        raise SimulationError("provide at least one symbol")

    target_root = Path(output_dir).expanduser().resolve()
    fetch = downloader or _download_yahoo
    saved: dict[str, Path] = {}
    for symbol in normalized_symbols:
        try:
            frame = fetch(symbol=symbol, start=start, end=end, interval=interval, auto_adjust=True)
        except SimulationError:
            raise
        except Exception as exc:
            raise SimulationError(f"historical download failed for {symbol}: {exc}") from None
        if frame is None or getattr(frame, "empty", False):
            raise SimulationError(f"provider returned no candles for {symbol}")
        columns = getattr(frame, "columns", ())
        column_map = {name: _column_name(columns, name) for name in _COLUMNS}
        missing = [name for name, actual in column_map.items() if actual is None]
        if missing:
            raise SimulationError(f"provider data for {symbol} is missing: {', '.join(missing)}")

        rows: list[tuple[str, float, float, float, float, int]] = []
        rejected_invalid_ohlc_rows: list[str] = []
        try:
            for index_value, row in frame.iterrows():
                try:
                    values = {
                        name: _finite_number(_row_value(row, column_map[name]), name)
                        for name in _COLUMNS
                    }
                except ValueError:
                    # yfinance may return NaN rows around exchange holidays or query edges.
                    continue
                if values["Volume"] < 0 or values["Volume"] != int(values["Volume"]):
                    raise SimulationError(f"provider returned invalid volume for {symbol}")
                timestamp = _timestamp_for_index(index_value)
                if (values["High"] < max(values["Open"], values["Low"], values["Close"])
                        or values["Low"] > min(values["Open"], values["High"], values["Close"])):
                    rejected_invalid_ohlc_rows.append(timestamp)
                    continue
                rows.append((timestamp, values["Open"], values["High"], values["Low"],
                             values["Close"], int(values["Volume"])))
        except SimulationError:
            raise
        except Exception as exc:
            raise SimulationError(f"cannot normalize provider data for {symbol}: {exc}") from None
        if not rows:
            raise SimulationError(f"provider returned no complete OHLCV rows for {symbol}")
        for previous, current in zip(rows, rows[1:], strict=False):
            if current[0] <= previous[0]:
                raise SimulationError(f"provider timestamps for {symbol} are duplicated or out of order")

        target_root.mkdir(parents=True, exist_ok=True)
        filename = f"{symbol}_{interval}_{start}_{end}.csv"
        csv_path = target_root / filename
        metadata_path = csv_path.with_suffix(".metadata.json")
        if csv_path.exists() or metadata_path.exists():
            raise SimulationError(f"refusing to overwrite historical data: {csv_path}")
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(("timestamp", "open", "high", "low", "close", "volume"))
            writer.writerows(rows)
        csv_hash = hashlib.sha256(csv_path.read_bytes()).hexdigest()
        metadata = {
            "provider": "yfinance",
            "symbol": symbol,
            "currency": currency,
            "start": start,
            "end_exclusive": end,
            "interval": interval,
            "auto_adjust": True,
            "price_basis": "Yahoo Finance adjusted OHLC (yfinance auto_adjust=true)",
            "fetched_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "rows": len(rows),
            "first_timestamp": rows[0][0],
            "last_timestamp": rows[-1][0],
            "rejected_invalid_ohlc_rows": rejected_invalid_ohlc_rows,
            "sha256": csv_hash,
        }
        metadata_path.write_text(
            json.dumps(metadata, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        saved[symbol] = csv_path
    return saved
