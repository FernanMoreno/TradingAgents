# Quickstart: Validate Private Trade Republic MCP Session

## Preconditions

- Complete CLI sign-in locally using file storage.
- Confirm the session file is present and mode `0600`.
- Configure the live MCP client to use that same file path.
- Restart the MCP host so the live server process receives the updated store settings.

## Validation

1. Call `tr_account_snapshot` and `tr_watchlists` through the live MCP.
2. Confirm both calls return successfully and their normal response shapes are intact.
3. Keep account values out of logs or screenshots; record only success/failure and observation timestamps.
4. Inspect the live MCP configuration to confirm it has no phone, PIN, OTP, or cookie values.
5. Compare the transparent and blind simulation entries with the pre-change configuration and confirm they are unchanged.

If the session has expired, sign in again with the CLI. The MCP does not initiate login or fall back to browser cookies.
