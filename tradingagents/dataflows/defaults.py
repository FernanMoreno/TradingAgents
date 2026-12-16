"""Deterministic defaults for provider-backed research data."""

from __future__ import annotations

import os
from pathlib import Path

_TRADINGAGENTS_HOME = Path.home() / ".tradingagents"


def _environment_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    value = raw.strip().lower()
    if value in {"true", "1", "yes", "on"}:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"Invalid value for {name}: expected a boolean")


def _social_retry_wait() -> float | None:
    raw = os.environ.get("TRADINGAGENTS_SOCIAL_MAX_RETRY_WAIT")
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except ValueError:
        raise ValueError("Invalid value for TRADINGAGENTS_SOCIAL_MAX_RETRY_WAIT") from None
    if value <= 0:
        raise ValueError("TRADINGAGENTS_SOCIAL_MAX_RETRY_WAIT must be positive")
    return value


DATAFLOW_DEFAULTS = {
    "data_cache_dir": os.environ.get(
        "TRADINGAGENTS_CACHE_DIR", str(_TRADINGAGENTS_HOME / "cache"),
    ),
    "social_max_retry_wait": _social_retry_wait(),
    "fundamentals_cache": _environment_bool("TRADINGAGENTS_FUNDAMENTALS_CACHE", True),
    "macro_cache": _environment_bool("TRADINGAGENTS_MACRO_CACHE", True),
    "news_article_limit": 20,
    "global_news_article_limit": 10,
    "global_news_lookback_days": 7,
    "global_news_queries": [
        "Federal Reserve interest rates inflation",
        "S&P 500 earnings GDP economic outlook",
        "geopolitical risk trade war sanctions",
        "ECB Bank of England BOJ central bank policy",
        "oil commodities supply chain energy",
    ],
    "data_vendors": {
        "core_stock_apis": "yfinance",
        "technical_indicators": "yfinance",
        "fundamental_data": "yfinance",
        "news_data": "yfinance",
        "macro_data": "fred",
        "prediction_markets": "polymarket",
    },
    "tool_vendors": {},
}
