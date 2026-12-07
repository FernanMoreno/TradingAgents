# Feature Specification: Isolated Trading Test and Simulation Lab

**Feature Branch**: `038-trading-simulation-lab`
**Created**: 2026-12-07
**Status**: Implemented
**Input**: User request to create a test and simulation environment for experimenting with Trade Republic trading agents.

## User Scenarios & Testing

### User Story 1 - Start an isolated fake account (Priority: P1)

As the account owner, I want a local simulated account with configurable cash, positions, instruments, and market candles so that I can test portfolios and trading agents without connecting to my Trade Republic account.

**Why this priority**: An isolated environment is the basis for every safe simulation and repeatable agent experiment.

**Independent Test**: Initialize a scenario using fixtures only; verify the starting account and market data are loaded, the run makes no network calls, and no live execution state is created or modified.

**Acceptance Scenarios**:

1. **Given** a scenario with cash, positions, favorites, and OHLCV candles, **When** the user starts a simulation, **Then** the environment runs with an isolated simulated account and a separate output directory.
2. **Given** Trade Republic credentials or a live execution configuration exist on the machine, **When** the user starts simulation mode, **Then** the simulator ignores those credentials and does not instantiate the live broker.
3. **Given** a missing, invalid, or unsupported scenario field, **When** the simulator starts, **Then** it returns a specific validation error before any simulated order is processed.

### User Story 2 - Replay agent decisions and simulated fills (Priority: P1)

As the account owner, I want to replay an agent's decisions over local historical or synthetic candles with explicit fill assumptions so I can compare strategies and inspect their orders, portfolio, and results.

**Why this priority**: A signal-only backtest does not show how an account evolves when simulated orders are filled.

**Independent Test**: Replay a fixed fixture and configuration twice; verify identical decisions, fills, account history, and metrics, with each decision limited to information available at its decision time.

**Acceptance Scenarios**:

1. **Given** timestamped candles and a strategy or agent-signal configuration, **When** a replay reaches a decision time, **Then** the decision sees only candles available up to that time.
2. **Given** a simulated buy or sell intent, **When** the fill model processes it, **Then** the resulting fill records price, quantity, fee, spread/slippage assumptions, and simulation timestamp.
3. **Given** the same scenario, candle files, signals, and fill assumptions, **When** replayed again, **Then** the ledger and aggregate metrics match exactly.
4. **Given** different fill assumptions or strategy parameters, **When** the user compares runs, **Then** each run records its full configuration and remains separately addressable.

### User Story 3 - Exercise failures and inspect results (Priority: P2)

As the account owner, I want deterministic fault scenarios and a report so I can test agent behavior under stale data, rejected or partial fills, and ambiguous simulated outcomes.

**Why this priority**: Failure handling can change a trading result as much as the market thesis.

**Independent Test**: Run local scenarios for stale candles, order rejection, partial fills, and ambiguous results; verify the report identifies the injected condition and that no live request is attempted.

**Acceptance Scenarios**:

1. **Given** stale or malformed candles, **When** replay starts, **Then** it marks the data invalid or stale and does not produce a current signal from it.
2. **Given** a partial fill, rejection, or unknown result, **When** the simulation advances, **Then** the fake account and audit ledger reflect that exact state without a blind retry.
3. **Given** a completed run, **When** the user requests its report, **Then** the system returns trade history, account-value series, fees, exposure, drawdown, and the assumptions used, with clear simulation labeling.

## Edge Cases

- Candle timestamps are duplicated, out of order, missing, stale, or include future rows.
- The scenario uses mixed currencies or lacks initial prices, cash, or position quantities.
- An order exceeds available cash or position quantity.
- A limit price is never reached, a bar gaps across the limit, or a candle has zero volume.
- A partial fill is followed by a rejection or an unknown outcome.
- A scenario requests a broker, data provider, or tool that can contact a live service.
- A rerun uses the same name but different input data or fill assumptions.
- A crash occurs while writing simulation results.

## Requirements

### Functional Requirements

- **FR-001**: The project MUST provide an explicit simulation mode using an isolated simulated account and local/synthetic data by default.
- **FR-002**: Simulation MUST NOT read Trade Republic credentials, use the authenticated browser session, instantiate `TradeRepublicBroker`, contact a live broker, or mutate the live execution database.
- **FR-003**: The user MUST be able to define or select initial cash, positions, instruments/watchlists, instrument and portfolio currency, timestamped OHLCV data, deterministic strategy/signal inputs, and fill assumptions. Mixed currencies MUST be rejected until FX conversion is implemented.
- **FR-004**: The replay MUST prevent look-ahead: a decision at timestamp T cannot consume market observations later than T, and simulated fills cannot occur before the decision.
- **FR-005**: The fake fill model MUST expose its assumptions for market/limit fills, fees, spread/slippage, and any partial-fill or rejection behavior.
- **FR-006**: Replaying the same versioned scenario, candle/signal bytes, strategy, and fill model MUST be deterministic.
- **FR-007**: Every run MUST write a separate local ledger and report containing input provenance, assumptions, orders, fills, cash/positions/equity history, and summary metrics.
- **FR-008**: Simulation outputs MUST be labeled simulated and MUST NOT be presented as Trade Republic fills, verified live prices, or expected future returns.
- **FR-009**: The simulator MUST refuse unsafe or unsupported scenarios before creating an order if they request live broker access or external data access.
- **FR-010**: Fault injection MUST be able to exercise stale/malformed data, rejection, partial fill, and unknown simulated result behavior without any live network dependency.
- **FR-011**: Testing MUST use local fixtures or synthetic inputs and MUST NOT use a real Trade Republic account, live orders, or live cancellations.
- **FR-012**: The CLI MAY download historical candles only through an explicit data-fetch command. A fetched dataset MUST be saved locally with provider, query parameters, declared currency, adjustment mode, fetch time, and content hash; simulation runs MUST read only that saved file and MUST NOT fetch or refresh data.

### Key Entities

- **Simulation Scenario**: Versioned configuration for initial account state, instrument universe and currency, local price data, strategy or recorded agent signals, fill model, and injected faults.
- **Replay Event**: Timestamped observation, decision, proposed order, fill, rejection, or account update in a run.
- **Simulated Account**: Fake cash, positions, open orders, and equity state isolated from real execution storage.
- **Simulation Run**: Unique output directory, input/config fingerprint, event ledger, account history, and metrics.
- **Fill Model**: Explicit simulated execution assumptions for prices, fees, spread/slippage, liquidity, and partial fills.

## Success Criteria

### Measurable Outcomes

- **SC-001**: A no-network fixture scenario initializes and completes without Trade Republic credentials or live broker construction.
- **SC-002**: Repeating a fixed scenario with identical local inputs produces byte-identical normalized event ledgers and account-value series.
- **SC-003**: A future-candle fixture is rejected or excluded before the decision that precedes it.
- **SC-004**: Built-in fault scenarios cover stale data, rejection, partial fill, and unknown simulated result, and all results remain in the simulation output directory.
- **SC-005**: Every report labels its fill/data assumptions and simulated status; no report claims profitability or live-equivalent fills.

## Assumptions

- Simulation is an experimentation tool, not a financial performance guarantee or a substitute for live broker reconciliation.
- The current backtest pipeline may already evaluate historical decisions; this feature focuses on an isolated account and simulated order/fill lifecycle, reusing existing code where it is safe.
- The first version uses bundled fixtures, synthetic scenarios, user-supplied local files, or an explicit historical-data fetch to a local file. It does not import current balances, favorites, credentials, or candles from a live Trade Republic session.
- Historical Yahoo Finance imports use adjusted OHLC prices through the existing `yfinance` dependency; reports identify this price basis. This is a personal research input, not a verified Trade Republic execution price.
- The operator chooses scenario capital and fill assumptions; the simulator does not infer a real account's risk limits.
