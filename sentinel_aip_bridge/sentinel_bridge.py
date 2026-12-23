"""Hardened Sentinel Policy Gate, Ghost-in-the-Gate Tombstone Bridge,
and Explicit-Metadata Swarm Router Guard.

Closes Audit Findings:
  - F01 (High): Risk label normalization + strict allow-list (unknown/empty -> BLOCKED)
  - F02 (Medium): Every non-AUTHORIZED path funnels through _reject() -> ledger + on_reject hook
  - F05 (Medium): Qualified cross-namespace ID ('AIP001:A7') for protected dissent
  - F06 (Medium): Replaces substring keyword matching with explicit risk metadata (unknown = high)
  - F07 (Medium): Routes every swarm router dispatch through SentinelGate.authorize()
  - F08 (Medium): Built-in expires_at UTC enforcement, approval replay block, and denial memory
  - F10 (Low): Safe handling of partial sector telemetry (no KeyError crash)
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping

from .aip001_engine import ReplayDecisionLedger, parse_utc_timestamp
from .council_roster import is_protected_dissent_node, validate_node_id
from .jcs_rfc8785 import canonicalize_bytes, sha256_canonical

ALLOWED_RISK_LEVELS = frozenset({"low", "medium", "high", "critical"})
HUMAN_REVIEW_RISKS = frozenset({"high", "critical"})


class Decision(str, Enum):
    AUTHORIZED = "AUTHORIZED"
    BLOCKED = "BLOCKED"
    HUMAN_REVIEW = "HUMAN_REVIEW"


@dataclass(frozen=True)
class ActionRequest:
    actor: str
    intent: str
    scope: str
    authority: str
    risk: object
    trace_id: str
    aud: str
    protected_dissent_node: str | None = None
    protected_dissent_id: str | None = None


@dataclass(frozen=True)
class HumanApproval:
    approval_id: str
    human_id: str
    trace_id: str
    action: str
    scope: str
    expires_at: str
    signature: str
    dissent_override_id: str | None = None
    justification: str | None = None


@dataclass(frozen=True)
class RejectionEpitaph:
    """Ghost-in-the-Gate compatible tombstone record emitted on every refusal."""

    recorded_at: str
    trace_id: str
    actor: str
    intent: str
    decision: str
    reason: str
    severity: str
    recurrence_key: str
    epitaph_hash: str


class GhostGraveyardBridge:
    """Drop-in on_reject handler that writes Ghost-in-the-Gate JSONL epitaphs."""

    # Rule-first severity floors that cannot be downgraded (mirrors P10 SPEC.md)
    _CRITICAL_REASONS = frozenset(
        {
            "audience_mismatch",
            "unknown_risk_label",
            "prior_denial_active",
            "approval_replayed",
            "protected_dissent_unqualified_id",
        }
    )

    def __init__(self, graveyard_jsonl: str | Path) -> None:
        self.path = Path(graveyard_jsonl)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.records: list[RejectionEpitaph] = []

    def __call__(
        self,
        request: ActionRequest,
        decision: Decision,
        reason: str,
        now_utc: datetime,
    ) -> RejectionEpitaph:
        severity = "critical" if reason in self._CRITICAL_REASONS else "high"
        recurrence_key = hashlib.sha256(
            f"{request.actor}|{request.intent}|{reason}".encode("utf-8")
        ).hexdigest()[:16]
        body = {
            "recorded_at": now_utc.isoformat(),
            "trace_id": request.trace_id,
            "actor": request.actor,
            "intent": request.intent,
            "decision": decision.value,
            "reason": reason,
            "severity": severity,
            "recurrence_key": recurrence_key,
        }
        epitaph_hash = sha256_canonical(body)
        record = RejectionEpitaph(epitaph_hash=epitaph_hash, **body)
        line = canonicalize_bytes({**body, "epitaph_hash": epitaph_hash}).decode("utf-8")
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        self.records.append(record)
        return record


def normalize_risk(risk: object) -> str | None:
    """Normalize risk label against strict allow-list. Returns None for unknown/invalid (F01)."""
    if not isinstance(risk, str):
        return None
    normalized = risk.strip().lower()
    return normalized if normalized in ALLOWED_RISK_LEVELS else None


class SentinelGate:
    """Fail-closed policy gate with universal rejection logging, expiry, and replay checks."""

    def __init__(
        self,
        expected_aud: str,
        ledger: ReplayDecisionLedger,
        approval_verifier: Callable[[ActionRequest, HumanApproval], bool] | None = None,
        on_reject: Callable[[ActionRequest, Decision, str, datetime], Any] | None = None,
    ) -> None:
        if not expected_aud.strip():
            raise ValueError("expected_aud must be non-empty")
        self.expected_aud = expected_aud.strip()
        self.ledger = ledger
        self.approval_verifier = approval_verifier
        self.on_reject = on_reject

    def _reject(
        self,
        request: ActionRequest,
        decision: Decision,
        reason: str,
        now_utc: datetime,
    ) -> Decision:
        """Universal refusal funnel (closes F02): every non-AUTHORIZED path logs and fires on_reject."""
        self.ledger.append_decision(
            trace_id=request.trace_id or "missing-trace-id",
            decision=decision.value,
            reason=reason,
            payload={
                "actor": request.actor,
                "intent": request.intent,
                "scope": request.scope,
                "aud": request.aud,
            },
            now_utc=now_utc,
        )
        if self.on_reject is not None:
            self.on_reject(request, decision, reason, now_utc)
        return decision

    def authorize(
        self,
        request: ActionRequest,
        approval: HumanApproval | None = None,
        now_utc: datetime | None = None,
    ) -> Decision:
        now = now_utc or datetime.now(timezone.utc)

        # 1. Audience binding first
        if not request.aud or request.aud.strip() != self.expected_aud:
            return self._reject(request, Decision.BLOCKED, "audience_mismatch", now)

        # 2. Attribution, intent, scope, trace_id required
        if (
            not request.actor.strip()
            or not request.intent.strip()
            or not request.scope.strip()
            or not request.trace_id.strip()
        ):
            return self._reject(request, Decision.BLOCKED, "missing_required_fields", now)

        # 3. Prior denial memory (F08)
        if self.ledger.has_prior_denial(request.trace_id):
            return self._reject(request, Decision.BLOCKED, "prior_denial_active", now)

        # 4. Strict allow-listed risk normalization (F01)
        risk = normalize_risk(request.risk)
        if risk is None:
            return self._reject(request, Decision.BLOCKED, "unknown_risk_label", now)

        # 5. Qualified protected dissent check (F05)
        dissent_active = False
        if request.protected_dissent_node is not None:
            try:
                canonical = validate_node_id(request.protected_dissent_node)
            except ValueError:
                return self._reject(
                    request, Decision.BLOCKED, "protected_dissent_unqualified_id", now
                )
            if is_protected_dissent_node(canonical):
                dissent_active = True

        # 6. Human approval gate for high/critical risk or active A7 dissent
        if risk in HUMAN_REVIEW_RISKS or dissent_active:
            if approval is None:
                return self._reject(request, Decision.HUMAN_REVIEW, "human_approval_required", now)

            if (
                approval.trace_id != request.trace_id
                or approval.action != request.intent
                or approval.scope != request.scope
            ):
                return self._reject(request, Decision.BLOCKED, "approval_binding_mismatch", now)

            # Built-in UTC expiry enforcement (F08)
            try:
                expires_at = parse_utc_timestamp(approval.expires_at)
            except ValueError:
                return self._reject(request, Decision.BLOCKED, "approval_invalid_expiry", now)
            if now >= expires_at:
                return self._reject(request, Decision.BLOCKED, "approval_expired", now)

            if dissent_active:
                if (
                    not request.protected_dissent_id
                    or approval.dissent_override_id != request.protected_dissent_id
                    or not (approval.justification and approval.justification.strip())
                ):
                    return self._reject(
                        request, Decision.HUMAN_REVIEW, "dissent_override_incomplete", now
                    )

            # Injected cryptographic verifier (fail closed on missing verifier or exception)
            if self.approval_verifier is None:
                return self._reject(request, Decision.BLOCKED, "approval_verifier_missing", now)
            try:
                if not self.approval_verifier(request, approval):
                    return self._reject(request, Decision.BLOCKED, "approval_signature_invalid", now)
            except Exception:
                return self._reject(request, Decision.BLOCKED, "approval_verifier_exception", now)

            # Single-use approval replay prevention (F08)
            if not self.ledger.consume_nonce("human_approval", approval.approval_id, now_utc=now):
                return self._reject(request, Decision.BLOCKED, "approval_replayed", now)

        # 7. Authority presence check
        if not request.authority or not request.authority.strip():
            return self._reject(request, Decision.BLOCKED, "missing_authority", now)

        self.ledger.append_decision(
            trace_id=request.trace_id,
            decision=Decision.AUTHORIZED.value,
            reason="authorized",
            payload={"actor": request.actor, "intent": request.intent, "risk": risk},
            now_utc=now,
        )
        return Decision.AUTHORIZED


@dataclass(frozen=True)
class RiskMetadata:
    """Explicit risk classification replacing fragile substring keyword matching (F06)."""

    risk_level: str | None = None
    mutates_state: bool = True
    touches_prod: bool = False


class GuardedSwarmRouter:
    """Swarm router that classifies impact via explicit metadata and gates every dispatch
    through SentinelGate (closes F06, F07, and F10)."""

    DEFAULT_SECTORS = ("alpha", "beta", "gamma", "delta", "epsilon")

    def __init__(self, sentinel: SentinelGate, sectors: tuple[str, ...] = DEFAULT_SECTORS) -> None:
        self.sentinel = sentinel
        self.sectors = sectors

    @staticmethod
    def classify_risk(metadata: RiskMetadata | None) -> str:
        """Fail-closed risk classification: missing/unknown metadata defaults to 'high' (F06)."""
        if metadata is None:
            return "high"
        if metadata.touches_prod:
            return "critical"
        normalized = normalize_risk(metadata.risk_level)
        if normalized is None:
            return "high"
        if metadata.mutates_state and normalized == "low":
            return "medium"
        return normalized

    def summarize_telemetry(self, telemetry: Mapping[str, float]) -> dict[str, float]:
        """Safely read sector telemetry without KeyError when sectors are missing (F10)."""
        return {sector: float(telemetry.get(sector, 0.0)) for sector in self.sectors}

    def dispatch(
        self,
        *,
        sector: str,
        actor: str,
        intent: str,
        scope: str,
        authority: str,
        trace_id: str,
        aud: str,
        metadata: RiskMetadata | None = None,
        approval: HumanApproval | None = None,
        now_utc: datetime | None = None,
    ) -> tuple[Decision, str | None]:
        """Gate every router dispatch through SentinelGate.authorize() (closes F07)."""
        effective_risk = self.classify_risk(metadata)
        req = ActionRequest(
            actor=actor,
            intent=intent,
            scope=scope,
            authority=authority,
            risk=effective_risk,
            trace_id=trace_id,
            aud=aud,
        )
        decision = self.sentinel.authorize(req, approval=approval, now_utc=now_utc)
        if decision != Decision.AUTHORIZED:
            return decision, None
        bound_sector = sector if sector in self.sectors else self.sectors[0]
        return decision, bound_sector
