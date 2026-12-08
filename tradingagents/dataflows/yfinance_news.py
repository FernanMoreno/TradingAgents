"""yfinance-based news data fetching functions."""

import contextlib
from datetime import datetime, timezone

import yfinance as yf
from dateutil.relativedelta import relativedelta

from .config import get_config
from .date_window import coverage_gap, in_window
from .errors import NoMarketDataError
from .stockstats_utils import run_memo, yf_retry
from .symbol_utils import normalize_symbol


def _extract_article_data(article: dict) -> dict:
    """Extract article data from yfinance news format (handles nested 'content' structure)."""
    # Handle nested content structure
    if "content" in article:
        content = article["content"]
        title = content.get("title", "No title")
        summary = content.get("summary", "")
        provider = content.get("provider", {})
        publisher = provider.get("displayName", "Unknown")

        # Get URL from canonicalUrl or clickThroughUrl
        url_obj = content.get("canonicalUrl") or content.get("clickThroughUrl") or {}
        link = url_obj.get("url", "")

        # Get publish date
        pub_date_str = content.get("pubDate", "")
        pub_date = None
        if pub_date_str:
            with contextlib.suppress(ValueError, AttributeError):
                pub_date = datetime.fromisoformat(pub_date_str.replace("Z", "+00:00"))

        return {
            "title": title,
            "summary": summary,
            "publisher": publisher,
            "link": link,
            "pub_date": pub_date,
        }
    else:
        # Fallback for flat structure. Parse the epoch publish time so flat
        # articles are date-filterable too (otherwise they bypass the
        # historical window and leak future news, #992/#1007).
        pub_date = None
        ts = article.get("providerPublishTime")
        if ts:
            # Epoch seconds are UTC; parse them as UTC-aware so filtering does
            # not shift with the host timezone (#1126).
            with contextlib.suppress(ValueError, OSError, TypeError):
                pub_date = datetime.fromtimestamp(ts, tz=timezone.utc)
        return {
            "title": article.get("title", "No title"),
            "summary": article.get("summary", ""),
            "publisher": article.get("publisher", "Unknown"),
            "link": article.get("link", ""),
            "pub_date": pub_date,
        }


def _raw_ticker_news(canonical: str, limit: int) -> list:
    """Yahoo's latest ``limit`` articles for ``canonical``, fetched once per run.

    Every caller asks Yahoo the same question (no window), so one answer serves
    the analysts and the evidence check; each applies its own window after.
    """
    def fetch():
        return yf_retry(lambda: yf.Ticker(canonical).get_news(count=limit)) or []

    return list(run_memo(("yahoo_news", canonical, limit), fetch)[0])


# Global news changes through the day; shared across tickers only briefly.
GLOBAL_NEWS_CACHE_TTL = 15 * 60


def _search_news(query: str, limit: int) -> list:
    """Yahoo news search results for ``query``, shared across tickers for 15 minutes."""
    from .daily_cache import cached_json

    def fetch():
        search = yf_retry(lambda: yf.Search(query=query, news_count=limit, enable_fuzzy_query=True))
        return list(search.news or [])

    return cached_json("yahoo_global_news", (query, limit), fetch, ttl=GLOBAL_NEWS_CACHE_TTL,
                       switch="macro_cache")


def fetch_news_items(
    ticker: str, start_date: str, end_date: str, limit: int | None = None
) -> list:
    """Window-filtered articles for ``ticker`` as structured ``NewsItem`` objects.

    Used by the evidence layer, which must see publisher and link separately
    rather than a rendered report. Same query and window rule as the text path.
    """
    from tradingagents.evidence.models import NewsItem

    article_limit = limit if limit is not None else get_config()["news_article_limit"]
    if type(article_limit) is not int or not 1 <= article_limit <= 100:
        raise ValueError("news limit must be an integer between 1 and 100")
    news = _raw_ticker_news(normalize_symbol(ticker), article_limit)
    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    items = []
    for article in news:
        data = _extract_article_data(article)
        if in_window(data["pub_date"], start_dt, end_dt):
            items.append(NewsItem(**data))
    return items


def search_news_items(
    query: str, start_date: str, end_date: str, limit: int = 10
) -> list:
    """Search dated market/company articles and return structured ``NewsItem`` values.

    Yahoo search is relevance-ranked and bounded to the requested result count. An
    empty result therefore does not prove that no article existed in the interval.
    """
    from tradingagents.evidence.models import NewsItem

    if not isinstance(query, str) or not query.strip() or len(query) > 160:
        raise ValueError("news query must contain between 1 and 160 characters")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("news limit must be an integer between 1 and 100")
    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    if start_dt > end_dt:
        raise ValueError("news start date must not be after end date")

    items, seen = [], set()
    for article in _search_news(query.strip(), limit):
        data = _extract_article_data(article)
        if not in_window(data["pub_date"], start_dt, end_dt):
            continue
        identity = data["link"] or data["title"].casefold()
        if identity in seen:
            continue
        seen.add(identity)
        items.append(NewsItem(**data))
        if len(items) >= limit:
            break
    return items


def fetch_global_news_items(curr_date: str, look_back_days: int | None = None,
                            limit: int | None = None) -> list:
    """Window-filtered macro articles as ``NewsItem`` objects (same searches as the text path)."""
    from tradingagents.evidence.models import NewsItem

    config = get_config()
    look_back_days = look_back_days if look_back_days is not None else config["global_news_lookback_days"]
    limit = limit if limit is not None else config["global_news_article_limit"]
    curr_dt = datetime.strptime(curr_date, "%Y-%m-%d")
    start_dt = curr_dt - relativedelta(days=look_back_days)
    items, seen = [], set()
    for query in config["global_news_queries"]:
        for article in _search_news(query, limit):
            data = _extract_article_data(article)
            if in_window(data["pub_date"], start_dt, curr_dt) and data["title"] not in seen:
                seen.add(data["title"])
                items.append(NewsItem(**data))
        if len(items) >= limit:
            break
    return items[:limit]


def get_news_yfinance(
    ticker: str,
    start_date: str,
    end_date: str,
) -> str:
    """
    Retrieve news for a specific stock ticker using yfinance.

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL")
        start_date: Start date in yyyy-mm-dd format
        end_date: End date in yyyy-mm-dd format

    Returns:
        Formatted string containing news articles
    """
    article_limit = get_config()["news_article_limit"]
    # Query Yahoo with the canonical symbol, like every other yfinance path —
    # a raw broker/forex/crypto alias (XAUUSD, BTCUSD) otherwise silently
    # returns no news. Keep the user's ticker in the report header.
    canonical = normalize_symbol(ticker)
    resolved = "" if canonical == ticker else f" (resolved to {canonical})"
    try:
        news = _raw_ticker_news(canonical, article_limit)

        # Parse date range for filtering
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_dt = datetime.strptime(end_date, "%Y-%m-%d")

        news_str = ""
        filtered_count = 0

        for article in news:
            data = _extract_article_data(article)

            # Keep only articles within the requested window (look-ahead safe).
            if not in_window(data["pub_date"], start_dt, end_dt):
                continue

            news_str += f"### {data['title']} (source: {data['publisher']})\n"
            if data["summary"]:
                news_str += f"{data['summary']}\n"
            if data["link"]:
                news_str += f"Link: {data['link']}\n"
            news_str += "\n"
            filtered_count += 1

        if filtered_count == 0:
            gap = coverage_gap(
                (_extract_article_data(a)["pub_date"] for a in news),
                start_date, end_date, "Yahoo Finance news", f"news for {ticker}{resolved}",
            )
            return gap or f"No news found for {ticker}{resolved} between {start_date} and {end_date}"

        return f"## {ticker}{resolved} News, from {start_date} to {end_date}:\n\n{news_str}"

    except Exception as e:
        raise NoMarketDataError(ticker, ticker, f"news unavailable: {e}") from e


def get_global_news_yfinance(
    curr_date: str,
    look_back_days: int | None = None,
    limit: int | None = None,
) -> str:
    """
    Retrieve global/macro economic news using yfinance Search.

    Args:
        curr_date: Current date in yyyy-mm-dd format
        look_back_days: Number of days to look back. ``None`` falls back to
            ``global_news_lookback_days`` from the active config.
        limit: Maximum number of articles to return. ``None`` falls back to
            ``global_news_article_limit`` from the active config.

    Returns:
        Formatted string containing global news articles
    """
    config = get_config()
    if look_back_days is None:
        look_back_days = config["global_news_lookback_days"]
    if limit is None:
        limit = config["global_news_article_limit"]
    search_queries = config["global_news_queries"]

    curr_dt = datetime.strptime(curr_date, "%Y-%m-%d")
    start_dt = curr_dt - relativedelta(days=look_back_days)
    start_date = start_dt.strftime("%Y-%m-%d")

    in_window_news = []
    seen_titles = set()

    try:
        for query in search_queries:
            for article in _search_news(query, limit):
                # Window first: the limit counts what the run may read, so an
                # out-of-window article must not spend the budget or cut the
                # remaining searches short (#1356). Flat articles are filtered
                # on the same rule, so none can leak future news (#1007).
                data = _extract_article_data(article)
                if not in_window(data["pub_date"], start_dt, curr_dt):
                    continue
                if data["title"] and data["title"] not in seen_titles:
                    seen_titles.add(data["title"])
                    in_window_news.append(data)

            if len(in_window_news) >= limit:
                break

        news_str = ""
        for data in in_window_news[:limit]:
            news_str += f"### {data['title']} (source: {data['publisher']})\n"
            if data["summary"]:
                news_str += f"{data['summary']}\n"
            if data["link"]:
                news_str += f"Link: {data['link']}\n"
            news_str += "\n"

        # Nothing fell inside the window -> say so rather than return an
        # empty-bodied report (#993).
        if not news_str:
            # Results merge several fuzzy searches, so their timestamps prove no
            # continuous coverage; judge the window against the present only.
            gap = coverage_gap((), start_date, curr_date, "Yahoo Finance global news", "market news")
            return gap or f"No global news found between {start_date} and {curr_date}"

        return f"## Global Market News, from {start_date} to {curr_date}:\n\n{news_str}"

    except Exception as e:
        raise NoMarketDataError("global news", "global news", f"unavailable: {e}") from e
