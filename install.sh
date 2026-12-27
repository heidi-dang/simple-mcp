#!/usr/bin/env bash
# One-click installer for Simple MCP (local development MCP server).
set -euo pipefail

REPO_URL="${SIMPLE_MCP_REPO_URL:-https://github.com/heidi-dang/simple-mcp.git}"
BRANCH="${SIMPLE_MCP_BRANCH:-main}"
INSTALL_DIR="${SIMPLE_MCP_INSTALL_DIR:-$HOME/.local/share/local-mcp}"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/local-mcp"
CONFIG_FILE="$CONFIG_DIR/config.json"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/local-mcp"
SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
BIN_DIR="$HOME/.local/bin"
NO_SERVICE=0
WANT_TUNNEL=0
TMP_DIR=""

usage() {
  cat <<'EOF'
Simple MCP one-click installer

Usage:
  curl -fsSL https://raw.githubusercontent.com/heidi-dang/simple-mcp/main/install.sh | bash
  ./install.sh [options]

Options:
  --no-service          Install files/venv/config only; do not touch systemd
  --tunnel              Install the optional OpenAI tunnel unit when tunnel-client exists
  --install-dir PATH    Install directory (default: ~/.local/share/local-mcp)
  --branch NAME         Git branch to download when run via curl (default: main)
  -h, --help            Show this help

Environment:
  SIMPLE_MCP_INSTALL_DIR, SIMPLE_MCP_REPO_URL, SIMPLE_MCP_BRANCH
EOF
}

cleanup() {
  if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
    rm -rf "$TMP_DIR"
  fi
}
trap cleanup EXIT

while [ $# -gt 0 ]; do
  case "$1" in
    --no-service) NO_SERVICE=1 ;;
    --tunnel) WANT_TUNNEL=1 ;;
    --install-dir) shift; INSTALL_DIR="${1:?--install-dir requires a path}" ;;
    --branch) shift; BRANCH="${1:?--branch requires a name}" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

# Locate source: use local checkout when run from the repo, otherwise download.
SCRIPT_PATH="${BASH_SOURCE[0]:-}"
SRC_DIR=""
if [ -n "$SCRIPT_PATH" ] && [ -f "$SCRIPT_PATH" ]; then
  CANDIDATE="$(cd "$(dirname "$SCRIPT_PATH")" && pwd)"
  if [ -f "$CANDIDATE/server.py" ] && [ -f "$CANDIDATE/requirements.txt" ]; then
    SRC_DIR="$CANDIDATE"
  fi
fi

if [ -z "$SRC_DIR" ]; then
  TMP_DIR="$(mktemp -d)"
  if command -v git >/dev/null 2>&1; then
    echo "Downloading Simple MCP from $REPO_URL ($BRANCH)..."
    git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$TMP_DIR/repo" >/dev/null 2>&1 || {
      echo "Failed to clone $REPO_URL (branch $BRANCH)." >&2
      exit 1
    }
    SRC_DIR="$TMP_DIR/repo"
  elif command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1; then
    echo "Downloading Simple MCP archive ($BRANCH)..."
    curl -fsSL "https://github.com/heidi-dang/simple-mcp/archive/refs/heads/$BRANCH.tar.gz" | tar -xz -C "$TMP_DIR"
    SRC_DIR="$(find "$TMP_DIR" -maxdepth 1 -type d -name 'simple-mcp-*' | head -n 1)"
    [ -n "$SRC_DIR" ] || { echo "Could not extract Simple MCP archive." >&2; exit 1; }
  else
    echo "git or curl+tar is required to download Simple MCP." >&2
    exit 1
  fi
fi

# Check Python and venv support.
if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required. Install Python 3.10+ and re-run." >&2
  exit 1
fi
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "Python 3.11 or newer is required (mcp 2.x dependency)." >&2
  exit 1
fi
if ! python3 -c 'import venv, ensurepip' >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    echo "Installing python3-venv..."
    if [ "$(id -u)" -eq 0 ]; then
      apt-get update -y && apt-get install -y python3-venv python3-pip
    elif command -v sudo >/dev/null 2>&1; then
      sudo apt-get update -y && sudo apt-get install -y python3-venv python3-pip
    else
      echo "Missing python3-venv. Install it and re-run." >&2
      exit 1
    fi
  else
    echo "Missing Python venv support. Install your distro's python3-venv package." >&2
    exit 1
  fi
fi

mkdir -p "$HOME/Workspace"
install -d -m 0700 "$CONFIG_DIR" "$STATE_DIR"
install -d -m 0755 "$INSTALL_DIR" "$BIN_DIR"

echo "Installing source into $INSTALL_DIR..."
install -m 0755 "$SRC_DIR/server.py" "$INSTALL_DIR/server.py"
install -m 0644 "$SRC_DIR/security.py" "$INSTALL_DIR/security.py"
install -m 0644 "$SRC_DIR/tasks.py" "$INSTALL_DIR/tasks.py"
install -m 0644 "$SRC_DIR/terminals.py" "$INSTALL_DIR/terminals.py"
install -m 0644 "$SRC_DIR/projects.py" "$INSTALL_DIR/projects.py"
install -m 0755 "$SRC_DIR/rootfs.py" "$INSTALL_DIR/rootfs.py"
install -m 0755 "$SRC_DIR/mcpctl" "$INSTALL_DIR/mcpctl"
install -m 0755 "$SRC_DIR/check-tunnel-env" "$INSTALL_DIR/check-tunnel-env"
install -m 0644 "$SRC_DIR/requirements.txt" "$INSTALL_DIR/requirements.txt"
install -m 0755 "$SRC_DIR/test_tools.py" "$INSTALL_DIR/test_tools.py"
if [ -f "$SRC_DIR/README.md" ]; then
  install -m 0644 "$SRC_DIR/README.md" "$INSTALL_DIR/README.md"
fi
if [ -f "$SRC_DIR/LICENSE" ]; then
  install -m 0644 "$SRC_DIR/LICENSE" "$INSTALL_DIR/LICENSE"
fi
if [ -f "$SRC_DIR/config.example.json" ]; then
  install -m 0644 "$SRC_DIR/config.example.json" "$INSTALL_DIR/config.example.json"
fi
ln -sf "$INSTALL_DIR/mcpctl" "$BIN_DIR/mcpctl"

# Python environment and hashed dependencies.
if [ ! -x "$INSTALL_DIR/venv/bin/python" ]; then
  echo "Creating Python virtual environment..."
  python3 -m venv "$INSTALL_DIR/venv"
fi
if ! "$INSTALL_DIR/venv/bin/python" -m pip --version >/dev/null 2>&1; then
  "$INSTALL_DIR/venv/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 || true
fi
echo "Installing Python dependencies..."
"$INSTALL_DIR/venv/bin/python" -m pip install --disable-pip-version-check --quiet \
  --require-hashes -r "$INSTALL_DIR/requirements.txt"

# Config (keep existing config on upgrades).
if [ ! -f "$CONFIG_FILE" ]; then
  echo "Writing default config to $CONFIG_FILE..."
  python3 - "$CONFIG_FILE" "$HOME" <<'PY'
import json
import os
import sys

path, home = sys.argv[1], sys.argv[2]
names = ["Workspace", "Desktop", "Documents", "Downloads", "Music", "Pictures", "Public", "Templates", "Videos"]
roots = []
for name in names:
    candidate = os.path.join(home, name)
    if os.path.isdir(candidate):
        roots.append(candidate)
if not roots:
    roots = [os.path.join(home, "Workspace")]
data = {
    "default_roots": roots,
    "host": "127.0.0.1",
    "port": 8765,
    "limits": {
        "max_read_bytes": 104857600,
        "max_write_bytes": 104857600,
        "max_output_bytes": 262144,
        "max_capture_bytes": 33554432,
        "max_task_output_bytes": 4194304,
        "command_timeout_seconds": 300,
        "max_command_timeout_seconds": 86400,
        "max_search_results": 10000,
        "max_entries": 10000,
        "max_tasks": 1000,
        "max_concurrent_tasks": 20,
        "max_terminals": 8,
        "max_terminal_output_bytes": 4194304,
    },
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
os.chmod(path, 0o600)
PY
else
  chmod 600 "$CONFIG_FILE" 2>/dev/null || true
fi

# Systemd user services.
if [ "$NO_SERVICE" -eq 0 ]; then
  if ! command -v systemctl >/dev/null 2>&1 || ! systemctl --user show-environment >/dev/null 2>&1; then
    echo "systemd user session not available; skipping service setup."
    echo "Start manually with: $INSTALL_DIR/venv/bin/python $INSTALL_DIR/server.py"
  else
    install -d -m 0755 "$SYSTEMD_DIR"
    install -m 0644 "$SRC_DIR/systemd/local-mcp.service" "$SYSTEMD_DIR/local-mcp.service"

    TUNNEL_READY=0
    if [ "$WANT_TUNNEL" -eq 1 ] || [ -x "$HOME/.local/bin/tunnel-client" ]; then
      if [ -x "$HOME/.local/bin/tunnel-client" ]; then
        install -m 0644 "$SRC_DIR/systemd/local-mcp-tunnel.service" "$SYSTEMD_DIR/local-mcp-tunnel.service"
        TUNNEL_READY=1
      else
        echo "Note: --tunnel requested but ~/.local/bin/tunnel-client is not installed; skipping tunnel unit."
      fi
    fi

    systemctl --user daemon-reload
    systemctl --user enable local-mcp.service >/dev/null 2>&1 || true
    systemctl --user restart local-mcp.service
    if [ "$TUNNEL_READY" -eq 1 ]; then
      systemctl --user enable local-mcp-tunnel.service >/dev/null 2>&1 || true
      systemctl --user restart local-mcp-tunnel.service 2>/dev/null || true
    fi
  fi
fi

echo
echo "Simple MCP installed."
echo "  Install dir : $INSTALL_DIR"
echo "  Config      : $CONFIG_FILE"
echo "  MCP URL     : http://127.0.0.1:8765/mcp"
echo "  CLI         : $INSTALL_DIR/mcpctl (linked at $BIN_DIR/mcpctl)"
echo
if [ "$NO_SERVICE" -eq 0 ] && command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  echo "Service status:"
  systemctl --user --no-pager --lines=0 status local-mcp.service 2>/dev/null | head -n 6 || true
  echo
  echo "Logs: journalctl --user -u local-mcp.service -f"
else
  echo "Start the server manually:"
  echo "  $INSTALL_DIR/venv/bin/python $INSTALL_DIR/server.py"
fi
if ! sudo -n true >/dev/null 2>&1; then
  echo
  echo "Note: root-only file access uses passwordless sudo. To enable it:"
  echo "  echo \"$USER ALL=(ALL:ALL) NOPASSWD: ALL\" | sudo tee /etc/sudoers.d/$USER-nopasswd"
  echo "  sudo chmod 440 /etc/sudoers.d/$USER-nopasswd"
fi
echo
echo "Optional ChatGPT/OpenAI tunnel:"
echo "  1. Install tunnel-client at ~/.local/bin/tunnel-client"
echo "  2. Run: $INSTALL_DIR/mcpctl configure-tunnel"
echo "See the README for details: https://github.com/heidi-dang/simple-mcp"
