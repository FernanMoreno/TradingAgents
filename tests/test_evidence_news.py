"""Structured news items for the evidence layer, window-filtered like the text path."""

from datetime import datetime, timezone

import pytest

import tradingagents.dataflows.yfinance_news as ynews


def _epoch(day):
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def _ticker_with(articles, monkeypatch):
    class FakeTicker:
        def __init__(self, *a, **k):
            pass

        def get_news(self, count=20):
            return articles

    monkeypatch.setattr(ynews.yf, "Ticker", FakeTicker)


ARTICLES = [
    {"title": "IN", "publisher": "Reuters", "link": "https://reuters.com/x", "summary": "s",
     "providerPublishTime": _epoch("2026-09-22")},
    {"title": "OUT", "publisher": "Blog", "link": "l", "providerPublishTime": _epoch("2026-08-01")},
]


@pytest.mark.unit
def test_fetch_news_items_returns_only_in_window_items(monkeypatch):
    _ticker_with(ARTICLES, monkeypatch)
    items = ynews.fetch_news_items("AAPL", "2026-09-18", "2026-09-25")
    assert [i.title for i in items] == ["IN"]
    assert items[0].publisher == "Reuters" and items[0].link == "https://reuters.com/x"


@pytest.mark.unit
def test_text_news_output_is_unchanged(monkeypatch):
    _ticker_with(ARTICLES, monkeypatch)
    out = ynews.get_news_yfinance("AAPL", "2026-09-18", "2026-09-25")
    assert "### IN (source: Reuters)" in out and "OUT" not in out
    assert "Link: https://reuters.com/x" in out


@pytest.mark.unit
def test_search_news_items_returns_deduplicated_dated_results(monkeypatch):
    monkeypatch.setattr(ynews, "_search_news", lambda query, limit: ARTICLES + ARTICLES[:1])

    items = ynews.search_news_items("earnings", "2026-09-18", "2026-09-25", limit=5)

    assert [item.title for item in items] == ["IN"]
    assert items[0].pub_date.date().isoformat() == "2026-09-22"


@pytest.mark.unit
def test_search_news_items_rejects_bad_window_and_unbounded_input(monkeypatch):
    monkeypatch.setattr(ynews, "_search_news", lambda *_args: [])

    with pytest.raises(ValueError, match="start date"):
        ynews.search_news_items("earnings", "2026-09-26", "2026-09-25")
    with pytest.raises(ValueError, match="query"):
        ynews.search_news_items("x" * 161, "2026-09-18", "2026-09-25")
