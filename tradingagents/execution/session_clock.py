"""Exchange-local session keys derived from UTC instants."""

from __future__ import annotations

import math
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def session_date(at: float, timezone_name: str) -> str:
    """Return the civil session date in a named exchange timezone."""
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        raise ValueError("session timestamp must be finite")
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise ValueError("session timezone is required")
    try:
        timezone = ZoneInfo(timezone_name)
        return datetime.fromtimestamp(float(at), timezone).date().isoformat()
    except (ZoneInfoNotFoundError, OverflowError, OSError, ValueError) as exc:
        raise ValueError("session timezone or timestamp is invalid") from exc
