"""casper: a terminal agent for the Sentinel MCP server.

Casper talks to ``mcp_server.py`` (spawned over stdio with the official MCP SDK) or, where
the MCP SDK is not installed (e.g. plain Termux), to the same ``SentinelGateway`` in-process.
Either way every action goes through the same Sentinel gate: reading and proposing are free,
executing needs an Ed25519 signature from the human, and execution is dry-run only.

    casper                               # interactive REPL (history + tab completion)
    casper status                        # read_status
    casper propose git.push --args '{"repo":"demo"}' --intent "push demo" [--scope repo:demo]
    casper sign --proposal ACTION_ID     # prints the exact command to run on the phone
    casper execute --proposal ACTION_ID --approval approval.sig
    casper log [-n 20]                   # tail + verify the hash-chained audit log
    casper ask "what is the gate status?" # optional LLM planner (read/propose only)

Casper never reads the real human private key. ``sign --key`` exists for throwaway TEST keys
only and refuses the default real key path.

Exit codes: 0 ok, 1 error, 2 usage/config, 3 action rejected, 4 audit log broken/missing,
5 brain refused or failed (fail closed).
"""
from __future__ import annotations

import argparse
import base64
import cmd
import json
import os
import shlex
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
TOOLS = ("read_status", "propose_action", "execute_action")
BRAIN_ALLOWED_TOOLS = frozenset({"read_status", "propose_action"})
LLM_KEY_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
DEFAULT_MODELS = {"anthropic": "claude-sonnet-4-5", "openai": "gpt-4.1-mini"}
REAL_KEY_DEFAULT = "~/.sentinel/human_ed25519.pem"

EXIT_OK, EXIT_ERR, EXIT_USAGE, EXIT_REJECTED, EXIT_LOG, EXIT_BRAIN = 0, 1, 2, 3, 4, 5


class CasperError(Exception):
    """Generic failure; message is shown to the user."""


class ToolCallError(CasperError):
    """The server refused or failed a tool call."""


class BrainForbidden(CasperError):
    """The LLM brain tried to call a tool it is not allowed to call."""


class BrainError(CasperError):
    """LLM brain unavailable or failed; casper fails closed."""


def _err(msg: str) -> None:
    print(f"casper: {msg}", file=sys.stderr)


def casper_home() -> Path:
    home = Path(os.environ.get("CASPER_HOME", "~/.casper")).expanduser()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    return home


# ---------------------------------------------------------------------------------------
# Sessions: one interface, three implementations (MCP stdio, in-process, guarded wrapper)
# ---------------------------------------------------------------------------------------
class Session:
    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover - interface
        raise NotImplementedError


class LocalSession(Session):
    """In-process SentinelGateway (no MCP SDK needed). Same gate, same audit log."""

    def __init__(self, gateway=None) -> None:
        if gateway is None:
            from sentinel_gateway import SentinelGateway
            gateway = SentinelGateway.from_env()
        self.gateway = gateway

    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        from approval_verifier import ApprovalError
        from audit_log import AuditLogError
        if name == "read_status":
            return self.gateway.read_status()
        if name == "propose_action":
            try:
                return self.gateway.propose_action(**args)
            except (TypeError, ValueError, ApprovalError, AuditLogError) as exc:
                raise ToolCallError(f"proposal rejected: {exc}") from None
        if name == "execute_action":
            try:
                return self.gateway.execute_action(**args)
            except TypeError as exc:
                raise ToolCallError(f"bad execute_action arguments: {exc}") from None
        raise ToolCallError(f"unknown tool {name!r}")


def server_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for the spawned server: inherit, add PYTHONPATH, and strip LLM API keys."""
    env = dict(os.environ if base is None else base)
    for var in LLM_KEY_VARS:
        env.pop(var, None)
    env["PYTHONPATH"] = str(HERE) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


class MCPSession(Session):
    """Calls the Sentinel MCP server via the official MCP SDK client.

    ``target`` is anything ``mcp.client.Client`` accepts: an in-memory server object (tests)
    or ``StdioServerParameters`` (default: spawn ``python mcp_server.py`` over stdio).
    A fresh connection is made per call so the CLI never holds a server open.
    """

    def __init__(self, target=None, server_path: str | Path | None = None) -> None:
        try:
            import anyio  # noqa: F401
            from mcp.client import Client  # noqa: F401
        except ImportError as exc:
            raise CasperError("the MCP SDK is not installed (pip install -r requirements-mcp.txt), "
                              "or use --transport local") from exc
        if target is None:
            from mcp.client.stdio import StdioServerParameters
            path = Path(server_path or os.environ.get("CASPER_SERVER", HERE / "mcp_server.py"))
            if not path.is_file():
                raise CasperError(f"MCP server not found: {path}")
            target = StdioServerParameters(command=sys.executable, args=[str(path)], env=server_env())
        self.target = target

    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        import anyio
        from mcp.client import Client

        async def run():
            async with Client(self.target) as client:
                return await client.call_tool(name, args)

        try:
            result = anyio.run(run)
        except Exception as exc:  # noqa: BLE001 - transport failures are reported, never ignored
            raise CasperError(f"MCP call {name} failed: {exc.__class__.__name__}: {exc}") from None
        if result.is_error:
            text = " ".join(getattr(c, "text", "") for c in result.content).strip()
            raise ToolCallError(text or f"{name} returned an error")
        data = result.structured_content
        if isinstance(data, dict) and set(data) == {"result"} and isinstance(data["result"], dict):
            data = data["result"]
        if not isinstance(data, dict):
            raise ToolCallError(f"{name} returned no structured result")
        return data


class GuardedSession(Session):
    """Allow-list wrapper. The brain only ever gets one of these: it cannot reach execute_action."""

    def __init__(self, inner: Session, allowed: frozenset[str] = BRAIN_ALLOWED_TOOLS) -> None:
        if "execute_action" in allowed:
            raise ValueError("execute_action may never be allow-listed for the brain")
        self._inner = inner
        self.allowed = frozenset(allowed)

    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name not in self.allowed:
            raise BrainForbidden(f"tool {name!r} is not allowed for the casper brain "
                                 f"(allowed: {', '.join(sorted(self.allowed))})")
        return self._inner.call(name, args)


def make_session(transport: str = "auto", server_path: str | None = None) -> Session:
    transport = (transport or "auto").lower()
    if transport == "local":
        return LocalSession()
    if transport == "mcp":
        return MCPSession(server_path=server_path)
    if transport == "auto":
        try:
            return MCPSession(server_path=server_path)
        except CasperError as exc:
            if "not installed" not in str(exc):
                raise
            _err("MCP SDK not installed; using the in-process Sentinel gateway (--transport local)")
            return LocalSession()
    raise CasperError(f"unknown transport {transport!r} (auto, mcp, local)")


# ---------------------------------------------------------------------------------------
# Proposal files
# ---------------------------------------------------------------------------------------
def proposals_dir() -> Path:
    d = casper_home() / "proposals"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def save_proposal(result: dict[str, Any], args: dict[str, Any], out: str | None = None) -> Path:
    action_id = result["action_id"]
    if not isinstance(action_id, str) or "/" in action_id or not action_id.startswith("act-"):
        raise CasperError(f"server returned an unexpected action id {action_id!r}")
    record = {"action_id": action_id, "args": args, "payload_b64": result["payload_b64"],
              "payload": result.get("payload"), "expires_at": result.get("expires_at"),
              "saved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    d = proposals_dir()
    path = d / f"{action_id}.json"
    _write_private(path, json.dumps(record, indent=2, sort_keys=True) + "\n")
    _write_private(Path(out).expanduser() if out else d / f"{action_id}.payload.b64", result["payload_b64"] + "\n")
    return path


def load_proposal(ref: str) -> dict[str, Any]:
    candidate = Path(ref).expanduser()
    if not candidate.is_file():
        if "/" in ref or not ref.startswith("act-"):
            raise CasperError(f"no proposal file {ref!r}")
        candidate = proposals_dir() / f"{ref}.json"
    try:
        record = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CasperError(f"cannot read proposal {ref!r}: {exc.__class__.__name__}") from None
    for field in ("action_id", "args", "payload_b64"):
        if field not in record:
            raise CasperError(f"proposal file {candidate} is missing {field!r}")
    return record


def list_proposal_ids() -> list[str]:
    try:
        return sorted(p.name[:-5] for p in proposals_dir().glob("act-*.json"))
    except OSError:
        return []


# ---------------------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------------------
def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, sort_keys=True))


def cmd_status(ns, session: Session) -> int:
    _print_json(session.call("read_status", {}))
    return EXIT_OK


def _parse_args_json(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise CasperError(f"--args is not valid JSON: {exc}") from None
    if not isinstance(value, dict):
        raise CasperError("--args must be a JSON object")
    return value


def do_propose(session: Session, tool: str, args: dict[str, Any], intent: str, scope: list[str] | None,
               risk: str = "high", out: str | None = None) -> tuple[dict[str, Any], Path]:
    scope = list(scope) if scope else [f"tool:{tool}"]
    result = session.call("propose_action", {"tool": tool, "args": args, "intent": intent,
                                             "scope": scope, "risk": risk})
    return result, save_proposal(result, args, out)


def cmd_propose(ns, session: Session) -> int:
    args = _parse_args_json(ns.args)
    result, path = do_propose(session, ns.tool, args, ns.intent, ns.scope, ns.risk, ns.out)
    print(f"action_id:  {result['action_id']}")
    print(f"expires_at: {result.get('expires_at')}")
    print(f"saved:      {path}")
    print("payload_b64:")
    print(result["payload_b64"])
    print(f"\nnext: casper sign --proposal {result['action_id']}")
    return EXIT_OK


def sign_instructions(record: dict[str, Any]) -> str:
    b64 = record["payload_b64"]
    if not isinstance(b64, str) or not b64 or any(c not in
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=" for c in b64):
        raise CasperError("proposal payload_b64 is not plain base64; refusing to build a shell command")
    aid = record["action_id"]
    sig = f"approval-{aid}.sig"
    return "\n".join([
        f"# Sign proposal {aid} ON THE PHONE (where your real key lives). Casper never touches that key.",
        f"P='{b64}'",
        "",
        "# 1. Read what you are approving:",
        "printf '%s' \"$P\" | base64 -d; echo",
        "",
        "# 2a. Sign with your existing script:",
        f"printf '%s' \"$P\" | ~/.sentinel/magic_sign_receipt.sh > {sig}",
        "",
        "# 2b. ...or the same thing with raw openssl:",
        "printf '%s' \"$P\" | openssl base64 -d -A > payload.bin && \\",
        f"  openssl pkeyutl -sign -rawin -inkey {REAL_KEY_DEFAULT} -in payload.bin | openssl base64 -A > {sig}",
        "",
        f"# 3. Copy {sig} back to where casper runs, then:",
        f"casper execute --proposal {aid} --approval {sig}",
    ])


def _is_real_key_path(path: Path) -> bool:
    real = {Path(REAL_KEY_DEFAULT).expanduser().resolve()}
    if os.environ.get("SENTINEL_HUMAN_KEY"):
        real.add(Path(os.environ["SENTINEL_HUMAN_KEY"]).expanduser().resolve())
    return path.resolve() in real


def sign_with_test_key(record: dict[str, Any], key_path: str) -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    path = Path(key_path).expanduser()
    if _is_real_key_path(path):
        raise CasperError("refusing: --key points at the real human key path. Sign on the phone instead.")
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError) as exc:
        raise CasperError(f"cannot load unencrypted test key {path}: {exc.__class__.__name__} "
                          "(encrypted keys are refused on purpose)") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise CasperError("test key must be Ed25519")
    payload = base64.b64decode(record["payload_b64"], validate=True)
    return base64.b64encode(key.sign(payload)).decode("ascii")


def cmd_sign(ns, session: Session | None) -> int:
    record = load_proposal(ns.proposal)
    if not ns.key:
        print(sign_instructions(record))
        return EXIT_OK
    banner = "!" * 72
    print(f"{banner}\n!! WARNING: signing with a local key file. This is for THROWAWAY TEST KEYS ONLY.\n"
          f"!! Never put your real Sentinel human key on this machine. Real approvals are signed\n"
          f"!! on the phone with magic_sign_receipt.sh.\n{banner}", file=sys.stderr)
    sig = sign_with_test_key(record, ns.key)
    out = Path(ns.out or f"approval-{record['action_id']}.sig").expanduser()
    _write_private(out, sig + "\n")
    print(f"test signature written to {out}")
    return EXIT_OK


def cmd_execute(ns, session: Session) -> int:
    record = load_proposal(ns.proposal)
    try:
        sig = Path(ns.approval).expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise CasperError(f"cannot read approval file: {exc.__class__.__name__}") from None
    if not sig:
        raise CasperError("approval file is empty")
    result = session.call("execute_action", {"action_id": record["action_id"], "args": record["args"],
                                             "signature_b64": sig})
    _print_json(result)
    return EXIT_OK if result.get("status") == "dry_run" else EXIT_REJECTED


def default_audit_db() -> Path:
    return Path(os.environ.get("SENTINEL_MCP_AUDIT_DB", "~/.sentinel/mcp_audit.db")).expanduser()


def cmd_log(ns, session: Session | None) -> int:
    from audit_log import AuditLog, AuditLogError
    path = Path(ns.db).expanduser() if ns.db else default_audit_db()
    if not path.is_file():  # AuditLog would create it; a missing log must not look healthy
        _err(f"no audit log at {path}")
        return EXIT_LOG
    try:
        entries = AuditLog(path).entries()
    except AuditLogError as exc:
        print(f"CHAIN BROKEN: {exc}")
        return EXIT_LOG
    tail = entries[-ns.n:] if ns.n > 0 else entries
    if ns.json:
        _print_json({"entries": tail, "count": len(entries), "verified": True})
        return EXIT_OK
    for e in tail:
        body = e["body"]
        extra = body.get("decision") or body.get("status") or body.get("reason", "")
        print(f"{e['seq']:>5}  {e['ts']}  {e['kind']:<18} {body.get('action_id', '-'):<42} "
              f"{str(extra)[:40]:<40} {e['row_hash'][:12]}")
    head = entries[-1]["row_hash"] if entries else "genesis"
    print(f"chain OK: {len(entries)} entries, head {head[:16]}")
    print("note: a valid chain cannot prove nothing was cut off the end (no witness yet).")
    return EXIT_OK


# ---------------------------------------------------------------------------------------
# Brain: optional LLM planner. Only read_status and propose_action. Fail closed.
# ---------------------------------------------------------------------------------------
BRAIN_SYSTEM = (
    "You are Casper, a planning assistant for Theodore's Sentinel-gated agent system. "
    "You can call read_status (read-only) and propose_action (logs a proposal for the human to sign). "
    "You can NOT execute anything: execution needs Theodore's offline Ed25519 signature and he runs it "
    "himself. Propose only what he asked for, with a precise intent and narrow scope. "
    "When done, reply with a short summary of what you found and what you proposed."
)

BRAIN_TOOL_SPECS = [
    {"name": "read_status", "description": "Read Sentinel gate status (read-only, no approval).",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "propose_action",
     "description": "Log a proposed action. Returns an action_id and payload the human must sign. Does not run it.",
     "parameters": {"type": "object", "properties": {
         "tool": {"type": "string", "description": "Tool/action name, e.g. git.push"},
         "args": {"type": "object", "description": "Exact arguments for the action"},
         "intent": {"type": "string", "description": "One-sentence human-readable intent"},
         "scope": {"type": "array", "items": {"type": "string"}, "description": "Narrow scope labels"},
         "risk": {"type": "string", "enum": ["high", "critical"]}},
         "required": ["tool", "args", "intent", "scope"], "additionalProperties": False}},
]
assert not any(s["name"] == "execute_action" for s in BRAIN_TOOL_SPECS)


class LLMClient:
    """complete(system, messages, tools) -> {"text": str, "tool_calls": [{"id","name","arguments"}]}.

    Neutral messages: {"role":"user","content"}, {"role":"assistant","text","tool_calls"},
    {"role":"tool","tool_call_id","name","content"}.
    """

    def complete(self, system: str, messages: list[dict], tools: list[dict]) -> dict:  # pragma: no cover
        raise NotImplementedError


def _http_json(url: str, headers: dict[str, str], body: dict, timeout: float = 60.0) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"content-type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https endpoints
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise BrainError(f"LLM HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise BrainError(f"LLM request failed: {exc.__class__.__name__}") from None


class AnthropicClient(LLMClient):
    URL = "https://api.anthropic.com/v1/messages"

    def __init__(self, api_key: str, model: str) -> None:
        self.api_key, self.model = api_key, model

    @staticmethod
    def to_wire(messages: list[dict]) -> list[dict]:
        wire: list[dict] = []
        for m in messages:
            if m["role"] == "user":
                wire.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                blocks = [{"type": "text", "text": m["text"]}] if m.get("text") else []
                blocks += [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["arguments"]}
                           for c in m.get("tool_calls", [])]
                wire.append({"role": "assistant", "content": blocks})
            elif m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if wire and wire[-1]["role"] == "user" and isinstance(wire[-1]["content"], list):
                    wire[-1]["content"].append(block)
                else:
                    wire.append({"role": "user", "content": [block]})
        return wire

    def complete(self, system, messages, tools):
        body = {"model": self.model, "max_tokens": 1024, "system": system, "messages": self.to_wire(messages),
                "tools": [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                          for t in tools]}
        data = _http_json(self.URL, {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}, body)
        text, calls = [], []
        for block in data.get("content") or []:
            if block.get("type") == "text":
                text.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                calls.append({"id": block.get("id"), "name": block.get("name"), "arguments": block.get("input")})
        return {"text": "\n".join(text).strip(), "tool_calls": calls}


class OpenAIClient(LLMClient):
    URL = "https://api.openai.com/v1/chat/completions"

    def __init__(self, api_key: str, model: str) -> None:
        self.api_key, self.model = api_key, model

    @staticmethod
    def to_wire(system: str, messages: list[dict]) -> list[dict]:
        wire: list[dict] = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "user":
                wire.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                msg: dict[str, Any] = {"role": "assistant", "content": m.get("text") or None}
                if m.get("tool_calls"):
                    msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                          "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                                         for c in m["tool_calls"]]
                wire.append(msg)
            elif m["role"] == "tool":
                wire.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
        return wire

    def complete(self, system, messages, tools):
        body = {"model": self.model, "messages": self.to_wire(system, messages),
                "tools": [{"type": "function", "function": t} for t in tools]}
        data = _http_json(self.URL, {"authorization": f"Bearer {self.api_key}"}, body)
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise BrainError("LLM returned no message") from None
        calls = []
        for c in msg.get("tool_calls") or []:
            fn = c.get("function") or {}
            try:
                arguments = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                arguments = {"__invalid_json__": fn.get("arguments")}
            calls.append({"id": c.get("id"), "name": fn.get("name"), "arguments": arguments})
        return {"text": (msg.get("content") or "").strip(), "tool_calls": calls}


def brain_from_env(env: dict[str, str] | None = None) -> LLMClient:
    """Off unless an API key is set. No key => BrainError before any network access."""
    env = os.environ if env is None else env
    provider = (env.get("CASPER_LLM_PROVIDER") or "").strip().lower()
    if not provider:
        provider = "anthropic" if env.get("ANTHROPIC_API_KEY") else "openai" if env.get("OPENAI_API_KEY") else ""
    if not provider:
        raise BrainError("brain is off: set ANTHROPIC_API_KEY or OPENAI_API_KEY to enable `casper ask`")
    if provider not in DEFAULT_MODELS:
        raise BrainError(f"unknown CASPER_LLM_PROVIDER {provider!r} (anthropic, openai)")
    key = env.get("ANTHROPIC_API_KEY" if provider == "anthropic" else "OPENAI_API_KEY")
    if not key:
        raise BrainError(f"brain is off: CASPER_LLM_PROVIDER={provider} but its API key is not set")
    model = env.get("CASPER_LLM_MODEL") or DEFAULT_MODELS[provider]
    return AnthropicClient(key, model) if provider == "anthropic" else OpenAIClient(key, model)


def run_brain(question: str, llm: LLMClient, session: Session, *, max_steps: int = 6,
              on_event: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Plan with the LLM. The session is always wrapped in GuardedSession (read/propose only)."""
    guarded = session if isinstance(session, GuardedSession) else GuardedSession(session)
    say = on_event or (lambda msg: print(msg, file=sys.stderr))
    messages: list[dict] = [{"role": "user", "content": question}]
    proposals: list[dict] = []
    refused: list[str] = []
    for _ in range(max_steps):
        reply = llm.complete(BRAIN_SYSTEM, messages, BRAIN_TOOL_SPECS)
        calls = reply.get("tool_calls") or []
        messages.append({"role": "assistant", "text": reply.get("text", ""), "tool_calls": calls})
        if not calls:
            return {"text": reply.get("text", ""), "proposals": proposals, "refused": refused, "complete": True}
        for call in calls:
            name, cargs = call.get("name"), call.get("arguments")
            try:
                if not isinstance(cargs, dict):
                    raise ToolCallError("arguments must be a JSON object")
                if name == "propose_action":
                    result, path = do_propose(guarded, cargs.get("tool"), cargs.get("args") or {},
                                              cargs.get("intent"), cargs.get("scope"), cargs.get("risk", "high"))
                    proposals.append({"action_id": result["action_id"], "tool": cargs.get("tool"),
                                      "intent": cargs.get("intent"), "file": str(path)})
                    say(f"[brain] proposed {cargs.get('tool')} -> {result['action_id']}")
                    content = {k: result[k] for k in ("action_id", "expires_at") if k in result}
                    content["note"] = "Logged. Theodore must sign it offline; you cannot execute it."
                else:
                    content = guarded.call(name, cargs)
                    say(f"[brain] called {name}")
            except BrainForbidden as exc:
                refused.append(str(name))
                say(f"[brain] REFUSED {name!r}: not allowed")
                content = {"error": str(exc)}
            except (ToolCallError, CasperError) as exc:
                content = {"error": str(exc)}
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "name": name,
                             "content": json.dumps(content, sort_keys=True)})
    return {"text": "(stopped: step limit reached)", "proposals": proposals, "refused": refused,
            "complete": False}


def cmd_ask(ns, session_factory: Callable[[], Session], llm: LLMClient | None = None) -> int:
    try:
        llm = llm or brain_from_env()
    except BrainError as exc:
        _err(str(exc))
        return EXIT_BRAIN
    try:
        result = run_brain(ns.question, llm, session_factory(), max_steps=ns.max_steps)
    except BrainError as exc:
        _err(f"brain failed (nothing executed): {exc}")
        return EXIT_BRAIN
    print(result["text"] or "(no answer)")
    for p in result["proposals"]:
        print(f"\nproposal {p['action_id']}  ({p['tool']}: {p['intent']})\n  next: casper sign --proposal {p['action_id']}")
    if result["refused"]:
        print(f"\nrefused brain calls: {', '.join(result['refused'])}")
    return EXIT_OK if result["complete"] else EXIT_BRAIN


# ---------------------------------------------------------------------------------------
# CLI + REPL
# ---------------------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="casper", description="Terminal agent for the Sentinel MCP server.")
    p.add_argument("--transport", default=os.environ.get("CASPER_TRANSPORT", "auto"),
                   choices=["auto", "mcp", "local"], help="mcp = spawn mcp_server.py over stdio; "
                   "local = in-process gateway (no MCP SDK); auto = mcp if installed")
    p.add_argument("--server", default=None, help="path to mcp_server.py (default: next to casper_cli.py)")
    sub = p.add_subparsers(dest="command")
    sub.add_parser("status", help="read_status")
    pp = sub.add_parser("propose", help="propose_action: log a proposal and write its payload")
    pp.add_argument("tool")
    pp.add_argument("--args", default="{}", help="JSON object of exact arguments")
    pp.add_argument("--intent", required=True)
    pp.add_argument("--scope", action="append", help="repeatable; default tool:<tool>")
    pp.add_argument("--risk", default="high", choices=["high", "critical"])
    pp.add_argument("--out", help="also write the payload base64 to this file")
    sp = sub.add_parser("sign", help="print the command to sign a proposal on the phone")
    sp.add_argument("--proposal", required=True, help="action id or proposal file")
    sp.add_argument("--key", help="TEST KEYS ONLY: sign locally with an unencrypted Ed25519 PEM")
    sp.add_argument("--out", help="with --key: where to write the signature")
    ep = sub.add_parser("execute", help="execute_action with a signed approval (dry-run)")
    ep.add_argument("--proposal", required=True, help="action id or proposal file")
    ep.add_argument("--approval", required=True, help="file holding the base64 signature")
    lp = sub.add_parser("log", help="tail and verify the hash-chained audit log")
    lp.add_argument("-n", type=int, default=20, help="entries to show (0 = all)")
    lp.add_argument("--db", help="audit db path (default $SENTINEL_MCP_AUDIT_DB or ~/.sentinel/mcp_audit.db)")
    lp.add_argument("--json", action="store_true")
    ap = sub.add_parser("ask", help="LLM planner: read_status/propose_action only (needs an API key)")
    ap.add_argument("question")
    ap.add_argument("--max-steps", type=int, default=6)
    sub.add_parser("proposals", help="list saved proposal ids")
    return p


def main(argv: list[str] | None = None, *, session_factory: Callable[[], Session] | None = None,
         llm: LLMClient | None = None) -> int:
    parser = build_parser()
    try:
        ns = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_OK
    factory = session_factory or (lambda: make_session(ns.transport, ns.server))
    if ns.command is None:
        return CasperRepl(factory, llm=llm).run()
    try:
        if ns.command == "status":
            return cmd_status(ns, factory())
        if ns.command == "propose":
            return cmd_propose(ns, factory())
        if ns.command == "sign":
            return cmd_sign(ns, None)
        if ns.command == "execute":
            return cmd_execute(ns, factory())
        if ns.command == "log":
            return cmd_log(ns, None)
        if ns.command == "ask":
            return cmd_ask(ns, factory, llm)
        if ns.command == "proposals":
            print("\n".join(list_proposal_ids()) or "(none)")
            return EXIT_OK
    except ToolCallError as exc:
        _err(str(exc))
        return EXIT_REJECTED
    except CasperError as exc:
        _err(str(exc))
        return EXIT_ERR
    return EXIT_USAGE


COMMANDS = ("status", "propose", "sign", "execute", "log", "ask", "proposals", "help", "quit", "exit")


class CasperRepl(cmd.Cmd):
    intro = ("casper - Sentinel terminal agent. Commands: status, propose, sign, execute, log, ask, "
             "proposals, help, quit.\nNothing runs without your signature; execution is dry-run.")
    prompt = "casper> "

    def __init__(self, session_factory, llm=None, stdin=None, stdout=None) -> None:
        super().__init__(stdin=stdin, stdout=stdout)
        if stdin is not None:
            self.use_rawinput = False
        self.session_factory, self.llm = session_factory, llm
        self.history_file = None
        self._readline = None
        try:
            import readline  # noqa: F401 - enables line editing where available (Termux, Debian)
            self._readline = readline
        except ImportError:
            pass

    def run(self) -> int:
        rl = self._readline
        if rl is not None and self.use_rawinput:
            self.history_file = casper_home() / "history"
            try:
                rl.read_history_file(self.history_file)
            except OSError:
                pass
            rl.set_history_length(1000)
            rl.set_completer_delims(" \t\n")  # keep act-... ids and --flags whole for completion
        try:
            self.cmdloop()
        except KeyboardInterrupt:
            print(file=self.stdout)
        finally:
            if rl is not None and self.history_file is not None:
                try:
                    rl.write_history_file(self.history_file)
                    os.chmod(self.history_file, 0o600)
                except OSError:
                    pass
        return EXIT_OK

    def emptyline(self):
        return False

    def default(self, line: str):
        if line.strip() in ("quit", "exit", "EOF"):
            return True
        try:
            argv = shlex.split(line)
        except ValueError as exc:
            print(f"parse error: {exc}", file=self.stdout)
            return False
        if argv and argv[0] in ("-h", "--help"):
            argv = ["--help"]
        code = main(argv, session_factory=self.session_factory, llm=self.llm)
        if code:
            print(f"(exit {code})", file=self.stdout)
        return False

    def do_EOF(self, _arg):
        print(file=self.stdout)
        return True

    def do_quit(self, _arg):
        return True

    do_exit = do_quit

    def do_help(self, arg):
        main([arg, "--help"] if arg else ["--help"], session_factory=self.session_factory, llm=self.llm)

    def completenames(self, text, *ignored):
        return [c for c in COMMANDS if c.startswith(text)]

    def completedefault(self, text, line, begidx, endidx):
        words = line[:begidx].split()
        if words and words[-1] == "--proposal":
            return [p for p in list_proposal_ids() if p.startswith(text)]
        options = {"propose": ["--args", "--intent", "--scope", "--risk", "--out"],
                   "sign": ["--proposal", "--key", "--out"], "execute": ["--proposal", "--approval"],
                   "log": ["-n", "--db", "--json"], "ask": ["--max-steps"]}
        return [o for o in options.get(words[0] if words else "", []) if o.startswith(text)]


def console_main() -> None:
    sys.exit(main())


if __name__ == "__main__":
    console_main()
