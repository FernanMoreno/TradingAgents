"""Deterministic article identity and source independence metadata."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from tradingagents.evidence.source_tiers import source_tier
from tradingagents.research.models import ResearchItem

_TRACKING_KEYS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source"}
_GENERIC_AGGREGATORS = {"unknown", "yahoo", "yahoo finance", "alpha vantage", "scenario fixtures"}
_TRUSTED_DOMAINS = {
    "apnews.com": "associated press",
    "bloomberg.com": "bloomberg",
    "businessinsider.com": "business insider",
    "cnbc.com": "cnbc",
    "economist.com": "the economist",
    "finance.yahoo.com": "yahoo finance",
    "forbes.com": "forbes",
    "fortune.com": "fortune",
    "ft.com": "financial times",
    "marketwatch.com": "marketwatch",
    "nytimes.com": "new york times",
    "reuters.com": "reuters",
    "sec.gov": "sec",
    "wsj.com": "wall street journal",
}
_PUBLISHER_ALIASES = {
    "ap": "associated press",
    "ap news": "associated press",
    "bloomberg news": "bloomberg",
    "ft": "financial times",
    "reuters news": "reuters",
    "the wall street journal": "wall street journal",
    "wsj": "wall street journal",
}


def _digest(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _canonical_url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        host = parsed.hostname.lower().removeprefix("www.")
        port = parsed.port
        netloc = host if port is None or (parsed.scheme.lower(), port) in {
            ("http", 80), ("https", 443),
        } else f"{host}:{port}"
        query = urlencode(sorted(
            (key, val) for key, val in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_KEYS
        ))
        path = parsed.path.rstrip("/") or "/"
        return urlunsplit((parsed.scheme.lower(), netloc, path, query, ""))
    except ValueError:
        return None


def _title(value: object) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _title_of(item: ResearchItem) -> str:
    return _title(item.content.get("title") or item.content.get("label"))


def _source_id(item: ResearchItem) -> str | None:
    url = _canonical_url(item.source_url)
    if url:
        return _digest({"url": url})
    title = _title_of(item)
    publication = item.published_at.isoformat() if item.published_at else None
    if not title and not item.content:
        return None
    return _digest({
        "publisher": _publisher_name(item.source_name),
        "title": title,
        "published_at": publication,
        "instrument_isin": item.instrument_isin,
        "exchange_id": item.exchange_id,
        "content": item.content if not title else None,
    })


def _host(url: str | None) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().removeprefix("www.") if url else ""
    except ValueError:
        return ""


def _publisher_name(value: str) -> str:
    name = " ".join(re.findall(r"[a-z0-9]+", value.casefold()))
    return _PUBLISHER_ALIASES.get(name, name)


def _publisher_identity(item: ResearchItem) -> tuple[str | None, int]:
    name = _publisher_name(item.source_name)
    host = _host(item.source_url)
    # Yahoo Finance often hosts copies from another outlet. Its hostname alone
    # does not identify an independent publisher.
    if host == "finance.yahoo.com" and name in _GENERIC_AGGREGATORS:
        return None, 3
    tier = source_tier(item.source_name, item.source_url or "")
    if name in _GENERIC_AGGREGATORS:
        domain_name = next(
            (publisher for domain, publisher in _TRUSTED_DOMAINS.items()
             if host == domain or host.endswith("." + domain)),
            None,
        )
        if domain_name is None or domain_name == "yahoo finance":
            return None, 3
        name = domain_name
    if tier > 2:
        return None, tier
    return name or None, tier


def enrich_research_provenance(items: list[ResearchItem]) -> list[ResearchItem]:
    """Attach stable article IDs and listing-scoped source counts.

    Counts describe distinct trusted publishers for one exact title, publication
    date, ISIN, and exchange. They do not verify an event or infer its direction.
    """
    prepared = []
    for item in items:
        title = _title_of(item)
        publisher, tier = _publisher_identity(item)
        published_date = item.published_at.date().isoformat() if item.published_at else None
        group_id = None
        if (
            title and published_date and item.instrument_isin and item.exchange_id
            and item.kind == "news"
        ):
            group_id = _digest({
                "title": title,
                "published_date": published_date,
                "instrument_isin": item.instrument_isin,
                "exchange_id": item.exchange_id,
            })
        source_id = _source_id(item)
        prepared.append((item, source_id, group_id, publisher, tier))

    publishers_by_group: dict[str, set[str]] = defaultdict(set)
    source_ids_by_group: dict[str, set[str]] = defaultdict(set)
    for _item, source_id, group_id, publisher, tier in prepared:
        if group_id is not None:
            if publisher is not None and tier <= 2:
                publishers_by_group[group_id].add(publisher)
            if source_id is not None:
                source_ids_by_group[group_id].add(source_id)

    enriched = []
    for item, source_id, group_id, _publisher, tier in prepared:
        group_sources = source_ids_by_group.get(group_id, set()) if group_id else set()
        enriched.append(item.model_copy(update={
            "source_id": source_id,
            "duplicate_group_id": group_id,
            "duplicate_source_ids": sorted(group_sources - {source_id}) if source_id else sorted(group_sources),
            "source_tier": tier,
            "independent_source_count": (
                len(publishers_by_group[group_id]) if group_id is not None else None
            ),
            "event_verification": "unverified" if group_id is not None else "unknown",
        }))
    return enriched


def unique_source_items(items: list[ResearchItem]) -> list[ResearchItem]:
    """Keep first copy of each stable source identity, preserving syndications."""
    seen: set[str] = set()
    result = []
    for item in items:
        if item.source_id is not None and item.source_id in seen:
            continue
        if item.source_id is not None:
            seen.add(item.source_id)
        result.append(item)
    return result


__all__ = ["enrich_research_provenance", "unique_source_items"]
