"""Normalize Yahoo, Alpha Vantage, and SEC results at the Trade Republic identity boundary."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from typing import Any

from tradingagents.dataflows.errors import (
    SanitizedProviderError,
    VendorNotConfiguredError,
    VendorRateLimitError,
)
from tradingagents.research.models import ResearchInstrument, ResearchItem
from tradingagents.research.normalization import normalize_timestamp

_MAX_NEWS = 20
_MAX_SUMMARY = 800


def _resolved_identity(raw: dict[str, Any]) -> tuple[ResearchInstrument, str]:
    identity = ResearchInstrument.model_validate(raw)
    symbol = identity.data_symbol or identity.ticker
    if not symbol:
        raise ValueError("resolved instrument has no supported research symbol")
    return identity, symbol


def _provider_call(provider: str, callback):
    try:
        return callback()
    except SanitizedProviderError:
        raise
    except VendorNotConfiguredError:
        raise SanitizedProviderError(provider, "not_configured") from None
    except VendorRateLimitError:
        raise SanitizedProviderError(provider, "rate_limited") from None
    except Exception:
        raise SanitizedProviderError(provider, "request_failed") from None


def _payload(value: Any, provider: str) -> dict[str, Any]:
    try:
        payload = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        raise SanitizedProviderError(provider, "invalid_response") from None
    if not isinstance(payload, dict):
        raise SanitizedProviderError(provider, "invalid_response")
    if any(key in payload for key in ("Error Message", "Note", "Information")):
        raise SanitizedProviderError(provider, "unavailable")
    return payload


def _requested_dates(start: str, end: str) -> tuple[date, date]:
    try:
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
    except (TypeError, ValueError):
        raise ValueError("research dates must be ISO dates") from None
    if start_date > end_date:
        raise ValueError("research start date must not be after end date")
    return start_date, end_date


def _item(
    *,
    identity: ResearchInstrument | None,
    provider: str,
    source_name: str,
    source_url: str | None,
    kind: str,
    content: dict[str, Any],
    published_at: datetime | str | None = None,
    observed_at: datetime | str | None = None,
    requested_from: date | None = None,
    requested_to: date | None = None,
    vintage: str = "unknown",
    status: str = "available",
) -> ResearchItem:
    return ResearchItem(
        instrument_isin=identity.isin if identity else None,
        exchange_id=identity.exchange_id if identity else None,
        provider=provider,
        source_name=source_name or provider,
        source_url=source_url,
        retrieved_at=datetime.now(timezone.utc),
        observed_at=normalize_timestamp(observed_at),
        published_at=normalize_timestamp(published_at),
        requested_from=requested_from,
        requested_to=requested_to,
        kind=kind,
        content=content,
        vintage=vintage,
        status=status,
    )


class YahooFinanceResearchProvider:
    name = "yahoo_finance"

    def search_news(self, query: str, start: str, end: str, limit: int) -> list[ResearchItem]:
        start_date, end_date = _requested_dates(start, end)
        if not query.strip() or len(query) > 160 or type(limit) is not int or not 1 <= limit <= _MAX_NEWS:
            raise ValueError("Yahoo research query or limit is invalid")

        def fetch():
            from tradingagents.dataflows.yfinance_news import search_news_items

            return search_news_items(query, start, end, limit=limit)

        raw_items = _provider_call(self.name, fetch)
        return [self._news_item(None, item, start_date, end_date) for item in raw_items[:limit]]

    def instrument_news(
        self, instrument: dict, start: str, end: str, limit: int
    ) -> list[ResearchItem]:
        identity, symbol = _resolved_identity(instrument)
        start_date, end_date = _requested_dates(start, end)
        if type(limit) is not int or not 1 <= limit <= _MAX_NEWS:
            raise ValueError("Yahoo research limit is invalid")

        def fetch():
            from tradingagents.dataflows.yfinance_news import fetch_news_items

            return fetch_news_items(symbol, start, end, limit=limit)

        raw_items = _provider_call(self.name, fetch)
        return [self._news_item(identity, item, start_date, end_date) for item in raw_items[:limit]]

    @staticmethod
    def _news_item(identity, item, start_date, end_date) -> ResearchItem:
        published_at = getattr(item, "pub_date", None)
        return _item(
            identity=identity,
            provider="yahoo_finance",
            source_name=(getattr(item, "publisher", None) or "Yahoo Finance")[:160],
            source_url=getattr(item, "link", None) or None,
            kind="news",
            content={
                "title": str(getattr(item, "title", ""))[:300],
                "summary": str(getattr(item, "summary", "") or "")[:_MAX_SUMMARY],
            },
            published_at=published_at,
            requested_from=start_date,
            requested_to=end_date,
            vintage="point_in_time" if published_at else "unknown",
            status="available" if published_at else "partial",
        )

    def company_context(self, instrument: dict, as_of: str, lookback_days: int) -> list[ResearchItem]:
        identity, symbol = _resolved_identity(instrument)
        cutoff = date.fromisoformat(as_of)
        if type(lookback_days) is not int or not 1 <= lookback_days <= 3650:
            raise ValueError("lookback_days must be between 1 and 3650")
        if cutoff < datetime.now(timezone.utc).date():
            return []

        def fetch():
            from tradingagents.dataflows.y_finance import get_fundamentals

            return get_fundamentals(symbol, curr_date=as_of)

        content = _provider_call(self.name, fetch)
        if not isinstance(content, str) or not content.strip():
            return []
        return [_item(
            identity=identity,
            provider=self.name,
            source_name="Yahoo Finance profile",
            source_url=None,
            kind="fundamental",
            content={"summary": content[:6000]},
            vintage="current_snapshot",
            status="available",
        )]


class AlphaVantageResearchProvider:
    name = "alpha_vantage"

    def search_news(self, query: str, start: str, end: str, limit: int) -> list[ResearchItem]:
        # Alpha Vantage has ticker/topic filters rather than reliable free-text search.
        if not query.strip():
            raise ValueError("research query must not be blank")
        return []

    def instrument_news(
        self, instrument: dict, start: str, end: str, limit: int
    ) -> list[ResearchItem]:
        identity, symbol = _resolved_identity(instrument)
        start_date, end_date = _requested_dates(start, end)
        if type(limit) is not int or not 1 <= limit <= _MAX_NEWS:
            raise ValueError("Alpha Vantage research limit is invalid")

        def fetch():
            from tradingagents.dataflows.alpha_vantage_news import get_news

            return get_news(symbol, start, end)

        feed = _payload(_provider_call(self.name, fetch), self.name).get("feed")
        if not isinstance(feed, list):
            raise SanitizedProviderError(self.name, "invalid_response")
        results = []
        for item in feed[:limit]:
            if not isinstance(item, dict):
                continue
            published = None
            raw_time = item.get("time_published")
            if isinstance(raw_time, str):
                try:
                    published = datetime.strptime(raw_time, "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
                except ValueError:
                    published = None
            results.append(_item(
                identity=identity,
                provider=self.name,
                source_name=str(item.get("source") or "Alpha Vantage")[:160],
                source_url=item.get("url") if isinstance(item.get("url"), str) else None,
                kind="news",
                content={
                    "title": str(item.get("title") or "")[:300],
                    "summary": str(item.get("summary") or "")[:_MAX_SUMMARY],
                    "sentiment_score": item.get("overall_sentiment_score"),
                    "sentiment_label": item.get("overall_sentiment_label"),
                },
                published_at=published,
                requested_from=start_date,
                requested_to=end_date,
                vintage="point_in_time" if published else "unknown",
                status="available" if published else "partial",
            ))
        return results

    def company_context(self, instrument: dict, as_of: str, lookback_days: int) -> list[ResearchItem]:
        identity, symbol = _resolved_identity(instrument)
        date.fromisoformat(as_of)
        if type(lookback_days) is not int or not 1 <= lookback_days <= 3650:
            raise ValueError("lookback_days must be between 1 and 3650")

        def fetch_overview():
            from tradingagents.dataflows.alpha_vantage_fundamentals import get_fundamentals

            return get_fundamentals(symbol, curr_date=as_of)

        items: list[ResearchItem] = []
        overview = _provider_call(self.name, fetch_overview)
        if isinstance(overview, str) and overview.strip() and "DATA_UNAVAILABLE" not in overview:
            try:
                content = json.loads(overview)
            except json.JSONDecodeError:
                content = {"summary": overview[:6000]}
            if isinstance(content, dict) and content:
                items.append(_item(
                    identity=identity,
                    provider=self.name,
                    source_name="Alpha Vantage company overview",
                    source_url=None,
                    kind="fundamental",
                    content={"data": content},
                    vintage="current_snapshot",
                ))

        for statement_name, method_name in (
            ("balance_sheet", "get_balance_sheet"),
            ("income_statement", "get_income_statement"),
            ("cashflow", "get_cashflow"),
        ):
            def fetch_statement(method_name=method_name):
                from tradingagents.dataflows import alpha_vantage_fundamentals as statements

                return getattr(statements, method_name)(symbol, curr_date=as_of)

            statement = _provider_call(self.name, fetch_statement)
            try:
                content = json.loads(statement) if isinstance(statement, str) else statement
            except (TypeError, json.JSONDecodeError):
                content = {"summary": str(statement)[:5000]}
            if isinstance(content, dict) and content:
                for key in ("annualReports", "quarterlyReports"):
                    if isinstance(content.get(key), list):
                        content[key] = content[key][:20]
                items.append(_item(
                    identity=identity,
                    provider=self.name,
                    source_name=f"Alpha Vantage {statement_name}",
                    source_url=None,
                    kind="fundamental",
                    content={
                        "statement": statement_name,
                        "data": content,
                        "publication_date": "unavailable; not inferred from fiscal period end",
                    },
                    vintage="unknown",
                    status="partial",
                ))
        return items


class SecEdgarResearchProvider:
    name = "sec_edgar"

    def search_news(self, query: str, start: str, end: str, limit: int) -> list[ResearchItem]:
        del query, start, end, limit
        return []

    def instrument_news(
        self, instrument: dict, start: str, end: str, limit: int
    ) -> list[ResearchItem]:
        identity, _symbol = _resolved_identity(instrument)
        start_date, end_date = _requested_dates(start, end)

        def fetch():
            from tradingagents.dataflows.sec_edgar import fetch_8k_items

            return fetch_8k_items(identity.ticker or identity.data_symbol or identity.isin, start, end)

        raw_items = _provider_call(self.name, fetch)
        return [YahooFinanceResearchProvider._news_item(identity, item, start_date, end_date).model_copy(
            update={"provider": self.name, "source_name": "SEC EDGAR", "kind": "filing"}
        ) for item in raw_items[:_MAX_NEWS]]

    def company_context(self, instrument: dict, as_of: str, lookback_days: int) -> list[ResearchItem]:
        identity, _symbol = _resolved_identity(instrument)
        cutoff = date.fromisoformat(as_of)
        if type(lookback_days) is not int or not 1 <= lookback_days <= 3650:
            raise ValueError("lookback_days must be between 1 and 3650")
        start = (cutoff - timedelta(days=lookback_days)).isoformat()

        def fetch():
            from tradingagents.dataflows.sec_edgar import fetch_company_facts

            return fetch_company_facts(identity.ticker or identity.data_symbol or identity.isin, as_of, start)

        facts = _provider_call(self.name, fetch)
        items = []
        for fact in facts[:100]:
            filed = datetime.combine(date.fromisoformat(fact["filed"]), datetime.min.time(), timezone.utc)
            accession = str(fact.get("accession") or "").replace("-", "")
            source_url = (
                f"https://www.sec.gov/Archives/edgar/data/{int(fact['cik'])}/{accession}/"
                if accession and str(fact.get("cik", "")).isdigit() else None
            )
            items.append(_item(
                identity=identity,
                provider=self.name,
                source_name="SEC EDGAR company facts",
                source_url=source_url,
                kind="company_fact",
                content={key: fact[key] for key in (
                    "tag", "label", "value", "unit", "period_end", "form", "accession",
                ) if key in fact},
                published_at=filed,
                observed_at=filed,
                requested_from=date.fromisoformat(start),
                requested_to=cutoff,
                vintage="point_in_time",
            ))
        return items


__all__ = [
    "AlphaVantageResearchProvider", "SecEdgarResearchProvider",
    "YahooFinanceResearchProvider",
]
