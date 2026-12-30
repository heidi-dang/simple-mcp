# Verification summary: MCP 2026-07-28 upgrade, Tasks 1-5

Branch: `feat/mcp-2026-07-28-stateless-discover`. Nothing on this branch has been pushed.

| Task | Commit | Summary |
|---|---|---|
| Baseline | `1f88d69` | Import of the live local-mcp server |
| Task 1 | `e50c408` | Stateless core, `server/discover`, dual-era validation for 2026-07-28 |
| Task 2 | `97ebabd` | `Mcp-Method` / `Mcp-Name` routing header validation, `ttlMs` / `cacheScope` cache metadata |
| Task 3 | `ca08e8c` | Multi round-trip requests (MRTR) via the `ask_user` tool |
| Chief review | `e1dcbae` | Chief-only `submit_review(assignment_id, decision, note=None)`; decisions `reviewed` / `needs_changes` only |
| Long waits | `568f5e7` | `wait_for_mention` cap raised to 600 s (default 20 s), Cloudflare calls capped at 85 s, new `wait_for_assignment_update` |
| Task 4 | `5a6c7db` | MCP tasks extension (`io.modelcontextprotocol/tasks`), legacy task deprecations |
| Task 5 | `be98dbc` | Isolated workflow DB fixture for the tests that copied the live DB; this summary |
| Task 5 handoff | `1d8694b` | Dedicated `muse` participant identity, per-agent mention handling, auth and submit-review tests |

## Task 5: isolated test fixture

- Assignment #3 cleanup replaced the live-copy fixture with a standalone fixture: `tests/workflow_fixture.py` now builds a disposable SQLite database from scratch with Dot/grok/muse participants, assignments, messages, and webhook tables. It never opens or copies live `workflow.sqlite`, and test results no longer depend on live assignment state.
- `tests/test_long_waits.py` and `tests/test_submit_review.py` both build that standalone fixture directly, including when run on their own.

## Test results (Task 5)

| Run | Before | After |
|---|---|---|
| Worktree, including Muse's uncommitted edits | 125 run, 122 passed, 3 failed (all in `test_long_waits`) | 125 run, 125 passed |
| Clean detached checkout of `5a6c7db` plus the Task 5 test files | 120 run, 110 passed, 10 failed (`test_long_waits` 3, `test_submit_review` 7) | 120 run, 120 passed |

The failures came from assignment 2 being `needs_changes` in the live DB, not from Muse's edits.

## Task 5 handoff: Muse identity and mention webhooks

- Muse verified and committed its four auth files (`api_auth.py`, `server.py`, `tests/test_auth.py`, `tests/test_submit_review.py`) as `1d8694b`.
- Full simple-mcp suite after the handoff: 126 tests run, all passed.
- Workflow mention webhooks are per agent: `@grok` and `@muse` have separate echo filters and separate 5-round caps per task. A Dot-authored `@muse` dispatch for assignment 2 returned HTTP 200 at Muse round 1 while Grok was at round 5.
- The configured Muse webhook URL is the signed local receiver on port 8766. Muse still polls with `wait_for_assignment_update` unless an external Muse automation URL is configured.

## Deploy state

- `568f5e7` was deployed to live port 8765 at 22:36 AEDT on 2026-12-30.
- Task 4 (`5a6c7db`) is not deployed: `mcp_tasks_ext.py` is not present in `/home/asus/.local/share/local-mcp/`.
- Live 8765 carries the Muse auth/identity, mention-handling, formal-report, and assignment-creation changes, with `mcp_tasks_ext.py` installed but disabled by default on the live/public route.
- Assignment #3 read-only verification on 2026-12-31 found both services active on loopback, 8765 `/healthz` returning HTTP 200, and 8766 root returning HTTP 200. The signed Muse receiver is `POST /api/muse-webhook`; generic 8766 health paths returned 404 before the Assignment #3 health-route code change, which was committed without deploying or restarting live services.

