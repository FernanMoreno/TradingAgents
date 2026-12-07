"""Disk cache for vendor answers that expire on a per-type schedule.

Each data type is cached for as long as it stays true: a company profile moves
with the price, insider filings arrive through the day, statements change once
a quarter. The caller passes the TTL. JSON and CSV only, so reading a cache file
never executes code. Empty answers are not stored, a corrupt file is a miss and
writes are atomic. ``fundamentals_cache`` (``TRADINGAGENTS_FUNDAMENTALS_CACHE``)
turns the cache off entirely.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd

from .config import get_config


def _now() -> float:
    return time.time()


def _enabled(switch: str) -> bool:
    return bool(get_config().get(switch, True))


def _path(namespace: str, key: tuple, suffix: str) -> Path:
    digest = hashlib.sha1(repr(key).encode("utf-8")).hexdigest()[:16]
    return Path(get_config()["data_cache_dir"]) / namespace / f"{digest}.{suffix}"


def _fresh(path: Path, ttl: float) -> bool:
    try:
        return _now() - path.stat().st_mtime < ttl
    except OSError:
        return False


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(text)
        os.replace(temp, path)
        stamp = _now()
        os.utime(path, (stamp, stamp))
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def cached_json(namespace: str, key: tuple, compute: Callable[[], Any], ttl: float,
                keep: Callable[[Any], bool] = bool, switch: str = "fundamentals_cache") -> Any:
    """``compute()`` at most once per ``ttl`` seconds and ``key``; only ``keep`` results are stored.

    ``switch`` names the config key that enables this cache family.
    """
    if not _enabled(switch):
        return compute()
    path = _path(namespace, key, "json")
    if _fresh(path, ttl):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            pass  # a truncated file is a miss
    value = compute()
    if keep(value):
        _write(path, json.dumps(value, default=str))
    return value


def cached_frame(namespace: str, key: tuple, compute: Callable[[], pd.DataFrame | None], ttl: float,
                 *, date_columns: bool = False, parse_dates: list[str] | None = None,
                 switch: str = "fundamentals_cache") -> pd.DataFrame | None:
    """A DataFrame computed at most once per ``ttl`` seconds and ``key``, cached as CSV.

    ``date_columns`` restores column labels as timestamps (financial statements
    are keyed by period end); ``parse_dates`` restores date-valued columns.
    Empty or missing frames are not stored.
    """
    if not _enabled(switch):
        return compute()
    path = _path(namespace, key, "csv")
    if _fresh(path, ttl):
        try:
            frame = pd.read_csv(path, index_col=0, parse_dates=parse_dates or False)
            if date_columns:
                frame.columns = pd.to_datetime(frame.columns)
            return frame
        except (ValueError, pd.errors.ParserError):
            pass
    frame = compute()
    if frame is not None and not frame.empty:
        _write(path, frame.to_csv())
    return frame
