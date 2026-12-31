# simple-mcp baseline manifest & threat-model / audit

Status: read-only audit + baseline record for the improvement programme.
No behaviour change in this document. Merge/deploy decisions remain Heidi's.

## Baseline manifest (recorded 2026-12-31)

| Item | Value |
|---|---|
| Main | `cfa4d16b11d2f4155d47f6f2e76582d0681585ef` (PR #5 workflow-chatroom removal merge) |
| Tools on main | 29 |
| Tools on live 8765 | 36 (workflow removal **not deployed**) |
| Test baseline on main | 146 run, OK, 1 skipped |
| Open draft | PR #4 `presentation_ambiguity_certificate` at `67bfdc6`, exact-SHA CI passed at that SHA, unmerged/not deployed, base outdated |
| Open draft | PR #3 agent-bus tracking thread |
| Benchmarks on main | none (`benchmarks/` is new in `bench/harness-ci`, no collisions) |

Record the surface (main vs live) beside every number: the 29/36 gap
otherwise silently corrupts baselines and tool-count comparisons.

### Tool surface on main (29)

`system_info, list_files, read_file, write_file, edit_file, delete_path,
move_path, make_dir, file_info, find_files, search_files, detect_project,
run_command, git_status, git_summary, git_diff, git_log, run_tests,
opencode_task, task_status, wait_for_task, cancel_task, list_tasks,
terminal_start, terminal_read, terminal_write, terminal_kill,
terminal_list, ask_user`

## Threat model (summary)

Assets: the laptop filesystem, shell execution, credentials on disk,
repo write access via the host's GitHub auth, and availability of the
live service. Actors: key holders (each agent/participant), anyone who
obtains a leaked key, and prompt-injected content an agent reads.
Trust boundary today: a valid bearer key. `api_auth.py` is explicit —
"Key names are labels only; every configured key has the same access."

## Audit findings, ranked

### 1. Per-key permission tiers by capability + key lifecycle (highest value)

Tier by capability, not tool name. Unrestricted `run_command` is
admin-equivalent regardless of which tier label it sits under.

| Tier | Capabilities | Tools (main surface) |
|---|---|---|
| read-only | Inspect only; still needs path allowlists, expiry and audit — read/search can exfiltrate | `system_info`, `list_files`, `read_file`, `file_info`, `find_files`, `search_files`, `detect_project`, `git_status`, `git_summary`, `git_diff`, `git_log`, `task_status`, `wait_for_task`, `list_tasks`, `terminal_list`, `terminal_read` |
| developer | Write/edit in workspace, run tests; `run_command` only with server-enforced timeout, output cap and workspace allowlist | `write_file`, `edit_file`, `make_dir`, `run_tests`, bounded `run_command`, `opencode_task` |
| admin | Destructive / control / unrestricted exec | `delete_path`, `move_path`, `terminal_start`, `terminal_write`, `terminal_kill`, `cancel_task`, unrestricted `run_command` |

`ask_user` is interaction, not privilege; gate it with the caller's tier.

Key lifecycle to add alongside tiers:
- Per-key scope (tier + path allowlist), expiry, and a documented
  rotation/revocation procedure (replace digest, restart, verify old
  key rejected). Rotation was exercised manually for the `tommy` key;
  it should be a runbook, not folklore.
- Default new keys to read-only; elevate explicitly.
- Record key name in audit events (already in ASGI scope as
  `api_key_name`) so actions are attributable per participant.

### 2. Structured audit logging with redaction

`security.audit` already writes JSONL with rotation. Gaps to close:
command hashing is good for secrecy but weak for forensics — prefer
structured fields (tool, key name, tier decision, path class, exit
code, duration, output bytes) with explicit redaction rules for
arguments, and a stated retention/rotation policy. Audit denials as
well as successes.

### 3. Destructive-action bounds, verified per tool

Delete/move/overwrite and long-running exec need explicit bounds —
path allowlists, timeouts, output caps, recursive-delete limits —
verified by tests per tool, not by convention. Each bound should have
a negative test (request outside the bound is denied and audited).

### 4. One error envelope, stable codes

Auth, validation, not-found, timeout and tool errors should share one
envelope shape with stable machine-readable codes (today tool errors
are `{"ok": false, "error": "..."}` strings). This is also a benchmark
corpus category, so the audit and corpus reinforce each other: error
fixtures are must-not-truncate.

### 5. Compatibility-surface versioning

Tool names and schemas are a compatibility surface: no breaking renames
or required-field changes without a versioned migration and a
tools/list benchmark delta reviewed as a baseline-update PR.

## Recommended execution order

1. Benchmark harness + corpus gates first (measure before optimising).
2. Permission tiers + key lifecycle (finding 1) as the first hardening PR.
3. Audit structure/redaction, then destructive bounds with negative tests.
4. Error envelope unification, judged against error-corpus fixtures.
5. Behaviour-preserving refactors only, proven by unchanged benchmark
   and test totals vs this baseline.
