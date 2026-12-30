"""MCP Tasks extension (io.modelcontextprotocol/tasks, SEP-2663) for the 2026-07-28 era.

The extension lets the server answer a `tools/call` with a durable task handle
(`resultType: "task"`) instead of blocking. Clients poll `tasks/get`, may send
`tasks/update` and `tasks/cancel`, and read the final `CallToolResult` (or JSON-RPC
error) inline from `tasks/get`.

Design:

- Server-directed: only `run_command` / `run_tests` with a long timeout and
  `opencode_task` are augmented, and only when the request is 2026-07-28 and its
  per-request client capabilities declare the extension. Everything else (and
  every legacy client) gets the unchanged synchronous result.
- Bridged to the durable `tasks.py` registry: the tool's own background mode
  starts the process, and an extension record maps an unguessable extension
  task id to the registry id. Records live in `~/.local/state/local-mcp/ext_tasks.json`.
- Bound to the caller: each record stores the API-key principal (SHA-256 of the
  key, as MRTR does); another key gets "Task not found" (-32602).
- `tasks/result` and `tasks/list` are removed by SEP-2663 and stay unregistered,
  so they answer -32601; the extension methods are bound to modern protocol
  versions only, so legacy (initialize-based) clients also get -32601.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import anyio.to_thread
from mcp import Method
from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver import require_client_extension
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS, CallToolRequestParams, RequestParams, Result
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

import mcp_mrtr
import security
import tasks

EXTENSION_ID = "io.modelcontextprotocol/tasks"
STORE_PATH_NAME = "ext_tasks.json"
DEFAULT_TTL_MS = 24 * 60 * 60 * 1000
POLL_INTERVAL_MS = 2000
MAX_RECORDS = 500
MAX_RECORDS_PER_CALLER = 50
MAX_ACTIVE_PER_CALLER = 5
MAX_REQUESTS_PER_CALLER = 60
REQUEST_WINDOW_SECONDS = 60
EXTENSION_ENABLED_ENV = "MCP_TASKS_EXTENSION_ENABLED"
RESULT_TAIL_LINES = 200
RESULT_TAIL_BYTES = 65536
TERMINAL = frozenset({"completed", "failed", "cancelled"})

# Tool -> (default timeout, minimum timeout in seconds for task augmentation).
# A short run_command stays synchronous; opencode_task is always asynchronous.
AUGMENTED_TOOLS: Mapping[str, tuple[int, int]] = {
    "run_command": (30, 60),
    "run_tests": (60, 60),
    "opencode_task": (120, 0),
}
FORCE_BACKGROUND = frozenset({"run_command", "run_tests"})

TaskStatusLiteral = Literal["working", "input_required", "completed", "failed", "cancelled"]


class TaskIdParams(RequestParams):
    task_id: str


class UpdateTaskParams(RequestParams):
    task_id: str
    input_responses: dict[str, Any]


class DetailedTaskResult(Result):
    """`tasks/get` result: `Result & DetailedTask` (SEP-2663)."""

    result_type: str = "complete"
    task_id: str
    status: TaskStatusLiteral
    status_message: str | None = None
    created_at: str
    last_updated_at: str
    ttl_ms: int | None
    poll_interval_ms: int | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    input_requests: dict[str, Any] | None = None


class AckResult(Result):
    """Empty acknowledgement for `tasks/update` and `tasks/cancel`."""

    result_type: str = "complete"


GET_TASK = Method("tasks/get", TaskIdParams, DetailedTaskResult, name_param="taskId")
UPDATE_TASK = Method("tasks/update", UpdateTaskParams, AckResult, name_param="taskId")
CANCEL_TASK = Method("tasks/cancel", TaskIdParams, AckResult, name_param="taskId")


def _iso(epoch: float | None = None) -> str:
    moment = datetime.fromtimestamp(time.time() if epoch is None else epoch, timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _not_found(detail: str = "Task not found") -> MCPError:
    return MCPError(code=INVALID_PARAMS, message=f"Failed to retrieve task: {detail}")


def extension_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Public task extension is disabled unless explicitly enabled."""
    values = os.environ if env is None else env
    if values.get("MCP_TASKS_PUBLIC_MODE") == "1":
        return False
    return values.get(EXTENSION_ENABLED_ENV) == "1"


def _validate_identity(principal: str | None, identity: Mapping[str, Any] | None = None) -> str:
    if not principal:
        raise _not_found("Authenticated caller required")
    if identity is not None:
        if identity.get("principal") != principal or identity.get("revoked"):
            raise _not_found("Authenticated caller required")
        expires = identity.get("expires_epoch")
        if expires is not None and time.time() >= float(expires):
            raise _not_found("Authenticated caller required")
    return principal


def is_public_route(ctx: Any) -> bool:
    """Cloudflare/tunnel-forwarded requests are public-route requests."""
    headers = getattr(getattr(ctx, "request", None), "headers", None)
    raw = getattr(headers, "raw", None) or []
    names = {str(k).lower() if isinstance(k,str) else k.decode("latin-1","ignore").lower() for k,v in raw}
    if isinstance(headers, Mapping): names |= {str(k).lower() for k in headers}
    return bool(names & {"cf-ray","cf-connecting-ip","cf-ipcountry","cf-visitor","x-forwarded-for","x-forwarded-host"})


def client_declares_extension(ctx: Any) -> bool:
    capabilities = getattr(getattr(ctx, "session", None), "client_capabilities", None)
    declared = getattr(capabilities, "extensions", None)
    return isinstance(declared, Mapping) and EXTENSION_ID in declared


def _map_registry(rec: dict[str, Any] | None, cancel_requested: bool) -> tuple[str, str]:
    """Map a tasks.py record to (extension status, status message)."""
    if rec is None:
        return "failed", "The underlying background task record is no longer available"
    status = rec.get("status")
    if status in ("queued", "running"):
        return "working", ("Cancellation requested" if cancel_requested else f"Background task {status}")
    if status == "cancelled":
        return "cancelled", "Task was cancelled"
    if status == "interrupted":
        return "failed", "Task was interrupted before it finished (server restart)"
    if status in ("completed", "failed", "timeout"):
        code = rec.get("exit_code")
        return "completed", f"Background task {status} (exit code {code})"
    return "failed", f"Unknown background task status {status!r}"


def _tool_result(tool: str, rec: dict[str, Any]) -> dict[str, Any]:
    """The CallToolResult the augmented tools/call resolves to (tool-level failures stay 'completed')."""
    status = rec.get("status")
    tail = rec.get("output_tail", "")
    structured = {
        "ok": status == "completed" and rec.get("exit_code") == 0,
        "tool": tool,
        "task_id": rec.get("id"),
        "status": status,
        "exit_code": rec.get("exit_code"),
        "timed_out": status == "timeout",
        "cwd": rec.get("cwd"),
        "command": rec.get("summary") or rec.get("command"),
        "started": rec.get("started"),
        "finished": rec.get("finished"),
        "output": tail,
        "output_truncated": bool(rec.get("output_truncated"))
        or int(rec.get("output_bytes_retained") or 0) > RESULT_TAIL_BYTES
        or tail.count("\n") + 1 >= RESULT_TAIL_LINES,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(structured, ensure_ascii=False, separators=(",", ":"))}],
        "structuredContent": structured,
        "isError": False,
    }


class TaskStore:
    """Extension task records, persisted as JSON in the server state directory."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (security.STATE / STORE_PATH_NAME)
        self._lock = threading.RLock()
        self._records: dict[str, dict[str, Any]] | None = None
        self._requests: dict[str, list[float]] = {}
        self._reservations: dict[str, int] = {}
        self.audit_path = self.path.with_name("ext_tasks_audit.jsonl")

    def _load_locked(self) -> dict[str, dict[str, Any]]:
        if self._records is None:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
                try:
                    if self.path.exists(): self.path.replace(self.path.with_suffix(".corrupt"))
                except OSError: pass
            self._records = {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}
            now = time.time()
            changed = False
            for key, rec in list(self._records.items()):
                if self._expired(rec, now):
                    self._records.pop(key, None); changed = True; self._audit("expired_cleanup", rec)
                elif not rec.get("final"):
                    registry = None
                    try: registry = tasks.get_status(rec.get("registry_id",""))
                    except Exception: registry = None
                    if registry and registry.get("status") in ("queued","running"):
                        rec.update(status="working", status_message=f"Background task {registry.get('status')}", last_updated=_iso(now)); changed=True; self._audit("restart_reconciled", rec)
                    elif registry and registry.get("status") in ("completed","failed","timeout","cancelled"):
                        status,msg=_map_registry(registry, bool(rec.get("cancel_requested")))
                        rec.update(status=status,status_message=msg,last_updated=_iso(now))
                        rec["final"]={"result":_tool_result(rec.get("tool",""),registry)} if status=="completed" else {"error":{"code":INTERNAL_ERROR,"message":msg}}
                        changed=True; self._audit("restart_reconciled", rec)
                    else:
                        rec.update(status="failed", status_message="Abandoned after restart; not resumed", last_updated=_iso(now), final={"error": {"code": INTERNAL_ERROR, "message": "Abandoned after restart; not resumed"}})
                        changed = True; self._audit("abandoned_terminalized", rec)
            if changed:
                security.atomic_write_json(self.path, self._records)
        return self._records

    def _save_locked(self) -> None:
        security.atomic_write_json(self.path, self._load_locked())

    def _expired(self, rec: dict[str, Any], now: float) -> bool:
        ttl = rec.get("ttl_ms")
        return isinstance(ttl, int) and now * 1000 >= rec["created_epoch"] * 1000 + ttl

    def _prune_locked(self, now: float) -> None:
        records = self._load_locked()
        for key in [k for k, r in records.items() if self._expired(r, now)]:
            records.pop(key, None)
        if len(records) >= MAX_RECORDS:
            done = sorted((k for k, r in records.items() if r.get("final")), key=lambda k: records[k]["created_epoch"])
            for key in done[: len(records) - MAX_RECORDS + 1]:
                records.pop(key, None)

    def _audit(self, event: str, rec: Mapping[str, Any]) -> None:
        entry = {"event": event, "time": _iso(), "task": hashlib.sha256(str(rec.get("id", "")).encode()).hexdigest()[:16], "caller": hashlib.sha256(str(rec.get("principal", "")).encode()).hexdigest()[:16], "tool": rec.get("tool"), "status": rec.get("status")}
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try: os.write(fd, (json.dumps(entry, sort_keys=True) + "\n").encode())
        finally: os.close(fd)

    def check_request(self, principal: str | None, identity: Mapping[str, Any] | None = None) -> str:
        try:
            principal = _validate_identity(principal, identity)
        except MCPError:
            self._audit("denied", {"principal": principal or "", "status": "denied"})
            raise
        now = time.time()
        with self._lock:
            recent = [t for t in self._requests.get(principal, []) if now - t < REQUEST_WINDOW_SECONDS]
            if len(recent) >= MAX_REQUESTS_PER_CALLER:
                self._audit("denied", {"principal":principal,"status":"rate_limited"}); raise _not_found("Per-caller request limit exceeded")
            recent.append(now); self._requests[principal] = recent
        return principal

    def admit(self, principal: str | None, identity: Mapping[str, Any] | None = None) -> str:
        principal = self.check_request(principal, identity)
        with self._lock:
            records = [r for r in self._load_locked().values() if r.get("principal") == principal]
            if len(records) >= MAX_RECORDS_PER_CALLER:
                self._audit("denied", {"principal":principal,"status":"record_limit"}); raise _not_found("Per-caller record limit exceeded")
            active = sum(1 for r in records if not r.get("final")) + self._reservations.get(principal, 0)
            if active >= MAX_ACTIVE_PER_CALLER:
                self._audit("denied", {"principal":principal,"status":"active_limit"}); raise _not_found("Per-caller active concurrency limit exceeded")
            self._reservations[principal] = self._reservations.get(principal, 0) + 1
        return principal

    def release_reservation(self, principal: str) -> None:
        with self._lock:
            self._reservations[principal] = max(0, self._reservations.get(principal, 0) - 1)

    def create(self, *, tool: str, registry_id: str, principal: str | None, identity: Mapping[str, Any] | None = None) -> dict[str, Any]:
        principal = _validate_identity(principal, identity)
        self.release_reservation(principal)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            if sum(1 for r in self._load_locked().values() if r.get("principal") == principal) >= MAX_RECORDS_PER_CALLER:
                self._audit("denied", {"principal":principal,"status":"record_limit"}); raise _not_found("Per-caller record limit exceeded")
            task_id = "mcpt_" + secrets.token_urlsafe(24)
            rec = {
                "id": task_id,
                "tool": tool,
                "registry_id": registry_id,
                "principal": principal,
                "created_epoch": now,
                "created": _iso(now),
                "last_updated": _iso(now),
                "status": "working",
                "status_message": "Background task started",
                "ttl_ms": DEFAULT_TTL_MS,
                "cancel_requested": False,
                "final": None,
            }
            self._load_locked()[task_id] = rec
            self._save_locked()  # Durable before the CreateTaskResult is sent.
            self._audit("created", rec)
            return dict(rec)

    def lookup(self, task_id: str, principal: str | None, identity: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Return the caller's record or raise -32602 (unknown, expired, or another principal's)."""
        principal = self.check_request(principal, identity)
        now = time.time()
        with self._lock:
            records = self._load_locked()
            rec = records.get(task_id)
            if rec is None or rec.get("principal") != principal:
                raise _not_found()
            if self._expired(rec, now):
                records.pop(task_id, None)
                self._save_locked(); self._audit("expired_cleanup", rec)
                raise _not_found("Task has expired")
            self._audit("retrieved", rec)
            return rec

    def refresh(self, rec: dict[str, Any]) -> dict[str, Any]:
        """Advance a record from the registry. Terminal states are frozen once reached."""
        with self._lock:
            if rec.get("final"):
                return rec
            try:
                live = tasks.get_status(rec["registry_id"], tail_lines=RESULT_TAIL_LINES, max_bytes=RESULT_TAIL_BYTES)
            except Exception:
                live = None
            status, message = _map_registry(live, bool(rec.get("cancel_requested")))
            changed = status != rec.get("status") or message != rec.get("status_message")
            if changed:
                rec["status"] = status
                rec["status_message"] = message
                rec["last_updated"] = _iso()
            if status in TERMINAL:
                final: dict[str, Any] = {}
                if status == "completed" and live is not None:
                    final["result"] = _tool_result(rec["tool"], live)
                elif status == "failed":
                    final["error"] = {"code": INTERNAL_ERROR, "message": message}
                rec["final"] = final or {"status": status}
            if changed or rec.get("final"):
                self._save_locked()
                self._audit("transition", rec)
                if status in TERMINAL: self._audit("terminal", rec)
            return rec

    def mark_cancel_requested(self, rec: dict[str, Any]) -> None:
        with self._lock:
            if not rec.get("final") and not rec.get("cancel_requested"):
                rec["cancel_requested"] = True
                rec["status_message"] = "Cancellation requested"
                rec["last_updated"] = _iso()
                self._save_locked(); self._audit("cancel_requested", rec)


def detailed(rec: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "resultType": "complete",
        "taskId": rec["id"],
        "status": rec["status"],
        "statusMessage": rec.get("status_message"),
        "createdAt": rec["created"],
        "lastUpdatedAt": rec["last_updated"],
        "ttlMs": rec.get("ttl_ms"),
    }
    if rec["status"] not in TERMINAL:
        out["pollIntervalMs"] = POLL_INTERVAL_MS
    final = rec.get("final") or {}
    if rec["status"] == "completed":
        out["result"] = final.get("result") or {"content": [], "isError": False}
    elif rec["status"] == "failed":
        out["error"] = final.get("error") or {"code": INTERNAL_ERROR, "message": rec.get("status_message") or "failed"}
    return {k: v for k, v in out.items() if v is not None or k == "ttlMs"}


def create_task_result(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "resultType": "task",
        "taskId": rec["id"],
        "status": "working",
        "statusMessage": rec.get("status_message"),
        "createdAt": rec["created"],
        "lastUpdatedAt": rec["last_updated"],
        "ttlMs": rec.get("ttl_ms"),
        "pollIntervalMs": POLL_INTERVAL_MS,
    }


def augmentation_arguments(name: str, arguments: Any) -> dict[str, Any] | None:
    """Return the arguments to start `name` as a background task, or None to stay synchronous."""
    if name not in AUGMENTED_TOOLS or not isinstance(arguments, dict):
        return None
    default_timeout, minimum = AUGMENTED_TOOLS[name]
    timeout = arguments.get("timeout", default_timeout)
    if type(timeout) is not int or timeout < minimum:
        return None
    if name in FORCE_BACKGROUND:
        if arguments.get("background") not in (None, False) or arguments.get("idempotency_key") is not None:
            # The caller chose tool-level background semantics (or an option that needs them).
            return None
        return {**arguments, "background": True}
    return dict(arguments)


ToolCaller = Callable[[str, dict[str, Any]], Awaitable[Any]]


class TasksExtension(Extension):
    identifier = EXTENSION_ID

    def __init__(self, store: TaskStore | None = None, identity_provider: Callable[[str | None], Mapping[str, Any] | None] | None = None) -> None:
        self.store = store or TaskStore()
        self.identity_provider = identity_provider
        self._call_tool: ToolCaller | None = None

    def bind(self, call_tool: ToolCaller) -> None:
        self._call_tool = call_tool

    def methods(self) -> Sequence[MethodBinding]:
        modern = frozenset(MODERN_PROTOCOL_VERSIONS)
        return [
            GET_TASK.server_binding(self._get, protocol_versions=modern),
            UPDATE_TASK.server_binding(self._update, protocol_versions=modern),
            CANCEL_TASK.server_binding(self._cancel, protocol_versions=modern),
        ]

    def _identity(self, principal: str | None) -> Mapping[str, Any] | None:
        if not self.identity_provider:
            return None
        try:
            identity = self.identity_provider(principal)
        except Exception:
            raise _not_found("Authenticated caller required") from None
        if not identity or identity.get("principal") != principal:
            raise _not_found("Authenticated caller required")
        return identity

    def _authorized(self, ctx: Any, task_id: str) -> dict[str, Any]:
        if is_public_route(ctx): raise _not_found("Tasks extension disabled on public route")
        require_client_extension(ctx, EXTENSION_ID)  # -32021 for non-declaring clients
        principal = mcp_mrtr.api_key_principal(ctx)
        return self.store.lookup(task_id, principal, self._identity(principal))

    async def _get(self, ctx: Any, params: TaskIdParams) -> dict[str, Any]:
        rec = self._authorized(ctx, params.task_id)
        rec = await anyio.to_thread.run_sync(self.store.refresh, rec)
        return detailed(rec)

    async def _update(self, ctx: Any, params: UpdateTaskParams) -> dict[str, Any]:
        # These tasks never enter input_required, so no inputResponses key is ever
        # outstanding; SEP-2663 says to ignore such responses and acknowledge.
        rec = self._authorized(ctx, params.task_id)
        self.store._audit("updated", rec)
        return {"resultType": "complete"}

    async def _cancel(self, ctx: Any, params: TaskIdParams) -> dict[str, Any]:
        rec = self._authorized(ctx, params.task_id)
        rec = await anyio.to_thread.run_sync(self.store.refresh, rec)
        if rec["status"] not in TERMINAL:
            # Cooperative and ack-only (SEP-2663): a terminal task is left unchanged.
            self.store.mark_cancel_requested(rec)
            await anyio.to_thread.run_sync(tasks.cancel_task, rec["registry_id"])
            await anyio.to_thread.run_sync(self.store.refresh, rec)
        return {"resultType": "complete"}

    async def intercept_tool_call(self, params: CallToolRequestParams, ctx: Any, call_next: Any) -> Any:
        if (
            self._call_tool is None
            or getattr(ctx, "protocol_version", None) not in MODERN_PROTOCOL_VERSIONS
            or not client_declares_extension(ctx)
            or is_public_route(ctx)
        ):
            return await call_next(ctx)
        arguments = augmentation_arguments(params.name, params.arguments)
        if arguments is None:
            return await call_next(ctx)
        principal = mcp_mrtr.api_key_principal(ctx)
        identity = self._identity(principal)
        principal = self.store.admit(principal, identity)
        try:
            started = await self._call_tool(params.name, arguments)
        except ToolError as exc:
            self.store.release_reservation(principal)
            return {"content":[{"type":"text","text":str(exc)}],"structuredContent":{"ok":False,"error":str(exc)},"isError":True}
        except BaseException:
            self.store.release_reservation(principal)
            raise
        structured = getattr(started, "structured_content", None)
        registry_id = structured.get("task_id") if isinstance(structured, dict) and structured.get("ok") is True else None
        if not isinstance(registry_id, str) or not tasks.TASK_ID_RE.match(registry_id):
            self.store.release_reservation(principal)
            return started
        try:
            rec = await anyio.to_thread.run_sync(lambda: self.store.create(tool=params.name, registry_id=registry_id, principal=principal, identity=identity))
        except BaseException:
            self.store.release_reservation(principal)
            try: await anyio.to_thread.run_sync(tasks.cancel_task, registry_id)
            except Exception: pass
            self.store._audit("create_failed_cleanup", {"principal":principal,"status":"failed","tool":params.name})
            raise
        return create_task_result(rec)


async def legacy_initialize_middleware(ctx: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
    """Keep legacy `initialize` results unchanged: the extension is not defined before 2026-07-28.

    SEP-2663 defines `io.modelcontextprotocol/tasks` only for the stateless era, so the
    handshake result does not advertise it (the SDK would otherwise copy every
    extension into `InitializeResult.capabilities.extensions`).
    """
    result = await call_next(ctx)
    if getattr(ctx, "method", None) not in ("initialize","server/discover") or not isinstance(result, dict):
        return result
    if getattr(ctx, "method", None) == "server/discover" and not is_public_route(ctx):
        return result
    capabilities = result.get("capabilities")
    extensions = capabilities.get("extensions") if isinstance(capabilities, dict) else None
    if isinstance(extensions, dict) and EXTENSION_ID in extensions:
        result = dict(result)
        capabilities = dict(capabilities)
        remaining = {k: v for k, v in extensions.items() if k != EXTENSION_ID}
        if remaining:
            capabilities["extensions"] = remaining
        else:
            capabilities.pop("extensions", None)
        result["capabilities"] = capabilities
    return result
