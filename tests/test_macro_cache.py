"""Macro and global data shared across tickers, with per-type expiry (spec 024)."""

from datetime import datetime, timezone

import pytest

from tradingagents.dataflows import daily_cache, fred, polymarket, yfinance_news
from tradingagents.dataflows.config import get_config, run_config

SECRET = "fred-key-0123456789"


@pytest.fixture()
def clock(monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(daily_cache, "_now", lambda: now[0])
    return now


class _Response:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status
        self.text = str(payload)

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


# --- FRED -----------------------------------------------------------------------------------------


@pytest.mark.unit
def test_fred_requests_are_shared_for_six_hours_and_keep_the_key_out(clock, monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", SECRET)
    calls = []
    monkeypatch.setattr(fred, "get_scrubbed",
                        lambda url, params, **k: calls.append(params) or _Response({"observations": [1]}))
    for _ in range(2):
        assert fred._request("series/observations", {"series_id": "CPIAUCSL"}) == {"observations": [1]}
    assert len(calls) == 1
    clock[0] += 6 * 3600 + 1
    fred._request("series/observations", {"series_id": "CPIAUCSL"})
    assert len(calls) == 2
    cache_dir = get_config()["data_cache_dir"]
    import pathlib
    for f in pathlib.Path(cache_dir).rglob("*"):
        assert SECRET not in f.name and (f.is_dir() or SECRET not in f.read_text(encoding="utf-8"))


@pytest.mark.unit
def test_fred_errors_are_not_cached(clock, monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", SECRET)
    calls = []

    def flaky(url, params, **k):
        calls.append(1)
        return _Response({"error_message": "bad"}, status=400) if len(calls) == 1 else _Response({"ok": 1})

    monkeypatch.setattr(fred, "get_scrubbed", flaky)
    with pytest.raises(ValueError):
        fred._request("series/observations", {"series_id": "X"})
    assert fred._request("series/observations", {"series_id": "X"}) == {"ok": 1}


# --- Polymarket --------------------------------------------------------------------------------


@pytest.mark.unit
def test_polymarket_is_shared_for_fifteen_minutes(clock, monkeypatch):
    calls = []
    monkeypatch.setattr(polymarket.requests, "get",
                        lambda url, params, timeout: calls.append(params) or _Response([{"id": 1}]))
    polymarket._request("markets", {"q": "fed"})
    clock[0] += 899
    polymarket._request("markets", {"q": "fed"})
    assert len(calls) == 1
    clock[0] += 2
    polymarket._request("markets", {"q": "fed"})
    assert len(calls) == 2


# --- global news --------------------------------------------------------------------------------


def _article(title, day):
    return {"content": {"title": title, "summary": "s", "provider": {"displayName": "Reuters"},
                        "canonicalUrl": {"url": f"https://www.reuters.com/{title}"},
                        "pubDate": datetime(2026, 9, day, 12, tzinfo=timezone.utc).isoformat()}}


@pytest.fixture()
def searches(monkeypatch):
    calls = []

    class Search:
        def __init__(self, query, news_count, enable_fuzzy_query):
            calls.append(query)
            self.news = [_article(f"{query}-late", 25), _article(f"{query}-early", 2)]

    monkeypatch.setattr(yfinance_news.yf, "Search", Search)
    return calls


@pytest.mark.unit
def test_global_news_paths_share_one_search_per_query(clock, searches):
    queries = get_config()["global_news_queries"]
    items = yfinance_news.fetch_global_news_items("2026-09-26", look_back_days=7, limit=20)
    text = yfinance_news.get_global_news_yfinance("2026-09-26", look_back_days=7, limit=20)
    assert searches == list(queries)
    assert all("late" in i.title for i in items)
    assert "early" not in text
    clock[0] += 901
    yfinance_news.fetch_global_news_items("2026-09-26", look_back_days=7, limit=20)
    assert len(searches) == 2 * len(queries)


# --- off switch --------------------------------------------------------------------------------


@pytest.mark.unit
def test_macro_cache_off_always_fetches(clock, monkeypatch, searches):
    calls = []
    monkeypatch.setattr(polymarket.requests, "get",
                        lambda url, params, timeout: calls.append(1) or _Response([{"id": 1}]))
    with run_config({"macro_cache": False}):
        polymarket._request("markets", {"q": "fed"})
        polymarket._request("markets", {"q": "fed"})
        yfinance_news.fetch_global_news_items("2026-09-26", look_back_days=7, limit=20)
        yfinance_news.fetch_global_news_items("2026-09-26", look_back_days=7, limit=20)
    assert len(calls) == 2
    assert len(searches) == 2 * len(get_config()["global_news_queries"])


@pytest.mark.unit
def test_macro_cache_env_var(monkeypatch):
    import importlib

    from tradingagents import default_config

    assert default_config.DEFAULT_CONFIG["macro_cache"] is True
    monkeypatch.setenv("TRADINGAGENTS_MACRO_CACHE", "off")
    try:
        assert importlib.reload(default_config).DEFAULT_CONFIG["macro_cache"] is False
    finally:
        monkeypatch.delenv("TRADINGAGENTS_MACRO_CACHE")
        importlib.reload(default_config)
