"""Company statements as they were filed, from SEC EDGAR.

Every other fundamentals vendor serves a period's current value and cuts the
statement at the fiscal period end. That is two claims a run should not make: a
period that has ended is not public until the company files, weeks later, and a
figure that was later restated is not what investors saw at the time.

EDGAR reports every fact with the date it was filed, so a run dated ``curr_date``
serves exactly what was on file by then, restatements included at the vintage
that was current: Apple's 2008 total assets read 39.6B until the 2010 amendment
restated them to 36.2B.

Access needs no key or account, only a User-Agent identifying the caller, which
SEC requires and refuses requests without. US filers only: anything absent from
EDGAR's ticker map falls through to the next configured vendor.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from importlib import metadata
from pathlib import Path

import requests

from .config import get_config
from .errors import NoMarketDataError, VendorRateLimitError

logger = logging.getLogger(__name__)

_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

# A filing history only changes when something new is filed, so one fetch per
# company per day serves every date a run asks about.
_CACHE_TTL_SECONDS = 24 * 60 * 60

# Line items, each with the tags filers use for it, best first. First match wins
# and values are never summed across tags: a company reporting revenue under two
# tags would otherwise be counted twice.
_STATEMENTS: dict[str, list[tuple[str, tuple[str, ...]]]] = {
    "balance_sheet": [
        ("Total Assets", ("Assets",)),
        ("Current Assets", ("AssetsCurrent",)),
        ("Cash and Equivalents", ("CashAndCashEquivalentsAtCarryingValue",)),
        ("Total Liabilities", ("Liabilities",)),
        ("Current Liabilities", ("LiabilitiesCurrent",)),
        ("Stockholders Equity", ("StockholdersEquity",
                                 "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest")),
    ],
    "income_statement": [
        ("Revenue", ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
                     "SalesRevenueNet")),
        ("Cost of Revenue", ("CostOfRevenue", "CostOfGoodsAndServicesSold")),
        ("Gross Profit", ("GrossProfit",)),
        ("Operating Income", ("OperatingIncomeLoss",)),
        ("Net Income", ("NetIncomeLoss",)),
        ("Diluted EPS", ("EarningsPerShareDiluted",)),
    ],
    "cashflow": [
        ("Operating Cash Flow", ("NetCashProvidedByUsedInOperatingActivities",
                                 "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations")),
        ("Investing Cash Flow", ("NetCashProvidedByUsedInInvestingActivities",)),
        ("Financing Cash Flow", ("NetCashProvidedByUsedInFinancingActivities",)),
        ("Capital Expenditure", ("PaymentsToAcquirePropertyPlantAndEquipment",
                                 "PaymentsToAcquireProductiveAssets")),
    ],
}

# A statement's figures cover a span: a quarter is about 90 days, a year about
# 365. One filing reports both the quarter and the year to date under the same
# end date, so a match on the end date alone can report half a year as a quarter.
_SPANS = {"quarterly": (60, 115), "annual": (300, 400)}

# A fiscal year is a period an annual report covers. A 10-Q balance has no span
# to reject, and some filers' 10-Qs report twelve-month totals that pass the span
# check, so either would read as a fiscal year. The value is still the latest
# filing of any form: a recast after a split or spin-off counts from its filing.
_ANNUAL_FORMS = ("10-K", "20-F", "40-F")


def _user_agent() -> str:
    """Who SEC sees. No account or key exists; callers identify themselves.

    www.sec.gov, which serves the ticker map, refuses a User-Agent carrying no
    contact address: a client name alone or with a project URL gets 403, one
    with an address gets 200. So the default carries a placeholder address and
    the package version. Set SEC_EDGAR_USER_AGENT to your own name and address
    so SEC can reach you about your traffic rather than the project.
    """
    configured = os.getenv("SEC_EDGAR_USER_AGENT", "").strip()
    return configured or f"TradingAgents/{_version()} (contact@example.com)"


def _version() -> str:
    """The installed package version, so a release identifies itself correctly."""
    try:
        return metadata.version("tradingagents")
    except metadata.PackageNotFoundError:
        return "dev"


def _fetch_json(url: str) -> dict:
    """Read a public EDGAR document, respecting SEC's identification rule."""
    try:
        response = requests.get(url, headers={"User-Agent": _user_agent()}, timeout=30)
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        # Every failure here is "this vendor cannot serve it now", so the router
        # moves on instead of seeing a transport exception it has no rule for.
        raise VendorRateLimitError(f"SEC EDGAR request failed ({status or type(exc).__name__})") from exc
    except ValueError as exc:
        raise VendorRateLimitError("SEC EDGAR returned an unreadable response") from exc


def _cached_json(url: str, name: str, *, max_age_seconds: float = _CACHE_TTL_SECONDS) -> dict:
    """Disk-cached EDGAR JSON, parsed once per run."""
    from .stockstats_utils import run_memo

    path = Path(get_config()["data_cache_dir"]) / "sec_edgar" / name
    try:
        cache_version = path.stat().st_mtime_ns
    except OSError:
        cache_version = None
    return run_memo(
        ("edgar_json", name, float(max_age_seconds), cache_version),
        lambda: _cached_json_uncached(url, name, max_age_seconds=max_age_seconds),
    )[0]


def _cached_json_uncached(url: str, name: str, *,
                          max_age_seconds: float = _CACHE_TTL_SECONDS) -> dict:
    if (isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, (int, float))
            or not math.isfinite(max_age_seconds) or max_age_seconds <= 0):
        raise ValueError("SEC cache max age must be positive")
    path = Path(get_config()["data_cache_dir"]) / "sec_edgar" / name
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        age = None
    if age is not None and 0 <= age < max_age_seconds:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            pass  # a truncated file is a miss, not a failure
    data = _fetch_json(url)
    path.parent.mkdir(parents=True, exist_ok=True)
    from .daily_cache import _write

    _write(path, json.dumps(data))
    return data


_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
_8K_FORMS = ("8-K", "8-K/A")
# Form 8-K item codes (https://www.sec.gov/files/form8-k.pdf), as short names.
_8K_ITEMS = {
    "1.01": "Entry into a Material Definitive Agreement",
    "1.02": "Termination of a Material Definitive Agreement",
    "1.03": "Bankruptcy or Receivership",
    "1.05": "Material Cybersecurity Incident",
    "2.01": "Completion of Acquisition or Disposition of Assets",
    "2.02": "Results of Operations and Financial Condition",
    "2.03": "Creation of a Direct Financial Obligation",
    "2.04": "Triggering Events That Accelerate an Obligation",
    "2.05": "Costs Associated with Exit or Disposal Activities",
    "2.06": "Material Impairments",
    "3.01": "Notice of Delisting or Failure to Satisfy a Listing Rule",
    "3.02": "Unregistered Sales of Equity Securities",
    "3.03": "Material Modification to Rights of Security Holders",
    "4.01": "Changes in Registrant's Certifying Accountant",
    "4.02": "Non-Reliance on Previously Issued Financial Statements",
    "5.01": "Changes in Control of Registrant",
    "5.02": "Departure or Appointment of Directors or Officers",
    "5.03": "Amendments to Articles of Incorporation or Bylaws",
    "5.07": "Submission of Matters to a Vote of Security Holders",
    "7.01": "Regulation FD Disclosure",
    "8.01": "Other Events",
    "9.01": "Financial Statements and Exhibits",
}


@dataclass(frozen=True)
class SecFiling:
    """Minimal structured identity for a recent 8-K or amendment."""

    accession: str
    form: str
    filing_date: str
    accepted_at: float
    item_codes: tuple[str, ...]
    link: str


def fetch_recent_8k_filings(ticker: str, *, after: float | None = None,
                            max_age_seconds: float = _CACHE_TTL_SECONDS) -> list[SecFiling]:
    """Return recent 8-K/8-K/A records after an optional UTC acceptance watermark.

    Event polling supplies a cache age no greater than the watch interval. The
    refreshed submissions artifact remains shared with ``fetch_8k_items`` so a
    subsequent ordinary news-evidence lookup can reuse the newly visible filing.
    """
    cik = cik_for(ticker)
    if cik is None:
        return []
    recent = _cached_json(
        _SUBMISSIONS_URL.format(cik=cik), f"submissions_{cik}.json",
        max_age_seconds=max_age_seconds,
    )
    recent = (recent.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    filings = []
    for index, form in enumerate(forms):
        if form not in _8K_FORMS:
            continue
        try:
            acceptance = recent["acceptanceDateTime"][index]
            accepted = datetime.fromisoformat(acceptance.replace("Z", "+00:00"))
            if accepted.tzinfo is None:
                continue
            accepted_at = accepted.timestamp()
            accession = recent["accessionNumber"][index]
            filing_date = recent["filingDate"][index]
            primary_document = recent["primaryDocument"][index]
        except (IndexError, KeyError, TypeError, ValueError, OverflowError):
            continue
        if after is not None and accepted_at <= after:
            continue
        if not isinstance(accession, str) or not accession.strip():
            continue
        plain_accession = accession.replace("-", "")
        if not plain_accession.isdigit():
            continue
        raw_items = (recent.get("items") or [""] * len(forms))[index]
        item_codes = tuple(code.strip() for code in (raw_items or "").split(",")
                           if code.strip())
        link = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
                f"{plain_accession}/{primary_document}")
        filings.append(SecFiling(
            accession=accession, form=form, filing_date=filing_date,
            accepted_at=accepted_at, item_codes=item_codes, link=link,
        ))
    return filings


def fetch_8k_items(ticker: str, start_date: str, end_date: str) -> list:
    """8-K filings filed inside [start_date, end_date] as tier-1 ``NewsItem``s.

    Point-in-time: a filing counts from its filing date, so nothing filed after
    ``end_date`` is visible. The item codes say what kind of event it reports.
    """
    from tradingagents.evidence.models import NewsItem

    cik = cik_for(ticker)
    if cik is None:
        return []
    recent = _cached_json(_SUBMISSIONS_URL.format(cik=cik), f"submissions_{cik}.json")
    recent = (recent.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    items = []
    for i, form in enumerate(forms):
        filed = recent["filingDate"][i]
        if form not in _8K_FORMS or not start_date <= filed <= end_date:
            continue
        codes = [c.strip() for c in (recent.get("items") or [""] * len(forms))[i].split(",") if c.strip()]
        names = [_8K_ITEMS.get(c, f"Item {c}") for c in codes if c != "9.01"] or ["Current report"]
        accession = recent["accessionNumber"][i].replace("-", "")
        link = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession}/"
                f"{recent['primaryDocument'][i]}")
        items.append(NewsItem(
            title=f"Form {form}: " + "; ".join(names),
            summary=f"{ticker.upper()} filed a Form {form} with the SEC on {filed}. Items: {', '.join(codes)}.",
            publisher="SEC EDGAR", link=link,
            pub_date=datetime.strptime(filed, "%Y-%m-%d").replace(tzinfo=timezone.utc),
        ))
    return items


def cik_for(ticker: str) -> str | None:
    """The filer's CIK, or None when the ticker is not a US filer."""
    table = _cached_json(_TICKERS_URL, "company_tickers.json")
    wanted = ticker.strip().upper()
    for entry in table.values():
        if entry.get("ticker", "").upper() == wanted:
            return f"{int(entry['cik_str']):010d}"
    return None


def _as_of(facts: dict, tags: tuple[str, ...], curr_date: str, span: tuple[int, int],
           forms: tuple[str, ...] = ()) -> tuple[dict, str]:
    """({period end: value}, unit) for the first tag the filer reports, as known then.

    A period reported more than once takes its latest filing on or before the
    date, so an amendment counts from the day it was filed and not before. The
    unit comes from the filing: most lines are USD, earnings per share are
    USD/shares, and scaling those alike would print a real figure as zero.
    """
    low, high = span
    values: dict[str, float] = {}
    chosen_unit = "USD"
    # Tags are tried in order and a period keeps the first one that reports it:
    # filers renamed lines over the years, so one tag covers only part of the
    # history. Values are never added across tags, which would double count.
    for tag in tags:
        for unit, unit_values in ((facts.get(tag) or {}).get("units", {})).items():
            latest: dict[str, dict] = {}
            covered: set[str] = set()   # period ends a filing of ``forms`` reports
            for fact in unit_values:
                if fact["filed"] > curr_date or fact["end"] in values:
                    continue
                # A duration fact (revenue, cash flow) must cover the span asked
                # for. An instant fact (a balance) has no span and serves both.
                if "start" in fact:
                    days = (date.fromisoformat(fact["end"]) - date.fromisoformat(fact["start"])).days
                    if not low <= days <= high:
                        continue
                if not forms or fact.get("form", "").startswith(forms):
                    covered.add(fact["end"])
                seen = latest.get(fact["end"])
                if seen is None or fact["filed"] >= seen["filed"]:
                    latest[fact["end"]] = fact
            latest = {end: fact for end, fact in latest.items() if end in covered}
            if latest:
                chosen_unit = unit
                values.update({end: fact["val"] for end, fact in latest.items()})
    return dict(sorted(values.items())), chosen_unit


def _statement(kind: str, ticker: str, freq: str, curr_date: str, title: str) -> str:
    curr_date = curr_date or datetime.now().strftime("%Y-%m-%d")
    cik = cik_for(ticker)
    if cik is None:
        raise NoMarketDataError(ticker, ticker, "not a US SEC filer")

    facts = _cached_json(_FACTS_URL.format(cik=cik), f"CIK{cik}.json")
    us_gaap = (facts.get("facts") or {}).get("us-gaap")
    if not us_gaap:
        raise NoMarketDataError(ticker, ticker, "US filer with no us-gaap facts")

    quarterly = freq.lower() == "quarterly"
    span = _SPANS["quarterly" if quarterly else "annual"]
    forms = () if quarterly else _ANNUAL_FORMS
    lines = {label: _as_of(us_gaap, tags, curr_date, span, forms) for label, tags in _STATEMENTS[kind]}
    periods = sorted({end for values, _ in lines.values() for end in values})
    if not periods:
        raise NoMarketDataError(ticker, ticker, f"no {freq} {title.lower()} filed by {curr_date}")

    header = (
        f"# {title} for {ticker.upper()} ({freq}), USD in millions unless the row says otherwise\n"
        f"# SEC EDGAR facts filed on or before {curr_date}, at the values filed then\n\n"
    )
    rows = [",".join([""] + periods)]
    for label, (values, unit) in lines.items():
        # Every row spans the same columns, or a reader lines the table up wrong.
        if not values:
            rows.append(",".join([label] + ["unavailable (not tagged by this filer)"] * len(periods)))
            continue
        name = label if unit == "USD" else f"{label} ({unit})"
        # Plain numbers: a thousands separator would split the CSV field.
        cells = [
            (f"{values[p] / 1e6:.0f}" if unit == "USD" else f"{values[p]:.2f}")
            if p in values else "" for p in periods
        ]
        rows.append(",".join([name] + cells))
    return header + "\n".join(rows) + "\n"


def fetch_company_facts(
    ticker: str,
    as_of: str,
    start_date: str | None = None,
    *,
    limit: int = 100,
) -> list[dict]:
    """Return bounded SEC facts with the filing date that made each value public.

    The value's fiscal ``end`` date is retained separately and is never used as
    a substitute for the actual ``filed`` date.
    """
    try:
        cutoff = date.fromisoformat(as_of)
        start = date.fromisoformat(start_date) if start_date else None
    except (TypeError, ValueError):
        raise ValueError("SEC company-fact dates must be ISO dates") from None
    if start is not None and start > cutoff:
        raise ValueError("SEC company-fact start date cannot follow as_of")
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("SEC company-fact limit must be between 1 and 500")
    cik = cik_for(ticker)
    if cik is None:
        return []
    payload = _cached_json(_FACTS_URL.format(cik=cik), f"CIK{cik}.json")
    concepts = ((payload.get("facts") or {}).get("us-gaap") or {})
    selected: dict[tuple[str, str, str], dict] = {}
    for statement in _STATEMENTS.values():
        for label, tags in statement:
            for tag in tags:
                concept = concepts.get(tag)
                if not isinstance(concept, dict):
                    continue
                for unit, values in (concept.get("units") or {}).items():
                    if not isinstance(values, list):
                        continue
                    for fact in values:
                        try:
                            filed = date.fromisoformat(fact["filed"])
                            period_end = date.fromisoformat(fact["end"])
                        except (KeyError, TypeError, ValueError):
                            continue
                        if filed > cutoff or (start is not None and filed < start):
                            continue
                        row = {
                            "cik": cik,
                            "tag": tag,
                            "label": label,
                            "value": fact.get("val"),
                            "unit": unit,
                            "period_end": period_end.isoformat(),
                            "filed": filed.isoformat(),
                            "form": fact.get("form"),
                            "accession": fact.get("accn"),
                        }
                        key = (tag, unit, period_end.isoformat())
                        previous = selected.get(key)
                        if previous is None or row["filed"] > previous["filed"]:
                            selected[key] = row
    return sorted(
        selected.values(),
        key=lambda item: (item["filed"], item["period_end"], item["tag"]),
        reverse=True,
    )[:limit]


def get_balance_sheet(ticker: str, freq: str = "quarterly", curr_date: str | None = None) -> str:
    """Balance sheet as filed on or before ``curr_date``."""
    return _statement("balance_sheet", ticker, freq, curr_date, "Balance Sheet")


def get_income_statement(ticker: str, freq: str = "quarterly", curr_date: str | None = None) -> str:
    """Income statement as filed on or before ``curr_date``.

    A fourth quarter is never derived: filers report it only inside the annual
    figure, and subtracting three separately filed quarters would invent a number
    with no filing date behind it.
    """
    return _statement("income_statement", ticker, freq, curr_date, "Income Statement")


def get_cashflow(ticker: str, freq: str = "quarterly", curr_date: str | None = None) -> str:
    """Cash flow statement as filed on or before ``curr_date``."""
    return _statement("cashflow", ticker, freq, curr_date, "Cash Flow Statement")
