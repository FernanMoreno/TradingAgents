import logging
from typing import Annotated

from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

from tradingagents.dataflows.date_window import as_of, as_of_window
from tradingagents.dataflows.interface import route_to_vendor
from tradingagents.dataflows.sec_edgar import fetch_8k_items
from tradingagents.dataflows.yfinance_news import fetch_global_news_items, fetch_news_items
from tradingagents.evidence.context import active_extractor
from tradingagents.evidence.render import render_events

logger = logging.getLogger(__name__)


def _quarantined_ticker_news(extractor, ticker: str, start_date: str, end_date: str) -> str:
    items = fetch_news_items(ticker, start_date, end_date)
    try:
        items += fetch_8k_items(ticker, start_date, end_date)
    except Exception as exc:  # EDGAR is extra evidence; its outage must not hide the news
        logger.warning("8-K lookup failed for %s: %s", ticker, exc)
    events, failed = extractor.extract(ticker, items)
    return render_events(ticker, events, failed)


@tool
def get_news(
    ticker: Annotated[str, "Ticker symbol"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
    trade_date: Annotated[str, InjectedState("trade_date")] = "",
) -> str:
    """
    Retrieve news data for a given ticker symbol.
    Uses the configured news_data vendor.
    Args:
        ticker (str): Ticker symbol
        start_date (str): Start date in yyyy-mm-dd format
        end_date (str): End date in yyyy-mm-dd format
    Returns:
        str: A formatted string containing news data
    """
    start_date, end_date = as_of_window(start_date, end_date, trade_date)
    extractor = active_extractor()
    if extractor is not None:
        return _quarantined_ticker_news(extractor, ticker, start_date, end_date)
    return route_to_vendor("get_news", ticker, start_date, end_date)

@tool
def get_global_news(
    curr_date: Annotated[str, "Current date in yyyy-mm-dd format"],
    look_back_days: Annotated[int | None, "Days to look back; omit to use the configured default"] = None,
    limit: Annotated[int | None, "Max articles to return; omit to use the configured default"] = None,
    trade_date: Annotated[str, InjectedState("trade_date")] = "",
) -> str:
    """
    Retrieve global news data.
    Uses the configured news_data vendor. Defaults for look_back_days and
    limit come from DEFAULT_CONFIG (global_news_lookback_days,
    global_news_article_limit); pass explicit values to override.

    Args:
        curr_date (str): Current date in yyyy-mm-dd format
        look_back_days (int): Number of days to look back; omit to inherit config
        limit (int): Maximum number of articles to return; omit to inherit config

    Returns:
        str: A formatted string containing global news data
    """
    curr_date = as_of(curr_date, trade_date)
    extractor = active_extractor()
    if extractor is not None:
        items = fetch_global_news_items(curr_date, look_back_days, limit)
        events, failed = extractor.extract("MARKET", items)
        return render_events("Global market", events, failed)
    return route_to_vendor("get_global_news", curr_date, look_back_days, limit)

@tool
def get_insider_transactions(
    ticker: Annotated[str, "ticker symbol"],
    trade_date: Annotated[str, InjectedState("trade_date")] = "",
) -> str:
    """
    Retrieve insider transaction information about a company.
    Uses the configured news_data vendor.
    Args:
        ticker (str): Ticker symbol of the company
    Returns:
        str: A report of insider transaction data
    """
    return route_to_vendor("get_insider_transactions", ticker, trade_date or None)
