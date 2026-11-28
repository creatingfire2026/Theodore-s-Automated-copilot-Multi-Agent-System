"""casper CLI: every subcommand, the REPL, fail-closed paths, and the brain can't-execute guarantee.

All keys here are throwaway test keys generated per test. No network: LLM calls are mocked.
"""
import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import casper_cli
from approval_verifier import Ed25519ApprovalVerifier, NonceStore
from audit_log import AuditLog
from casper_cli import (
    BRAIN_TOOL_SPECS, AnthropicClient, BrainError, BrainForbidden, GuardedSession, LocalSession, OpenAIClient,
    brain_from_env, main, run_brain, server_env,
)
from sentinel import Sentinel
from sentinel_gateway import SentinelGateway

REPO_ROOT = Path(__file__).resolve().parent.parent
HAS_MCP = True
try:
    import mcp.client  # noqa: F401
except ImportError:
    HAS_MCP = False
needs_mcp = pytest.mark.skipif(not HAS_MCP, reason="mcp SDK not installed")


@pytest.fixture(autouse=True)
def _hermetic_casper_env(monkeypatch, tmp_path):
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CASPER_LLM_PROVIDER", "CASPER_LLM_MODEL",
                "CASPER_TRANSPORT", "CASPER_SERVER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CASPER_HOME", str(tmp_path / "casper_home"))
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def key():
    return Ed25519PrivateKey.generate()


@pytest.fixture
def world(tmp_path, key, monkeypatch):
    """Gateway with a test key + env pointing a spawned server at the same files."""
    pub = tmp_path / "human.pub.pem"
    pub.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo))
    priv = tmp_path / "test_key.pem"
    priv.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    audit_db, nonce_db = tmp_path / "audit.db", tmp_path / "nonces.db"
    monkeypatch.setenv("SENTINEL_HUMAN_PUBKEY", str(pub))
    monkeypatch.setenv("SENTINEL_APPROVAL_NONCE_DB", str(nonce_db))
    monkeypatch.setenv("SENTINEL_MCP_AUDIT_DB", str(audit_db))
    verifier = Ed25519ApprovalVerifier(audience="sentinel-mcp", trusted_humans={"theodore": key.public_key()},
                                       nonce_store=NonceStore(nonce_db))
    gw = SentinelGateway(Sentinel("sentinel-mcp", human_approval_verifier=verifier), AuditLog(audit_db))

    class W:
        pass
    w = W()
    w.gw, w.key, w.priv, w.audit_db, w.tmp = gw, key, priv, audit_db, tmp_path
    w.local = lambda: LocalSession(gw)
    return w


def _propose(w, capsys, factory=None, args='{"repo": "demo"}', extra=()):
    rc = main(["propose", "git.push", "--args", args, "--intent", "push demo", *extra],
              session_factory=factory or w.local)
    out = capsys.readouterr().out
    assert rc == 0, out
    action_id = next(l.split()[1] for l in out.splitlines() if l.startswith("action_id:"))
    return action_id, out


def _sign_file(w, action_id, name="ok.sig"):
    record = casper_cli.load_proposal(action_id)
    sig = base64.b64encode(w.key.sign(base64.b64decode(record["payload_b64"]))).decode()
    path = w.tmp / name
    path.write_text(sig + "\n")
    return path


def _kinds(w):
    return [e["kind"] for e in AuditLog(w.audit_db).entries()]


# --- status ------------------------------------------------------------------------------
def test_status_local(world, capsys):
    assert main(["status"], session_factory=world.local) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["audience"] == "sentinel-mcp" and status["dry_run"] is True
    assert status["approval_verifier"] == "Ed25519ApprovalVerifier"


def test_status_local_transport_flag_uses_env_config(world, capsys):
    assert main(["--transport", "local", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["audit_log"]["ok"] is True


@needs_mcp
def test_status_mcp_in_memory(world, capsys):
    from mcp_server import build_server
    server = build_server(world.gw)
    assert main(["status"], session_factory=lambda: casper_cli.MCPSession(target=server)) == 0
    assert json.loads(capsys.readouterr().out)["audience"] == "sentinel-mcp"


# --- propose -----------------------------------------------------------------------------
def test_propose_writes_payload_and_proposal_file(world, capsys):
    out_file = world.tmp / "payload.txt"
    action_id, out = _propose(world, capsys, extra=("--scope", "repo:demo", "--out", str(out_file)))
    record = casper_cli.load_proposal(action_id)
    assert record["args"] == {"repo": "demo"}
    assert record["payload_b64"] in out and out_file.read_text().strip() == record["payload_b64"]
    payload = json.loads(base64.b64decode(record["payload_b64"]))
    assert payload["tool"] == "git.push" and payload["scope"] == ["repo:demo"] and payload["intent"] == "push demo"
    prop_file = casper_cli.proposals_dir() / f"{action_id}.json"
    assert oct(prop_file.stat().st_mode & 0o777) == "0o600"
    assert _kinds(world) == ["proposal"]


def test_propose_default_scope(world, capsys):
    action_id, _ = _propose(world, capsys)
    assert casper_cli.load_proposal(action_id)["payload"]["scope"] == ["tool:git.push"]


@pytest.mark.parametrize("bad, rc", [("{not json", 1), ("[1, 2]", 1)])
def test_propose_bad_args_json(world, capsys, bad, rc):
    assert main(["propose", "x", "--args", bad, "--intent", "i"], session_factory=world.local) == rc
    assert _kinds(world) == []


def test_propose_rejected_by_gateway(world, capsys):
    assert main(["propose", "git.push", "--intent", "   "], session_factory=world.local) == 3
    assert "proposal rejected" in capsys.readouterr().err


def test_propose_usage_errors(world):
    assert main(["propose", "x", "--intent", "i", "--risk", "low"], session_factory=world.local) == 2
    assert main(["propose", "x"], session_factory=world.local) == 2


# --- sign --------------------------------------------------------------------------------
def test_sign_prints_phone_commands_and_touches_no_key(world, capsys, monkeypatch):
    action_id, _ = _propose(world, capsys)
    opened = []
    real_load = serialization.load_pem_private_key
    monkeypatch.setattr(serialization, "load_pem_private_key", lambda *a, **k: opened.append(1) or real_load(*a, **k))
    assert main(["sign", "--proposal", action_id]) == 0
    out = capsys.readouterr().out
    record = casper_cli.load_proposal(action_id)
    assert f"P='{record['payload_b64']}'" in out
    assert "magic_sign_receipt.sh" in out and "openssl pkeyutl -sign -rawin" in out
    assert f"casper execute --proposal {action_id}" in out
    assert opened == [] and not list(world.tmp.glob("approval-*.sig"))


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
@pytest.mark.parametrize("variant", ["magic", "openssl"])
def test_sign_printed_commands_really_work(world, capsys, variant):
    """Run the exact printed lines (test key substituted for the real path) and execute with the result."""
    action_id, _ = _propose(world, capsys)
    main(["sign", "--proposal", action_id])
    lines = capsys.readouterr().out.splitlines()
    p_line = next(l for l in lines if l.startswith("P='"))
    if variant == "magic":
        cmd_lines = [next(l for l in lines if "magic_sign_receipt.sh" in l)]
        cmd_lines = [c.replace("~/.sentinel/magic_sign_receipt.sh", str(REPO_ROOT / "magic_sign_receipt.sh"))
                     for c in cmd_lines]
    else:
        i = next(i for i, l in enumerate(lines) if "openssl base64 -d -A" in l)
        cmd_lines = [lines[i], lines[i + 1].replace("~/.sentinel/human_ed25519.pem", str(world.priv))]
    env = {**os.environ, "SENTINEL_HUMAN_KEY": str(world.priv), "SENTINEL_HUMAN_PASS": str(world.tmp / "none")}
    subprocess.run(["sh", "-ec", "\n".join([p_line, *cmd_lines])], cwd=world.tmp, env=env, check=True,
                   stdin=subprocess.DEVNULL)
    sig = world.tmp / f"approval-{action_id}.sig"
    assert main(["execute", "--proposal", action_id, "--approval", str(sig)], session_factory=world.local) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "dry_run"


def test_sign_with_test_key_warns_and_execute_then_replay(world, capsys):
    action_id, _ = _propose(world, capsys)
    assert main(["sign", "--proposal", action_id, "--key", str(world.priv), "--out", "t.sig"]) == 0
    err = capsys.readouterr().err
    assert "THROWAWAY TEST KEYS ONLY" in err
    assert main(["execute", "--proposal", action_id, "--approval", "t.sig"], session_factory=world.local) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "dry_run"
    assert main(["execute", "--proposal", action_id, "--approval", "t.sig"], session_factory=world.local) == 3
    assert "replay" in json.loads(capsys.readouterr().out)["verifier_detail"]
    assert _kinds(world) == ["proposal", "decision", "dry_run_execution", "decision"]


def test_sign_key_refuses_real_key_path(world, capsys, monkeypatch):
    action_id, _ = _propose(world, capsys)
    monkeypatch.setenv("SENTINEL_HUMAN_KEY", str(world.priv))
    assert main(["sign", "--proposal", action_id, "--key", str(world.priv)]) == 1
    assert "real human key" in capsys.readouterr().err
    assert not list(world.tmp.glob("approval-*.sig"))


def test_sign_key_refuses_encrypted_and_non_ed25519(world, capsys):
    action_id, _ = _propose(world, capsys)
    enc = world.tmp / "enc.pem"
    enc.write_bytes(world.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.BestAvailableEncryption(b"pw")))
    assert main(["sign", "--proposal", action_id, "--key", str(enc)]) == 1
    assert "encrypted keys are refused" in capsys.readouterr().err
    from cryptography.hazmat.primitives.asymmetric import ec
    other = world.tmp / "ec.pem"
    other.write_bytes(ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    assert main(["sign", "--proposal", action_id, "--key", str(other)]) == 1


def test_sign_unknown_proposal(world, capsys):
    assert main(["sign", "--proposal", "act-does-not-exist"]) == 1
    assert main(["sign", "--proposal", "../../etc/passwd"]) == 1


def test_sign_refuses_non_base64_payload(world, capsys):
    path = world.tmp / "evil.json"
    path.write_text(json.dumps({"action_id": "act-x", "args": {}, "payload_b64": "abc'; rm -rf ~; '"}))
    assert main(["sign", "--proposal", str(path)]) == 1
    assert "not plain base64" in capsys.readouterr().err


# --- execute -----------------------------------------------------------------------------
def test_execute_dry_run(world, capsys):
    action_id, _ = _propose(world, capsys)
    sig = _sign_file(world, action_id)
    assert main(["execute", "--proposal", action_id, "--approval", str(sig)], session_factory=world.local) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "dry_run" and result["would"]["tool"] == "git.push"


def test_execute_tampered_args_rejected(world, capsys):
    action_id, _ = _propose(world, capsys)
    sig = _sign_file(world, action_id)
    prop = casper_cli.proposals_dir() / f"{action_id}.json"
    record = json.loads(prop.read_text())
    record["args"] = {"repo": "prod"}
    prop.write_text(json.dumps(record))
    assert main(["execute", "--proposal", action_id, "--approval", str(sig)], session_factory=world.local) == 3
    assert "args_sha256" in json.loads(capsys.readouterr().out)["verifier_detail"]
    assert "dry_run_execution" not in _kinds(world)


def test_execute_bad_signature_rejected(world, capsys):
    action_id, _ = _propose(world, capsys)
    other = Ed25519PrivateKey.generate()
    record = casper_cli.load_proposal(action_id)
    (world.tmp / "bad.sig").write_text(base64.b64encode(other.sign(base64.b64decode(record["payload_b64"]))).decode())
    assert main(["execute", "--proposal", action_id, "--approval", "bad.sig"], session_factory=world.local) == 3
    (world.tmp / "junk.sig").write_text("not-base64!!")
    assert main(["execute", "--proposal", action_id, "--approval", "junk.sig"], session_factory=world.local) == 3
    assert "dry_run_execution" not in _kinds(world)


def test_execute_missing_or_empty_approval(world, capsys):
    action_id, _ = _propose(world, capsys)
    assert main(["execute", "--proposal", action_id, "--approval", "nope.sig"], session_factory=world.local) == 1
    (world.tmp / "empty.sig").write_text("  \n")
    assert main(["execute", "--proposal", action_id, "--approval", "empty.sig"], session_factory=world.local) == 1
    assert main(["execute", "--proposal", "act-missing", "--approval", "empty.sig"], session_factory=world.local) == 1
    assert _kinds(world) == ["proposal"]


def test_execute_fails_closed_without_verifier(world, capsys, monkeypatch):
    """No SENTINEL_HUMAN_PUBKEY => no verifier => every execute is rejected, even with a 'valid' signature."""
    action_id, _ = _propose(world, capsys)
    sig = _sign_file(world, action_id)
    monkeypatch.delenv("SENTINEL_HUMAN_PUBKEY")
    assert main(["--transport", "local", "execute", "--proposal", action_id, "--approval", str(sig)]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "rejected"


# --- log ---------------------------------------------------------------------------------
def test_log_tail_and_verify(world, capsys):
    action_id, _ = _propose(world, capsys)
    assert main(["execute", "--proposal", action_id, "--approval", str(_sign_file(world, action_id))],
                session_factory=world.local) == 0
    capsys.readouterr()
    assert main(["log", "-n", "2"]) == 0
    out = capsys.readouterr().out
    assert "chain OK: 3 entries" in out and "dry_run_execution" in out and "proposal " not in out
    assert main(["log", "--json", "-n", "0"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["count"] == 3 and data["verified"] is True


def test_log_missing_db_fails_and_is_not_created(world, capsys):
    missing = world.tmp / "nope.db"
    assert main(["log", "--db", str(missing)]) == 4
    assert not missing.exists()


def test_log_detects_tampering(world, capsys):
    _propose(world, capsys)
    _propose(world, capsys)
    conn = sqlite3.connect(world.audit_db)
    conn.execute("DROP TRIGGER audit_log_no_update")
    conn.execute("UPDATE audit_log SET body = ? WHERE seq = 1", ('{"action_id":"act-forged"}',))
    conn.commit()
    conn.close()
    assert main(["log"]) == 4
    assert "CHAIN BROKEN" in capsys.readouterr().out


# --- REPL --------------------------------------------------------------------------------
def test_repl_runs_commands_and_quits(world, capsys):
    import io
    out = io.StringIO()
    repl = casper_cli.CasperRepl(world.local, stdin=io.StringIO(
        'status\npropose git.push --args \'{"repo":"demo"}\' --intent "push demo"\nproposals\nbogus\n"unterminated\nquit\n'),
        stdout=out)
    assert repl.run() == 0
    printed = capsys.readouterr().out
    assert '"audience": "sentinel-mcp"' in printed and "act-" in printed
    assert "(exit 2)" in out.getvalue() and "parse error" in out.getvalue()
    assert _kinds(world) == ["proposal"]


def test_repl_eof_exits(world):
    import io
    assert casper_cli.CasperRepl(world.local, stdin=io.StringIO(""), stdout=io.StringIO()).run() == 0


def test_repl_completion(world, capsys):
    action_id, _ = _propose(world, capsys)
    repl = casper_cli.CasperRepl(world.local)
    assert {"propose", "proposals"} <= set(repl.completenames("pro"))
    line = "execute --proposal act-"
    assert repl.completedefault("act-", line, len(line) - 4, len(line)) == [action_id]
    assert repl.completedefault("--ap", "execute --ap", 8, 12) == ["--approval"]


def test_no_args_starts_repl(world, monkeypatch):
    started = []
    monkeypatch.setattr(casper_cli.CasperRepl, "run", lambda self: started.append(1) or 0)
    assert main([], session_factory=world.local) == 0 and started == [1]


# --- brain: off by default, fail closed, can never execute ----------------------------------
class ScriptedLLM(casper_cli.LLMClient):
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def complete(self, system, messages, tools):
        self.calls.append({"system": system, "messages": [dict(m) for m in messages], "tools": tools})
        if not self.replies:
            return {"text": "done", "tool_calls": []}
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _call(name, arguments, cid="c1"):
    return {"id": cid, "name": name, "arguments": arguments}


@pytest.fixture
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(urllib.request, "urlopen", boom)


def test_ask_off_without_key_and_no_network(world, capsys, no_network):
    assert main(["ask", "anything"], session_factory=world.local) == 5
    assert "brain is off" in capsys.readouterr().err
    assert _kinds(world) == []


def test_brain_from_env_selection():
    with pytest.raises(BrainError, match="brain is off"):
        brain_from_env({})
    with pytest.raises(BrainError, match="API key is not set"):
        brain_from_env({"CASPER_LLM_PROVIDER": "openai", "ANTHROPIC_API_KEY": "x"})
    with pytest.raises(BrainError, match="unknown"):
        brain_from_env({"CASPER_LLM_PROVIDER": "other", "OPENAI_API_KEY": "x"})
    assert isinstance(brain_from_env({"ANTHROPIC_API_KEY": "k"}), AnthropicClient)
    assert isinstance(brain_from_env({"OPENAI_API_KEY": "k"}), OpenAIClient)
    c = brain_from_env({"OPENAI_API_KEY": "k", "ANTHROPIC_API_KEY": "k", "CASPER_LLM_PROVIDER": "openai",
                        "CASPER_LLM_MODEL": "m1"})
    assert isinstance(c, OpenAIClient) and c.model == "m1"


def test_brain_tool_specs_never_include_execute():
    assert sorted(s["name"] for s in BRAIN_TOOL_SPECS) == ["propose_action", "read_status"]


def test_guarded_session_blocks_execute(world):
    g = GuardedSession(world.local())
    with pytest.raises(BrainForbidden):
        g.call("execute_action", {"action_id": "x", "args": {}, "signature_b64": "x"})
    with pytest.raises(BrainForbidden):
        g.call("anything_else", {})
    with pytest.raises(ValueError):
        GuardedSession(world.local(), allowed=frozenset({"read_status", "execute_action"}))


def test_ask_mocked_llm_reads_proposes_and_cannot_execute(world, capsys):
    llm = ScriptedLLM([
        {"text": "checking", "tool_calls": [_call("read_status", {}, "c1")]},
        {"text": "", "tool_calls": [_call("propose_action", {"tool": "git.push", "args": {"repo": "demo"},
                                                             "intent": "push demo", "scope": ["repo:demo"]}, "c2")]},
        {"text": "", "tool_calls": [_call("execute_action", {"action_id": "act-x", "args": {"repo": "demo"},
                                                             "signature_b64": "AAAA"}, "c3")]},
        {"text": "Proposed a push; please sign it.", "tool_calls": []},
    ])
    assert main(["ask", "push demo"], session_factory=world.local, llm=llm) == 0
    out = capsys.readouterr()
    assert "Proposed a push" in out.out and "refused brain calls: execute_action" in out.out
    assert "REFUSED 'execute_action'" in out.err
    assert _kinds(world) == ["proposal"]  # no decision, no dry_run_execution: execute never reached the gateway
    tool_msgs = [m for m in llm.calls[-1]["messages"] if m["role"] == "tool"]
    assert "not allowed" in json.loads(tool_msgs[-1]["content"])["error"]
    assert all(sorted(t["name"] for t in c["tools"]) == ["propose_action", "read_status"] for c in llm.calls)
    assert len(casper_cli.list_proposal_ids()) == 1


def test_brain_cannot_execute_even_with_valid_signature(world, capsys):
    """Even if the LLM somehow had a real signature, the brain path cannot reach execute_action."""
    action_id, _ = _propose(world, capsys)
    record = casper_cli.load_proposal(action_id)
    sig = base64.b64encode(world.key.sign(base64.b64decode(record["payload_b64"]))).decode()
    llm = ScriptedLLM([{"text": "", "tool_calls": [_call("execute_action", {
        "action_id": action_id, "args": record["args"], "signature_b64": sig})]}])
    result = run_brain("go", llm, world.local(), on_event=lambda m: None)
    assert result["refused"] == ["execute_action"]
    assert _kinds(world) == ["proposal"]
    # the signature is still unused: the human can execute it themselves
    (world.tmp / "s.sig").write_text(sig)
    assert main(["execute", "--proposal", action_id, "--approval", "s.sig"], session_factory=world.local) == 0


@needs_mcp
def test_brain_over_mcp_cannot_execute(world, capsys):
    from mcp_server import build_server
    server = build_server(world.gw)
    llm = ScriptedLLM([
        {"text": "", "tool_calls": [_call("propose_action", {"tool": "t", "args": {}, "intent": "i",
                                                             "scope": ["s"]})]},
        {"text": "", "tool_calls": [_call("execute_action", {"action_id": "a", "args": {}, "signature_b64": "x"})]},
    ])
    result = run_brain("q", llm, casper_cli.MCPSession(target=server), on_event=lambda m: None)
    assert result["refused"] == ["execute_action"] and len(result["proposals"]) == 1
    assert _kinds(world) == ["proposal"]


def test_ask_llm_failure_fails_closed(world, capsys):
    llm = ScriptedLLM([BrainError("LLM HTTP 500")])
    assert main(["ask", "q"], session_factory=world.local, llm=llm) == 5
    assert "nothing executed" in capsys.readouterr().err
    assert _kinds(world) == []


def test_ask_step_limit_fails_closed(world, capsys):
    llm = ScriptedLLM([{"text": "", "tool_calls": [_call("read_status", {})]}] * 10)
    assert main(["ask", "loop", "--max-steps", "3"], session_factory=world.local, llm=llm) == 5
    assert len(llm.calls) == 3


def test_ask_bad_tool_args_reported_to_llm(world, capsys):
    llm = ScriptedLLM([{"text": "", "tool_calls": [_call("propose_action", "not-a-dict"),
                                                   _call("propose_action", {"tool": "t", "args": {}, "intent": " ",
                                                                            "scope": ["s"]}, "c2")]}])
    result = run_brain("q", llm, world.local(), on_event=lambda m: None)
    tool_msgs = [m for m in llm.calls[-1]["messages"] if m["role"] == "tool"]
    assert all("error" in json.loads(m["content"]) for m in tool_msgs)
    assert result["proposals"] == [] and _kinds(world) == []


# --- provider adapters (wire format only; HTTP mocked) --------------------------------------
def test_anthropic_adapter_wire_format(monkeypatch):
    seen = {}

    def fake(url, headers, body, timeout=60.0):
        seen.update(url=url, headers=headers, body=body)
        return {"content": [{"type": "text", "text": "hi"},
                            {"type": "tool_use", "id": "t1", "name": "read_status", "input": {}}]}
    monkeypatch.setattr(casper_cli, "_http_json", fake)
    msgs = [{"role": "user", "content": "q"},
            {"role": "assistant", "text": "", "tool_calls": [_call("read_status", {}, "t0"), _call("x", {}, "t9")]},
            {"role": "tool", "tool_call_id": "t0", "name": "read_status", "content": "{}"},
            {"role": "tool", "tool_call_id": "t9", "name": "x", "content": "{}"}]
    reply = AnthropicClient("k", "m").complete("sys", msgs, BRAIN_TOOL_SPECS)
    assert reply == {"text": "hi", "tool_calls": [{"id": "t1", "name": "read_status", "arguments": {}}]}
    assert seen["headers"]["x-api-key"] == "k" and seen["body"]["system"] == "sys"
    assert [t["name"] for t in seen["body"]["tools"]] == ["read_status", "propose_action"]
    wire = seen["body"]["messages"]
    assert wire[2]["role"] == "user" and [b["tool_use_id"] for b in wire[2]["content"]] == ["t0", "t9"]


def test_openai_adapter_wire_format(monkeypatch):
    seen = {}

    def fake(url, headers, body, timeout=60.0):
        seen.update(headers=headers, body=body)
        return {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "propose_action", "arguments": '{"tool":"t"}'}},
            {"id": "c2", "type": "function", "function": {"name": "read_status", "arguments": "{bad"}}]}}]}
    monkeypatch.setattr(casper_cli, "_http_json", fake)
    msgs = [{"role": "user", "content": "q"},
            {"role": "assistant", "text": "", "tool_calls": [_call("read_status", {}, "c0")]},
            {"role": "tool", "tool_call_id": "c0", "name": "read_status", "content": "{}"}]
    reply = OpenAIClient("k", "m").complete("sys", msgs, BRAIN_TOOL_SPECS)
    assert reply["tool_calls"][0] == {"id": "c1", "name": "propose_action", "arguments": {"tool": "t"}}
    assert "__invalid_json__" in reply["tool_calls"][1]["arguments"]
    assert seen["headers"]["authorization"] == "Bearer k"
    assert seen["body"]["messages"][0] == {"role": "system", "content": "sys"}
    assert seen["body"]["messages"][2]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert [t["function"]["name"] for t in seen["body"]["tools"]] == ["read_status", "propose_action"]


def test_http_errors_become_brain_errors(monkeypatch):
    import urllib.error

    def refuse(*a, **k):
        raise urllib.error.URLError("offline")
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(BrainError):
        OpenAIClient("k", "m").complete("s", [{"role": "user", "content": "q"}], BRAIN_TOOL_SPECS)


# --- transport plumbing -------------------------------------------------------------------
def test_server_env_strips_llm_keys():
    env = server_env({"ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "o", "PATH": "/bin", "PYTHONPATH": "/x"})
    assert "ANTHROPIC_API_KEY" not in env and "OPENAI_API_KEY" not in env
    assert env["PYTHONPATH"].startswith(str(REPO_ROOT)) and env["PYTHONPATH"].endswith("/x")


def test_auto_transport_falls_back_to_local(world, monkeypatch, capsys):
    def no_mcp(*a, **k):
        raise casper_cli.CasperError("the MCP SDK is not installed")
    monkeypatch.setattr(casper_cli, "MCPSession", no_mcp)
    assert isinstance(casper_cli.make_session("auto"), LocalSession)
    assert "in-process" in capsys.readouterr().err
    with pytest.raises(casper_cli.CasperError):
        casper_cli.make_session("mcp")
    with pytest.raises(casper_cli.CasperError):
        casper_cli.make_session("bogus")


@needs_mcp
def test_end_to_end_stdio_subprocess(world, capsys):
    """Real `python casper_cli.py` processes spawning mcp_server.py over stdio."""
    env = {k: v for k, v in os.environ.items()}
    run = lambda *a: subprocess.run([sys.executable, str(REPO_ROOT / "casper_cli.py"), "--transport", "mcp", *a],
                                    cwd=world.tmp, env=env, capture_output=True, text=True, timeout=60)
    st = run("status")
    assert st.returncode == 0, st.stderr
    assert json.loads(st.stdout)["approval_verifier"] == "Ed25519ApprovalVerifier"
    pr = run("propose", "git.push", "--args", '{"repo":"demo"}', "--intent", "push demo")
    assert pr.returncode == 0, pr.stderr
    action_id = next(l.split()[1] for l in pr.stdout.splitlines() if l.startswith("action_id:"))
    sg = run("sign", "--proposal", action_id, "--key", str(world.priv), "--out", "e2e.sig")
    assert sg.returncode == 0 and "TEST KEYS ONLY" in sg.stderr
    ex = run("execute", "--proposal", action_id, "--approval", "e2e.sig")
    assert ex.returncode == 0, ex.stderr + ex.stdout
    assert json.loads(ex.stdout)["status"] == "dry_run"
    assert run("execute", "--proposal", action_id, "--approval", "e2e.sig").returncode == 3
    lg = run("log")
    assert lg.returncode == 0 and "chain OK: 4 entries" in lg.stdout


def test_console_entry_point_declared():
    text = (REPO_ROOT / "pyproject.toml").read_text()
    assert 'casper = "casper_cli:console_main"' in text
    for module in ("casper_cli", "mcp_server", "sentinel_gateway", "approval_verifier", "audit_log", "sentinel",
                   "dissent_store", "dissent_witness", "aip001_council"):
        assert f'"{module}"' in text
