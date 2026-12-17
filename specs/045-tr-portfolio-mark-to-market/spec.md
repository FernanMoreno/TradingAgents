# Feature Specification: Trade Republic Portfolio Mark-to-Market

**Feature Branch**: `045-tr-portfolio-mark-to-market`
**Created**: 2026-12-17
**Status**: Implemented

## Background

Trade Republic's categorized portfolio response includes position quantity and a currencyless `averageBuyIn`, but omits current value. Instrument metadata can contain listings in several currencies. The account snapshot currently preserves positions but leaves market value and equity unavailable.

The system must mark supported positions from a fresh quote for one exact listing whose currency is known. A quote listing is not evidence for the currency of historical purchase cost.

## User Scenarios & Testing

### User Story 1 — See a safely valued position (Priority: P1)

As an operator, I need a current market value for a held position when Trade Republic omits it, with its source and quote time visible.

**Acceptance Scenarios**:

1. **Given** a supported position with quantity and a uniquely identified listing, **When** a fresh quote exists for that listing, **Then** the snapshot reports quantity multiplied by the last price in that listing's currency and marks the value as quote-derived.
2. **Given** the listing currency is missing or conflicting, the quote is stale, or the asset type is unsupported, **When** the snapshot is built, **Then** current value remains unknown.
3. **Given** Trade Republic supplies current value directly, **When** the snapshot is built, **Then** the reported value remains authoritative and is marked as broker-reported.

### User Story 2 — Calculate complete account equity (Priority: P1)

As an operator, I need equity only when cash and every position value use the same currency.

**Acceptance Scenarios**:

1. **Given** all positions have values in the cash currency, **When** any value came from a live quote, **Then** equity is calculated and marked as estimated.
2. **Given** any position value is missing or uses another currency, **When** the snapshot is built, **Then** equity remains unknown.
3. **Given** estimated quote-derived marks reach execution risk checks, **When** a risk-increasing order is evaluated, **Then** those marks alone do not satisfy complete account-risk evidence.

### User Story 3 — Preserve truthful cost basis (Priority: P1)

As an operator, I need historical average cost to remain unknown when the broker omits its currency.

**Acceptance Scenarios**:

1. **Given** `averageBuyIn` has no currency and instrument listings disagree, **When** the snapshot is built, **Then** average price remains unknown even if the current quote listing has a currency.
2. **Given** `averageBuyIn` includes its own currency, **When** the snapshot is built, **Then** that explicit amount and currency are preserved.

## Requirements

- **FR-001**: Position values omitted by the broker MAY be filled from a fresh last quote only for supported per-unit asset types and an exact listing.
- **FR-002**: The selected listing currency MUST come from metadata that uniquely associates the selected exchange with a three-letter currency code.
- **FR-003**: A quote-derived value MUST equal position quantity multiplied by the quote's last price. Bid or ask MUST NOT substitute for a missing last price.
- **FR-004**: A quote-derived value MUST expose its source and observation time. A broker-reported value MUST remain distinguishable from a quote-derived value.
- **FR-005**: Equity MUST remain unknown when any position value is missing or its currency differs from cash. Equity calculated with any quote-derived value MUST be marked estimated.
- **FR-006**: The system MUST NOT use current listing currency to infer the currency of `averageBuyIn`. Missing or ambiguous cost currency remains unknown.
- **FR-007**: Missing, stale, malformed, or ambiguous quote data MUST leave valuation unknown without failing the rest of the read-only account snapshot.
- **FR-008**: Account valuation MUST use read-only broker calls. It MUST NOT place or modify orders.
- **FR-009**: Quote-derived position values or estimated equity MUST NOT by themselves satisfy execution risk completeness for risk-increasing orders.

## Edge Cases

- Multiple listings share an instrument ISIN but use different currencies.
- Selected exchange is absent from `exchangeIds` or has no uniquely matching listing record.
- Quote has bid/ask but no last price.
- Quote has a last price but no timestamp for that last observation.
- Quote time is stale or in the future.
- Unsupported bonds, derivatives, and other non-unit-priced assets lack a broker-reported value.
- Cash and all position values are complete but not denominated in EUR; equity still uses the shared snapshot currency rules.

## Success Criteria

- **SC-001**: A live categorized payload with four stock positions preserves all four quantities and reports quote-derived values only when the exact listing quote is fresh and denominated.
- **SC-002**: A stale quote, missing listing currency, missing last price, or unsupported asset leaves position value unknown and prevents incomplete equity.
- **SC-003**: Currencyless average cost remains unknown under mixed listing currencies; explicit broker currency remains preserved.
- **SC-004**: Downstream broker snapshots identify when position values and equity use live quote marks.
- **SC-005**: Provider, broker snapshot, MCP contracts, full project tests, and composition checks pass.
- **SC-006**: A quote-derived snapshot remains available for analysis, while execution risk checks reject risk-increasing orders when that estimate is required for completeness.

## Assumptions

- A configured or broker-preferred listing is suitable for current mark-to-market when its identity and currency are explicit.
- Freshness follows the provider's existing quote-age limit.
- Historical average cost requires its own currency evidence or a complete transaction ledger; this feature does not reconstruct it.

## Out of Scope

- Reconstructing average cost from transactions or documents.
- FX conversion between a listing currency and account currency.
- Bond face-value scaling, derivative multipliers, or marks for unsupported asset types.
- Any order submission, cancellation, or mutation.
