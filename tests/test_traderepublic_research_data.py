"""Research adapters keep source dates and exact Trade Republic identity."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from tradingagents.dataflows.errors import SanitizedProviderError
from tradingagents.dataflows.traderepublic_research import (
    AlphaVantageResearchProvider,
    SecEdgarResearchProvider,
    YahooFinanceResearchProvider,
)
from tradingagents.research.models import ResearchItem
from tradingagents.research.traderepublic import company_context, research_news

_IDENTITY = {
    "isin": "US0378331005",
    "exchange_id": "XNAS",
    "ticker": "AAPL",
    "name": "Apple Inc.",
    "currency": "USD",
    "data_symbol": "AAPL",
}


def test_yahoo_news_adapter_preserves_exact_listing_and_publication_time(monkeypatch):
    published = datetime(2026, 1, 7, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "tradingagents.dataflows.yfinance_news.fetch_news_items",
        lambda *_args, **_kwargs: [SimpleNamespace(
            title="Dated event", summary="Bounded summary", publisher="Publisher",
            link="https://example.test/story", pub_date=published,
        )],
    )

    items = YahooFinanceResearchProvider().instrument_news(
        _IDENTITY, "2026-01-01", "2026-01-08", 5
    )

    assert len(items) == 1
    assert items[0].instrument_isin == _IDENTITY["isin"]
    assert items[0].exchange_id == _IDENTITY["exchange_id"]
    assert items[0].published_at == published
    assert items[0].source_url == "https://example.test/story"


def test_alpha_vantage_adapter_parses_dated_news_into_research_items(monkeypatch):
    payload = {
        "feed": [{
            "title": "Earnings event", "url": "https://example.test/alpha",
            "time_published": "20260107T120000", "source": "Alpha Publisher",
            "summary": "Short event summary", "overall_sentiment_score": "0.25",
        }]
    }
    monkeypatch.setattr(
        "tradingagents.dataflows.alpha_vantage_news.get_news",
        lambda *_args: json.dumps(payload),
    )

    items = AlphaVantageResearchProvider().instrument_news(
        _IDENTITY, "2026-01-01", "2026-01-08", 5
    )

    assert items[0].provider == "alpha_vantage"
    assert items[0].published_at == datetime(2026, 1, 7, 12, tzinfo=timezone.utc)
    assert items[0].content["summary"] == "Short event summary"


def test_alpha_provider_error_does_not_expose_raw_key_or_payload(monkeypatch):
    def fail(*_args):
        raise RuntimeError("apikey=secret private response body")

    monkeypatch.setattr("tradingagents.dataflows.alpha_vantage_news.get_news", fail)

    with pytest.raises(SanitizedProviderError) as raised:
        AlphaVantageResearchProvider().instrument_news(
            _IDENTITY, "2026-01-01", "2026-01-08", 5
        )

    assert str(raised.value) == "alpha_vantage:request_failed"
    assert "secret" not in str(raised.value)
    assert "private" not in str(raised.value)


def test_sec_company_fact_items_use_filing_date_as_point_in_time_vintage(monkeypatch):
    facts = {
        "facts": {"us-gaap": {"RevenueFromContractWithCustomerExcludingAssessedTax": {
            "label": "Revenue", "units": {"USD": [{
                "end": "2025-09-27", "filed": "2025-11-01", "val": 100,
                "form": "10-K", "accn": "0000320193-25-000001",
            }]},
        }}}
    }
    monkeypatch.setattr("tradingagents.dataflows.sec_edgar.cik_for", lambda _ticker: "0000320193")
    monkeypatch.setattr("tradingagents.dataflows.sec_edgar._cached_json", lambda *_args, **_kwargs: facts)

    items = SecEdgarResearchProvider().company_context(
        _IDENTITY, "2025-11-15", 365
    )

    fact = next(item for item in items if item.kind == "company_fact")
    assert fact.vintage == "point_in_time"
    assert fact.published_at == datetime(2025, 11, 1, tzinfo=timezone.utc)
    assert fact.content["period_end"] == "2025-09-27"


def test_sec_company_facts_exclude_filings_after_requested_as_of(monkeypatch):
    facts = {
        "facts": {"us-gaap": {"RevenueFromContractWithCustomerExcludingAssessedTax": {
            "label": "Revenue", "units": {"USD": [
                {"end": "2025-09-27", "filed": "2025-11-01", "val": 100,
                 "form": "10-K", "accn": "0000320193-25-000001"},
                {"end": "2025-09-27", "filed": "2025-11-20", "val": 120,
                 "form": "10-K/A", "accn": "0000320193-25-000002"},
            ]},
        }}}
    }
    monkeypatch.setattr("tradingagents.dataflows.sec_edgar.cik_for", lambda _ticker: "0000320193")
    monkeypatch.setattr("tradingagents.dataflows.sec_edgar._cached_json", lambda *_args, **_kwargs: facts)

    items = SecEdgarResearchProvider().company_context(_IDENTITY, "2025-11-15", 365)

    fact = next(item for item in items if item.kind == "company_fact")
    assert fact.content["value"] == 100
    assert fact.published_at == datetime(2025, 11, 1, tzinfo=timezone.utc)


def test_company_context_withholds_undated_alpha_statements_for_historical_as_of(monkeypatch):
    from tradingagents.dataflows.traderepublic_research import AlphaVantageResearchProvider

    monkeypatch.setattr(
        "tradingagents.dataflows.alpha_vantage_fundamentals.get_fundamentals",
        lambda *_args, **_kwargs: json.dumps({"Name": "Apple"}),
    )
    for method in ("get_balance_sheet", "get_income_statement", "get_cashflow"):
        monkeypatch.setattr(
            f"tradingagents.dataflows.alpha_vantage_fundamentals.{method}",
            lambda *_args, **_kwargs: json.dumps({"annualReports": [{"fiscalDateEnding": "2025-09-27"}]}),
        )

    result = company_context(
        identity=_IDENTITY,
        as_of="2025-11-15",
        providers=[AlphaVantageResearchProvider()],
    )

    assert result["fundamentals"]["items"] == []
    assert result["profile"]["status"] == "withheld_current_only"
    assert {gap["reason"] for gap in result["coverage_gaps"]} == {
        "current_only", "missing_source_timestamp",
    }


def test_research_news_preserves_partial_provider_coverage_without_leaking_errors():
    now = datetime.now(timezone.utc)
    item = ResearchItem(
        instrument_isin=_IDENTITY["isin"], exchange_id=_IDENTITY["exchange_id"],
        provider="fixture", source_name="Fixture Publisher", source_url="https://example.test/news",
        retrieved_at=now, published_at=now - __import__("datetime").timedelta(days=1),
        kind="news", content={"title": "Dated item", "summary": "Short"},
        vintage="point_in_time", status="available",
    )

    class GoodProvider:
        name = "fixture"

        def search_news(self, *_args):
            return [item]

        def instrument_news(self, *_args):
            return [item]

        def company_context(self, *_args):
            return []

    class BrokenProvider(GoodProvider):
        name = "alpha_vantage"

        def search_news(self, *_args):
            raise SanitizedProviderError(self.name, "rate_limited", raw="apikey=secret")

    result = research_news(
        query="Apple", start_date=(now.date() - __import__("datetime").timedelta(days=7)).isoformat(),
        end_date=now.date().isoformat(), limit=5, providers=[GoodProvider(), BrokenProvider()],
    )

    assert result["status"] == "partial"
    assert result["items"][0]["provider"] == "fixture"
    assert result["items"][0]["published_at"]
    assert result["items"][0]["content_is_untrusted"] is True
    assert result["coverage_gaps"] == [{"provider": "alpha_vantage", "reason": "rate_limited"}]
    assert "secret" not in str(result)


def test_company_context_keeps_sec_facts_point_in_time_and_marks_current_only_gaps():
    published = datetime(2026, 1, 7, tzinfo=timezone.utc)
    sec_item = ResearchItem(
        instrument_isin=_IDENTITY["isin"], exchange_id=_IDENTITY["exchange_id"],
        provider="sec_edgar", source_name="SEC EDGAR", source_url="https://sec.example/fact",
        retrieved_at=datetime.now(timezone.utc), published_at=published, observed_at=published,
        kind="company_fact", content={"tag": "Revenue", "value": 100},
        vintage="point_in_time", status="available",
    )
    current_item = ResearchItem(
        instrument_isin=_IDENTITY["isin"], exchange_id=_IDENTITY["exchange_id"],
        provider="yahoo_finance", source_name="Yahoo profile", retrieved_at=datetime.now(timezone.utc),
        kind="fundamental", content={"summary": "Current profile"},
        vintage="current_snapshot", status="available",
    )

    class ContextProvider:
        name = "fixture"

        def search_news(self, *_args):
            return []

        def instrument_news(self, *_args):
            return []

        def company_context(self, *_args):
            return [sec_item, current_item]

    result = company_context(
        identity=_IDENTITY, as_of="2026-01-08", providers=[ContextProvider()]
    )

    assert result["company_facts"]["items"][0]["content"]["value"] == 100
    assert result["profile"]["status"] == "withheld_current_only"
    assert any(gap["reason"] == "current_only" for gap in result["coverage_gaps"])
