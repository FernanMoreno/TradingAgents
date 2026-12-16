# Research Bundle Contract

## MCP Tool

`tr_research_bundle(isin, exchange_id?, range_="1y", indicators?, news_query?, news_start_date?, news_end_date?, news_limit=10, company_lookback_days=365, include_history=true, include_portfolio_context=true)`

The same schema is exposed in live and simulated MCP servers.

## Compatibility

- Omitting `include_history` and `include_portfolio_context` preserves the current full history and account/favorites response.
- `include_history=false` omits `candidate.history`, sets `candidate.history_included=false`, and retains indicator values plus requested range, first timestamp, and candle count.
- `include_portfolio_context=false` sets `portfolio_context_included=false`, returns empty account/favorites containers, and skips those two data reads.
- A full history remains available through `tr_candles` or `include_history=true`.
- `candidate.fingerprint` and the outer fingerprint are computed over the returned representation. They never claim an omitted history or context was returned.

## Internal Work

- A bundle resolves its instrument identity once.
- A bundle fetches and validates one selected candle series, then reuses it for indicators and optional response history.
- Existing point-in-time, freshness, source provenance, failure sanitization, and coverage-gap contracts remain in effect.

## Agent Policy

- Screen holdings/favorites using `range_="1y"`, `include_history=false`, and `include_portfolio_context=false` after account/favorites have been read once.
- Deepen no more than five decision-relevant candidates in the normal review with `range_="5y"`; request full candles only when a calculation requires the series.
- Do not repeat separate news/company calls when the bundle already reports a coverage gap that those tools cannot fill.
