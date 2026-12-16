"""Shared, fail-closed authorization for real-money execution paths."""

from __future__ import annotations

import hashlib
import json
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


def build_live_evaluation_report(
    config, store, price_series, open_series=None, *, include_shadow: bool = False,
):
    """Verify the audit chain and produce the exact paper-readiness report.

    ``open_series`` supplies daily opens for the next-session entry basis; without
    it those outcomes are not evaluable and the report cannot pass (spec 039).
    Benchmarks follow the analysis graph's ``benchmark_ticker``/``benchmark_map``.
    """
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.execution.audit import AuditLog
    from tradingagents.execution.config import ExecutionDisabled
    from tradingagents.execution.evaluation import build_report

    audit = AuditLog(store)
    valid, bad_seq = audit.verify()
    if not valid:
        raise ExecutionDisabled(f"audit chain is invalid at sequence {bad_seq}")
    events = audit.events()

    def is_shadow(event):
        payload = event.get("payload") or {}
        account_key = payload.get("account_key")
        return (payload.get("environment") == "shadow"
                or payload.get("account_mode") == "shadow"
                or payload.get("mode") == "shadow"
                or isinstance(account_key, str) and account_key.startswith("shadow:"))

    shadow_events = [event for event in events if is_shadow(event)]
    if not include_shadow:
        shadow_intents = {
            intent_id
            for event in shadow_events
            for intent_id in (event.get("intent_id"), (event.get("payload") or {}).get("intent_id"))
            if isinstance(intent_id, str) and intent_id
        }
        events = [event for event in events if not is_shadow(event)]
        intents = [intent for intent in store.all_intents() if intent.intent_id not in shadow_intents]
    else:
        intents = store.all_intents()
    report = build_report(
        events,
        intents,
        config.limits,
        price_series,
        config.go_live,
        require_protection=(config.protection is not None and config.protection.enabled),
        protection_policy=config.protection,
        open_of=open_series,
        costs=getattr(config, "evaluation_costs", None),
        benchmark_ticker=DEFAULT_CONFIG.get("benchmark_ticker"),
        benchmark_map=DEFAULT_CONFIG.get("benchmark_map"),
    )
    included_shadow = bool(include_shadow and shadow_events)
    report.metrics["evidence_scope"] = "paper_plus_shadow" if included_shadow else "paper"
    report.metrics["shadow_evidence_included"] = included_shadow
    report.fingerprint = hashlib.sha256(json.dumps(
        [report.metrics, report.criteria, report.by_tag], sort_keys=True, default=str,
    ).encode()).hexdigest()[:12]
    return report


def _daily_column(symbol: str, column: str):
    from tradingagents.dataflows.stockstats_utils import load_ohlcv
    from tradingagents.dataflows.utils import get_current_date

    try:
        data = load_ohlcv(symbol, get_current_date())
    except Exception:
        return None
    if data is None or data.empty or "Date" not in data or column not in data:
        return None
    return data.set_index("Date")[column].astype(float)


def market_price_series(symbol: str):
    """Return daily closes for paper evaluation, or None without usable prices."""
    return _daily_column(symbol, "Close")


def market_open_series(symbol: str):
    """Return daily opens for the next-session entry basis, or None without usable prices."""
    return _daily_column(symbol, "Open")


__all__ = [
    "LIVE_CONFIRMATION_PHRASE", "LiveAuthorizationError", "LiveAuthorizationReceipt",
    "build_live_evaluation_report", "market_open_series", "market_price_series",
    "require_live_authorization",
]
