"""Canonical AIP-001 Council Roster and Cross-Namespace Role Mapping.

Closes Audit Findings F04 and F05:
  - Establishes AIP001:A1..AIP001:A7 as the single canonical council roster
  - Enforces qualified cross-namespace IDs (e.g. 'AIP001:A7', rejecting bare 'A7')
  - Enforces invariants: no council node may authorize; only AIP001:A7 holds protected dissent
  - Maps legacy Charter Addendum D and Cognitive Circuit Constitution Art. III names
    explicitly to canonical IDs or non-council operational roles
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Mapping


class ConnectionState(str, Enum):
    NOT_CONNECTED = "NOT_CONNECTED"
    UNVERIFIED = "UNVERIFIED"
    AVAILABLE = "AVAILABLE"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class CouncilNode:
    node_id: str
    identity: str
    responsibility: str
    boundary: str
    may_authorize: bool = False
    protected_dissent: bool = False

    def __post_init__(self) -> None:
        if not self.node_id.startswith("AIP001:"):
            raise ValueError(f"Council node_id must be namespace-qualified: {self.node_id!r}")
        if self.may_authorize:
            raise ValueError("AIP-001 invariant violation: no council node may authorize")


@dataclass(frozen=True)
class NodeAttestation:
    node_id: str
    state: ConnectionState
    attestation_ref: str | None
    last_heartbeat_utc: datetime | None

    def is_routeable(self, now_utc: datetime | None = None, max_age_seconds: int = 300) -> bool:
        """Zero-Hearsay cold-start check (AIP-001 §1.2): AVAILABLE + attestation + <=300s heartbeat."""
        if self.state != ConnectionState.AVAILABLE:
            return False
        if not self.attestation_ref or not self.attestation_ref.strip():
            return False
        if self.last_heartbeat_utc is None:
            return False
        now = now_utc or datetime.now(timezone.utc)
        hb = self.last_heartbeat_utc
        if hb.tzinfo is None:
            return False  # Fail closed on naive timestamps
        age = (now - hb).total_seconds()
        return 0 <= age <= max_age_seconds


COUNCIL_ROSTER: Mapping[str, CouncilNode] = {
    "AIP001:A1": CouncilNode(
        node_id="AIP001:A1",
        identity="ChatGPT",
        responsibility="Orchestration and synthesis",
        boundary="Proposes routing only; no cloud or repo writes",
    ),
    "AIP001:A2": CouncilNode(
        node_id="AIP001:A2",
        identity="Gemini",
        responsibility="Multimodal analysis and research",
        boundary="Read-only external data",
    ),
    "AIP001:A3": CouncilNode(
        node_id="AIP001:A3",
        identity="Claude",
        responsibility="Formal reasoning and specification review",
        boundary="Auditing and reasoning only; no write or deploy authority",
    ),
    "AIP001:A4": CouncilNode(
        node_id="AIP001:A4",
        identity="Cloudflare Lee",
        responsibility="Cloud infrastructure and edge operations",
        boundary="Sandboxed; mutating operations need attestation plus a human capability token",
    ),
    "AIP001:A5": CouncilNode(
        node_id="AIP001:A5",
        identity="Codex",
        responsibility="Repository engineering and verification",
        boundary="Scoped branch writes; new code starts UNVERIFIED until test vectors pass",
    ),
    "AIP001:A6": CouncilNode(
        node_id="AIP001:A6",
        identity="Kimi",
        responsibility="Long-context research and discovery",
        boundary="Read-only research; cannot bypass governance",
    ),
    "AIP001:A7": CouncilNode(
        node_id="AIP001:A7",
        identity="Grok",
        responsibility="Adversarial review and independent dissent",
        boundary="Protected dissent; cannot authorize; cannot be outvoted",
        protected_dissent=True,
    ),
}

# Explicit mapping from Charter v2.1 Addendum D & Constitution v1.0 Art. III (closes F04)
LEGACY_ROLE_MAP: Mapping[str, tuple[str, ...]] = {
    # Charter Addendum D
    "charter:owner": ("HUMAN_OPERATOR",),
    "charter:null": ("AIP001:A1", "AIP001:A5"),  # Addendum D merged ChatGPT/Codex as "Null"
    "charter:github_copilot": ("AIP001:A5",),
    "charter:github": ("EXTERNAL_PROVENANCE_STEWARD",),
    "charter:claude": ("AIP001:A3",),
    # Cognitive Circuit Constitution v1.0 Art. III
    "constitution:divergers": ("AIP001:A6", "AIP001:A7"),  # DeepSeek is non-council observer
    "constitution:converger": ("AIP001:A3",),
    "constitution:auditor": ("AIP001:A2",),
    "constitution:hands": ("AIP001:A5",),
    "constitution:ghost": ("LOCAL_FALLBACK:LLAMA3",),
}


def validate_node_id(node_id: object) -> str:
    """Validate that node_id is a fully qualified canonical AIP-001 ID (rejects bare 'A7')."""
    if not isinstance(node_id, str):
        raise ValueError("Council node_id must be a string")
    cleaned = node_id.strip()
    if cleaned not in COUNCIL_ROSTER:
        raise ValueError(
            f"Unqualified or unknown council node_id {node_id!r}; expected one of {sorted(COUNCIL_ROSTER)}"
        )
    return cleaned


def is_protected_dissent_node(node_id: object) -> bool:
    """Return True strictly if node_id is a valid qualified ID with protected_dissent=True."""
    try:
        canonical = validate_node_id(node_id)
    except ValueError:
        return False
    return COUNCIL_ROSTER[canonical].protected_dissent


def resolve_legacy_alias(alias: str) -> tuple[str, ...]:
    """Resolve a Charter Addendum D or Constitution Art. III role to canonical IDs."""
    key = alias.strip().lower()
    if key not in LEGACY_ROLE_MAP:
        raise KeyError(f"Unknown legacy roster alias: {alias!r}")
    return LEGACY_ROLE_MAP[key]
