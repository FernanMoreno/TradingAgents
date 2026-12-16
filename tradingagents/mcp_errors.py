"""Versioned, secret-safe error contract for the Trade Republic MCP surface."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PublicToolError:
    code: str
    recovery: str


PUBLIC_ERRORS = {
    "stale_data": PublicToolError("stale_data", "Refresh the quote or snapshot, then retry after validation."),
    "disconnected": PublicToolError("disconnected", "Wait for stream recovery, then read status before retrying."),
    "unavailable_input": PublicToolError("unavailable_input", "Check required account, listing, and market inputs."),
    "policy_refusal": PublicToolError("policy_refusal", "Review the active mandate and approval policy."),
    "resource_contention": PublicToolError("resource_contention", "Wait for the active operation to finish."),
    "submission_unknown": PublicToolError(
        "submission_unknown", "Read request and broker status. Do not submit again until reconciled."
    ),
    "internal_error": PublicToolError("internal_error", "Use the correlation ID to inspect the local service log."),
}


class McpServiceError(RuntimeError):
    """A known, safe MCP failure with a stable public code."""

    def __init__(self, code: str):
        if code not in PUBLIC_ERRORS:
            raise ValueError("unknown public MCP error code")
        self.public_error = PUBLIC_ERRORS[code]
        super().__init__(code)
