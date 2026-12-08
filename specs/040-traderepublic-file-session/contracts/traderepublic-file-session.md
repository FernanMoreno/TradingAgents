# Contract: Trade Republic File Session

## Live MCP startup

- With file storage selected and a valid owner-only session file, the live client may load authenticated session cookies without a phone number.
- With file storage selected but no valid session, the client fails closed with a safe missing-session error.
- With keyring storage selected, a valid phone number remains required to select the session.
- The live MCP configuration contains the storage kind and private path only; it does not contain phone, PIN, OTP, or cookie values.

## CLI login

- CLI login requires a normalized international phone number before requesting a PIN or making a request.
- PIN and authenticator code are supplied transiently and are not stored.
- File-backed session data is written owner-only.

## Scope boundary

Only the live Trade Republic MCP entries change. Transparent and blind scenario MCP entries retain their current configuration and remain unable to load the live session.

## Current account and favorites payloads

- `cash` and `availableCash` are separate reads. Each may return rows with `accountNumber`, `currencyId`, and `amount`.
- The provider selects exactly one compatible row for each cash value. It pairs currencies and account numbers when present; it does not sum currencies or substitute total cash for available cash.
- An empty, mismatched, or ambiguous cash response fails closed.
- `compactPortfolioByType.categories[].positions[]` is flattened. `netSize` is quantity and `averageBuyIn` is cost basis. Missing market value remains unknown and cannot be replaced with cost basis.
- Watchlist instrument fields may be nested under `core` or flattened as dotted keys such as `core.tickerSymbol`.
- Account numbers, balances, cookies, phone numbers, PINs, and authenticator codes are omitted from diagnostic output.
