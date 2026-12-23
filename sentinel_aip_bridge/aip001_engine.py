"""AIP-001 v1.1 Reference Engine: Ed25519 Envelopes, Capability Tokens,
Single-Use Nonce / Hash-Chained Replay Ledger, and 15-State Lifecycle Machine.

Closes Audit Findings F25 (missing AIP-001 reference engine) and F08 (expiry & replay ledger),
and enforces F21 (refuses test-only key IDs outside explicit test mode).
"""

from __future__ import annotations

import base64
import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .council_roster import validate_node_id
from .jcs_rfc8785 import canonicalize_bytes, sha256_canonical

TEST_KEY_PREFIXES = ("test-", "test_", "TEST-", "TEST_")

SIGNED_ENVELOPE_HEADERS = (
    "protocol",
    "message_id",
    "task_id",
    "correlation_id",
    "sender",
    "recipient",
    "message_type",
    "timestamp",
    "nonce",
    "task",
    "evidence",
    "authorization",
)


def parse_utc_timestamp(value: object) -> datetime:
    """Parse an ISO-8601 timestamp with explicit timezone and convert to UTC."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Timestamp must be a non-empty ISO-8601 string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        raise ValueError("Timestamp must include an explicit timezone offset (UTC required)")
    return dt.astimezone(timezone.utc)


class Ed25519KeyRegistry:
    """Registry of trusted Ed25519 public keys with F21 test-key refusal."""

    def __init__(self, allow_test_keys: bool = False) -> None:
        self._keys: dict[str, Ed25519PublicKey] = {}
        self.allow_test_keys = allow_test_keys

    def register(self, key_id: str, public_key: Ed25519PublicKey) -> None:
        if not key_id or not key_id.strip():
            raise ValueError("key_id must be non-empty")
        if not self.allow_test_keys and key_id.startswith(TEST_KEY_PREFIXES):
            raise ValueError(f"Refusing test-only key_id {key_id!r} outside test mode (F21)")
        self._keys[key_id] = public_key

    def get(self, key_id: str) -> Ed25519PublicKey:
        if not self.allow_test_keys and key_id.startswith(TEST_KEY_PREFIXES):
            raise ValueError(f"Refusing test-only key_id {key_id!r} outside test mode (F21)")
        if key_id not in self._keys:
            raise KeyError(f"Unknown key_id: {key_id!r}")
        return self._keys[key_id]


class ReplayDecisionLedger:
    """SQLite-backed single-use nonce replay store + SHA-256 hash-chained decision log."""

    GENESIS_HASH = "0" * 64

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._conn = sqlite3.connect(str(db_path))
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS consumed_nonces (
                    scope TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    consumed_at TEXT NOT NULL,
                    PRIMARY KEY (scope, nonce)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS decision_ledger (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_at TEXT NOT NULL,
                    trace_id TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL
                )
                """
            )

    def consume_nonce(self, scope: str, nonce: str, now_utc: datetime | None = None) -> bool:
        """Atomically record a nonce. Returns True if fresh, False if replayed."""
        if not nonce or not nonce.strip():
            return False
        ts = (now_utc or datetime.now(timezone.utc)).isoformat()
        try:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO consumed_nonces (scope, nonce, consumed_at) VALUES (?, ?, ?)",
                    (scope, nonce.strip(), ts),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def append_decision(
        self,
        trace_id: str,
        decision: str,
        reason: str,
        payload: Mapping[str, Any],
        now_utc: datetime | None = None,
    ) -> str:
        """Append a tamper-evident SHA-256 hash-chained decision record."""
        ts = (now_utc or datetime.now(timezone.utc)).isoformat()
        payload_bytes = canonicalize_bytes(dict(payload))
        payload_json = payload_bytes.decode("utf-8")

        cur = self._conn.execute(
            "SELECT entry_hash FROM decision_ledger ORDER BY seq DESC LIMIT 1"
        )
        row = cur.fetchone()
        prev_hash = row[0] if row else self.GENESIS_HASH

        chain_input = canonicalize_bytes(
            {
                "recorded_at": ts,
                "trace_id": trace_id,
                "decision": decision,
                "reason": reason,
                "payload_json": payload_json,
                "prev_hash": prev_hash,
            }
        )
        entry_hash = hashlib.sha256(chain_input).hexdigest()

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO decision_ledger
                    (recorded_at, trace_id, decision, reason, payload_json, prev_hash, entry_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, trace_id, decision, reason, payload_json, prev_hash, entry_hash),
            )
        return entry_hash

    def has_prior_denial(self, trace_id: str) -> bool:
        """Return True if trace_id already has a BLOCKED/DENIED record (closes F08)."""
        cur = self._conn.execute(
            """
            SELECT 1 FROM decision_ledger
            WHERE trace_id = ? AND decision IN ('BLOCKED', 'DENIED', 'REJECTED')
            LIMIT 1
            """,
            (trace_id,),
        )
        return cur.fetchone() is not None

    def verify_chain(self) -> tuple[bool, int]:
        """Recompute the entire SHA-256 chain from genesis. Returns (is_valid, count)."""
        cur = self._conn.execute(
            """
            SELECT recorded_at, trace_id, decision, reason, payload_json, prev_hash, entry_hash
            FROM decision_ledger ORDER BY seq ASC
            """
        )
        rows = cur.fetchall()
        expected_prev = self.GENESIS_HASH
        for recorded_at, trace_id, decision, reason, payload_json, prev_hash, entry_hash in rows:
            if prev_hash != expected_prev:
                return False, len(rows)
            chain_input = canonicalize_bytes(
                {
                    "recorded_at": recorded_at,
                    "trace_id": trace_id,
                    "decision": decision,
                    "reason": reason,
                    "payload_json": payload_json,
                    "prev_hash": prev_hash,
                }
            )
            if hashlib.sha256(chain_input).hexdigest() != entry_hash:
                return False, len(rows)
            expected_prev = entry_hash
        return True, len(rows)

    def close(self) -> None:
        self._conn.close()


class LifecycleState(str, Enum):
    """Exact 15-state lifecycle from AIP-001 v1.1 Section 3."""

    RECEIVED = "RECEIVED"
    CAPABILITY_CHECK = "CAPABILITY_CHECK"
    REFERRAL_PROPOSED = "REFERRAL_PROPOSED"
    AUTHORIZATION_CHECK = "AUTHORIZATION_CHECK"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
    AUTHORIZED = "AUTHORIZED"
    EXECUTION = "EXECUTION"
    EVIDENCE_RETURNED = "EVIDENCE_RETURNED"
    INDEPENDENT_VERIFICATION = "INDEPENDENT_VERIFICATION"
    REMEDIATION_REQUIRED = "REMEDIATION_REQUIRED"
    RECONCILIATION = "RECONCILIATION"
    ESCALATION = "ESCALATION"
    HUMAN_DECISION = "HUMAN_DECISION"
    REROUTE = "REROUTE"
    CLOSED = "CLOSED"


class TerminalOutcome(str, Enum):
    """Six terminal outcomes on CLOSED from AIP-001 v1.1 Section 3."""

    COMPLETED = "COMPLETED"
    WITH_UNCERTAINTY = "WITH_UNCERTAINTY"
    ESCALATED = "ESCALATED"
    REJECTED = "REJECTED"
    BLOCKED = "BLOCKED"
    UNAVAILABLE = "UNAVAILABLE"


_ALLOWED_TRANSITIONS: Mapping[LifecycleState, frozenset[LifecycleState]] = {
    LifecycleState.RECEIVED: frozenset({LifecycleState.CAPABILITY_CHECK, LifecycleState.CLOSED}),
    LifecycleState.CAPABILITY_CHECK: frozenset(
        {LifecycleState.REFERRAL_PROPOSED, LifecycleState.REROUTE}
    ),
    LifecycleState.REFERRAL_PROPOSED: frozenset(
        {LifecycleState.AUTHORIZATION_CHECK, LifecycleState.CLOSED}
    ),
    LifecycleState.AUTHORIZATION_CHECK: frozenset(
        {LifecycleState.AUTHORIZED, LifecycleState.WAITING_FOR_APPROVAL, LifecycleState.CLOSED}
    ),
    LifecycleState.WAITING_FOR_APPROVAL: frozenset(
        {LifecycleState.AUTHORIZED, LifecycleState.CLOSED}
    ),
    LifecycleState.AUTHORIZED: frozenset({LifecycleState.EXECUTION, LifecycleState.CLOSED}),
    LifecycleState.EXECUTION: frozenset({LifecycleState.EVIDENCE_RETURNED, LifecycleState.CLOSED}),
    LifecycleState.EVIDENCE_RETURNED: frozenset({LifecycleState.INDEPENDENT_VERIFICATION}),
    LifecycleState.INDEPENDENT_VERIFICATION: frozenset(
        {
            LifecycleState.RECONCILIATION,
            LifecycleState.REMEDIATION_REQUIRED,
            LifecycleState.ESCALATION,
        }
    ),
    LifecycleState.REMEDIATION_REQUIRED: frozenset({LifecycleState.INDEPENDENT_VERIFICATION}),
    LifecycleState.RECONCILIATION: frozenset({LifecycleState.HUMAN_DECISION}),
    LifecycleState.ESCALATION: frozenset({LifecycleState.HUMAN_DECISION}),
    LifecycleState.HUMAN_DECISION: frozenset({LifecycleState.CLOSED}),
    LifecycleState.REROUTE: frozenset({LifecycleState.REFERRAL_PROPOSED, LifecycleState.CLOSED}),
    LifecycleState.CLOSED: frozenset(),
}


class LifecycleTransitionError(RuntimeError):
    """Raised when a task attempts an illegal AIP-001 state transition."""


class TaskLifecycleMachine:
    """Fail-closed 15-state AIP-001 task lifecycle tracker with A7 dissent lock."""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        self.state = LifecycleState.RECEIVED
        self.terminal_outcome: TerminalOutcome | None = None
        self.history: list[tuple[LifecycleState, str]] = [(LifecycleState.RECEIVED, "init")]
        self.dissent_active: bool = False
        self.dissent_id: str | None = None
        self.dissent_cleared_by: str | None = None

    def transition(
        self,
        next_state: LifecycleState,
        reason: str = "",
        terminal_outcome: TerminalOutcome | None = None,
    ) -> LifecycleState:
        allowed = _ALLOWED_TRANSITIONS[self.state]
        if next_state not in allowed:
            raise LifecycleTransitionError(
                f"Illegal transition {self.state.value} -> {next_state.value} for task {self.task_id}"
            )
        if next_state == LifecycleState.CLOSED:
            if terminal_outcome is None:
                raise LifecycleTransitionError("Transition to CLOSED requires a TerminalOutcome")
            if self.dissent_active and terminal_outcome == TerminalOutcome.COMPLETED:
                raise LifecycleTransitionError(
                    "Cannot close as COMPLETED while AIP001:A7 protected dissent is unresolved"
                )
            self.terminal_outcome = terminal_outcome
        elif terminal_outcome is not None:
            raise LifecycleTransitionError("TerminalOutcome is only valid when entering CLOSED")

        self.state = next_state
        self.history.append((next_state, reason))
        return self.state

    def raise_protected_dissent(self, node_id: str, dissent_id: str, reason: str) -> None:
        """Record task-scoped AIP001:A7 protected dissent and force ESCALATION."""
        canonical = validate_node_id(node_id)
        if canonical != "AIP001:A7":
            raise ValueError(f"Only AIP001:A7 may file protected dissent, got {canonical}")
        if not dissent_id.strip():
            raise ValueError("dissent_id must be non-empty")
        self.dissent_active = True
        self.dissent_id = dissent_id.strip()
        if self.state == LifecycleState.INDEPENDENT_VERIFICATION:
            self.transition(LifecycleState.ESCALATION, f"A7 dissent {self.dissent_id}: {reason}")

    def clear_dissent_with_human_receipt(
        self, dissent_override_id: str, remediation_ref: str, human_id: str
    ) -> None:
        """Clear A7 dissent only with an exact dissent_id match and remediation reference."""
        if not self.dissent_active:
            raise ValueError("No active dissent to clear")
        if dissent_override_id != self.dissent_id:
            raise ValueError("dissent_override_id does not match active A7 dissent")
        if not remediation_ref.strip() or not human_id.strip():
            raise ValueError("Both remediation_ref and human_id are required to clear dissent")
        self.dissent_active = False
        self.dissent_cleared_by = f"{human_id}:{remediation_ref}"


@dataclass(frozen=True)
class VerificationOutcome:
    ok: bool
    reason: str
    envelope_hash: str | None = None
    token_hash: str | None = None


class AIP001Engine:
    """Signs and verifies AIP-001 v1.1 referral envelopes and human capability tokens."""

    def __init__(
        self,
        expected_audience: str,
        key_registry: Ed25519KeyRegistry,
        ledger: ReplayDecisionLedger,
    ) -> None:
        if not expected_audience.strip():
            raise ValueError("expected_audience must be non-empty")
        self.expected_audience = expected_audience.strip()
        self.key_registry = key_registry
        self.ledger = ledger

    @staticmethod
    def sign_capability_token(
        token_body: Mapping[str, Any],
        human_private_key: Ed25519PrivateKey,
        key_id: str,
    ) -> dict[str, Any]:
        """Sign an inner human capability token using RFC 8785 JCS + SHA-256 + Ed25519."""
        body = {k: v for k, v in token_body.items() if k != "signature"}
        payload_hash = sha256_canonical(body)
        sig_bytes = human_private_key.sign(canonicalize_bytes(body))
        signed = dict(body)
        signed["signature"] = {
            "alg": "Ed25519",
            "key_id": key_id,
            "payload_hash": payload_hash,
            "sig": base64.b64encode(sig_bytes).decode("ascii"),
        }
        return signed

    @staticmethod
    def sign_envelope(
        envelope_headers: Mapping[str, Any],
        sender_private_key: Ed25519PrivateKey,
        key_id: str,
    ) -> dict[str, Any]:
        """Sign an AIP-001 referral envelope over the 12 canonical header fields."""
        missing = [h for h in SIGNED_ENVELOPE_HEADERS if h not in envelope_headers]
        if missing:
            raise ValueError(f"Missing required AIP-001 envelope headers: {missing}")
        signed_part = {h: envelope_headers[h] for h in SIGNED_ENVELOPE_HEADERS}
        payload_hash = sha256_canonical(signed_part)
        task_sha256 = sha256_canonical(signed_part["task"])
        sig_bytes = sender_private_key.sign(canonicalize_bytes(signed_part))
        result = dict(signed_part)
        result["integrity"] = {
            "alg": "Ed25519",
            "key_id": key_id,
            "canonicalization": "RFC8785",
            "payload_hash": payload_hash,
            "task_sha256": task_sha256,
            "sig": base64.b64encode(sig_bytes).decode("ascii"),
        }
        return result

    def verify_capability_token(
        self,
        token: Mapping[str, Any],
        expected_task_id: str,
        now_utc: datetime | None = None,
    ) -> VerificationOutcome:
        now = now_utc or datetime.now(timezone.utc)
        sig_block = token.get("signature")
        if not isinstance(sig_block, Mapping):
            return VerificationOutcome(False, "Missing capability_token signature block")

        if token.get("issuer") != "HUMAN_OPERATOR":
            return VerificationOutcome(False, "Capability token issuer must be HUMAN_OPERATOR")
        if token.get("audience") != self.expected_audience:
            return VerificationOutcome(False, "Capability token audience mismatch")
        if token.get("task_id") != expected_task_id:
            return VerificationOutcome(False, "Capability token task_id mismatch")

        try:
            expires_at = parse_utc_timestamp(token.get("expires_at"))
        except ValueError as exc:
            return VerificationOutcome(False, f"Invalid token expires_at: {exc}")
        if now >= expires_at:
            return VerificationOutcome(False, "Capability token expired")

        body = {k: v for k, v in token.items() if k != "signature"}
        computed_hash = sha256_canonical(body)
        if sig_block.get("payload_hash") != computed_hash:
            return VerificationOutcome(False, "Capability token payload_hash mismatch")

        try:
            pub_key = self.key_registry.get(str(sig_block.get("key_id", "")))
            sig_bytes = base64.b64decode(str(sig_block.get("sig", "")), validate=True)
            pub_key.verify(sig_bytes, canonicalize_bytes(body))
        except (KeyError, ValueError, InvalidSignature) as exc:
            return VerificationOutcome(False, f"Capability token signature failed: {exc}")

        nonce = str(token.get("nonce", "")).strip()
        if not self.ledger.consume_nonce("capability_token", nonce, now_utc=now):
            return VerificationOutcome(False, "Capability token nonce missing or replayed")

        return VerificationOutcome(True, "ok", token_hash=computed_hash)

    def verify_envelope(
        self,
        envelope: Mapping[str, Any],
        now_utc: datetime | None = None,
    ) -> VerificationOutcome:
        """Verify structure, audience, sender/recipient IDs, hashes, Ed25519 signature,
        replay nonce, and inner human capability token (when consequential)."""
        now = now_utc or datetime.now(timezone.utc)

        missing = [h for h in SIGNED_ENVELOPE_HEADERS if h not in envelope]
        if missing:
            return VerificationOutcome(False, f"Missing envelope headers: {missing}")

        if envelope.get("aud") and envelope.get("aud") != self.expected_audience:
            return VerificationOutcome(False, "Envelope aud mismatch")

        try:
            validate_node_id(envelope["sender"])
            validate_node_id(envelope["recipient"])
        except ValueError as exc:
            return VerificationOutcome(False, f"Invalid council node ID: {exc}")

        integrity = envelope.get("integrity")
        if not isinstance(integrity, Mapping):
            return VerificationOutcome(False, "Missing envelope integrity block")

        signed_part = {h: envelope[h] for h in SIGNED_ENVELOPE_HEADERS}
        computed_hash = sha256_canonical(signed_part)
        computed_task_hash = sha256_canonical(signed_part["task"])

        if integrity.get("payload_hash") != computed_hash:
            return VerificationOutcome(False, "Envelope payload_hash mismatch")
        if integrity.get("task_sha256") != computed_task_hash:
            return VerificationOutcome(False, "Envelope task_sha256 mismatch")

        try:
            pub_key = self.key_registry.get(str(integrity.get("key_id", "")))
            sig_bytes = base64.b64decode(str(integrity.get("sig", "")), validate=True)
            pub_key.verify(sig_bytes, canonicalize_bytes(signed_part))
        except (KeyError, ValueError, InvalidSignature) as exc:
            return VerificationOutcome(False, f"Envelope Ed25519 verification failed: {exc}")

        nonce = str(envelope.get("nonce", "")).strip()
        if not self.ledger.consume_nonce("envelope", nonce, now_utc=now):
            return VerificationOutcome(False, "Envelope nonce missing or replayed")

        auth = envelope.get("authorization")
        token_hash: str | None = None
        if isinstance(auth, Mapping) and auth.get("consequential"):
            token = auth.get("capability_token")
            if not isinstance(token, Mapping):
                return VerificationOutcome(False, "Consequential task missing capability_token")
            tok_res = self.verify_capability_token(
                token, expected_task_id=str(envelope["task_id"]), now_utc=now
            )
            if not tok_res.ok:
                return tok_res
            token_hash = tok_res.token_hash

        self.ledger.append_decision(
            trace_id=str(envelope["task_id"]),
            decision="VERIFIED",
            reason="envelope_verified",
            payload={"envelope_hash": computed_hash, "token_hash": token_hash},
            now_utc=now,
        )
        return VerificationOutcome(
            True, "ok", envelope_hash=computed_hash, token_hash=token_hash
        )
