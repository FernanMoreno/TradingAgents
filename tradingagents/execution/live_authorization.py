"""Shared, fail-closed authorization for real-money execution paths."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

LIVE_CONFIRMATION_PHRASE = "I accept real-money trading"


class LiveAuthorizationError(RuntimeError):
    """Stable denial code for a missing live-execution prerequisite."""

    def __init__(self, code: str, *, details: str | None = None):
        self.code = code
        self.details = details
        super().__init__(code)


@dataclass(frozen=True)
class LiveAuthorizationReceipt:
    checked_at: str
    evaluation_fingerprint: str
    protection_mode: str
    policy_hash: str | None = None


def _resolve(value: Any) -> Any:
    return value() if callable(value) else value


def require_live_authorization(
    config,
    *,
    confirmation: str | None,
    capabilities: Any,
    evaluation_report: Any,
    mode: str = "live",
    kill_switch_active: bool | Any = False,
) -> LiveAuthorizationReceipt:
    """Require every live gate before an automatic order may reach a broker.

    Callers can pass lazy providers for venue capabilities, paper evaluation,
    and kill-switch state. Earlier denials avoid touching those dependencies.
    """
    if mode != "live":
        raise LiveAuthorizationError("not_live_mode")
    if not getattr(config, "allow_live", False):
        raise LiveAuthorizationError("live_disabled")
    if confirmation != LIVE_CONFIRMATION_PHRASE:
        raise LiveAuthorizationError("confirmation_required")
    if _resolve(kill_switch_active):
        raise LiveAuthorizationError("kill_switch_active")
    protection = getattr(config, "protection", None)
    if protection is None or not protection.enabled:
        raise LiveAuthorizationError("protection_policy_required")
    if getattr(config, "go_live", None) is None:
        raise LiveAuthorizationError("go_live_criteria_required")

    try:
        capability_value = _resolve(capabilities)
    except Exception:
        raise LiveAuthorizationError("protection_capability_unavailable") from None
    supported = (
        getattr(capability_value, "position_stops", False)
        if protection.entry_protection_mode == "post_fill"
        else getattr(capability_value, "first_fill_protected", False)
    )
    if not supported:
        raise LiveAuthorizationError("protection_capability_unsupported")

    try:
        report = _resolve(evaluation_report)
    except Exception:
        raise LiveAuthorizationError("evaluation_unavailable") from None
    if report is None:
        raise LiveAuthorizationError("evaluation_unavailable")
    if not getattr(report, "passed", False):
        failures = [
            f"{item.get('name', 'unknown')} ({item.get('value')} vs {item.get('threshold')})"
            for item in (getattr(report, "criteria", None) or [])
            if isinstance(item, dict) and not item.get("ok", False)
        ]
        raise LiveAuthorizationError(
            "evaluation_failed", details=", ".join(failures) or None
        )
    fingerprint = getattr(report, "fingerprint", None)
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        raise LiveAuthorizationError("evaluation_provenance_missing")

    return LiveAuthorizationReceipt(
        checked_at=datetime.now(timezone.utc).isoformat(),
        evaluation_fingerprint=fingerprint,
        protection_mode=protection.entry_protection_mode,
    )


def build_live_evaluation_report(config, store, price_series):
    """Verify the audit chain and produce the exact paper-readiness report."""
    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.config import ExecutionDisabled
    from tradingagents.execution.evaluation import build_report

    audit = AuditLog(store)
    valid, bad_seq = audit.verify()
    if not valid:
        raise ExecutionDisabled(f"audit chain is invalid at sequence {bad_seq}")
    return build_report(
        audit.events(),
        store.all_intents(),
        config.limits,
        price_series,
        config.go_live,
        require_protection=(config.protection is not None and config.protection.enabled),
        protection_policy=config.protection,
    )


def market_price_series(symbol: str):
    """Return daily closes for paper evaluation, or None without usable prices."""
    from tradingagents.dataflows.stockstats_utils import load_ohlcv
    from tradingagents.dataflows.utils import get_current_date

    try:
        data = load_ohlcv(symbol, get_current_date())
    except Exception:
        return None
    if data is None or data.empty or "Date" not in data or "Close" not in data:
        return None
    return data.set_index("Date")["Close"].astype(float)


__all__ = [
    "LIVE_CONFIRMATION_PHRASE", "LiveAuthorizationError", "LiveAuthorizationReceipt",
    "build_live_evaluation_report", "market_price_series", "require_live_authorization",
]
