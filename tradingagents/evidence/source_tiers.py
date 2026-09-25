"""Source tiers by publisher name or link domain.

Tier 1: regulator filings and company wire releases (the issuer speaking).
Tier 2: established financial and general news outlets.
Tier 3: everything else, including blogs, forums and social media.
"""

from __future__ import annotations

from urllib.parse import urlparse

_TIER1_PUBLISHERS = ("business wire", "businesswire", "pr newswire", "prnewswire",
                     "globenewswire", "globe newswire", "accesswire", "sec", "u.s. securities")
_TIER1_DOMAINS = ("sec.gov", "businesswire.com", "prnewswire.com", "globenewswire.com",
                  "accesswire.com")
_TIER2_PUBLISHERS = ("reuters", "bloomberg", "associated press", "ap news", "wall street journal",
                     "wsj", "financial times", "ft.com", "cnbc", "marketwatch", "barron",
                     "yahoo finance", "investor's business daily", "the economist", "new york times",
                     "fortune", "forbes", "business insider", "axios", "dow jones")
# Aggregator domains (finance.yahoo.com) are deliberately absent: they host
# syndicated blogs, so for them only the publisher name counts.
_TIER2_DOMAINS = ("reuters.com", "bloomberg.com", "apnews.com", "wsj.com", "ft.com", "cnbc.com",
                  "marketwatch.com", "barrons.com", "investors.com",
                  "economist.com", "nytimes.com", "fortune.com", "forbes.com",
                  "businessinsider.com", "axios.com")


def _domain(link: str) -> str:
    try:
        host = urlparse(link).hostname or ""
    except ValueError:
        return ""
    return host.lower().removeprefix("www.")


def _matches_domain(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def source_tier(publisher: str, link: str) -> int:
    name = (publisher or "").strip().lower()
    host = _domain(link)
    if _matches_domain(host, _TIER1_DOMAINS) or any(p == name or name.startswith(p + " ")
                                                     for p in _TIER1_PUBLISHERS):
        return 1
    if _matches_domain(host, _TIER2_DOMAINS) or any(p in name for p in _TIER2_PUBLISHERS):
        return 2
    return 3
