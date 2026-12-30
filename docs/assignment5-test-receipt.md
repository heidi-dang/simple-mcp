# Assignment 5 sanitized test receipt

- Candidate: `candidate/http-loopback-boundary`
- Baseline: `0a60501`; cycle 1: `b69995a`; cycle 2 revision recorded in formal report.
- Exact loopback command: `python -m unittest discover -s tests -p 'test_loopback_task_service.py'`
- Loopback result: collected 7, passed 7, skipped 0, failed 0, exit status 0.
- Exact full command: `python -m unittest discover -s tests`
- Full result: collected 143, passed 143, skipped 0, failed 0, exit status 0.
- HTTP outcomes: health 200; denied grants 401; cross-caller retrieval/update/cancel 404; authorised create 201, retrieval/update/cancel/complete 200; oversized metadata 400; concurrent active-limit excess 429; rate/TTL denial verified.
- Restart outcome: disposable service process restart persisted metadata, terminalized abandoned working record as failed, and expired records are cleaned/denied.
- Audit: redacted created/retrieved/updated/cancelled/terminal/denied events; no tokens or real payloads in receipt.
- Scope: non-executing REST harness only. Actual MCP protocol/execution integration is NO-GO/unqualified. No live services, tunnel, credentials, deployment, or privileged execution.

## Final cycle receipt

- Source declarations: 139 unique `def test_` declarations across `tests/test_*.py`.
- Collected executions: 145. Difference: 6 inherited repetitions from subclassed loopback test classes.
- Loopback command result: collected 9, passed 9, skipped 0, failed 0, exit status 0.
- Full command result: collected 145, passed 145, skipped 0, failed 0, exit status 0.
- Sanitized runner stdout tail: `Ran 145 tests` / `OK`.
- HTTP/restart evidence: operation-wide revoked/expired grant denial, expired-record denial, retained-record cap, bounded rate accumulation, terminal retrieval, default-disabled startup, public-mode denial, abrupt disposable-process restart cleanup of expired/abandoned metadata, redacted audit.
- Remaining loophole: this is a non-executing REST harness only; actual MCP protocol/execution, production identity, worker containment and deployment provenance remain unqualified/no-go.

## Evidence cycle correction

- Correction at `d6cd2b0`: 142 unique declarations + 3 inherited repeats = 145 collected. Earlier 139+6 was incorrect.
- New revision inventory and counts are recorded in the formal report; sanitized actual loopback runner output is preserved in `docs/assignment5-loopback-runner-output.txt`.
- Ordinary HTTP rate accumulation, SIGKILL termination/restart of disposable non-executing process, direct disposable DB expired-row removal, and audit coverage are asserted.
- No release activation; actual MCP execution remains no-go/unqualified.
- New revision: 144 declaration occurrences including async tests, 149 collected executions, 5 inherited repeats. Loopback 13/13; full 149/149; exit 0.

## Final narrow evidence pass

- Active benign metadata created in first disposable HTTP process, SIGKILLed, restarted same DB: abandoned terminalized failed, expired row removed, startup audit events `expired_cleanup` and `abandoned_terminalized` asserted.
- Simultaneous synthetic HTTP creates bounded by active limit; subprocess pipes closed.
- Full sanitized loopback and full-suite runner stdout preserved in docs.
- Scope limit: non-executing harness only; no real MCP executor/integration/activation.
- Final inventory: 145 declarations + 7 inherited repeats = 152 collected. Loopback 16/16; full 152/152; both exit 0; no ResourceWarning in loopback output.
