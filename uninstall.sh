#!/usr/bin/env bash
# Uninstall Simple MCP.
set -euo pipefail

INSTALL_DIR="${SIMPLE_MCP_INSTALL_DIR:-}"
# security.py and the systemd units use HOME-based paths rather than XDG_* overrides.
CONFIG_DIR="$HOME/.config/local-mcp"
STATE_DIR="$HOME/.local/state/local-mcp"
SYSTEMD_DIR="$HOME/.config/systemd/user"
BIN_DIR="$HOME/.local/bin"
PURGE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --purge) PURGE=1 ;;
    -h|--help)
      echo "Usage: ./uninstall.sh [--purge]"
      echo "  --purge  Also remove config, tunnel/API-key credentials, and audit/task state"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

# Recover a custom --install-dir from the installer marker unless overridden.
if [ -z "$INSTALL_DIR" ] && [ -f "$STATE_DIR/install-dir" ]; then
  IFS= read -r SAVED_INSTALL_DIR < "$STATE_DIR/install-dir" || SAVED_INSTALL_DIR=""
  case "$SAVED_INSTALL_DIR" in
    /*) INSTALL_DIR="$SAVED_INSTALL_DIR" ;;
  esac
fi
if [ -z "$INSTALL_DIR" ]; then
  INSTALL_DIR="$HOME/.local/share/local-mcp"
fi

if [ "$INSTALL_DIR" = "/" ] || [ "$INSTALL_DIR" = "$HOME" ] || [ -z "$INSTALL_DIR" ]; then
  echo "uninstall.sh: refusing unsafe install directory: $INSTALL_DIR" >&2
  exit 1
fi

if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user disable --now local-mcp-cloudflare.service local-mcp-tunnel.service local-mcp.service >/dev/null 2>&1 || true
  # Newer task runners live in their own transient scopes and survive service
  # stop, so terminate and collect them before deleting state.
  while IFS= read -r unit; do
    [ -n "$unit" ] || continue
    systemctl --user kill --kill-whom=all --signal=SIGKILL "$unit" >/dev/null 2>&1 || true
    systemctl --user stop "$unit" >/dev/null 2>&1 || true
  done < <(systemctl --user list-units --all --plain --no-legend 'local-mcp-task*.scope' 2>/dev/null | awk '{print $1}' | sort -u || true)
  rm -f "$SYSTEMD_DIR/local-mcp.service" "$SYSTEMD_DIR/local-mcp-tunnel.service" "$SYSTEMD_DIR/local-mcp-cloudflare.service"
  systemctl --user daemon-reload >/dev/null 2>&1 || true
fi

# Stop the persistent root filesystem helper if it is still running.
PID_FILE="$STATE_DIR/rootfs.pid"
if [ -f "$PID_FILE" ]; then
  PID="$(tr -dc '0-9' < "$PID_FILE" || true)"
  if [ -n "$PID" ] && [ -r "/proc/$PID/cmdline" ] && grep -aq 'rootfs.py' "/proc/$PID/cmdline"; then
    sudo -n kill "$PID" >/dev/null 2>&1 || kill "$PID" >/dev/null 2>&1 || true
    sleep 0.3
    if [ -d "/proc/$PID" ]; then
      sudo -n kill -9 "$PID" >/dev/null 2>&1 || true
    fi
  fi
fi
rm -f "$STATE_DIR/rootfs.sock" "$STATE_DIR/rootfs.pid" "$STATE_DIR/rootfs-daemon.log"

rm -f "$BIN_DIR/mcpctl"
rm -rf "$INSTALL_DIR"

if [ "$PURGE" -eq 1 ]; then
  rm -rf "$CONFIG_DIR" "$STATE_DIR"
  echo "Simple MCP, config, credentials, and state removed."
else
  rm -f "$STATE_DIR/install-dir"
  echo "Simple MCP removed. Kept config in $CONFIG_DIR and state in $STATE_DIR (use --purge to remove)."
fi
