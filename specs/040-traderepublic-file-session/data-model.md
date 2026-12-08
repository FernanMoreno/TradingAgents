# Data Model: Use Private Trade Republic Session in MCP

## Trade Republic Session

Represents an authenticated client session.

| Field | Source | Use |
|---|---|---|
| Phone | CLI environment at login, or absent for file-backed MCP reads | Login payload or keyring account lookup |
| Device identifier | Private session store | Authenticated request headers |
| Session cookies | Private session store | Authenticated HTTP and websocket requests |
| Store | Explicit keyring or file-backed store | Load, save, or delete session data |
| Account key | Normalized phone for keyring; stable internal key for file store | Select the session entry; file store ignores this field |

## Session Store Configuration

Represents where an MCP process loads an already authenticated session.

| Field | Constraint |
|---|---|
| Store kind | `file` for WSL MCP processes in this setup |
| Session path | Same private path used by CLI login; file mode must be `0600` |
| Phone | Not present in MCP configuration for file-backed reads |

## MCP Client Entry

Represents the live Trade Republic server launch for one client. Each live entry points to the same file store and path. Simulation entries own separate commands/configuration and never receive live session state.

## Account Cash Rows

The current websocket API returns cash as rows keyed by account and currency. Total cash comes from `cash`; order-available cash comes from the separate `availableCash` topic.

| Field | Source | Use |
|---|---|---|
| Account number | Cash row `accountNumber` | Pair total and available rows when present; never expose it in diagnostics |
| Currency | Cash row `currencyId` | Select one unambiguous currency row and prevent cross-currency sums |
| Amount | Cash row `amount` | Normalize to `MoneyAmount` |

## Portfolio and Favorite Items

| Entity | Current shape | Normalized fields |
|---|---|---|
| Portfolio category | `categories[].positions[]` | Flattened position rows |
| Portfolio position | `isin`, `netSize`, `averageBuyIn`; market value may be absent | Quantity, identity, optional average price; absent current value stays unknown |
| Favorite item | `isin` and flattened `core.tickerSymbol`, `core.shortName`, `core.currency` | `InstrumentIdentity` |
