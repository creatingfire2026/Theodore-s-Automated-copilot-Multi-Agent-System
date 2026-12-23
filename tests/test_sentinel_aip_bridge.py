"""Comprehensive verification suite for Sentinel + AIP-001 Remediation Kit.

Verifies Audit Findings F01, F02, F04, F05, F06, F07, F08, F10, F21, F24, and F25,
plus Ghost-in-the-Gate JSONL tombstone bridging and SHA-256 ledger tamper detection.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sentinel_aip_bridge import (
    AIP001Engine,
    ActionRequest,
    COUNCIL_ROSTER,
    ConnectionState,
    Decision,
    Ed25519KeyRegistry,
    GhostGraveyardBridge,
    GuardedSwarmRouter,
    HumanApproval,
    LifecycleState,
    LifecycleTransitionError,
    NodeAttestation,
    ReplayDecisionLedger,
    RiskMetadata,
    SentinelGate,
    TaskLifecycleMachine,
    TerminalOutcome,
    canonicalize,
    resolve_legacy_alias,
    validate_node_id,
)

NOW = datetime(2026, 12, 23, 14, 0, 0, tzinfo=timezone.utc)
FUTURE = (NOW + timedelta(hours=1)).isoformat()
PAST = (NOW - timedelta(minutes=5)).isoformat()


# ---------------------------------------------------------------------------
# F24: RFC 8785 (JCS) Canonicalization
# ---------------------------------------------------------------------------
def test_f24_rfc8785_utf8_and_es2015_numbers() -> None:
    # Exact counterexample from Workbook F24: Python json.dumps prints \u00e9 and 1.0
    assert canonicalize({"a": "é", "b": 1.0}) == '{"a":"é","b":1}'
    assert canonicalize(-0.0) == "0"
    assert canonicalize(1e20) == "100000000000000000000"
    assert canonicalize(1e21) == "1e+21"
    assert canonicalize(1e-6) == "0.000001"
    assert canonicalize(1e-7) == "1e-7"
    assert canonicalize(1e-5) == "0.00001"
    assert canonicalize(333333333.33333329) == "333333333.3333333"


def test_f24_rfc8785_utf16_key_sorting_and_nan_rejection() -> None:
    # RFC 8785 §3.2.3: U+1F600 (UTF-16: D83D DE00) must sort BEFORE U+E000 (UTF-16: E000),
    # whereas Python Unicode code-point sort puts U+E000 before U+1F600.
    obj = {"\ue000": 1, "\U0001f600": 2}
    assert canonicalize(obj) == '{"\U0001f600":2,"\ue000":1}'

    with pytest.raises(ValueError):
        canonicalize(math.nan)
    with pytest.raises(ValueError):
        canonicalize(math.inf)


# ---------------------------------------------------------------------------
# F04 & F05: Canonical Council Roster & Qualified IDs
# ---------------------------------------------------------------------------
def test_f04_f05_canonical_roster_and_legacy_mapping() -> None:
    assert len(COUNCIL_ROSTER) == 7
    assert all(not node.may_authorize for node in COUNCIL_ROSTER.values())
    assert COUNCIL_ROSTER["AIP001:A7"].protected_dissent is True
    assert sum(1 for n in COUNCIL_ROSTER.values() if n.protected_dissent) == 1

    # F05: Reject bare 'A7', require 'AIP001:A7'
    assert validate_node_id("AIP001:A7") == "AIP001:A7"
    with pytest.raises(ValueError):
        validate_node_id("A7")

    # F04: Legacy Charter Addendum D & Constitution Art. III mapping
    assert resolve_legacy_alias("charter:null") == ("AIP001:A1", "AIP001:A5")
    assert resolve_legacy_alias("constitution:auditor") == ("AIP001:A2",)

    # Zero-Hearsay heartbeat freshness (<= 300s)
    fresh = NodeAttestation("AIP001:A4", ConnectionState.AVAILABLE, "att-1", NOW - timedelta(seconds=60))
    stale = NodeAttestation("AIP001:A4", ConnectionState.AVAILABLE, "att-1", NOW - timedelta(seconds=301))
    assert fresh.is_routeable(now_utc=NOW) is True
    assert stale.is_routeable(now_utc=NOW) is False


# ---------------------------------------------------------------------------
# F01, F02, F05, F08: Hardened SentinelGate + Ghost in the Gate Bridge
# ---------------------------------------------------------------------------
def test_f01_risk_normalization_and_unknown_blocked(tmp_path: Path) -> None:
    ledger = ReplayDecisionLedger()
    graveyard = GhostGraveyardBridge(tmp_path / "graveyard.jsonl")
    gate = SentinelGate(expected_aud="sentinel-prod", ledger=ledger, on_reject=graveyard)

    def req(risk: object, tid: str) -> ActionRequest:
        return ActionRequest(
            actor="AIP001:A5",
            intent="deploy_worker",
            scope="staging",
            authority="grant-1",
            risk=risk,
            trace_id=tid,
            aud="sentinel-prod",
        )

    # Capitalized/padded high risks MUST require human review (was AUTHORIZED on main!)
    assert gate.authorize(req("High", "t-1"), now_utc=NOW) == Decision.HUMAN_REVIEW
    assert gate.authorize(req("HIGH", "t-2"), now_utc=NOW) == Decision.HUMAN_REVIEW
    assert gate.authorize(req(" high ", "t-3"), now_utc=NOW) == Decision.HUMAN_REVIEW

    # Unknown/empty/non-string risk labels MUST be BLOCKED fail-closed
    assert gate.authorize(req("severe", "t-4"), now_utc=NOW) == Decision.BLOCKED
    assert gate.authorize(req("", "t-5"), now_utc=NOW) == Decision.BLOCKED
    assert gate.authorize(req(None, "t-6"), now_utc=NOW) == Decision.BLOCKED

    # Valid medium risk passes
    assert gate.authorize(req("Medium", "t-7"), now_utc=NOW) == Decision.AUTHORIZED

    # F02: All 6 non-AUTHORIZED paths fired GhostGraveyardBridge and wrote JSONL
    assert len(graveyard.records) == 6
    lines = (tmp_path / "graveyard.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 6
    parsed = json.loads(lines[3])
    assert parsed["reason"] == "unknown_risk_label"
    assert parsed["severity"] == "critical"

    # Hash-chained ledger integrity holds
    ok, count = ledger.verify_chain()
    assert ok is True
    assert count == 7


def test_f05_f08_dissent_expiry_replay_and_prior_denial(tmp_path: Path) -> None:
    ledger = ReplayDecisionLedger()
    graveyard = GhostGraveyardBridge(tmp_path / "graveyard.jsonl")
    gate = SentinelGate(
        expected_aud="sentinel-prod",
        ledger=ledger,
        approval_verifier=lambda _r, a: a.signature == "valid-sig",
        on_reject=graveyard,
    )

    # F05: Bare 'A7' dissent node is rejected fail-closed
    bad_dissent = ActionRequest(
        actor="AIP001:A4",
        intent="deploy",
        scope="edge",
        authority="grant-1",
        risk="low",
        trace_id="t-bare-a7",
        aud="sentinel-prod",
        protected_dissent_node="A7",
        protected_dissent_id="d-1",
    )
    assert gate.authorize(bad_dissent, now_utc=NOW) == Decision.BLOCKED

    # F08: Prior denial memory blocks silent retries on the same trace_id
    retry_clean = ActionRequest(
        actor="AIP001:A4",
        intent="deploy",
        scope="edge",
        authority="grant-1",
        risk="low",
        trace_id="t-bare-a7",
        aud="sentinel-prod",
    )
    assert gate.authorize(retry_clean, now_utc=NOW) == Decision.BLOCKED

    # F08: Expired approval is rejected inside Sentinel
    high_req = ActionRequest(
        actor="AIP001:A4",
        intent="deploy",
        scope="edge",
        authority="grant-1",
        risk="high",
        trace_id="t-exp",
        aud="sentinel-prod",
    )
    expired_approval = HumanApproval(
        approval_id="app-exp",
        human_id="THEODORE",
        trace_id="t-exp",
        action="deploy",
        scope="edge",
        expires_at=PAST,
        signature="valid-sig",
    )
    assert gate.authorize(high_req, approval=expired_approval, now_utc=NOW) == Decision.BLOCKED

    # Valid approval with AIP001:A7 dissent override passes once, then replay is blocked
    dissent_req = ActionRequest(
        actor="AIP001:A4",
        intent="deploy",
        scope="edge",
        authority="grant-1",
        risk="high",
        trace_id="t-ok",
        aud="sentinel-prod",
        protected_dissent_node="AIP001:A7",
        protected_dissent_id="d-99",
    )
    good_approval = HumanApproval(
        approval_id="app-once",
        human_id="THEODORE",
        trace_id="t-ok",
        action="deploy",
        scope="edge",
        expires_at=FUTURE,
        signature="valid-sig",
        dissent_override_id="d-99",
        justification="Verified staging smoke test pass",
    )
    assert gate.authorize(dissent_req, approval=good_approval, now_utc=NOW) == Decision.AUTHORIZED
    # Replaying the exact same approval_id MUST fail closed
    assert gate.authorize(dissent_req, approval=good_approval, now_utc=NOW) == Decision.BLOCKED


# ---------------------------------------------------------------------------
# F06, F07, F10: GuardedSwarmRouter
# ---------------------------------------------------------------------------
def test_f06_f07_f10_router_metadata_sentinel_wiring_and_telemetry() -> None:
    ledger = ReplayDecisionLedger()
    gate = SentinelGate(expected_aud="sentinel-prod", ledger=ledger)
    router = GuardedSwarmRouter(sentinel=gate)

    # F06/F07: Destructive actions without explicit low-risk non-mutating metadata are held
    for destructive_intent in ("delete-prod", "wipe_database", "l0ckdown", "shutdown-core"):
        decision, sector = router.dispatch(
            sector="alpha",
            actor="AIP001:A5",
            intent=destructive_intent,
            scope="prod",
            authority="grant-1",
            trace_id=f"tr-{destructive_intent}",
            aud="sentinel-prod",
            metadata=None,  # Unknown metadata -> high -> HUMAN_REVIEW via Sentinel
            now_utc=NOW,
        )
        assert decision == Decision.HUMAN_REVIEW
        assert sector is None

    # Read-only explicitly classified low-risk action passes through Sentinel
    decision, sector = router.dispatch(
        sector="beta",
        actor="AIP001:A2",
        intent="fetch_metrics",
        scope="readonly",
        authority="grant-1",
        trace_id="tr-read",
        aud="sentinel-prod",
        metadata=RiskMetadata(risk_level="low", mutates_state=False, touches_prod=False),
        now_utc=NOW,
    )
    assert decision == Decision.AUTHORIZED
    assert sector == "beta"

    # F10: Partial telemetry does not raise KeyError
    summary = router.summarize_telemetry({"alpha": 0.4})
    assert summary == {"alpha": 0.4, "beta": 0.0, "gamma": 0.0, "delta": 0.0, "epsilon": 0.0}


# ---------------------------------------------------------------------------
# F21 & F25: AIP-001 Ed25519 Envelope Engine + 15-State Lifecycle + Tamper Check
# ---------------------------------------------------------------------------
def test_f21_test_key_refused_in_production_mode() -> None:
    priv = Ed25519PrivateKey.generate()
    prod_registry = Ed25519KeyRegistry(allow_test_keys=False)
    with pytest.raises(ValueError, match="F21"):
        prod_registry.register("TEST-ONLY-ANCHOR", priv.public_key())


def test_f25_aip001_ed25519_envelope_replay_and_tamper_detection() -> None:
    a1_priv = Ed25519PrivateKey.generate()
    human_priv = Ed25519PrivateKey.generate()

    registry = Ed25519KeyRegistry(allow_test_keys=False)
    registry.register("prod-a1-key", a1_priv.public_key())
    registry.register("prod-human-key", human_priv.public_key())

    ledger = ReplayDecisionLedger()
    engine = AIP001Engine(expected_audience="edge-staging", key_registry=registry, ledger=ledger)

    cap_token = AIP001Engine.sign_capability_token(
        {
            "issuer": "HUMAN_OPERATOR",
            "subject": "AIP001:A4",
            "audience": "edge-staging",
            "task_id": "task-101",
            "resource_allowlist": ["edge_token_shield_v2"],
            "scope": "deploy:staging",
            "nonce": "tok-nonce-001",
            "issued_at": NOW.isoformat(),
            "expires_at": FUTURE,
            "consequential": True,
            "epoch": 1,
        },
        human_priv,
        key_id="prod-human-key",
    )

    envelope = AIP001Engine.sign_envelope(
        {
            "protocol": "AGIS-AIP/1.2",
            "message_id": "msg-001",
            "task_id": "task-101",
            "correlation_id": "corr-001",
            "sender": "AIP001:A1",
            "recipient": "AIP001:A4",
            "message_type": "REFERRAL",
            "timestamp": NOW.isoformat(),
            "nonce": "env-nonce-001",
            "task": {"action": "deploy", "target": "edge_token_shield_v2", "ratio": 1.0},
            "evidence": [{"epistemic": "KNOWN", "verification": "VERIFIED_PASS"}],
            "authorization": {"consequential": True, "capability_token": cap_token},
        },
        a1_priv,
        key_id="prod-a1-key",
    )

    # First verification passes
    res1 = engine.verify_envelope(envelope, now_utc=NOW)
    assert res1.ok is True
    assert res1.envelope_hash is not None
    assert res1.token_hash is not None

    # Second verification of identical envelope fails closed on nonce replay
    res2 = engine.verify_envelope(envelope, now_utc=NOW)
    assert res2.ok is False
    assert "replayed" in res2.reason

    # Tampering with the ledger DB breaks verify_chain()
    ok, count = ledger.verify_chain()
    assert ok is True and count == 1
    ledger._conn.execute("UPDATE decision_ledger SET reason = 'forged' WHERE seq = 1")
    ok_after_tamper, _ = ledger.verify_chain()
    assert ok_after_tamper is False


def test_f25_15_state_lifecycle_and_a7_dissent_lock() -> None:
    sm = TaskLifecycleMachine("task-202")
    assert sm.state == LifecycleState.RECEIVED

    # Illegal jump directly to EXECUTION fails closed
    with pytest.raises(LifecycleTransitionError):
        sm.transition(LifecycleState.EXECUTION)

    sm.transition(LifecycleState.CAPABILITY_CHECK)
    sm.transition(LifecycleState.REFERRAL_PROPOSED)
    sm.transition(LifecycleState.AUTHORIZATION_CHECK)
    sm.transition(LifecycleState.WAITING_FOR_APPROVAL)
    sm.transition(LifecycleState.AUTHORIZED)
    sm.transition(LifecycleState.EXECUTION)
    sm.transition(LifecycleState.EVIDENCE_RETURNED)
    sm.transition(LifecycleState.INDEPENDENT_VERIFICATION)

    # A7 protected dissent forces ESCALATION and blocks COMPLETED until cleared by human receipt
    sm.raise_protected_dissent("AIP001:A7", "dissent-77", "Unverified edge header")
    assert sm.state == LifecycleState.ESCALATION
    sm.transition(LifecycleState.HUMAN_DECISION)

    with pytest.raises(LifecycleTransitionError, match="dissent"):
        sm.transition(LifecycleState.CLOSED, terminal_outcome=TerminalOutcome.COMPLETED)

    sm.clear_dissent_with_human_receipt("dissent-77", "ci-run-98765", "THEODORE")
    sm.transition(LifecycleState.CLOSED, "cleared", terminal_outcome=TerminalOutcome.COMPLETED)
    assert sm.state == LifecycleState.CLOSED
    assert sm.terminal_outcome == TerminalOutcome.COMPLETED
