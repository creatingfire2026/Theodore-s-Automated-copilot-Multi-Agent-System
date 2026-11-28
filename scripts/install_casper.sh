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
