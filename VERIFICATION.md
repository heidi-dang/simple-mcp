# Verification summary: MCP 2026-07-28 upgrade

Historical record of the protocol upgrade, covering only the current MCP surface.

| Area | Commit | Summary |
|---|---|---|
| Baseline | `1f88d69` | Import of the live local-mcp server |
| Stateless core | `e50c408` | `server/discover`, dual-era validation for 2026-07-28 |
| Routing/cache | `97ebabd` | `Mcp-Method` / `Mcp-Name` routing header validation, `ttlMs` / `cacheScope` cache metadata |
| MRTR | `ca08e8c` | Multi round-trip requests via the `ask_user` tool |
| Tasks extension | `5a6c7db` | MCP tasks extension (`io.modelcontextprotocol/tasks`), legacy task deprecations |

## Current surface

- 13 MCP tools (compact surface; MCP_COMPACT_TOOLS=0 restores the legacy 29): filesystem/shell/Git/test/terminal/task tools plus `ask_user`.
- Static Bearer/API-key auth: key names are labels only; no per-key identity
  mapping or role semantics.
- The GitHub PR Agent Bus (`bus/`, `workers/`) is separate from the MCP server
  and remains loopback-only. The Grok webhook
  signing secret is supplied explicitly via `GROK_WEBHOOK_SECRET_FILE`.
- `remote_server.py` is the separate OAuth-protected remote-dev server; its
  default port 8766 is configurable via `remote_dev_port`.

## Deploy state

Deployment is owner-gated and separate from this document. The tasks extension
is loopback-enabled only when explicitly configured and is denied on
public/tunnel-forwarded routes.
