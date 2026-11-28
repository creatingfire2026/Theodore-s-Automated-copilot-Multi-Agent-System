# casper — terminal agent for the Sentinel MCP server

`casper` is a small terminal agent that talks to `mcp_server.py`. Reading and proposing are free.
Execution needs **your** Ed25519 signature, made on the phone, and it is still dry-run only.

## Transports

| `--transport` | What it does | Needs |
|---|---|---|
| `mcp` | Starts `python mcp_server.py` over stdio and calls it with the official MCP SDK client. | `pip install -r requirements-mcp.txt` (mcp==2.3.0) |
| `local` | Runs the same `SentinelGateway` in-process: same verifier, same audit log, no MCP SDK. | `cryptography` only |
| `auto` (default) | Uses `mcp` if the SDK is installed, otherwise `local`, and prints a notice. | |

The MCP SDK pulls in Rust-built packages (`pydantic-core`, `rpds-py`). On plain Termux, use the
pure-Python `local` transport. To use `mcp` on Termux, first install `python-rpds-py` (main repo) and
`python-pydantic-core` (TUR). That route is untested.

## Install (Termux or Debian), one paste

```sh
cat > "$HOME/install_casper.sh" <<'CASPER_EOF'
#!/usr/bin/env sh
# Install casper (Sentinel terminal agent) on Termux or Debian/Ubuntu.
#   sh scripts/install_casper.sh            # core only (in-process gateway, no MCP SDK)
#   CASPER_WITH_MCP=1 sh scripts/install_casper.sh   # also install mcp==2.3.0 for --transport mcp
set -eu
REPO_URL="${CASPER_REPO_URL:-https://github.com/creatingfire2026/Theodore-s-Automated-copilot-Multi-Agent-System.git}"
DIR="${CASPER_DIR:-$HOME/casper/mas}"
BRANCH="${CASPER_BRANCH:-main}"
if [ -n "${PREFIX:-}" ] && [ -d "/data/data/com.termux" ]; then
  echo "[casper] Termux detected"
  pkg install -y python git openssl-tool python-cryptography
  VENV_FLAGS="--system-site-packages"   # reuse Termux's prebuilt cryptography
else
  echo "[casper] Debian/Ubuntu path"
  if command -v apt-get >/dev/null 2>&1 && ! python3 -c "import ensurepip" >/dev/null 2>&1; then
    sudo apt-get update && sudo apt-get install -y python3 python3-venv git openssl
  fi
  VENV_FLAGS=""
fi
PY="$(command -v python3 || command -v python)"
if [ -d "$DIR/.git" ]; then git -C "$DIR" fetch -q origin && git -C "$DIR" checkout -q "$BRANCH" && git -C "$DIR" pull -q --ff-only
else mkdir -p "$(dirname "$DIR")" && git clone -q --branch "$BRANCH" "$REPO_URL" "$DIR"; fi
cd "$DIR"
"$PY" -m venv $VENV_FLAGS .venv
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements-casper.txt
.venv/bin/python -m pip install -q -e . --no-deps
if [ "${CASPER_WITH_MCP:-0}" = "1" ]; then .venv/bin/python -m pip install -q -r requirements-mcp.txt; fi
mkdir -p "$HOME/.local/bin" && ln -sf "$DIR/.venv/bin/casper" "$HOME/.local/bin/casper"
echo "[casper] installed: $HOME/.local/bin/casper  (add \$HOME/.local/bin to PATH if needed)"
"$DIR/.venv/bin/casper" --help >/dev/null && echo "[casper] OK"
CASPER_EOF
sh "$HOME/install_casper.sh"
```

Set `CASPER_BRANCH=<branch>` to install a branch that hasn't merged yet. Set `CASPER_WITH_MCP=1` to
also install the MCP SDK. On Termux, the venv uses `--system-site-packages`, so it picks up
`pkg install python-cryptography` and never compiles `cryptography`.

## Configure (same env vars as the server)

```sh
export SENTINEL_HUMAN_PUBKEY="$HOME/.sentinel/human_ed25519.pub.pem"   # PUBLIC key only
export SENTINEL_MCP_AUDIT_DB="$HOME/.sentinel/mcp_audit.db"
export SENTINEL_APPROVAL_NONCE_DB="$HOME/.sentinel/approval_nonces.db"
```

Without `SENTINEL_HUMAN_PUBKEY` there is no verifier, so every `execute` is rejected (fail closed).
Proposals are saved under `~/.casper/proposals/` (mode 0600). Override with `CASPER_HOME`.

## Commands

```sh
casper                                   # REPL: history (~/.casper/history) + tab completion
casper status                            # read_status
casper propose git.push --args '{"repo":"demo"}' --intent "push demo" --scope repo:demo
casper sign --proposal act-...           # prints the exact command to run on the phone
casper execute --proposal act-... --approval approval-act-....sig
casper log [-n 20] [--json]              # tail + verify the hash-chained audit log
casper proposals                         # list saved proposal ids
casper ask "is the gate healthy? propose pushing demo"   # optional LLM planner
```

`sign` never reads your real key. It prints `printf '%s' "$P" | ~/.sentinel/magic_sign_receipt.sh > approval-<id>.sig`
and the equivalent raw `openssl pkeyutl -sign -rawin` line. `sign --key PATH` exists for **throwaway
test keys only**: it prints a loud warning, refuses encrypted keys, and refuses `~/.sentinel/human_ed25519.pem`
and `$SENTINEL_HUMAN_KEY`.

Exit codes: 0 ok, 1 error, 2 usage/config, 3 action rejected, 4 audit log broken or missing,
5 brain off/refused/failed.

## Brain (`casper ask`): off by default, can never execute

- Off unless `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` is set. With no key it exits 5 before any network call.
  Pick a provider with `CASPER_LLM_PROVIDER=anthropic|openai`, and a model with `CASPER_LLM_MODEL`.
- The LLM is only offered `read_status` and `propose_action`. Its tool calls go through `GuardedSession`,
  an allow-list that raises on `execute_action` (and on any other tool), and `execute_action` can't be
  added to that list. A refused call is reported back to the LLM and shown to you. Nothing reaches the gateway.
- Any LLM or HTTP error, or hitting the step limit, exits 5. Nothing is executed.
- API keys are stripped from the environment of the spawned MCP server.
- Pure stdlib HTTP (`urllib`), so no SDK is needed. The adapters are tested against mocked HTTP only.

## Limits (honest)

- Execution is dry-run (the server has no live executor). There is no OAuth on the MCP transport yet.
- `casper log` verifies the hash chain, but a valid chain can't prove the tail wasn't truncated
  (no witness yet).
- The Termux install has not been run on a real device. The LLM adapters have not been run against the
  live APIs.
