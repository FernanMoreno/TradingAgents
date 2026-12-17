# Tasks: Trade Republic Portfolio Mark-to-Market

## Phase 1: Provider behavior

- [x] T001 Add failing tests for exact listing currency, fresh quote valuation, provenance, and currencyless cost basis in `tests/test_traderepublic_provider.py`.
- [x] T002 Implement exact listing currency and quote-derived position values in `tradingagents/execution/broker/traderepublic/models.py` and `provider.py`.
- [x] T003 Add failing tests for stale quotes, missing listing currency, unsupported assets, and incomplete equity in `tests/test_traderepublic_provider.py`.
- [x] T004 Implement quote freshness fallback and estimated-equity reporting in `provider.py` and `models.py`.

## Phase 2: Broker and client contracts

- [x] T005 Add a failing test that carries estimated position values into `BrokerSnapshot` in `tests/test_traderepublic_broker_snapshot.py`.
- [x] T006 Propagate quote-value provenance through `tradingagents/execution/models.py` and `tradingagents/execution/broker/traderepublic/broker.py`.
- [x] T007 Update MCP model/schema assertions in `tests/test_traderepublic_mcp.py` for additive provenance fields.

## Phase 3: Risk composition

- [x] T008 Prevent estimated marks from completing risk-increasing order checks; preserve their use in read-only account analysis.
- [x] T009 Verify estimated snapshots are rejected for risk-increasing orders in `tests/test_execution_risk.py`.

## Phase 4: Verification

- [x] T010 Run provider, broker, MCP, full pytest, Ruff, import-linter, and composition checks; record actual results in this feature directory.
- [x] T011 Review final diff and verify a live read-only snapshot; confirm no order writes.
