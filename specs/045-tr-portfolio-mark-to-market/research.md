# Research: Portfolio Mark-to-Market

**Date**: 2026-12-17

## Live read-only evidence

- The authenticated categorized portfolio read returned four positions and no open orders.
- Each position supplied `isin`, `netSize`, `averageBuyIn`, and `instrumentType`; it supplied no `currentValue`.
- `averageBuyIn` was a string without currency for every position.
- Instrument metadata listed multiple exchange currencies. The preferred LSX listing mapped explicitly to EUR.
- Fresh LSX ticker responses supplied `last.price` and `last.time`, but no currency. The listing metadata supplies the exact currency for that exchange.
- A replay of the captured portfolio through `TradeRepublicProvider.account_snapshot` preserved all four quantities. Current value, average cost, and equity were unknown before listing-aware quote valuation.
- The flat `compactPortfolio` topic failed; categorized `compactPortfolioByType` is the available position source in this account.
- No terminated orders were returned, so this endpoint cannot reconstruct historical cost basis.

## Decisions

- Use a quote only when the exchange maps to one listing with one explicit currency and the quote passes existing freshness validation.
- Use `last` only. Do not substitute bid, ask, or an unrelated listing.
- Keep `InstrumentIdentity.currency` as instrument-wide currency. Add a separate exact-listing currency for the selected exchange.
- Keep currencyless average buy-in unknown. Current listing currency is not proof of purchase currency.
- Leave unsupported or incomplete marks unknown so existing risk gates continue to fail closed.
