# Simple MCP

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)

**One-command local MCP server that gives your AI developer full control of your Linux computer — files, shell, root, package managers, Git, tests, and OpenCode delegation.**

Simple MCP runs a single-user [Model Context Protocol](https://modelcontextprotocol.io/) server on
`127.0.0.1:8765`. Connect Claude Code, OpenCode, Codex, or any MCP-capable HTTP client on the same
machine — or expose it remotely through an OpenAI Secure MCP Tunnel.

> [!CAUTION]
> **Simple MCP is intentionally unrestricted.** It provides full read/write/execute access as your
> user, transparently uses passwordless `sudo` for root-only paths, and exposes tools that can run
> arbitrary shell commands and install packages. Only connect trusted clients, and only expose the
> OpenAI tunnel to people you trust with your machine. See [Security model](#security-model).

---

## Quick start

### One-line install (recommended)

```bash
curl -fsSL https://raw.githubusercontent.com/heidi-dang/simple-mcp/main/install.sh | bash
```

Prefer to inspect before running? Download and run locally:

```bash
git clone https://github.com/heidi-dang/simple-mcp.git
cd simple-mcp
./install.sh
```

The installer is idempotent and safe to re-run for upgrades.

### Installer options

```text
--no-service          Install files/venv/config only; do not touch systemd
--tunnel              Install the optional OpenAI tunnel unit when tunnel-client exists
--install-dir PATH    Install directory (default: ~/.local/share/local-mcp)
--branch NAME         Git branch to download when run via curl (default: main)
-h, --help            Show help
```

Environment overrides: `SIMPLE_MCP_INSTALL_DIR`, `SIMPLE_MCP_REPO_URL`,
`SIMPLE_MCP_BRANCH`.

---

## What the installer sets up

| Item | Path |
| --- | --- |
| Source + virtualenv | `~/.local/share/local-mcp/` |
| Python dependencies | `~/.local/share/local-mcp/venv/` |
| Config | `~/.config/local-mcp/config.json` |
| State, tasks, audit log, artifacts | `~/.local/state/local-mcp/` |
| Systemd user service | `~/.config/systemd/user/local-mcp.service` |
| Optional tunnel service | `~/.config/systemd/user/local-mcp-tunnel.service` |
| Operator CLI | `~/.local/bin/mcpctl` → `~/.local/share/local-mcp/mcpctl` |

After installation the MCP endpoint is available at:

```text
http://127.0.0.1:8765/mcp
```

Check status:

```bash
mcpctl status
systemctl --user status local-mcp.service
journalctl --user -u local-mcp.service -f
```

---

## Tools

| Tool | What it does |
| --- | --- |
| `system_info` | OS, kernel, CPU, RAM, disk usage, uptime, default roots |
| `list_files` | List any directory (root fallback for root-only paths) |
| `read_file` | Read any text file (line range, size, SHA-256) |
| `write_file` | Create, overwrite, or append any file; preserves existing mode/owner (root fallback) |
| `edit_file` | Atomically replace exact text with diff preview, `dry_run`, and optional `expected_sha256` concurrency check |
| `delete_path` | Delete a file or directory recursively (root fallback) |
| `move_path` | Move or rename files/directories with optional overwrite (root fallback) |
| `make_dir` | Create directories and parents (root fallback) |
| `file_info` | Type, size, mode, owner, mtime, and optional SHA-256 for any path |
| `search_files` | Search text across directories as root (skips build/cache dirs) |
| `run_command` | Run **any** shell command via `bash -lc`; bounded streaming output, artifact offload, and `background=true` task mode |
| `git_status` | Branch, working-tree changes, last commit — works on root-only repositories too |
| `git_summary` | One-call git overview: branch, changes, last commit, diffstat |
| `git_diff` | Unified diff for unstaged/staged changes, optional file filter and line limit |
| `git_log` | Recent commits with hash, author, date, and subject |
| `run_tests` | Auto-detect pytest/unittest or run a custom test command in any directory |
| `opencode_task` | Delegate an asynchronous development task to the local [OpenCode](https://opencode.ai/) CLI |
| `task_status` | Poll progress and bounded output tail for any background task |
| `wait_for_task` | Wait up to 60 seconds for a background task to finish |
| `cancel_task` | Terminate a running background task (SIGTERM then SIGKILL) |
| `list_tasks` | List recent tasks, optionally filtered by status |

Example calls once connected:

```json
{"tool": "run_command", "arguments": {"command": "sudo -n apt-get update && sudo -n apt-get install -y jq", "timeout": 300}}
{"tool": "run_command", "arguments": {"command": "npm run dev", "cwd": "~/Workspace/app", "background": true, "timeout": 3600}}
{"tool": "read_file", "arguments": {"path": "/etc/hosts"}}
{"tool": "write_file", "arguments": {"path": "/etc/myapp/config.toml", "content": "..."}}
{"tool": "edit_file", "arguments": {"path": "~/Workspace/app/src/main.py", "old_text": "DEBUG = True", "new_text": "DEBUG = False", "dry_run": true}}
{"tool": "git_summary", "arguments": {"path": "~/Workspace/app"}}
{"tool": "opencode_task", "arguments": {"prompt": "Add pytest coverage for utils.py", "path": "~/Workspace/app"}}
```

---

## Connect a client

### Local MCP clients

Use the streamable-HTTP endpoint:

```text
http://127.0.0.1:8765/mcp
```

The server is stateless, JSON-response mode, bound only to `127.0.0.1`. Any MCP-compatible HTTP client
can connect directly. For example, with the Python MCP SDK:

```python
import asyncio
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async def main():
    async with streamablehttp_client("http://127.0.0.1:8765/mcp") as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print([t.name for t in tools.tools])

asyncio.run(main())
```

### ChatGPT / OpenAI Secure MCP Tunnel (optional)

1. Install the official OpenAI `tunnel-client` binary at `~/.local/bin/tunnel-client`.
2. Create a tunnel at <https://platform.openai.com/settings/organization/tunnels> and a restricted
   runtime API key with **Tunnels Read + Use** at
   <https://platform.openai.com/settings/organization/api-keys>.
3. Run `mcpctl configure-tunnel` locally and enter the tunnel ID and API key (hidden input).
4. Re-run `./install.sh --tunnel` (or copy `systemd/local-mcp-tunnel.service` to
   `~/.config/systemd/user/` and run `systemctl --user daemon-reload`).
5. In <https://chatgpt.com/plugins>, choose **Add custom MCP server** → **Tunnel**, select the tunnel,
   review the risk warning, and create the plugin.
6. Verify health locally:

```bash
curl -fsS http://127.0.0.1:8080/readyz
mcpctl status
```

Tunnel credentials are stored locally at `~/.config/local-mcp/tunnel.env` (mode `600`) and never
leave the machine except as required by `tunnel-client`.

---

## Configuration

`~/.config/local-mcp/config.json` is created on first install:

```json
{
  "default_roots": [
    "~/Workspace"
  ],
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
    "max_concurrent_tasks": 20
  }
}
```

- `default_roots`: base directories used when relative paths are passed (for example `.`).
  Absolute paths work anywhere on the filesystem regardless of this list.
- `host` / `port`: bind address and port for the MCP HTTP server (default loopback `127.0.0.1:8765`).
- `limits`: operational caps for file size, command output/time, search/list results, and background
  tasks. They are resource limits, not access controls.
  - `max_output_bytes`: inline preview cap per stream (default 256 KiB).
  - `max_capture_bytes`: maximum bytes captured per stream before discard (default 32 MiB).
  - `max_task_output_bytes`: maximum log size retained per background task (default 4 MiB).
  - When command output exceeds the inline cap, the full captured output is saved under
    `~/.local/state/local-mcp/artifacts/` and the response includes the artifact path.
- Audit entries are written asynchronously to `~/.local/state/local-mcp/audit.jsonl` so logging does
  not add latency to tool calls.

Restart the service after editing config:

```bash
systemctl --user restart local-mcp.service
```

### Root access

Root-only paths and commands use passwordless sudo (`sudo -n`). If root-only access is needed, enable
it once for your user:

```bash
echo "$USER ALL=(ALL:ALL) NOPASSWD: ALL" | sudo tee /etc/sudoers.d/$USER-nopasswd
sudo chmod 440 /etc/sudoers.d/$USER-nopasswd
```

Without passwordless sudo, the server still works as your normal user; only root-only operations will
fail with permission errors.

### OpenCode delegation

`opencode_task` runs the OpenCode CLI at `~/.opencode/bin/opencode`. Install OpenCode and authenticate
it as your user; the MCP server can then delegate coding tasks asynchronously and expose results via
`task_status`. Root-only working directories are handled with `opencode --standalone` as root.

---

## Operator CLI

`mcpctl` is a local-only control utility (never exposed as an MCP tool):

```bash
mcpctl status                 # services, tunnel credentials, default roots
mcpctl shutdown               # stop both MCP services
mcpctl resume                 # start both MCP services
mcpctl audit 20               # show last 20 audit entries
mcpctl configure-tunnel       # save tunnel ID + restricted runtime key (hidden input)
mcpctl clear-tunnel           # remove stored tunnel credentials
```

Useful systemd commands:

```bash
systemctl --user status local-mcp.service local-mcp-tunnel.service
systemctl --user restart local-mcp.service
journalctl --user -u local-mcp.service -f
```

---

## Architecture

```text
┌───────────────────────┐        ┌─────────────────────────────┐
│ MCP client            │        │ OpenAI Secure MCP Tunnel    │
│ Claude/OpenCode/Codex │        │ (optional, outbound only)   │
└──────────┬────────────┘        └──────────────┬──────────────┘
           │ streamable HTTP                    │
           ▼                                    ▼
    127.0.0.1:8765 ◄────────────────── tunnel-client (127.0.0.1:8080 health)
           │
           ▼
┌──────────────────────────────────────────────────────────────┐
│ local-mcp.service (systemd --user, FastMCP server)           │
│  server.py                                                   │
│   ├── security.py   paths / config / env / audit helpers     │
│   ├── tasks.py      async task registry                      │
│   └── rootfs.py     sudo helper for root-only filesystem ops │
└──────────────────────────────────────────────────────────────┘
```

Components:

- `server.py` — FastMCP streamable-HTTP server and tool definitions.
- `security.py` — path resolution, config loading, environment, audit logging, output truncation;
  intentionally contains no allowlist/denylist/approval/secret-redaction restrictions.
- `rootfs.py` — privileged filesystem helper invoked via `sudo -n` for root-only list/read/write/search.
- `tasks.py` — async task registry for `opencode_task` / `task_status`.
- `mcpctl` — local operator CLI.
- `check-tunnel-env` — validates tunnel credentials in `tunnel.env` before starting the tunnel service.
- `systemd/` — user service unit templates.
- `requirements.txt` — pinned, hashed Python dependencies installed into an isolated virtualenv.

---

## Security model

Simple MCP is designed for a **trusted single-user developer machine**. By design:

- **No command allowlist or denylist.** Any non-empty command is executed through `/bin/bash -lc`.
- **No workspace confinement.** Any absolute path on the computer is reachable; relative paths default
  to `default_roots`.
- **No approval prompts.** `opencode_task`, package installs, network tools, and destructive commands
  do not require per-call approval.
- **No secret scanning or redaction.** Tool output and audit arguments are stored/returned verbatim.
- **Root-capable file tools.** `list_files`, `read_file`, `write_file`, and `search_files` fall back to
  a passwordless-sudo helper when the service user cannot access a path.
- **Audit logging remains enabled.** Every tool call is appended to
  `~/.local/state/local-mcp/audit.jsonl` (mode `600`, rotated at 5 MB).
- **Localhost-only by default.** The MCP server has no authentication and binds only to `127.0.0.1`.
  Remote access requires an OpenAI tunnel plus your OpenAI account/tunnel credentials.
- **Tunnel credentials are local secrets.** Keep `~/.config/local-mcp/tunnel.env` private (mode `600`).

If you expose this server through a tunnel, anyone who can invoke the plugin can run commands as your
user and escalate with passwordless sudo. Only use it with people and clients you trust, and stop the
services with `mcpctl shutdown` when not needed.

---

## Requirements

- Linux with a systemd user session (for the installer-created services)
- Python 3.10+ with `venv` (installer offers to install `python3-venv` on apt systems)
- `git` or `curl` + `tar` to download the source
- Optional: `~/.opencode/bin/opencode` for `opencode_task`
- Optional: OpenAI `tunnel-client` at `~/.local/bin/tunnel-client` for ChatGPT/remote access
- Optional: passwordless `sudo` for root-only paths

Manual start without systemd:

```bash
~/.local/share/local-mcp/venv/bin/python ~/.local/share/local-mcp/server.py
```

---

## Development & testing

```bash
python3 -m py_compile server.py security.py tasks.py rootfs.py mcpctl test_tools.py
~/.local/share/local-mcp/venv/bin/python ~/.local/share/local-mcp/test_tools.py
```

`test_tools.py` exercises all MCP tools against the running server and the demo project at
`~/Workspace/demo-project` (override with `SIMPLE_MCP_TEST_PROJECT` / `SIMPLE_MCP_URL`).

---

## Updating

Re-run the installer:

```bash
curl -fsSL https://raw.githubusercontent.com/heidi-dang/simple-mcp/main/install.sh | bash
```

Your existing `~/.config/local-mcp/config.json` and tunnel credentials are kept.

---

## Uninstall

```bash
curl -fsSL https://raw.githubusercontent.com/heidi-dang/simple-mcp/main/uninstall.sh | bash
```

Or from a checkout:

```bash
./uninstall.sh          # removes services, CLI link, and install dir
./uninstall.sh --purge  # also removes config, tunnel credentials, and state/audit logs
```

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Service not active | `systemctl --user status local-mcp.service` and `journalctl --user -u local-mcp.service -n 100` |
| Port 8765 in use | Change `port` in `~/.config/local-mcp/config.json` and restart the service |
| Root-only file access denied | Enable passwordless sudo (see [Root access](#root-access)) |
| `opencode_task` not found | Install OpenCode at `~/.opencode/bin/opencode` or adjust `OPENCODE_BIN` in `security.py` |
| Tunnel not connecting | Check `~/.local/bin/tunnel-client`, run `mcpctl configure-tunnel`, then `systemctl --user restart local-mcp-tunnel.service` |
| Service stops in a headless/SSH session | Enable lingering: `loginctl enable-linger "$USER"` |

---

## License

[MIT](LICENSE) © 2026 heidi-dang
