#!/usr/bin/env bash
# One-click installer for Simple MCP (local development MCP server).
set -euo pipefail

REPO_URL="${SIMPLE_MCP_REPO_URL:-https://github.com/heidi-dang/simple-mcp.git}"
BRANCH="${SIMPLE_MCP_BRANCH:-main}"
INSTALL_DIR="${SIMPLE_MCP_INSTALL_DIR:-$HOME/.local/share/local-mcp}"
# security.py and the systemd units use HOME-based paths rather than XDG_* overrides.
CONFIG_DIR="$HOME/.config/local-mcp"
CONFIG_FILE="$CONFIG_DIR/config.json"
STATE_DIR="$HOME/.local/state/local-mcp"
SYSTEMD_DIR="$HOME/.config/systemd/user"
BIN_DIR="$HOME/.local/bin"
NO_SERVICE=0
WANT_TUNNEL=0
WANT_CLOUDFLARE=0
TMP_DIR=""
VENV_STAGE=""

usage() {
  cat <<'EOF'
Simple MCP one-click installer

Usage:
  curl -fsSL https://raw.githubusercontent.com/heidi-dang/simple-mcp/main/install.sh | bash
  ./install.sh [options]

Options:
  --no-service          Install files/venv/config only; do not touch systemd
  --tunnel              Install the optional OpenAI tunnel unit when tunnel-client exists
  --cloudflare          Install the optional Cloudflare tunnel unit for a public endpoint
  --install-dir PATH    Install directory (default: ~/.local/share/local-mcp)
  --branch NAME         Git branch to download when run via curl (default: main)
  -h, --help            Show this help

Environment:
  SIMPLE_MCP_INSTALL_DIR, SIMPLE_MCP_REPO_URL, SIMPLE_MCP_BRANCH
EOF
}

die() {
  echo "install.sh: $*" >&2
  exit 1
}

cleanup() {
  if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
    rm -rf "$TMP_DIR"
  fi
  if [ -n "$VENV_STAGE" ] && [ -e "$VENV_STAGE" ]; then
    rm -rf "$VENV_STAGE"
  fi
}
trap cleanup EXIT

while [ $# -gt 0 ]; do
  case "$1" in
    --no-service) NO_SERVICE=1 ;;
    --tunnel) WANT_TUNNEL=1 ;;
    --cloudflare) WANT_CLOUDFLARE=1 ;;
    --install-dir) shift; INSTALL_DIR="${1:?--install-dir requires a path}" ;;
    --branch) shift; BRANCH="${1:?--branch requires a name}" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

# Normalize and validate the install directory before doing any destructive work.
case "$INSTALL_DIR" in
  "~") INSTALL_DIR="$HOME" ;;
  "~/"*) INSTALL_DIR="$HOME/${INSTALL_DIR#\~/}" ;;
esac
case "$INSTALL_DIR" in
  /*) ;;
  *) INSTALL_DIR="$(pwd)/$INSTALL_DIR" ;;
esac
case "$INSTALL_DIR" in
  "/"|"$HOME") die "refusing unsafe --install-dir: $INSTALL_DIR" ;;
  *[[:space:]]*) die "install directory must not contain whitespace: $INSTALL_DIR" ;;
esac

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
    if git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$TMP_DIR/repo" >/dev/null 2>&1; then
      SRC_DIR="$TMP_DIR/repo"
    else
      rm -rf "$TMP_DIR/repo"
      echo "git clone failed; trying archive download..." >&2
    fi
  fi
  if [ -z "$SRC_DIR" ]; then
    if command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1; then
      echo "Downloading Simple MCP archive ($BRANCH)..."
      if curl -fsSL "https://github.com/heidi-dang/simple-mcp/archive/refs/heads/$BRANCH.tar.gz" | tar -xz -C "$TMP_DIR"; then
        SRC_DIR="$(find "$TMP_DIR" -maxdepth 1 -type d -name 'simple-mcp-*' | head -n 1)"
      fi
      [ -n "$SRC_DIR" ] || die "Could not download or extract Simple MCP from $REPO_URL ($BRANCH)."
    else
      die "git or curl+tar is required to download Simple MCP."
    fi
  fi
fi

if [ ! -f "$SRC_DIR/server.py" ] || [ ! -f "$SRC_DIR/requirements.txt" ]; then
  die "incomplete Simple MCP source directory: $SRC_DIR"
fi

# Check Python and venv support. mcp 2.4.1's pinned dependency set needs Python 3.12+.
if ! command -v python3 >/dev/null 2>&1; then
  die "python3 is required. Install Python 3.12+ and re-run."
fi
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'; then
  die "Python 3.12 or newer is required (mcp 2.x dependencies); found $(python3 --version 2>&1)."
fi
if ! python3 -c 'import venv, ensurepip' >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    echo "Installing python3-venv..."
    if [ "$(id -u)" -eq 0 ]; then
      apt-get update -y && apt-get install -y python3-venv python3-pip || die "failed to install python3-venv"
    elif command -v sudo >/dev/null 2>&1; then
      sudo apt-get update -y && sudo apt-get install -y python3-venv python3-pip || die "failed to install python3-venv"
    else
      die "Missing python3-venv. Install it and re-run."
    fi
  else
    die "Missing Python venv support. Install your distro's python3-venv package."
  fi
fi

mkdir -p "$HOME/Workspace"
install -d -m 0700 "$CONFIG_DIR" "$STATE_DIR"
install -d -m 0755 "$INSTALL_DIR" "$BIN_DIR"

# Config (keep existing config on upgrades, but validate it before restarting anything).
if [ ! -f "$CONFIG_FILE" ]; then
  echo "Writing default config to $CONFIG_FILE..."
  python3 - "$CONFIG_FILE" "$HOME" <<'PY' || die "failed to write config: $CONFIG_FILE"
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
tmp = f"{path}.{os.getpid()}.tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PY
else
  chmod 600 "$CONFIG_FILE" 2>/dev/null || true
fi

if ! MCP_CONFIG_VALUES="$(python3 - "$CONFIG_FILE" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        raise ValueError("top-level value must be an object")
    host = str(cfg.get("host") or "127.0.0.1")
    port = int(cfg.get("port") or 8765)
    if not host or any(ch.isspace() for ch in host):
        raise ValueError("invalid host")
    if not (1 <= port <= 65535):
        raise ValueError("port out of range")
    if host in ("0.0.0.0", ""):
        connect_host = "127.0.0.1"
        url_host = "127.0.0.1"
    elif host == "::":
        connect_host = "::1"
        url_host = "[::1]"
    else:
        connect_host = host.strip("[]")
        url_host = f"[{connect_host}]" if ":" in connect_host else connect_host
    print(host, port, connect_host, url_host)
except Exception as exc:
    print(f"invalid config {sys.argv[1]}: {exc}", file=sys.stderr)
    sys.exit(1)
PY
)"; then
  die "invalid configuration in $CONFIG_FILE"
fi
read -r MCP_HOST MCP_PORT MCP_CONNECT_HOST MCP_URL_HOST <<<"$MCP_CONFIG_VALUES"

# Build a fresh virtualenv beside the live one, verify it, then swap it in. A
# failed dependency install leaves the existing venv and source untouched.
VENV_DIR="$INSTALL_DIR/venv"
VENV_OLD="$INSTALL_DIR/.venv.old"
VENV_STAGE="$INSTALL_DIR/.venv.new"
rm -rf "$VENV_STAGE"
echo "Creating Python virtual environment..."
python3 -m venv "$VENV_STAGE" || die "failed to create Python virtual environment"
if ! "$VENV_STAGE/bin/python" -m pip --version >/dev/null 2>&1; then
  "$VENV_STAGE/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 || die "failed to bootstrap pip in virtual environment"
fi
echo "Installing Python dependencies..."
if ! "$VENV_STAGE/bin/python" -m pip install --disable-pip-version-check --quiet \
  --require-hashes -r "$SRC_DIR/requirements.txt"; then
  die "dependency installation failed; existing installation left unchanged"
fi
"$VENV_STAGE/bin/python" -c 'import anyio, httpx2, uvicorn; from mcp.server.mcpserver import MCPServer' \
  || die "installed dependencies failed import verification"

# Rewrite venv script shebangs/activation paths before moving the venv to its final path.
python3 - "$VENV_STAGE" "$VENV_DIR" <<'PY'
import pathlib
import sys

stage, final = sys.argv[1], sys.argv[2]
old_b, new_b = stage.encode(), final.encode()
for entry in (pathlib.Path(stage) / "bin").iterdir():
    if not entry.is_file() or entry.is_symlink():
        continue
    try:
        data = entry.read_bytes()
    except OSError:
        continue
    if old_b in data and b"\0" not in data:
        try:
            entry.write_bytes(data.replace(old_b, new_b))
        except OSError:
            pass
PY

if [ -e "$VENV_DIR" ]; then
  rm -rf "$VENV_OLD"
  mv "$VENV_DIR" "$VENV_OLD"
fi
if ! mv "$VENV_STAGE" "$VENV_DIR"; then
  if [ -e "$VENV_OLD" ] && [ ! -e "$VENV_DIR" ]; then
    mv "$VENV_OLD" "$VENV_DIR"
  fi
  die "failed to activate new virtual environment"
fi
VENV_STAGE=""
rm -rf "$VENV_OLD"

# Install source files with per-file atomic replacement.
install_file() {
  local src="$1" dest="$2" mode="$3" tmp
  tmp="${dest}.tmp.$$"
  if ! install -m "$mode" "$src" "$tmp"; then
    rm -f "$tmp"
    return 1
  fi
  if ! mv -f "$tmp" "$dest"; then
    rm -f "$tmp"
    return 1
  fi
}

echo "Installing source into $INSTALL_DIR..."
for spec in \
  "server.py:0755" \
  "security.py:0644" \
  "tasks.py:0644" \
  "terminals.py:0644" \
  "projects.py:0644" \
  "rootfs.py:0755" \
  "api_auth.py:0644" \
  "mcp_protocol.py:0644" \
  "mcp_mrtr.py:0644" \
  "mcp_tasks_ext.py:0644" \
  "github_oauth.py:0644" \
  "remote_dev.py:0644" \
  "remote_server.py:0755" \
  "mcpctl:0755" \
  "check-tunnel-env:0755" \
  "cloudflared-run:0755" \
  "requirements.txt:0644" \
  "test_tools.py:0755"; do
  name="${spec%%:*}"
  mode="${spec##*:}"
  [ -f "$SRC_DIR/$name" ] || die "missing source file: $SRC_DIR/$name"
  install_file "$SRC_DIR/$name" "$INSTALL_DIR/$name" "$mode" || die "failed to install $name"
done
for optional in README.md LICENSE config.example.json; do
  if [ -f "$SRC_DIR/$optional" ]; then
    install_file "$SRC_DIR/$optional" "$INSTALL_DIR/$optional" 0644 || die "failed to install $optional"
  fi
done
ln -sf "$INSTALL_DIR/mcpctl" "$BIN_DIR/mcpctl" || die "failed to link mcpctl"

"$VENV_DIR/bin/python" -m py_compile \
  "$INSTALL_DIR/server.py" "$INSTALL_DIR/security.py" "$INSTALL_DIR/api_auth.py" "$INSTALL_DIR/mcp_protocol.py" \
  "$INSTALL_DIR/mcp_mrtr.py" "$INSTALL_DIR/mcp_tasks_ext.py" "$INSTALL_DIR/github_oauth.py" \
  "$INSTALL_DIR/remote_dev.py" "$INSTALL_DIR/remote_server.py" \
  "$INSTALL_DIR/tasks.py" "$INSTALL_DIR/terminals.py" "$INSTALL_DIR/projects.py" \
  "$INSTALL_DIR/rootfs.py" "$INSTALL_DIR/mcpctl" "$INSTALL_DIR/check-tunnel-env" \
  "$INSTALL_DIR/test_tools.py" \
  || die "installed Python files failed syntax verification"
printf '%s\n' "$INSTALL_DIR" > "$STATE_DIR/install-dir"
chmod 600 "$STATE_DIR/install-dir" 2>/dev/null || true

# Render unit templates for the chosen install directory and configured port.
render_unit() {
  local src="$1" dest="$2"
  python3 - "$src" "$dest" "$INSTALL_DIR" "$MCP_URL_HOST" "$MCP_PORT" <<'PY'
import os
import sys

src, dest, install_dir, url_host, port = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
with open(src, "r", encoding="utf-8") as f:
    text = f.read()
text = text.replace("%h/.local/share/local-mcp", install_dir.replace("%", "%%"))
text = text.replace("http://127.0.0.1:8765/mcp", f"http://{url_host}:{port}/mcp")
tmp = f"{dest}.{os.getpid()}.tmp"
with open(tmp, "w", encoding="utf-8") as f:
    f.write(text)
os.chmod(tmp, 0o644)
os.replace(tmp, dest)
PY
}

health_check_service() {
  MCP_CONNECT_HOST="$MCP_CONNECT_HOST" MCP_PORT="$MCP_PORT" "$VENV_DIR/bin/python" - <<'PY'
import os
import socket
import sys
import time

host = os.environ.get("MCP_CONNECT_HOST") or "127.0.0.1"
port = int(os.environ.get("MCP_PORT") or "8765")
deadline = time.monotonic() + 15.0
last = None
while time.monotonic() < deadline:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            sys.exit(0)
    except OSError as exc:
        last = exc
    time.sleep(0.25)
print(f"timed out connecting to {host}:{port}: {last}", file=sys.stderr)
sys.exit(1)
PY
}

# Systemd user services.
if [ "$NO_SERVICE" -eq 0 ]; then
  if ! command -v systemctl >/dev/null 2>&1 || ! systemctl --user show-environment >/dev/null 2>&1; then
    echo "systemd user session not available; skipping service setup."
    echo "Start manually with: $VENV_DIR/bin/python $INSTALL_DIR/server.py"
  else
    install -d -m 0755 "$SYSTEMD_DIR"
    render_unit "$SRC_DIR/systemd/local-mcp.service" "$SYSTEMD_DIR/local-mcp.service" || die "failed to render local-mcp.service"

    TUNNEL_READY=0
    if [ "$WANT_TUNNEL" -eq 1 ] || [ -x "$HOME/.local/bin/tunnel-client" ]; then
      if [ -x "$HOME/.local/bin/tunnel-client" ]; then
        render_unit "$SRC_DIR/systemd/local-mcp-tunnel.service" "$SYSTEMD_DIR/local-mcp-tunnel.service" \
          || die "failed to render local-mcp-tunnel.service"
        TUNNEL_READY=1
      else
        echo "Note: --tunnel requested but ~/.local/bin/tunnel-client is not installed; skipping tunnel unit."
      fi
    fi

    CLOUDFLARE_READY=0
    if [ "$WANT_CLOUDFLARE" -eq 1 ]; then
      if [ -x "$HOME/.local/bin/cloudflared" ] || command -v cloudflared >/dev/null 2>&1; then
        render_unit "$SRC_DIR/systemd/local-mcp-cloudflare.service" "$SYSTEMD_DIR/local-mcp-cloudflare.service" \
          || die "failed to render local-mcp-cloudflare.service"
        CLOUDFLARE_READY=1
      else
        echo "Note: --cloudflare requested but cloudflared is not installed; skipping Cloudflare tunnel unit."
      fi
    fi

    systemctl --user daemon-reload || die "systemctl --user daemon-reload failed"
    systemctl --user enable local-mcp.service >/dev/null 2>&1 || echo "Warning: could not enable local-mcp.service" >&2
    if ! systemctl --user restart local-mcp.service; then
      echo "ERROR: local-mcp.service failed to start." >&2
      systemctl --user --no-pager --lines=20 status local-mcp.service >&2 || true
      command -v journalctl >/dev/null 2>&1 && journalctl --user -u local-mcp.service -n 30 --no-pager >&2 || true
      exit 1
    fi
    if ! health_check_service || ! systemctl --user is-active --quiet local-mcp.service; then
      echo "ERROR: local-mcp.service failed its startup health check on $MCP_HOST:$MCP_PORT." >&2
      systemctl --user --no-pager --lines=20 status local-mcp.service >&2 || true
      command -v journalctl >/dev/null 2>&1 && journalctl --user -u local-mcp.service -n 30 --no-pager >&2 || true
      exit 1
    fi
    if [ "$TUNNEL_READY" -eq 1 ]; then
      systemctl --user enable local-mcp-tunnel.service >/dev/null 2>&1 || echo "Warning: could not enable local-mcp-tunnel.service" >&2
      if ! systemctl --user restart local-mcp-tunnel.service; then
        echo "Warning: local-mcp-tunnel.service failed to restart; check mcpctl configure-tunnel and journalctl --user -u local-mcp-tunnel.service" >&2
      fi
    fi
    if [ "$CLOUDFLARE_READY" -eq 1 ]; then
      systemctl --user enable local-mcp-cloudflare.service >/dev/null 2>&1 || echo "Warning: could not enable local-mcp-cloudflare.service" >&2
      if [ -f "$STATE_DIR/cloudflare-ready" ]; then
        if ! systemctl --user restart local-mcp-cloudflare.service; then
          echo "Warning: local-mcp-cloudflare.service failed to restart; check mcpctl configure-cloudflare and journalctl --user -u local-mcp-cloudflare.service" >&2
        fi
      fi
    fi
  fi
fi

USER_NAME="$(id -un)"
echo
echo "Simple MCP installed."
echo "  Install dir : $INSTALL_DIR"
echo "  Config      : $CONFIG_FILE"
echo "  MCP URL     : http://$MCP_URL_HOST:$MCP_PORT/mcp"
echo "  CLI         : $INSTALL_DIR/mcpctl (linked at $BIN_DIR/mcpctl)"
echo
if [ "$NO_SERVICE" -eq 0 ] && command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  echo "Service status:"
  systemctl --user --no-pager --lines=0 status local-mcp.service 2>/dev/null | head -n 6 || true
  echo
  echo "Logs: journalctl --user -u local-mcp.service -f"
else
  echo "Start the server manually:"
  echo "  $VENV_DIR/bin/python $INSTALL_DIR/server.py"
fi
if ! sudo -n true >/dev/null 2>&1; then
  echo
  echo "Note: root-only file access uses passwordless sudo. To enable it:"
  echo "  echo \"$USER_NAME ALL=(ALL:ALL) NOPASSWD: ALL\" | sudo tee /etc/sudoers.d/$USER_NAME-nopasswd"
  echo "  sudo chmod 440 /etc/sudoers.d/$USER_NAME-nopasswd"
fi
echo
echo "Optional ChatGPT/OpenAI tunnel:"
echo "  1. Install tunnel-client at ~/.local/bin/tunnel-client"
echo "  2. Run: $INSTALL_DIR/mcpctl configure-tunnel"
echo
echo "Optional Cloudflare public endpoint + static Bearer API key:"
echo "  1. Run: $INSTALL_DIR/mcpctl configure-api-key"
echo "  2. Install cloudflared, re-run with --cloudflare, then: $INSTALL_DIR/mcpctl configure-cloudflare"
echo "See the README for details: https://github.com/heidi-dang/simple-mcp"
