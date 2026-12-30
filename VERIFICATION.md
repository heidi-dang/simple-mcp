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
| Task 5 | this commit | Isolated workflow DB fixture for the tests that copied the live DB; this summary |

## Task 5: isolated test fixture

- `tests/workflow_fixture.py` copies the live `workflow.sqlite` read-only with sqlite3's backup API and then sets assignment 2 to `reported` on the disposable copy.
- `tests/test_long_waits.py` uses `workflow_fixture.fixture_backup`. Importing `workflow_fixture` also points `test_submit_review.backup` at the same fixture, so `tests/test_submit_review.py` did not need editing.
- Limitation: the `test_submit_review` hook only applies when `test_long_waits` is imported, which happens in a full `unittest discover` run. Running `tests/test_submit_review.py` on its own still copies the live state. The direct fix is the two-line normalization Muse already has uncommitted in that file: after each `backup(LIVE_DB, ...)` in `setUp` and `setUpClass`, open the copy and run `UPDATE work_assignments SET status='reported' WHERE id=2`.

## Test results (Task 5)

| Run | Before | After |
|---|---|---|
| Worktree, including Muse's uncommitted edits | 125 run, 122 passed, 3 failed (all in `test_long_waits`) | 125 run, 125 passed |
| Clean detached checkout of `5a6c7db` plus the Task 5 test files | 120 run, 110 passed, 10 failed (`test_long_waits` 3, `test_submit_review` 7) | 120 run, 120 passed |

The failures came from assignment 2 being `needs_changes` in the live DB, not from Muse's edits. Muse's uncommitted edits to `api_auth.py`, `server.py`, `tests/test_auth.py` and `tests/test_submit_review.py` were left untouched and are not part of this commit.

## Deploy state

- `568f5e7` was deployed to live port 8765 at 22:36 AEDT on 2026-12-30.
- Task 4 (`5a6c7db`) is not deployed: `mcp_tasks_ext.py` is not present in `/home/asus/.local/share/local-mcp/`.
- Since then, the live `server.py` and `api_auth.py` were changed at about 22:57 AEDT and the service restarted at 22:59:48 AEDT (PID 334620). The live `api_auth.py` matches Muse's uncommitted worktree copy, and the live `server.py` is close to the worktree copy but not identical. So live 8765 is `568f5e7` plus later Muse auth/identity changes, not plain `568f5e7`.

