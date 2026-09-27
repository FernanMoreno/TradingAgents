"""Disk cache that serves a vendor answer for the rest of the local day.

For data that changes at most daily (company profile, financial statements,
insider filings). JSON and CSV only, so reading a cache file never executes
code. Empty answers are not stored, a corrupt file is a miss, writes are atomic
and older days are pruned from the namespace.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from .config import get_config


def _today() -> str:
    return date.today().isoformat()


def _path(namespace: str, key: tuple, suffix: str) -> Path:
    digest = hashlib.sha1(repr(key).encode("utf-8")).hexdigest()[:16]
    return Path(get_config()["data_cache_dir"]) / namespace / f"{_today()}-{digest}.{suffix}"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    for old in path.parent.glob(f"*.{path.suffix.lstrip('.')}"):
        if not old.name.startswith(_today()):
            old.unlink(missing_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def daily_json(namespace: str, key: tuple, compute: Callable[[], Any],
               keep: Callable[[Any], bool] = bool) -> Any:
    """``compute()`` once per day and ``key``; only results passing ``keep`` are stored."""
    path = _path(namespace, key, "json")
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            pass  # a truncated file is a miss
    value = compute()
    if keep(value):
        _write(path, json.dumps(value, default=str))
    return value


def daily_frame(namespace: str, key: tuple, compute: Callable[[], pd.DataFrame | None],
                *, date_columns: bool = False, parse_dates: list[str] | None = None
                ) -> pd.DataFrame | None:
    """A DataFrame computed once per day and ``key``, cached as CSV.

    ``date_columns`` restores column labels as timestamps (financial statements
    are keyed by period end); ``parse_dates`` restores date-valued columns.
    Empty or missing frames are not stored.
    """
    path = _path(namespace, key, "csv")
    if path.exists():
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
