# Implementation Plan: Read Trade Republic Account and Favorites Through MCP

**Branch**: `032-execution-integrity` | **Date**: 2026-12-07 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `specs/040-traderepublic-file-session/spec.md`

## Summary

Allow the live Trade Republic adapter to load an authenticated session from the existing owner-only file store without requiring a phone number in MCP client configuration, and normalize current account and favorites response shapes. Keep phone validation mandatory for CLI sign-in and phone-keyed OS keyring sessions. Configure only the live MCP entries in Codex, Claude, and OpenCode to use the same private file path; leave both simulation entries untouched.

## Technical Context

**Language/Version**: Python 3.11+

**Primary Dependencies**: Existing Trade Republic client, `httpx`, `keyring` optional extra, FastMCP

**Storage**: Owner-only JSON session file (`0600`) or existing OS keyring

**Testing**: Pytest unit and adapter tests with current-shape fixtures, MCP configuration inspection, focused read-only live MCP calls after successful CLI authentication and server restart

**Target Platform**: Linux/WSL user session shared by Codex, Claude, and OpenCode

**Project Type**: Python CLI and stdio MCP server

**Performance Goals**: No additional network calls or retries during client construction

**Constraints**: Never store the phone number in MCP configuration; never print or expose cookies; CLI login still requires the phone; preserve existing keyring semantics; do not modify transparent or blind simulation configuration.

**Scale/Scope**: One private session file per configured MCP environment and the live Trade Republic server only

## Constitution Check

`/mnt/c/users/ferna/desktop/tai/.specify/memory/constitution.md` is an unfilled template, not a ratified project constitution. Follow the repository `AI_WORKFLOW.md` and `AGENTS.md`: preserve unrelated state, inspect the final diff, run applicable tests and architecture/composition checks, and do not claim a live read passed unless it actually succeeds. No additional complexity is introduced beyond the file-session capability already present.

## Proposed Design

- `TradeRepublicSession` accepts an absent phone only when explicitly injected with `FileSessionStore`; it uses a stable internal account key because that store is a single configured file and ignores the account argument.
- Starting a login without a phone fails before sending a request. Phone-keyed stores continue to require a valid phone.
- `TradeRepublicBroker._default_client` selects the configured store first. It permits phone-less construction only for file-backed session loading, and it still rejects a missing session.
- Codex, Claude, and OpenCode live MCP entries receive `TRADINGAGENTS_TR_SESSION_STORE=file` and the existing private session path. No phone, PIN, OTP, or cookie is added to client configuration.
- Simulation aliases and their scenario configuration are not changed.
- Parse current cash and available-cash arrays without conflating balances; pair rows by currency/account and reject ambiguity.
- Flatten current portfolio category positions; retain unavailable market values as incomplete so the existing live risk gates fail closed.
- Keep `averageBuyIn` unavailable when its currency cannot be established from the position or consistent instrument metadata. Use `notionalCurrency` only when listing metadata is absent or complete and consistent; never infer it from conflicting or incomplete listings.
- Accept nested or flattened dotted instrument fields in watchlists.
- Forward `TRADINGAGENTS_TR_SESSION_FILE` through the MCP launcher's explicit environment allowlist so file-backed sessions survive the process boundary.
- Dispatch every synchronous service method registered as a live/simulation MCP tool through `asyncio.to_thread`; preserve the simulator's service-level lock and the existing sanitized error boundary.
- Do not mark a restored session fresh based on client-construction time. Revalidate it through the existing web-session refresh before its first authenticated operation in each newly constructed client.

## Contracts and Boundaries

- **Login contract**: CLI login requires a normalized international phone number; PIN and verification codes are transient.
- **File-session contract**: Reads may load an existing session without a phone; the file store remains owner-only and validates its permissions before reading.
- **Keyring contract**: Keyring session lookup continues to use the configured phone as the account key.
- **MCP config contract**: The live server receives only file-store selection and session-file path; simulation server settings remain byte-for-byte unchanged.
- **Error contract**: Missing or unreadable sessions fail closed and never fall back to another account, the browser, or a simulated service.

## Validation Strategy

Run focused session, broker, provider, and MCP tests covering file-store-without-phone, current cash/portfolio/watchlist payloads, unavailable average-price currency, fail-closed ambiguity, worker-thread dispatch, and restored-session refresh. Run the existing Trade Republic MCP tests, the full applicable test suite, Ruff, Import Linter, and `project-composition-check`. Inspect MCP configuration diffs and confirm simulation entries are unchanged. After CLI authentication completes, make read-only account and favorites calls through a fresh MCP server while suppressing balances, account identifiers, and session details in verification output; ask the user to reload already-running MCP hosts if their process does not refresh.

## Risks

- A session file can expire; this change does not automate reauthentication. The CLI must be used again with a phone when that happens.
- Codex, Claude, and OpenCode must use the same WSL home and session-file path. A separate Windows-side installation cannot read the WSL file directly.
- The Trade Republic session is bearer authentication material; the existing `0600` requirement remains mandatory.

## Project Structure

```text
tradingagents/execution/broker/traderepublic/client.py
tradingagents/execution/broker/traderepublic/broker.py
cli/traderepublic_commands.py
tests/test_traderepublic_session.py
tests/test_execution_broker.py
~/.codex/config.toml
~/.claude.json
~/.config/opencode/opencode.json
```

**Structure Decision**: Extend the existing Trade Republic session/client boundary and update only the live MCP environment in each configured client. Keep code, tests, and existing session stores in their current modules.
