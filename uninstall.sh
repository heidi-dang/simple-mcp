#!/usr/bin/env bash
# Uninstall Simple MCP.
set -euo pipefail

INSTALL_DIR="${SIMPLE_MCP_INSTALL_DIR:-$HOME/.local/share/local-mcp}"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/local-mcp"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/local-mcp"
SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
BIN_DIR="$HOME/.local/bin"
PURGE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --purge) PURGE=1 ;;
    -h|--help)
      echo "Usage: ./uninstall.sh [--purge]"
      echo "  --purge  Also remove config, tunnel credentials, and audit/task state"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user disable --now local-mcp-tunnel.service local-mcp.service >/dev/null 2>&1 || true
  rm -f "$SYSTEMD_DIR/local-mcp.service" "$SYSTEMD_DIR/local-mcp-tunnel.service"
  systemctl --user daemon-reload >/dev/null 2>&1 || true
fi

rm -f "$BIN_DIR/mcpctl"
rm -rf "$INSTALL_DIR"

if [ "$PURGE" -eq 1 ]; then
  rm -rf "$CONFIG_DIR" "$STATE_DIR"
  echo "Simple MCP, config, credentials, and state removed."
else
  echo "Simple MCP removed. Kept config in $CONFIG_DIR and state in $STATE_DIR (use --purge to remove)."
fi
