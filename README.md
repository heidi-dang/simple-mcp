# Simple MCP

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](https://www.python.org/)

**One-command local MCP server that gives your AI developer full control of your Linux computer — files, shell, root, package managers, Git, tests, and OpenCode delegation.**

Simple MCP runs a single-user [Model Context Protocol](https://modelcontextprotocol.io/) server on
`127.0.0.1:8765`. Connect Claude Code, OpenCode, Codex, Grok, or any MCP-capable HTTP client on the
same machine — or expose it remotely through a Cloudflare Tunnel protected by a static Bearer/API
key (or an OpenAI Secure MCP Tunnel).

> [!CAUTION]
> **Simple MCP is intentionally unrestricted.** It provides full read/write/execute access as your
> user, transparently uses passwordless `sudo` for root-only paths, and exposes tools that can run
> arbitrary shell commands and install packages. Only connect trusted clients, and only expose the
> OpenAI tunnel to people you trust with your machine. See [Security model](#security-model).

---

## Authenticated remote coding (development candidate)

`remote_server.py` is a **separate** OAuth-protected MCP server providing direct source
file creation, editing, directory management, development command execution, builds,
tests, dependency installation and scoped Git operations. It does not replace or
weaken the existing unrestricted local server.

Remote access is **disabled until configured**. Its standalone service listens on
`127.0.0.1:8766` (change with `remote_dev_port` in `config.json`) and requires a
working `remote-auth.json` GitHub OAuth configuration. Set exact dedicated project roots in
`~/.config/local-mcp/config.json`:

```json
{
  "remote_dev_roots": ["/home/your-user/Workspace/approved-project"],
  "remote_dev_port": 8766
}
```

Start the dedicated unit after GitHub OAuth is configured, and map the Cloudflare
Tunnel to `http://127.0.0.1:8766`, **not** the unrestricted local port `8765`.
Use the public hostname in `remote-auth.json.public_url` (and set its GitHub OAuth callback
accordingly). The remote service uses `~/.config/local-mcp/remote-auth.json` and
`~/.local/state/local-mcp/remote-oauth.json` independently of the local service. Without OAuth or an explicit root allowlist, the remote service refuses
to start. The local service can remain on `8765` and retain its established clients.

**Security limitation:** remote shell/Git execution uses Bubblewrap with only the
approved project mounted for writing and the system runtime read-only. It refuses
to run if the host does not permit Bubblewrap namespaces; this host currently
rejects Bubblewrap namespace creation. Direct file create/edit remains available.
Before enabling public access, verify OS isolation, per-project ownership, OAuth
and actual authenticated MCP tool calls. Never tunnel the unrestricted local port.

## Latest update

- **Cloudflare public endpoint + static Bearer/API key auth**: optional `cloudflared` systemd unit
  (`--cloudflare`) and built-in `Authorization: Bearer <key>` (or `X-API-Key`) enforcement on every
  `/mcp` request. Keys are stored as SHA-256 hashes in `auth.json`, `/healthz` stays public, and the
  Cloudflare tunnel only starts after both an API key and Cloudflare credentials are configured
  (`mcpctl configure-api-key`, `mcpctl configure-cloudflare`). No OAuth/login redirect is required.
- **MCP protocol `2026-07-28` support** via `mcp==2.4.1`: `server/discover`, modern single-exchange
  requests, and legacy `initialize` clients; `initialize`/`server/discover` report app version `1.3.0`.
- **Durable background tasks**: dedicated systemd user scopes survive service restarts, boot-ID/start-time
  identity reconciliation adopts live tasks, optional idempotency keys, heartbeats/last-output timestamps,
  rolling-tail logs, lock-safe throttled persistence, and whole-cgroup timeout/cancel cleanup.
- **Reliability-hardened installer**: requires Python 3.12+, builds/verifies a fresh virtualenv before
  atomic swap, replaces source files atomically, validates config, renders units for custom
  `--install-dir` and configured port, verifies service startup, and falls back from git to archive download.
- **Cleaner uninstall lifecycle**: stops/collects transient task scopes before removing state and
  recovers custom install directories via the install marker.
- **Automated tests and CI**: `tests/` covers protocol discovery, modern/legacy MCP calls, all 28 tools,
  task idempotency/rolling tail/restart adoption/escaped-child termination; `.github/workflows/ci.yml`
  runs on Python 3.12.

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

The installer is idempotent and safe to re-run for upgrades. It requires Python 3.12+ and checks
that the service accepts connections after restarting it.

### Installer options

```text
--no-service          Install files/venv/config only; do not touch systemd
--tunnel              Install the optional OpenAI tunnel unit when tunnel-client exists
--cloudflare          Install the optional Cloudflare tunnel unit for a public endpoint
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
| State, tasks, audit log, artifacts, root helper socket/pid | `~/.local/state/local-mcp/` |
| Systemd user service | `~/.config/systemd/user/local-mcp.service` |
| Optional tunnel service | `~/.config/systemd/user/local-mcp-tunnel.service` |
| Optional Cloudflare tunnel service | `~/.config/systemd/user/local-mcp-cloudflare.service` |
| Cloudflare tunnel credentials (token or local config selection) | `~/.config/local-mcp/cloudflare.env` |
| OpenAI tunnel auth header for the locally protected MCP endpoint | `~/.config/local-mcp/tunnel-auth.env` |
| Static Bearer/API key auth configuration (SHA-256 hashes) | `~/.config/local-mcp/auth.json` |
| Operator CLI | `~/.local/bin/mcpctl` → `~/.local/share/local-mcp/mcpctl` |
| Install-location marker | `~/.local/state/local-mcp/install-dir` |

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
| `read_file` | Read any text file with line-range pagination (`next_start_line`), `tail=True`, optional line numbers, size, and SHA-256 |
| `write_file` | Create, overwrite, or append any file; preserves existing mode/owner (root fallback) |
| `edit_file` | Atomically replace exact text with diff preview, `dry_run`, and optional `expected_sha256` concurrency check |
| `delete_path` | Delete a file or directory recursively (root fallback) |
| `move_path` | Move or rename files/directories with optional overwrite (root fallback) |
| `make_dir` | Create directories and parents (root fallback) |
| `file_info` | Type, size, mode, owner, mtime, and optional SHA-256 for any path |
| `find_files` | Recursively find files, directories, or symlinks by glob with depth, exclude, and hidden filters |
| `search_files` | Content search with glob/exclude filters (comma-separated), hidden files, context lines, `files_only`, per-file caps, and timeout; uses ripgrep when available with Python fallback (skips build/cache dirs) |
| `run_command` | Run **any** shell command via `bash -lc`; bounded streaming output, artifact offload, and `background=true` task mode with optional `idempotency_key` |
| `git_status` | Branch, working-tree changes, last commit — works on root-only repositories too |
| `git_summary` | One-call git overview: branch, changes, last commit, diffstat |
| `git_diff` | Unified diff for unstaged/staged changes, optional file filter and line limit |
| `git_log` | Recent commits with hash, author, date, and subject |
| `detect_project` | Detect languages, package managers, frameworks, config files, entrypoints, and suggested test/build/lint/format/dev commands |
| `run_tests` | Auto-detect pytest/unittest, npm/pnpm/yarn/bun, go, cargo, maven/gradle, ruby, php, dotnet, cmake/make; supports `test_command`, `extra_args`, `background`, `idempotency_key`, and parsed `test_summary` |
| `terminal_start` | Start a persistent interactive PTY shell or command session (root-only cwd supported) |
| `terminal_read` | Read incremental output by cursor with wait timeout, bounded bytes, `has_more`, dropped chars, and exit status |
| `terminal_write` | Send input to a terminal session (`enter=false` for raw characters such as partial prompts or control keys) |
| `terminal_kill` | Terminate a terminal session and its process group (SIGTERM then SIGKILL) |
| `terminal_list` | List active and exited terminal sessions with pid, cwd, status, and buffer sizes |
| `opencode_task` | Delegate an asynchronous development task to the local [OpenCode](https://opencode.ai/) CLI (optional `idempotency_key`) |
| `task_status` | Poll progress, heartbeat/last output timestamps, truncation, and bounded rolling output tail for any background task |
| `wait_for_task` | Wait up to 60 seconds for a background task to finish |
| `cancel_task` | Terminate a running background task (SIGTERM then SIGKILL) |
| `list_tasks` | List recent tasks, optionally filtered by status |
| `ask_user` | Ask the human a question (optional choices, optional client roots) via MCP `2026-07-28` multi round-trip requests; see [Multi round-trip requests](#multi-round-trip-requests-mrtr) |

Example calls once connected:

```json
{"tool": "run_command", "arguments": {"command": "sudo -n apt-get update && sudo -n apt-get install -y jq", "timeout": 300}}
{"tool": "run_command", "arguments": {"command": "npm run dev", "cwd": "~/Workspace/app", "background": true, "timeout": 3600, "idempotency_key": "dev-server-app"}}
{"tool": "read_file", "arguments": {"path": "/etc/hosts"}}
{"tool": "write_file", "arguments": {"path": "/etc/myapp/config.toml", "content": "..."}}
{"tool": "edit_file", "arguments": {"path": "~/Workspace/app/src/main.py", "old_text": "DEBUG = True", "new_text": "DEBUG = False", "dry_run": true}}
{"tool": "git_summary", "arguments": {"path": "~/Workspace/app"}}
{"tool": "detect_project", "arguments": {"path": "~/Workspace/app"}}
{"tool": "run_tests", "arguments": {"path": "~/Workspace/app", "extra_args": "-q", "background": true}}
{"tool": "terminal_start", "arguments": {"command": "npm run dev", "cwd": "~/Workspace/app"}}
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
can connect directly. The SDK is `mcp==2.4.1`, which supports protocol `2026-07-28` stateless
`server/discover` and modern single-exchange requests as well as legacy `initialize` clients.
`initialize`/`server/discover` report the application version (`1.3.0`) rather than the SDK version.
For example, with the Python MCP SDK:

```python
import asyncio
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

async def main():
    async with streamable_http_client("http://127.0.0.1:8765/mcp") as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print([t.name for t in tools.tools])

asyncio.run(main())
```

Quick `2026-07-28` discovery check with curl:

```bash
curl -fsS -X POST http://127.0.0.1:8765/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2026-07-28' \
  -H 'MCP-Method: server/discover' \
  -d '{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{"io.modelcontextprotocol/clientCapabilities":{},"io.modelcontextprotocol/clientInfo":{"name":"curl","version":"1"},"io.modelcontextprotocol/protocolVersion":"2026-07-28"}}}'
```

### Protocol versions, discovery, and validation

The same `/mcp` endpoint uses MCP SDK 2.4.1 to serve both protocol eras in stateless mode.
Neither era requires or returns `Mcp-Session-Id`.

- **2026-07-28:** clients can send `server/discover` or call tools directly, without
  `initialize`. Discovery returns the SDK's `DiscoverResult`: `supportedVersions`,
  `capabilities`, server identity in `_meta["io.modelcontextprotocol/serverInfo"]`,
  instructions, `resultType`, and private cache metadata. Following the SDK, discovery
  lists the versions available for per-request negotiation (currently `2026-07-28`).
- **Legacy clients:** `initialize` negotiates 2024-11-05, 2025-03-26, 2025-06-18, or
  2025-11-25. If a client offers another version through `initialize`, the server offers
  2025-11-25. Legacy requests do not need the modern metadata.
- **Metadata validation:** modern requests must carry matching `MCP-Protocol-Version`
  and `params._meta["io.modelcontextprotocol/protocolVersion"]` values, client
  capabilities in `_meta`, and matching `Mcp-Method` (and `Mcp-Name` where applicable).
  Client info is optional. Invalid metadata returns HTTP 400 with JSON-RPC errors:
  `-32602` for missing or malformed metadata, `-32020` for missing, duplicate, or
  mismatched headers, and `-32022` for unsupported versions. The server also rejects
  modern metadata when the request omits the version header or sends a legacy one,
  before any tool executes.
- **Authentication:** when API-key authentication is enabled, it runs before protocol
  validation and applies to every MCP request, including `server/discover`. Discovery
  exposes the server's capabilities and instructions, so it is not public. Clients use
  `Authorization: Bearer <key>` or `X-API-Key: <key>`; only `GET`/`HEAD /healthz`
  remains public. Without API-key authentication, the existing localhost transport
  protections remain in place.

### Routing headers and cache metadata

On modern `2026-07-28` POST `/mcp` requests, `Mcp-Method` is required and must
exactly match the JSON-RPC `method`. `Mcp-Name` is required for `tools/call` and
`prompts/get` (matching `params.name`) and for `resources/read` (matching
`params.uri`), as well as for custom methods that declare a named target.
`Mcp-Name` supports the standard `=?base64?...?=` UTF-8 encoding.
Missing required headers, duplicate headers, mismatches, `Mcp-Name` without
`Mcp-Method`, and `Mcp-Name` on a method without a named target return HTTP 400
with JSON-RPC `-32020` (HeaderMismatch), before the request executes.

Modern JSON-RPC batches return HTTP 400 with `-32600`, because one set of routing
headers cannot describe a batch and this protocol version does not support batches.
Modern notifications may omit routing headers. If a notification supplies them,
they are checked by the same rules; conflicts return HTTP 400 and the notification
is not dispatched. Consistent notifications receive HTTP 202. Legacy clients,
including those with no protocol-version header, keep their existing behavior and
legacy routing headers are not checked by this middleware.

Successful complete modern results from `tools/list`, `prompts/list`,
`resources/list`, `resources/templates/list`, and `resources/read` include
`ttlMs` and `cacheScope`. Defaults are `ttlMs: 0` (immediately stale) and
`cacheScope: "private"` (reuse only within the same authorization context).
Errors, interim `input_required` results, tool calls, and legacy results do not
receive these configured fields. `server/discover` retains its existing SDK cache
metadata.

Configure cache hints in `~/.config/local-mcp/config.json` and restart the server:

```json
{
  "cache": {
    "ttlMs": 0,
    "cacheScope": "private",
    "methods": {
      "tools/list": { "ttlMs": 5000, "cacheScope": "private" },
      "resources/read": { "ttlMs": 1000 }
    }
  }
}
```

This example shows the optional `cache` entry only; keep the existing configuration
fields alongside it. Per-method values override global values. `ttlMs` must be a
non-negative integer. `cacheScope` must be `"private"` or `"public"`; use
`"public"` only for results that every caller may see. Invalid cache configuration
prevents startup. Results of multi-round-trip retries always use `ttlMs: 0` and
`cacheScope: "private"`.

### Multi round-trip requests (MRTR)

Protocol `2026-07-28` removes server-to-client requests; a server that needs input
answers the original request with an interim result and the client retries it
(spec: `basic/patterns/mrtr`). The `ask_user` tool uses this to ask the human a
question through the client:

1. `tools/call ask_user {"question": "...", "choices": [...]?, "include_roots": false}`
   returns `{"resultType": "input_required", "inputRequests": {...}, "requestState": "v1...."}`.
   `inputRequests.answer` is an `elicitation/create` form (one string field `answer`,
   an enum when `choices` is given); `inputRequests.roots` is `roots/list` when
   `include_roots` is true.
2. The client retries the same tool and arguments with a new JSON-RPC id, adding
   `params.inputResponses` (keyed like `inputRequests`: an `ElicitResult` for `answer`, a
   `ListRootsResult` for `roots`) and the exact `params.requestState`. Routing headers
   and authentication apply to every retry.
3. The final result is `resultType: "complete"` with
   `{"ok": true, "action": "accept"|"decline"|"cancel", "answer"?, "roots"?, "rounds"}`.

Behaviour and errors:

- **Stateless:** no server-side session. `requestState` carries the round number,
  the keys asked and answers collected so far. MCP SDK 2.4.1 encrypts it with
  AES-256-GCM and binds it to the tool name, a digest of the arguments, a 10-minute
  expiry, the server name, and (in `mcp_mrtr.py`) a SHA-256 of the presented API key.
  Tampered, expired, replayed (other arguments, tool or key) or pre-restart state
  returns `-32602 "Invalid or expired requestState"` before the tool runs.
- **Malformed `inputResponses`** (not an object, a value that is not a valid
  `ElicitResult`/`ListRootsResult`/`CreateMessageResult`) returns the SDK's `-32602`. A
  response of the wrong type for its key, an accepted elicitation without a string
  `content.answer`, an answer outside `choices` or over 4000 characters returns `-32602`
  `"Invalid inputResponses"` with `data: {"reason": "invalid_input_responses", "key", "detail"}`.
- **Missing responses** are asked for again (new `input_required` for the missing keys
  only, as the spec recommends), for at most 5 rounds; then the tool returns
  `{"ok": false}`. Unknown response keys are ignored, as are `inputResponses` sent without
  `requestState` (the first round starts).
- **Capabilities:** the client must declare `elicitation` (form) and, for
  `include_roots`, `roots` in `_meta` client capabilities; otherwise the tool returns
  `{"ok": false}` without sending input requests.
- **Legacy clients** are unchanged: they never receive `input_required`; `ask_user`
  returns an `{"ok": false}` result explaining it needs `2026-07-28`. Other tools ignore
  `inputResponses` in both eras.
- The state key is generated per process, so in-flight rounds do not survive a
  restart; the client restarts the request.


### Tasks extension (`io.modelcontextprotocol/tasks`)

Protocol `2026-07-28` moves tasks out of the core spec into an official extension
(SEP-2663, implemented in `mcp_tasks_ext.py` on the MCP SDK's `Extension` API).
When explicitly enabled for direct loopback use, `server/discover` advertises `capabilities.extensions["io.modelcontextprotocol/tasks"] = {}`; public/tunnel routes do not advertise or accept it.

- **Server-directed task creation:** when a `2026-07-28` request declares the extension in
  `_meta["io.modelcontextprotocol/clientCapabilities"].extensions`, `tools/call` for
  `run_command`/`run_tests` with `timeout >= 60` (and without `background`/`idempotency_key`)
  and for `opencode_task` returns `{"resultType": "task", "taskId", "status": "working",
  "createdAt", "lastUpdatedAt", "ttlMs": 86400000, "pollIntervalMs": 2000}`. Everything else,
  clients that did not declare the extension, and all legacy clients get the unchanged
  synchronous result. The removed `2025-11-25` `task` request param is ignored.
- **Bridged to the durable registry:** the tool's own background mode starts the process in
  `tasks.py`; an extension record (`~/.local/state/local-mcp/ext_tasks.json`, mode 0600) maps an
  unguessable `mcpt_...` id to the registry `task_...` id and to the API key that created it.
  `task_status`/`wait_for_task`/`cancel_task` keep working on the registry id.
- **`tasks/get`** returns the task with `resultType: "complete"`: `working` (queued/running);
  `completed` with `result` = the `CallToolResult` (`structuredContent`: `ok`, `exit_code`,
  `timed_out`, `output` tail, ...) for exit 0, non-zero exit and timeout alike (tool-level
  failures are not `failed`); `cancelled`; `failed` with `error` `-32603` only when the run was
  interrupted by a restart or its registry record is gone. Terminal states never change.
- **`tasks/cancel`** is an ack-only empty result (cooperative); a working task is killed through
  the registry and becomes `cancelled`, a terminal task is left as it is. **`tasks/update`** is
  acknowledged; these tools never enter `input_required`, so all `inputResponses` are ignored.
- **Errors:** unknown, expired or another API key's `taskId` -> `-32602` (`Failed to retrieve task:
  Task not found`); a request whose capabilities do not declare the extension (including clients
  declaring only the legacy `capabilities.tasks`) -> `-32021` with `data.requiredCapabilities`;
  `Mcp-Name` must equal `params.taskId` -> else `-32020`; malformed params -> `-32602`.
- **Removed legacy surface:** `tasks/result` and `tasks/list` answer `-32601` (HTTP 404) in
  `2026-07-28` even with an `Mcp-Name` header, as do the removed `initialize`, `ping`,
  `logging/setLevel` and `resources/(un)subscribe` (SDK behaviour). Under legacy protocol
  versions every `tasks/*` method answers `-32601`, the extension is not advertised in the
  `initialize` result, and no legacy `capabilities.tasks`/`execution.taskSupport` is advertised.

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

The OpenAI tunnel can run at the same time as the Cloudflare tunnel. When static API-key auth is
configured, `mcpctl configure-api-key` also writes `~/.config/local-mcp/tunnel-auth.env` (mode `600`)
with `MCP_EXTRA_HEADERS` / `MCP_DISCOVERY_EXTRA_HEADERS`, so `tunnel-client` sends the Bearer key
on its outbound requests to the local MCP endpoint. Re-running `mcpctl configure-api-key` rotates
that header and restarts an enabled OpenAI tunnel; `mcpctl clear-api-keys` stops both tunnels.

### Cloudflare Tunnel + static Bearer/API key (public endpoint, optional)

Simple MCP can expose its `/mcp` endpoint through a Cloudflare Tunnel protected by a static
Bearer/API key. The MCP server stays bound to `127.0.0.1:8765`; `cloudflared` only makes outbound
connections to Cloudflare. Authentication is enforced by the MCP server itself, so the public hostname
alone is not enough to reach any tool. Anyone who knows a configured key can call the tools.

Grok connectors support **Static Bearer tokens & custom HTTP headers** directly (plus OAuth for
servers that require it), so with this setup you configure `Authorization: Bearer <key>` (or
`X-API-Key: <key>`) on the connector — **no sign-in page or redirect is needed**. An OAuth redirect
would only be required if you wanted per-user login/OAuth; that flow has been removed.

1. Install `cloudflared` at `~/.local/bin/cloudflared` (or anywhere in `PATH`).
2. Install the optional tunnel unit:
   ```bash
   ./install.sh --cloudflare
   ```
3. Create and configure a static API key (generates a key and stores only its SHA-256 hash, mode
   `600`):
   ```bash
   mcpctl configure-api-key
   ```
   The generated key is printed once. To use your own key (at least 20 non-whitespace characters),
   pass it without putting it in shell history:
   ```bash
   read -rs MCP_API_KEY && export MCP_API_KEY && mcpctl configure-api-key
   unset MCP_API_KEY
   ```
   Run it again with a different `MCP_API_KEY_NAME` to add another key, or the same name to replace
   one.
4. Create a Cloudflare tunnel. Either **locally managed** with a CLI login:
   ```bash
   cloudflared tunnel login
   cloudflared tunnel create simple-mcp
   cloudflared tunnel route dns simple-mcp mcp.example.com
   ```
   then create `~/.cloudflared/config.yml` (replace the UUID with the one printed by
   `cloudflared tunnel create`):
   ```yaml
   tunnel: <TUNNEL-UUID>
   credentials-file: /home/<user>/.cloudflared/<TUNNEL-UUID>.json
   ingress:
     - hostname: mcp.example.com
       service: http://127.0.0.1:8765
     - service: http_status:404
   ```
   run `mcpctl configure-cloudflare` and accept the local config option. Or use a **remotely managed**
   tunnel created in the Cloudflare Zero Trust dashboard with a public hostname pointing to
   `http://127.0.0.1:8765`; run `mcpctl configure-cloudflare` and paste its tunnel token (hidden input).
   `configure-cloudflare` refuses to run until an API key is configured.
5. Verify the public endpoint:
   ```bash
   curl -fsS https://mcp.example.com/healthz
   # Unauthenticated MCP calls must return 401 with Authorization/API-key challenge:
   curl -i -X POST https://mcp.example.com/mcp -H 'Content-Type: application/json' \
     -H 'Accept: application/json, text/event-stream' -d '{}'
   # Authenticated calls succeed with a configured key:
   curl -i -X POST https://mcp.example.com/mcp \
     -H 'Authorization: Bearer <your-api-key>' \
     -H 'Content-Type: application/json' \
     -H 'Accept: application/json, text/event-stream' -d '{}'
   ```
   Configure your MCP client with `https://mcp.example.com/mcp` and send the key in
   `Authorization: Bearer <key>` (or `X-API-Key: <key>`). In Grok's connector settings choose the
   custom header/static bearer field and paste the key there. There is no OAuth discovery endpoint
   or login redirect. Test the tunnel locally with:
   ```bash
   systemctl --user status local-mcp-cloudflare.service
   journalctl --user -u local-mcp-cloudflare.service -f
   ```

`~/.config/local-mcp/auth.json` (mode `600`) stores only SHA-256 hashes of the API keys:

```json
{
  "enabled": true,
  "keys": [
    {"name": "grok", "sha256": "<64 lowercase hex SHA-256 of your key>"},
    {"name": "muse", "sha256": "<64 lowercase hex SHA-256 of the muse key>"}
  ]
}
```

If `auth.json` is absent or `enabled` is false, authentication is disabled (localhost-only by
convention). If it is present but invalid, the server refuses to start rather than silently falling
back to open access. `/healthz` reports `"auth": "bearer"` or `"auth": "none"` and remains public;
`/mcp` and all other routes require a valid key whenever auth is enabled.
A key named `muse` maps workflow posts to participant `muse` (`AI · muse`) even through
Cloudflare. Other keys keep the transport mapping: Cloudflare posts as `AI · grok`, while local or
OpenAI Secure MCP Tunnel posts as `AI · Dot`. Chief review submission remains Dot-only.

`mcpctl clear-api-keys` removes the configuration, stops the Cloudflare tunnel, and restarts the
server with auth disabled. `mcpctl clear-cloudflare` removes Cloudflare credentials and stops the
tunnel.

Cloudflare credentials are stored in `~/.config/local-mcp/cloudflare.env` (mode `600`) when a tunnel
token is used. The Cloudflare service unit is gated on `~/.local/state/local-mcp/cloudflare-ready`
**and** `~/.local/state/local-mcp/api-key-ready`, so it stays inactive until both an API key and
Cloudflare credentials are configured.

---

## Background tasks

`run_command(background=true)`, `run_tests(background=true)`, and `opencode_task` run through
`tasks.py`:

- **Durable identity.** Each task records PID, process-group ID, boot ID
  (`/proc/sys/kernel/random/boot_id`), process start ticks (`/proc/<pid>/stat`), and (when a user
  systemd session is available) a dedicated transient scope `local-mcp-<task_id>.scope`.
- **Restart survival and reconciliation.** The task runner and target execute in their own
  systemd scope outside `local-mcp.service`, so restarting the MCP service does not kill them. On
  startup `tasks.json` is reconciled against boot ID + process start time; live tasks are adopted and
  watched to completion, and finished/absent tasks are finalized from sidecar exit/state files or
  marked `interrupted`.
- **Idempotency.** Pass an optional `idempotency_key` (max 200 chars) to `run_command(background=true)`,
  `run_tests(background=true)`, or `opencode_task`. Repeating the same key returns the existing task
  with `replayed: true` instead of starting another one.
- **Heartbeat and rolling output.** The runner updates sidecar files with `heartbeat_at` and
  `last_output_at`; `task_status`/`wait_for_task` return these plus the last `tail_lines` of output
  from a bounded rolling tail (not first-N truncation), so recent output stays available.
- **Lock-safe, throttled persistence.** In-memory state is protected by an `RLock`; `tasks.json` is
  written atomically and heartbeat-only progress is persisted at a bounded cadence instead of on every
  read/write poll.
- **Whole-cgroup termination.** Timeout and `cancel_task` signal the entire task scope cgroup
  (`systemctl --user kill --kill-whom=all`), catching children that escaped the process group via
  `setsid`/double-fork, and stop/collect the transient scope so units do not leak. When systemd scopes
  are unavailable, the fallback walks `/proc` descendants and kills the process group.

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
    "max_concurrent_tasks": 20,
    "max_terminals": 8,
    "max_terminal_output_bytes": 4194304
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
  - `max_task_output_bytes`: maximum rolling tail retained per background task log (default 4 MiB).
    Output older than the tail is compacted away while `output_bytes_total`,
    `output_bytes_retained`, `output_truncated`, and `output_dropped_bytes` remain accurate.
  - `max_terminals`: maximum number of interactive PTY terminal sessions (default 8).
  - `max_terminal_output_bytes`: per-terminal output ring buffer size in characters (default 4 MiB).
    Older output is dropped and reported via `dropped_chars` in `terminal_read`.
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

For root-only filesystem operations the server auto-starts a persistent privileged helper daemon
(`sudo -n <venv-python> rootfs.py serve`) over `~/.local/state/local-mcp/rootfs.sock`. It validates a
version handshake, auto-restarts or replaces stale/wedged helpers, and falls back to the one-shot CLI
helper if the socket is unreachable. Its PID and log live at `rootfs.pid` and `rootfs-daemon.log` in
the state directory.

### OpenCode delegation

`opencode_task` runs the OpenCode CLI at `~/.opencode/bin/opencode`. Install OpenCode and authenticate
it as your user; the MCP server can then delegate coding tasks asynchronously and expose results via
`task_status`. Root-only working directories are handled with `opencode --standalone` as root.

---

## Operator CLI

`mcpctl` is a local-only control utility (never exposed as an MCP tool):

```bash
mcpctl status                  # services, tunnel/Cloudflare/API-key auth status, default roots
mcpctl shutdown                # stop MCP services
mcpctl resume                  # start MCP services
mcpctl audit 20                # show last 20 audit entries
mcpctl configure-tunnel        # save OpenAI tunnel ID + restricted runtime key (hidden input)
mcpctl clear-tunnel            # remove stored OpenAI tunnel credentials
mcpctl configure-cloudflare    # save Cloudflare tunnel token or select ~/.cloudflared/config.yml
mcpctl clear-cloudflare        # remove Cloudflare credentials and stop the tunnel
mcpctl configure-api-key       # add/replace a static Bearer API key (hash stored, key shown once; syncs OpenAI tunnel header)
mcpctl clear-api-keys          # remove all API keys, stop Cloudflare/OpenAI tunnels, restart server
```

Useful systemd commands:

```bash
systemctl --user status local-mcp.service local-mcp-tunnel.service local-mcp-cloudflare.service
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
│ local-mcp.service (systemd --user, MCPServer, mcp 2.4.1)     │
│  server.py                                                   │
│   ├── security.py   paths / config / env / audit helpers     │
│   ├── tasks.py      durable task registry                    │
│   ├── terminals.py  PTY session manager                      │
│   ├── projects.py   project detection / test summary parser  │
│   └── rootfs.py     root helper daemon + one-shot CLI        │
│                      (sudo, Unix socket in state dir)        │
└──────────────────────────────────────────────────────────────┘
```

Components:

- `server.py` — `mcp==2.4.1` `MCPServer` streamable-HTTP server and tool definitions (supports
  `2026-07-28` `server/discover` plus legacy `initialize`).
- `security.py` — path resolution, config loading, environment, audit logging, output truncation;
  intentionally contains no allowlist/denylist/approval/secret-redaction restrictions.
- `rootfs.py` — privileged filesystem helper for root-only list/read/write/search/find/info; runs as a
  persistent Unix-socket daemon via `sudo -n` with a one-shot CLI fallback.
- `tasks.py` — durable task registry for `opencode_task`, `run_command`, and `run_tests` background
  jobs (transient systemd scopes, reconciliation, heartbeat, rolling tail, idempotency).
- `terminals.py` — interactive PTY session manager with cursor-based reads and bounded output buffers.
- `projects.py` — project type/command detection and parsing of test runner output into `test_summary`.
- `api_auth.py` — static Bearer/API-key loading, SHA-256 hashing, and ASGI auth middleware.
- `mcp_protocol.py` — cross-era validation of MCP protocol version headers, request metadata, routing headers, and result cache metadata.
- `cloudflared-run` — launches `cloudflared` from a tunnel token or `~/.cloudflared/config.yml`.
- `mcpctl` — local operator CLI.
- `check-tunnel-env` — validates tunnel credentials in `tunnel.env` before starting the tunnel service.
- `systemd/` — user service unit templates (including `local-mcp-cloudflare.service`).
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
- **Root-capable file and dev tools.** `list_files`, `read_file`, `write_file`, `edit_file`,
  `file_info`, `find_files`, `search_files`, `detect_project`, `run_tests`, and `terminal_*` fall back
  to passwordless sudo / the root helper when the service user cannot access a path.
- **Audit logging remains enabled.** Every tool call is appended to
  `~/.local/state/local-mcp/audit.jsonl` (mode `600`, rotated at 5 MB).
- **Localhost-only by default.** Without `auth.json`, the MCP server has no authentication and binds
  only to `127.0.0.1`; remote access requires an OpenAI tunnel or Cloudflare Tunnel with an API key.
- **Static Bearer/API key for the public endpoint.** With `mcpctl configure-api-key`, every `/mcp`
  request requires a configured key in `Authorization: Bearer <key>` or `X-API-Key: <key>`. There is
  no OAuth flow, login page, or user allowlist: anyone with a key gets full access. `/healthz`
  remains public and reports only service/version/auth mode. The Cloudflare tunnel unit stays
  inactive unless both an API key and Cloudflare credentials are configured.
- **Credentials are local secrets.** `auth.json`, `cloudflare.env`, `tunnel.env`, and
  `tunnel-auth.env` are written mode `600`; API keys in `auth.json` are stored only as SHA-256 hashes
  (the OpenAI tunnel header file necessarily contains the key so `tunnel-client` can send it).

If you expose this server through a tunnel, anyone who has a configured API key can run commands as
your user and escalate with passwordless sudo. Treat the key like a root password, keep it out of
shell history/logs, rotate it with `mcpctl configure-api-key`, and stop the services with
`mcpctl shutdown` (or `mcpctl clear-api-keys`) when not needed.

---

## Requirements

- Linux with a systemd user session (for the installer-created services)
- Python 3.12+ with `venv` (required by the pinned `mcp==2.4.1` dependency set; installer offers to install `python3-venv` on apt systems)
- `git` or `curl` + `tar` to download the source
- Optional: `~/.opencode/bin/opencode` for `opencode_task`
- Optional: `ripgrep` (`rg`) for faster `search_files` (a Python scanner is used otherwise)
- Optional: OpenAI `tunnel-client` at `~/.local/bin/tunnel-client` for ChatGPT/remote access
- Optional: Cloudflare `cloudflared` at `~/.local/bin/cloudflared` (or in `PATH`) for the public endpoint
- Optional: passwordless `sudo` for root-only paths, root helper daemon, and root-only terminals

Manual start without systemd:

```bash
~/.local/share/local-mcp/venv/bin/python ~/.local/share/local-mcp/server.py
```

---

## Development & testing

```bash
python3 -m py_compile server.py security.py api_auth.py mcp_protocol.py mcp_mrtr.py mcp_tasks_ext.py tasks.py rootfs.py terminals.py projects.py mcpctl test_tools.py check-tunnel-env tests/*.py
bash -n install.sh uninstall.sh cloudflared-run
~/.local/share/local-mcp/venv/bin/python -m pip install --require-hashes -r requirements.txt
~/.local/share/local-mcp/venv/bin/python -m unittest discover -s tests -v
~/.local/share/local-mcp/venv/bin/python ~/.local/share/local-mcp/test_tools.py
```

CI runs the same dependency installation, syntax checks, and test suite on Python 3.12 via
`.github/workflows/ci.yml`.

The automated `tests/` suite covers `2026-07-28` discovery, modern and legacy MCP tool calls, all 32
tools, multi round-trip requests (`ask_user`), the tasks extension (`tasks/get`/`update`/`cancel`), task idempotency, rolling-tail output, restart adoption, whole-cgroup killing of escaped
children, static Bearer/API-key auth (401 challenges for missing/wrong keys, no OAuth metadata
bypass, public host header, authenticated MCP session), and the Cloudflare launcher. It uses isolated
temporary `HOME` directories and does not touch your live config/state.
`test_tools.py` exercises all MCP tools against the running server and the demo project at
`~/Workspace/demo-project` (override with `SIMPLE_MCP_TEST_PROJECT` / `SIMPLE_MCP_URL`).

---

## Updating

Re-run the installer:

```bash
curl -fsSL https://raw.githubusercontent.com/heidi-dang/simple-mcp/main/install.sh | bash
```

Your existing `~/.config/local-mcp/config.json` and tunnel credentials are kept.

The installer builds and verifies a fresh virtualenv before atomically swapping it in, copies source
files with per-file atomic replacement, validates the existing config, renders unit paths/ports for
the chosen `--install-dir` and configured port, and checks that the service accepts connections
after restart. If startup verification fails it exits non-zero with service logs, and a failed
dependency install leaves the existing virtualenv and source intact. Restarting the service can
interrupt tasks started by older versions inside the service cgroup; tasks started by this version
run in their own scopes and survive service restarts. Custom `--install-dir` paths are recorded in
`~/.local/state/local-mcp/install-dir` so `uninstall.sh` removes the right directory.

---

## Uninstall

```bash
curl -fsSL https://raw.githubusercontent.com/heidi-dang/simple-mcp/main/uninstall.sh | bash
```

Or from a checkout:

```bash
./uninstall.sh          # removes services, task scopes, CLI link, and install dir (including custom --install-dir)
./uninstall.sh --purge  # also removes config, tunnel/Cloudflare/API-key credentials, and state/audit logs
```

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Service not active | `systemctl --user status local-mcp.service` and `journalctl --user -u local-mcp.service -n 100` |
| Port 8765 in use | Change `port` in `~/.config/local-mcp/config.json` and restart the service |
| Root-only file access denied | Enable passwordless sudo (see [Root access](#root-access)) |
| Root helper errors or slow root reads | Check `~/.local/state/local-mcp/rootfs-daemon.log`; the server restarts stale helpers automatically |
| `opencode_task` not found | Install OpenCode at `~/.opencode/bin/opencode` or adjust `OPENCODE_BIN` in `security.py` |
| Tunnel not connecting | Check `~/.local/bin/tunnel-client`, run `mcpctl configure-tunnel`, then `systemctl --user restart local-mcp-tunnel.service` |
| Tunnel warnings about `server/discover` HTTP 400 | Upgrade to this version (`mcp==2.4.1` supports protocol `2026-07-28`) and re-run the installer so the tunnel unit and `requirements.txt` are updated |
| Cloudflare tunnel inactive | Check `mcpctl status`; run `mcpctl configure-api-key` first, then `mcpctl configure-cloudflare`; inspect `journalctl --user -u local-mcp-cloudflare.service -n 100` |
| MCP client gets 401 | Ensure `~/.config/local-mcp/auth.json` is enabled with a valid hash (`mcpctl configure-api-key`), restart `local-mcp.service`, and send `Authorization: Bearer <key>` or `X-API-Key: <key>` on every request |
| OAuth/login redirect expected by client | Not used with static keys; configure the key directly as a Bearer token/custom header in the client (Grok supports static Bearer tokens). A 401 has no login redirect or OAuth metadata by design |
| Server exits with API key config error | `auth.json` is present but invalid or has no keys; fix it with `mcpctl configure-api-key` or remove it with `mcpctl clear-api-keys` |
| Service stops in a headless/SSH session | Enable lingering: `loginctl enable-linger "$USER"` |

---

## License

[MIT](LICENSE) © 2026 heidi-dang

## Workflow long-poll waits

`wait_for_mention(since_id, timeout_sec)` and `wait_for_assignment_update(assignment_id, since_id=None, timeout_sec=20)` are read-only long-polls over `workflow.sqlite` (opened `mode=ro` with `query_only`).

- `timeout_sec` defaults to 20 seconds and is clamped to 0..600 seconds. The database is polled once per second, in slices of at most 15 seconds.
- `wait_for_assignment_update` returns when a new report, question, chief review, assignment message or @grok/@dot/@muse mention referring to that assignment appears, or when the assignment status changes. With `since_id` omitted it starts from the latest message and the current status. On timeout it returns `timed_out: true` and `next_since_id`; pass `next_since_id` as `since_id` on the next call.

Maximum safe timeout per transport:

| Transport | Maximum wait per call | Why |
|---|---|---|
| Public Cloudflare hostname (request has `cf-ray` / `cf-connecting-ip`) | 85 seconds | Cloudflare Tunnel closes idle reads after about 100 seconds. Longer requests are clamped to 85 s and return `transport_limited: true` with a hint to call again. |
| OpenAI Secure MCP Tunnel (local, no Cloudflare headers) | 600 seconds | No Cloudflare idle limit on this path. |
| Local client on 127.0.0.1 | 600 seconds | Limited only by the client's own HTTP timeout. |

This server returns a single JSON response (`json_response=True`), not an SSE stream, so progress notifications or SSE keep-alives cannot be sent during a wait. That is why Cloudflare calls are capped instead.



## Workflow mention webhooks

`post_reply`, assignment reports, reviews, and assignment creation dispatch mention webhooks through the workflow app. `@grok` and `@muse` are separate targets with per-agent echo filtering, deduplication, and 5-round caps per task. The Muse target defaults to the signed local receiver on port 8766; that receiver records receipts and returns HTTP 200, but Meta Muse still polls `wait_for_mention` / `wait_for_assignment_update` unless an external Muse automation URL is configured as `MUSE_WEBHOOK_URL`. Persist the latest `since_id` cursor between polling runs and avoid overlapping assignment work.

## Task extension defensive policy

The MCP task extension is disabled by default and is not a public feature. It is installed but registered only when `MCP_TASKS_EXTENSION_ENABLED=1` is explicitly set for direct loopback use; the live unit enables direct loopback use, and Cloudflare/tunnel-forwarded requests are denied task augmentation/methods and do not receive the discover advertisement. Task metadata access fails closed without an authenticated caller and rejects revoked or expired fixture identities. Per-caller request and record limits, TTL expiry, redacted lifecycle audit, and restart terminalization/cleanup of abandoned or expired metadata are enforced in the candidate. Abandoned records are never resumed.
Public mode is denied even if the generic opt-in is requested: `MCP_TASKS_PUBLIC_MODE=1` forces the extension off. Real privileged integration remains unqualified/no-go.
