"""Dynamic approval policy (US2): which orders wait for a human, editable at runtime.

``approval_policy.yaml`` is the source of truth; ``PolicyStore`` re-reads it when
its modification time changes and keeps the last valid policy if an edit is
broken. No file means ``manual``: every order waits for a human.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tradingagents.execution.config import HardLimits
from tradingagents.execution.models import OrderIntent, OrderSide


class TelegramAccess(BaseModel):
    """Who may approve from Telegram. Empty lists authorize nobody."""

    model_config = ConfigDict(extra="forbid")

    allowed_chat_ids: list[int] = Field(default_factory=list)
    allowed_user_ids: list[int] = Field(default_factory=list)


class ApprovalPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["manual", "auto", "rules"] = "manual"
    # A separate account-policy switch. `mode=auto` alone can never dispatch live orders.
    allow_live_auto: bool = False
    max_auto_notional: float = Field(default=1000.0, ge=0)
    max_auto_pct: float = Field(default=5.0, ge=0, le=100)
    require_on_weak_evidence: bool = True
    # Share of voting runs that must agree for automatic approval (1.0 = unanimity).
    min_auto_agreement: float = Field(default=1.0, ge=0, le=1)
    expiry_minutes: int = Field(default=60, ge=1, le=24 * 60)
    telegram: TelegramAccess = Field(default_factory=TelegramAccess)

    def hash(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:12]


def needs_approval(intent: OrderIntent, evidence_strength: str | None, policy: ApprovalPolicy,
                   limits: HardLimits) -> tuple[bool, str]:
    """(approval required, reason), with separate opt-in and hard bounds for live auto."""
    if intent.mode == "live":
        if not policy.allow_live_auto:
            return True, "live_account"
        if policy.mode == "manual":
            return True, "manual_mode"
    if policy.mode == "manual":
        return True, "manual_mode"
    if policy.mode == "auto":
        if intent.mode == "live":
            # Live automatic orders always use the policy's explicit notional,
            # portfolio-share, evidence, and consensus bounds.
            notional = intent.qty * intent.limit_price
            if notional > policy.max_auto_notional:
                return True, "above_notional"
            if notional / limits.allocated_capital * 100 > policy.max_auto_pct:
                return True, "above_pct"
            if (policy.require_on_weak_evidence and intent.side == OrderSide.BUY
                    and evidence_strength != "strong"):
                return True, "weak_evidence"
            if policy.min_auto_agreement > 0 and (
                    intent.vote_agreement is None
                    or intent.vote_agreement < policy.min_auto_agreement):
                return True, "weak_consensus"
        return False, "auto_mode"
    notional = intent.qty * intent.limit_price
    if notional > policy.max_auto_notional:
        return True, "above_notional"
    if notional / limits.allocated_capital * 100 > policy.max_auto_pct:
        return True, "above_pct"
    if (policy.require_on_weak_evidence and intent.side == OrderSide.BUY
            and evidence_strength != "strong"):
        return True, "weak_evidence"
    if policy.min_auto_agreement > 0 and (
            intent.vote_agreement is None
            or intent.vote_agreement < policy.min_auto_agreement):
        return True, "weak_consensus"
    return False, "within_rules"


class PolicyStore:
    """The live policy file with last-valid fallback and atomic writes."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._policy = ApprovalPolicy()
        self._mtime: float | None = None
        self.last_error: str | None = None

    def current(self) -> ApprovalPolicy:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return self._policy
        if mtime != self._mtime:
            self._mtime = mtime
            try:
                import yaml

                data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
                self._policy = ApprovalPolicy.model_validate(data)
                self.last_error = None
            except (OSError, ValidationError, ValueError, TypeError) as exc:
                self.last_error = f"approval policy {self.path} ignored, keeping previous: {exc}"
            except Exception as exc:  # yaml.YAMLError; keep the last valid policy
                self.last_error = f"approval policy {self.path} ignored, keeping previous: {exc}"
        return self._policy

    def save(self, policy: ApprovalPolicy) -> None:
        import yaml

        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".approval_policy.", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                yaml.safe_dump(policy.model_dump(), handle, sort_keys=False)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        self._policy, self._mtime, self.last_error = policy, None, None
