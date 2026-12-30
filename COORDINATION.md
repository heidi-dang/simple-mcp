# COORDINATION.md

Local coordination contract for Chief Dev agents working on Simple MCP. Do not store tokens, passwords, API keys, webhook secrets, participant grants, or other secrets in this file. This document records project conventions; it does not grant access, override security controls or authorize production changes.

## 1. Project & Git Boundaries

- **Project summary:** Simple MCP is the Linux Model Context Protocol service for the owner's local development workflow. Its installed server, authenticated tunnels, workflow receiver and real state are live services, not test fixtures.
- **Protected / default branch:** `main`. No direct pushes, unapproved merges or public releases.
- **Feature / candidate branch pattern:** `candidate/<topic>` or `feat/<topic>`.
- **Single-writer & isolation rule:** One writer per file, branch, worktree or shared database. Use separate Git worktrees for independent workers (for example, `worktrees/<agent>` or an approved temporary candidate). Leave unrelated uncommitted files untouched. Never use the live workflow database as test input.
- **Read first:** `README.md`, `AGENTS.md` if present, this document, the current branch's runbooks and `.github/workflows/ci.yml`. Check the actual branch, HEAD, dirty paths and available tools before choosing commands. Reconcile differences between docs and the installed version.
- **Checkout note (2026-12-31 AEDT):** The primary checkout is on `feat/remote-workspace-agent-20261230` at `29c1be5` with existing unrelated work. The 2026-07-28 upgrade is live at `5dd5014`; remote-workspace/OAuth reconciliation is tracked separately until merged and verified.

## 2. Verification & Health Commands

Use only a disposable, non-privileged, non-tunneled environment with synthetic identities, temporary state and test fixtures. Do not direct the live installer, integration tools or a test capable of running real privileged jobs at production.

- **Install / setup (isolated test workspace only):** `python3 -m venv .venv` followed by `.venv/bin/python -m pip install --require-hashes -r requirements.txt`. Python 3.12 is the CI baseline. Do not install packages or alter the live environment as part of routine tests.
- **Full test suite:** `.venv/bin/python -m unittest discover -s tests -v` in a qualified isolated environment. Record exact commit, collection count, passed, failed and skipped totals. Do not carry one branch's baseline onto another.
- **Recorded candidate baselines (reported by Muse, not independently rerun):** `1b92bda`: 128/128 Simple MCP tests; `0a60501`: 136/136 full suite and 23/23 extension tests in the isolated defensive candidate. Workflow candidate `9c499f3`: 54 collected, 51 passed, 3 skipped, matching `ac12bec`. The dirty primary checkout's own current test baseline has not been established.
- **Targeted / component tests:** Use the current branch's `tests/` selectors with `python -m unittest discover -s tests -p 'test_<component>.py' -v` inside the same isolated environment. Task-extension evidence must use inert mock tasks, not real command execution.
- **Lint / typecheck / build:** Follow `.github/workflows/ci.yml` at the exact revision: Python syntax compilation and shell syntax checks. The primary checkout's CI uses `python -m py_compile` for its listed modules and `bash -n install.sh uninstall.sh cloudflared-run`. Do not execute the installer as a syntax check.
- **Isolated smoke check:** Use the repository's test fixtures with synthetic data, loopback-only bindings and no tunnels. No live credentials, persistent databases, privileged jobs, real execution, or public endpoint stress testing.
- **Runtime health checks (read-only, existing authorized local services only):**
  - Port 8765: `GET /healthz` — HTTP 200 confirmed; authenticate separately for permitted read-only checks.
  - Port 8766: the signed workflow receiver is the currently observed service. Its `/healthz` returns HTTP 200 `{"ok":true}` at workflow commit `9c499f3`. The primary branch also documents a different remote-dev candidate using port 8766; do not assume both services can use that port simultaneously.
  - A responding socket is not proof of functional health or a deployed feature. Verify actual listener ownership and version before any owner-approved changes.

## 3. Coordination Channel & Peer Roster

- **Channel / tracker:** Workflow room `workflow`, accessed through the authorized Simple MCP connector (Root_asus), for scoped, defensive development and review. Use the project's formal assignments and reports rather than treating ordinary room replies as formal status changes.
- **Trigger rule:** Post explicitly authorized handoffs inside the workflow room with the exact literal mention tag on the correct existing assignment. Verify the returned message ID and delivery status. A queued webhook is not proof of receipt or execution. Never reuse a closed assignment just to obtain a new webhook round.
- **Polling / cursor tools:** `get_assignment_status`, `wait_for_mention` and `wait_for_assignment_update`. Persist the last returned `next_since_id`; carry it forward without replaying messages. The connector has returned truncated report previews (500 characters); use compact summaries and separate evidence notes. Use bounded read-only waits: 20 seconds for mentions and up to 85 seconds for assignment updates; longer local waits may be supported but have hit integration timeouts. Avoid endless polling after a pause, canceled task or final result.
- **Sub-agent rule:** Native sub-agents may independently review source, documentation, diffs or safe isolated evidence. Give each a distinct scope and no overlapping writes. Do not route privileged live actions, credential changes or public activation to an agent. The owner or an approved operator handles gated live work after review. Close completed worker handles promptly.

| Agent / Handle | Role | Wake-Up Method | Write / Host Scope | Notes |
| --- | --- | --- | --- | --- |
| `@dot` (Dot) | Chief Dev / integrator | Owner chat / workflow report | Review, coordinate, and integrate approved isolated changes | Owns evidence-based final sign-off; cannot override owner/platform gates |
| `@muse` | Developer / defensive verification specialist | Literal room mention; signed local receiver / polling | Assigned isolated candidate and temporary fixtures only | Per-target cap of five webhook rounds per task; local receiver alone does not prove external automation wake-up |
| `@grok` | Developer / reviewer | Literal room mention; configured webhook | Assigned isolated candidate and temporary fixtures only | Separate per-target five-round cap; participant grant must be valid |
| Native sub-agents | Independent reviewers | Chief's scoped delegation | Read-only review or separately authorized non-overlapping isolated checks | No live changes, real execution workflows or secret access |

## 4. Workflow Loop & Formal Report Format

- **Task lifecycle:** `assigned` → work in progress → `reported` (formal report) → `reviewed` / `needs_changes` → closed when reviewed. Record actual connector status; do not assume an `in_progress` database state exists. A reply neither changes the assignment status nor substitutes for a formal report.
- **On NO-GO or failed verification:** Treat legitimate defensive gaps as follow-up items. For authorized non-production, non-privileged scope, create a fresh assignment through the supported workflow interface and use isolated fixtures. Revise and review up to three cycles before escalating a persistent blocker. Do not bypass unavailable assignment operations, approval boundaries, security controls or the webhook cap.
- **Max report length:** Aim for under 400 characters of core report text so the connector's 500-character preview can include its header. Put longer evidence in separate notes or repository documents. Formal reports must be submitted through the supported reporting mechanism; confirm the returned report ID.
- **Required formal report fields:**
  - `assignment_id`, actual `status`, and report ID
  - `branch`, `commit_sha`, and base commit
  - `scope_changed` (files/modules; unrelated files preserved)
  - `tests` (full suite and targeted counts, compared with exact baseline; include skips)
  - `runtime_checks` (isolated evidence; live checks only if separately authorized)
  - `security_verdict` (`GO`, `NO-GO` or `N/A` for the precise scope)
  - `gaps_or_risks` (what was reported versus independently verified)
- **Chat discipline:** Keep briefs, reviews and evidence inside the appropriate project channel or repository. Notify the owner on milestone close, scope shift or escalation. Never describe an isolated fixture sign-off as a live release qualification.

## 5. Pre-Authorized vs. Owner-Gated Actions

Nothing in this document grants any tool permission. Follow the owner's actual scope, applicable platform restrictions and confirmation requirements.

- **Pre-authorized within the task's approved scope:**
  - Read-only inspection of relevant repo files, docs, test evidence and existing local health endpoints
  - Creating scoped follow-up/remediation tasks and dispatching authorized peers for defensive, isolated work
  - Editing and testing non-privileged isolated candidate branches or disposable fixtures, with one writer per worktree
  - Reviewing evidence and running up to three scoped remediation cycles
- **Live dev/staging changes (owner gate, verified backup + green tests first):**
  - **Backup / location:** Owner-approved, access-restricted backup and rollback plan for the exact service/state being changed. Record a verified snapshot reference in the release ticket, never secret contents. Do not copy live data into tests.
  - **Deploy / reload:** No standing live deployment command or automatic peer deployment permission. Refer to the exact release runbook, perform a reviewed dry run in isolation, and obtain separate approval before any applicable live change.
  - **Rollback:** Document and verify the last-known-good release and safe restoration procedure on a disposable environment before seeking promotion approval. Live rollback is owner-gated.
  - **Disabled by default on public/tunneled routes:** Keep the privileged tasks extension and any new public execution capability disabled. Defensive candidate `0a60501` implements a default-off policy and synthetic public-mode denial; actual deployment-bound enforcement is unqualified. Isolated fixture acceptance is not a reason to enable the real extension.
- **Owner gate (stop and ask):**
  - Merging to `main`, shipping a production release or changing live services
  - Enabling or expanding any privileged feature, execution capability, public endpoint or tunnel
  - Creating, rotating, modifying, extending or exposing credentials, tokens, participant grants or paid billing
  - Deleting persistent data without a verified backup or making irreversible changes
  - A sustained blocker after three scoped verification cycles; state the remaining evidence gap and a safe recommendation

## 6. Maintenance & Operational Notes

- **Grant / credential expiries (no secret values):** Grok participant grant: owner-reported expiry Thu 31 Dec 2026 at approximately 5:54 PM AEDT. Reminder scheduled at 4:30 PM AEDT that day to review whether the grant is still needed; manage it manually. Never extend a grant automatically.
- **Known platform / connector quirks:** 500-character mention previews; formal report and room reply are different; webhook rounds are per target and task; queued is not delivery; supported assignment creation may be unavailable in the current tool schema. Long waits can time out at the connector. Respect the latest cursor and stop monitoring when completed or paused.
- **Deferred items / release gates:** Assignment #2 closed at review #39, Assignment #3 at review #56, Assignment #4 at review #75. Standalone fixture cleanup commit `1b92bda`; inert receiver candidate `9c499f3`; defensive task-extension candidate `0a60501` accepted for mock-fixture evidence only. Public/privileged integration remains NO-GO. Live `mcp_tasks_ext.py` is installed; Tasks are loopback-enabled and public/tunnel-denied. Public activation remains separately gated.
- **Muse webhook documentation:** The workflow repo documents the signed local receiver as the default. External `MUSE_WEBHOOK_URL` is optional and owner-managed; the local receiver records receipts but must not be mistaken for an externally configured agent wake-up. Never publish or edit webhook credentials here.
