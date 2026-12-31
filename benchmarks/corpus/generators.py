"""Deterministic synthetic corpus for simple-mcp benchmark spec v1.

Stdlib only. Every fixture is generated from a fixed seed with synthetic
paths, timestamps and content: no real hostnames, usernames, secrets or
user data ever enter the corpus. ``generate`` returns one canonical
JSON-RPC transcript (``{"request": ..., "response": ...}``) per fixture;
the harness owns serialization, token counting and gating.

Corpus rules (spec v1):
- Fixture IDs are stable across corpus versions; additions never renumber.
- Each fixture declares a lossiness class so token-saving candidates
  cannot silently truncate a must-not-truncate fixture.
- Content is varied rather than pure repetition, which would flatter
  compression candidates; large fixtures include a high-entropy segment.
- Any fixture change bumps CORPUS_VERSION and invalidates direct
  baseline comparison.
"""

from __future__ import annotations

import base64
import hashlib
import json
import random
from dataclasses import dataclass

CORPUS_VERSION = 1
SEED = 20261231

LOSSLESS = "lossless"
PREVIEWABLE = "previewable"
MUST_NOT_TRUNCATE = "must-not-truncate"
LOSSINESS_CLASSES = (LOSSLESS, PREVIEWABLE, MUST_NOT_TRUNCATE)

# Approximate payload character targets per size band. Token bands in
# spec v1 are tiny <100, small 100-1k, medium 1-8k, large 8-32k tokens;
# characters are the generator-side proxy (roughly 4 chars per token).
SIZE_TARGETS = {"tiny": 240, "small": 2400, "medium": 14000, "large": 64000}


@dataclass(frozen=True)
class Fixture:
    id: str
    category: str
    size_band: str
    lossiness: str
    required_fields: tuple = ()
    gate: bool = True
    derived: bool = False
    acceptance_only: bool = False


def _f(fid, category, size, lossiness, required=(), **kw):
    return Fixture(fid, category, size, lossiness, tuple(required), **kw)


FIXTURES = (
    _f("tools-list.full", "tools-list", "large", MUST_NOT_TRUNCATE,
       ("result.tools",)),
    _f("tools-list.per-tool", "tools-list", "large", MUST_NOT_TRUNCATE,
       ("result.tools",), gate=False, derived=True),
    _f("init.handshake", "handshake", "small", MUST_NOT_TRUNCATE,
       ("result.protocolVersion", "result.serverInfo")),
    _f("sys.info", "system", "tiny", LOSSLESS,
       ("result.structuredContent.ok",)),
    _f("read.small", "read", "small", LOSSLESS, ("result.content",)),
    _f("read.large-code", "read", "large", PREVIEWABLE, ("result.content",)),
    _f("read.unicode", "read", "medium", PREVIEWABLE, ("result.content",)),
    _f("dir.small", "directory", "tiny", LOSSLESS, ("result.content",)),
    _f("dir.large", "directory", "medium", PREVIEWABLE, ("result.content",)),
    _f("search.few", "search", "small", LOSSLESS, ("result.content",)),
    _f("search.many", "search", "large", PREVIEWABLE, ("result.content",)),
    _f("search.no-matches", "search", "tiny", LOSSLESS, ("result.content",)),
    _f("exec.success-small", "exec", "tiny", LOSSLESS,
       ("result.structuredContent.exit_code",)),
    _f("exec.failure", "exec", "small", MUST_NOT_TRUNCATE,
       ("result.structuredContent.exit_code", "result.isError")),
    _f("exec.stdout-stderr", "exec", "medium", PREVIEWABLE,
       ("result.structuredContent.exit_code",)),
    _f("exec.long-lines", "exec", "medium", PREVIEWABLE, ("result.content",)),
    _f("exec.no-trailing-newline", "exec", "small", LOSSLESS,
       ("result.content",)),
    _f("exec.binary-ish", "exec", "medium", MUST_NOT_TRUNCATE,
       ("result.content",)),
    _f("exec.ansi-control", "exec", "medium", PREVIEWABLE,
       ("result.content",)),
    _f("exec.large-log", "exec", "large", PREVIEWABLE, ("result.content",)),
    _f("git.status-clean", "git", "tiny", LOSSLESS, ("result.content",)),
    _f("git.status-dirty", "git", "medium", PREVIEWABLE, ("result.content",)),
    _f("git.diff-small", "git", "small", LOSSLESS, ("result.content",)),
    _f("git.diff-large", "git", "large", PREVIEWABLE, ("result.content",)),
    _f("git.log", "git", "medium", PREVIEWABLE, ("result.content",)),
    _f("test.pass", "test", "small", LOSSLESS,
       ("result.structuredContent.passed",)),
    _f("test.fail", "test", "medium", MUST_NOT_TRUNCATE,
       ("result.structuredContent.failed", "result.isError")),
    _f("json.structured-duplicated", "json", "medium", LOSSLESS,
       ("result.content", "result.structuredContent")),
    _f("json.nested-large", "json", "large", PREVIEWABLE,
       ("result.structuredContent",)),
    _f("error.validation", "error", "tiny", MUST_NOT_TRUNCATE,
       ("result.isError",)),
    _f("error.not-found", "error", "tiny", MUST_NOT_TRUNCATE,
       ("result.isError",)),
    _f("error.auth", "error", "tiny", MUST_NOT_TRUNCATE, ("error.code",)),
    _f("error.timeout", "error", "tiny", MUST_NOT_TRUNCATE,
       ("result.isError",)),
    _f("error.malformed", "error", "tiny", MUST_NOT_TRUNCATE, ("error.code",)),
    _f("result.empty", "result", "tiny", LOSSLESS, ("result.content",)),
    _f("result.unicode-escapes", "result", "small", LOSSLESS,
       ("result.content",)),
    _f("volatile.fields", "acceptance", "small", LOSSLESS,
       ("result.content",), gate=False, acceptance_only=True),
    _f("bloated.regression", "acceptance", "medium", LOSSLESS,
       ("result.content",), gate=False, acceptance_only=True),
)

FIXTURES_BY_ID = {fixture.id: fixture for fixture in FIXTURES}

_WORDS = (
    "alpha bravo cache delta engine fixture gateway handler index journal "
    "kernel ledger metric node output pipeline query registry schema token "
    "upstream vector worker yield zone buffer channel digest envelope "
    "fragment header ingress journal kernel latency manifest offset packet"
).split()

_CODE_TEMPLATES = (
    "def handle_{w}(request, context):",
    "    result = registry.lookup({w!r}, default=None)",
    "    if result is None: raise LookupError({w!r})",
    "    return envelope(result, status=200, trace=context.trace_id)",
    "class {W}Handler(BaseHandler):  # synthetic fixture code",
    "    timeout = {n}  # milliseconds, bounded by policy",
    "    for attempt in range({n}): yield retry(attempt, backoff=True)",
    "assert payload[{w!r}] is not None, 'required field missing'",
)


def _rng(fixture_id):
    seed = int.from_bytes(
        hashlib.sha256(f"{SEED}:{fixture_id}".encode()).digest()[:8], "big")
    return random.Random(seed)


def _words(rng, count):
    return " ".join(rng.choice(_WORDS) for _ in range(count))


def _lines(rng, target_chars, make_line):
    lines, total, index = [], 0, 0
    while total < target_chars:
        line = make_line(rng, index)
        lines.append(line)
        total += len(line) + 1
        index += 1
    return "\n".join(lines)


def _high_entropy(rng, chars=1024):
    raw = bytes(rng.getrandbits(8) for _ in range(chars * 3 // 4))
    return base64.b64encode(raw).decode()[:chars]


def _text_payload(rng, fixture, make_line):
    text = _lines(rng, SIZE_TARGETS[fixture.size_band], make_line)
    if fixture.size_band == "large":
        text += "\n" + _high_entropy(rng)
    return text


def _code_line(rng, index):
    template = rng.choice(_CODE_TEMPLATES)
    word = rng.choice(_WORDS)
    return template.format(w=word, W=word.title(), n=rng.randint(2, 900))


def _log_line(rng, index):
    level = rng.choice(("INFO", "DEBUG", "WARN", "INFO", "INFO"))
    return (f"2026-01-01T00:{index // 60 % 60:02d}:{index % 60:02d}Z "
            f"{level} worker-{index % 8} {_words(rng, 9)} "
            f"duration_ms={rng.randint(1, 4000)}")


def _search_line(rng, index):
    return (f"/fixture/src/module_{index % 47}.py:{rng.randint(1, 900)}:"
            f"    return handle_{rng.choice(_WORDS)}(request)  "
            f"# {_words(rng, 4)}")


def _diff_line(rng, index):
    sign = rng.choice(("+", "-", " ", "+", " "))
    return f"{sign}    {rng.choice(_WORDS)} = compute_{rng.choice(_WORDS)}({index})"


def _result(text, structured=None, is_error=False):
    result = {"content": [{"type": "text", "text": text}],
              "isError": is_error}
    if structured is not None:
        result["structuredContent"] = structured
    return result


def _transcript(method, params, result=None, error=None, request_id=1):
    response = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        response["error"] = error
    else:
        response["result"] = result
    return {
        "request": {"jsonrpc": "2.0", "id": request_id, "method": method,
                    "params": params},
        "response": response,
    }


def _tool_call(name, arguments, result, request_id=1):
    return _transcript("tools/call", {"name": name, "arguments": arguments},
                       result=result, request_id=request_id)


def _tools_list(rng):
    tools = []
    for index in range(29):
        word = _WORDS[index % len(_WORDS)]
        tools.append({
            "name": f"fixture_tool_{index:02d}_{word}",
            "description": (
                f"Synthetic fixture tool {index} for benchmark corpus v1. "
                f"Handles {word} operations within bounded fixture roots, "
                "validates arguments, and returns structured results."),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                             "description": "Fixture path under /fixture."},
                    "limit": {"type": "integer", "minimum": 1,
                              "maximum": 1000, "default": 100},
                    "mode": {"type": "string",
                             "enum": ["summary", "full", "preview"],
                             "description": "Result detail level; preview "
                                            "returns bounded output with "
                                            "continuation metadata."},
                    "offset": {"type": "integer", "minimum": 0,
                               "default": 0,
                               "description": "Continuation offset for "
                                              "paginated fixture results."},
                    "filter": {"type": "string",
                               "description": "Optional substring filter "
                                              "applied before limiting."},
                },
                "required": ["path"],
            },
            "outputSchema": {
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean"},
                    "items": {"type": "array",
                              "items": {"type": "string"}},
                    "truncated": {"type": "boolean"},
                    "total": {"type": "integer"},
                },
                "required": ["ok"],
            },
            "annotations": {
                "readOnlyHint": index % 3 == 0,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
                "title": f"Fixture tool {index} ({word})",
            },
        })
    return {"tools": tools}


def _structured_records(rng, count, depth=0):
    records = []
    for index in range(count):
        record = {
            "id": f"fixture-{index:04d}",
            "kind": rng.choice(_WORDS),
            "score": rng.randint(0, 10000) / 100,
            "tags": [rng.choice(_WORDS) for _ in range(3)],
            "summary": _words(rng, 12),
        }
        if depth:
            record["children"] = _structured_records(rng, 3, depth - 1)
        records.append(record)
    return records


def generate(fixture_id, volatile_variant=0):
    """Return the deterministic transcript for one fixture.

    ``volatile_variant`` only affects ``volatile.fields``: it varies the
    request ID, timestamp, path and PID so the harness acceptance test
    can prove normalisation produces identical numbers.
    """
    fixture = FIXTURES_BY_ID[fixture_id]
    rng = _rng(fixture_id)
    size = SIZE_TARGETS[fixture.size_band]

    if fixture_id in ("tools-list.full", "tools-list.per-tool"):
        return _transcript("tools/list", {}, result=_tools_list(rng))
    if fixture_id == "init.handshake":
        return _transcript("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "fixture-client", "version": "1.0.0"},
        }, result={
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "simple-mcp-fixture", "version": "0.0.0"},
            "instructions": (
                "Synthetic fixture server for benchmark corpus v1. "
                "Tools operate only under /fixture roots, validate "
                "arguments before execution, bound output size and "
                "runtime, and return structured results with stable "
                "error codes. Prefer targeted reads, search and "
                "pagination over whole-file or whole-log retrieval; "
                "partial results carry explicit truncation metadata "
                "and a continuation handle. Destructive operations "
                "require explicit confirmation and are never implied "
                "by a read-only call."),
        })
    if fixture_id == "sys.info":
        structured = {"ok": True, "hostname": "fixture-host", "os": "Linux",
                      "cpu_count": 8, "memory_total_mb": 16384,
                      "disk_free_mb": 512000,
                      "default_roots": ["/fixture"],
                      "server_version": "fixture"}
        return _tool_call("system_info", {},
                          _result(json.dumps(structured, sort_keys=True),
                                  structured))
    if fixture_id.startswith("read."):
        if fixture_id == "read.unicode":
            make = lambda r, i: (f"行 {i}: 設定と検証 — café, naïve, "
                                 f"emoji 🧪, {_words(r, 6)}")
        else:
            make = _code_line
        text = _text_payload(rng, fixture, make)
        return _tool_call("read_file", {"path": "/fixture/src/module.py"},
                          _result(text))
    if fixture_id.startswith("dir."):
        text = _lines(rng, size, lambda r, i: (
            f"-rw-r--r--  {r.randint(10, 90000):>7}  "
            f"module_{i:03d}_{r.choice(_WORDS)}.py"))
        return _tool_call("list_directory", {"path": "/fixture/src"},
                          _result(text))
    if fixture_id.startswith("search."):
        if fixture_id == "search.no-matches":
            text = "No matches for 'fixture_absent_symbol' under /fixture."
        else:
            text = _text_payload(rng, fixture, _search_line)
        return _tool_call("search_files",
                          {"query": "handle_", "path": "/fixture"},
                          _result(text))
    if fixture_id.startswith("exec."):
        return _exec_fixture(fixture, rng)
    if fixture_id.startswith("git."):
        return _git_fixture(fixture, rng)
    if fixture_id.startswith("test."):
        failed = fixture_id == "test.fail"
        structured = {"passed": 145 if failed else 146,
                      "failed": 1 if failed else 0, "skipped": 1}
        body = _lines(rng, size, lambda r, i: (
            f"test_fixture_{i:03d} ({r.choice(_WORDS)}) ... "
            f"{'FAIL' if failed and i == 7 else 'ok'}"))
        if failed:
            body += ("\nFAIL: test_fixture_007\nAssertionError: expected "
                     "required field 'ok' to be preserved")
        return _tool_call("run_tests", {"path": "/fixture/tests"},
                          _result(body, structured, is_error=failed))
    if fixture_id == "json.structured-duplicated":
        structured = {"ok": True,
                      "records": _structured_records(rng, 40)}
        # The duplication this fixture exists to measure: the same JSON
        # carried as text content and as structuredContent.
        return _tool_call("fixture_query", {"limit": 40},
                          _result(json.dumps(structured, sort_keys=True),
                                  structured))
    if fixture_id == "json.nested-large":
        structured = {"ok": True,
                      "records": _structured_records(rng, 18, depth=2)}
        return _tool_call("fixture_query", {"limit": 18},
                          _result("18 fixture records returned.",
                                  structured))
    if fixture_id.startswith("error."):
        return _error_fixture(fixture)
    if fixture_id == "result.empty":
        return _tool_call("fixture_query", {"limit": 0}, _result(""))
    if fixture_id == "result.unicode-escapes":
        text = _lines(rng, size, lambda r, i: (
            f'line {i}: "quoted" \\ backslash \t tab, '
            f"control \u0001, unicode é漢🧪, {_words(r, 5)}"))
        return _tool_call("read_file", {"path": "/fixture/escapes.txt"},
                          _result(text))
    if fixture_id == "volatile.fields":
        text = _lines(rng, size, _log_line)
        structured = {
            "ok": True,
            "timestamp": f"2026-01-01T00:00:{volatile_variant:02d}Z",
            "path": f"/fixture/tmp/run-{volatile_variant}/output.log",
            "pid": 4000 + volatile_variant,
            "duration_ms": 100 + volatile_variant,
        }
        return _tool_call("fixture_query", {},
                          _result(text, structured),
                          request_id=1 + volatile_variant)
    if fixture_id == "bloated.regression":
        padding = _lines(rng, size, lambda r, i: (
            f"diagnostic padding {i}: {_words(r, 14)}"))
        return _tool_call("fixture_query", {},
                          _result("ok\n" + padding))
    raise KeyError(fixture_id)  # pragma: no cover - registry is closed


def _exec_fixture(fixture, rng):
    fid = fixture.id
    size = SIZE_TARGETS[fixture.size_band]
    if fid == "exec.success-small":
        structured = {"exit_code": 0, "stdout": "fixture ok\n",
                      "stderr": ""}
        return _tool_call("run_command", {"command": "fixture-check"},
                          _result("fixture ok", structured))
    if fid == "exec.failure":
        structured = {"exit_code": 2, "stdout": "",
                      "stderr": "fixture-check: required field 'ok' "
                                "missing from envelope\n"}
        body = _lines(rng, size, _log_line)
        return _tool_call("run_command", {"command": "fixture-check"},
                          _result(body, structured, is_error=True))
    if fid == "exec.stdout-stderr":
        stdout = _lines(rng, size // 2, _log_line)
        stderr = _lines(rng, size // 2, lambda r, i: (
            f"warning: {_words(r, 8)}"))
        structured = {"exit_code": 0, "stdout": stdout, "stderr": stderr}
        return _tool_call("run_command", {"command": "fixture-build"},
                          _result(stdout, structured))
    if fid == "exec.long-lines":
        text = _lines(rng, size, lambda r, i: _words(r, 220))
        return _tool_call("run_command", {"command": "fixture-report"},
                          _result(text, {"exit_code": 0}))
    if fid == "exec.no-trailing-newline":
        text = _lines(rng, size, _log_line)  # join adds no trailing \n
        return _tool_call("run_command", {"command": "fixture-report"},
                          _result(text, {"exit_code": 0}))
    if fid == "exec.binary-ish":
        text = _lines(rng, size, lambda r, i: _high_entropy(r, 96))
        return _tool_call("run_command", {"command": "fixture-encode"},
                          _result(text, {"exit_code": 0}))
    if fid == "exec.ansi-control":
        text = _lines(rng, size, lambda r, i: (
            f"\x1b[32mOK\x1b[0m step {i} {_words(r, 7)}\rprogress {i}%"))
        return _tool_call("run_command", {"command": "fixture-build"},
                          _result(text, {"exit_code": 0}))
    # exec.large-log
    text = _text_payload(rng, fixture, _log_line)
    return _tool_call("run_command", {"command": "fixture-suite"},
                      _result(text, {"exit_code": 0}))


def _git_fixture(fixture, rng):
    fid = fixture.id
    size = SIZE_TARGETS[fixture.size_band]
    if fid == "git.status-clean":
        return _tool_call("git_status", {"path": "/fixture/repo"},
                          _result("On branch fixture\nnothing to commit, "
                                  "working tree clean"))
    if fid == "git.status-dirty":
        text = _lines(rng, size, lambda r, i: (
            f" modified:   src/module_{i:03d}_{r.choice(_WORDS)}.py"))
        return _tool_call("git_status", {"path": "/fixture/repo"},
                          _result(text))
    if fid in ("git.diff-small", "git.diff-large"):
        header = ("diff --git a/src/module.py b/src/module.py\n"
                  "--- a/src/module.py\n+++ b/src/module.py\n"
                  "@@ -1,40 +1,40 @@\n")
        text = header + _text_payload(rng, fixture, _diff_line)
        return _tool_call("git_diff", {"path": "/fixture/repo"},
                          _result(text))
    # git.log
    text = _lines(rng, size, lambda r, i: (
        f"{hashlib.sha256(f'commit-{i}'.encode()).hexdigest()[:12]} "
        f"{_words(r, 7)}"))
    return _tool_call("git_log", {"path": "/fixture/repo", "limit": 100},
                      _result(text))


def _error_fixture(fixture):
    fid = fixture.id
    if fid == "error.auth":
        return _transcript("tools/call",
                           {"name": "system_info", "arguments": {}},
                           error={"code": -32001,
                                  "message": "unauthorized fixture key"})
    if fid == "error.malformed":
        return _transcript("tools/call", {"name": 42},
                           error={"code": -32600,
                                  "message": "invalid request fixture"})
    messages = {
        "error.validation": "validation failed: 'path' is required",
        "error.not-found": "not found: /fixture/absent.py",
        "error.timeout": "timed out after 30000 ms running fixture-check; "
                         "partial output discarded",
    }
    return _tool_call("fixture_query", {},
                      _result(messages[fid], {"ok": False}, is_error=True))


def generate_all():
    """Return ``{fixture_id: transcript}`` for the whole corpus."""
    return {fixture.id: generate(fixture.id) for fixture in FIXTURES}
