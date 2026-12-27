"""Background task registry for opencode_task, run_command and task tools."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import security

TASK_ID_RE = re.compile(r"^task_[0-9a-f]{16}$")
FINAL_STATUSES = {"completed", "failed", "timeout", "cancelled", "interrupted"}
_active_procs: dict[str, subprocess.Popen[bytes]] = {}
_lock = threading.Lock()


def init_registry() -> None:
    """Mark tasks interrupted by a previous server shutdown as failed."""
    security.ensure_state_dirs()
    store = security.load_json(security.TASKS_FILE, {"tasks": {}})
    changed = False
    for rec in store.get("tasks", {}).values():
        if rec.get("status") in ("queued", "running"):
            rec["status"] = "interrupted"
            rec["finished"] = security.now_iso()
            rec["exit_code"] = -1
            changed = True
    if changed:
        security.atomic_write_json(security.TASKS_FILE, store)


def get_store() -> dict[str, Any]:
    return security.load_json(security.TASKS_FILE, {"tasks": {}})


def task_output_path(task_id: str) -> Path:
    return security.TASK_STATE / (task_id + ".log")


def _pump_output(out_path: Path, stream: Any, max_bytes: int) -> None:
    """Read a task's combined stdout/stderr and cap the log file size."""
    total = 0
    written = 0
    truncated = False
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    read = getattr(stream, "read1", stream.read)
    try:
        with os.fdopen(fd, "wb") as f:
            while True:
                chunk = read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if written < max_bytes:
                    take = chunk[: max_bytes - written]
                    f.write(take)
                    written += len(take)
                if total > max_bytes:
                    truncated = True
            if truncated:
                f.write(f"\n[OUTPUT TRUNCATED at {max_bytes} bytes of {total} bytes]\n".encode("utf-8"))
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def read_tail(task_id: str, max_lines: int = 80, max_bytes: int = 32768) -> str:
    p = task_output_path(task_id)
    if not p.exists():
        return ""
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            raw = f.read()
    except OSError:
        return ""
    text = security.redact(raw.decode("utf-8", errors="replace"))
    return "\n".join(text.splitlines()[-max_lines:])


def _watch(
    task_id: str,
    proc: subprocess.Popen[bytes],
    timeout: int,
    max_bytes: int,
    pump: threading.Thread,
) -> None:
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    finally:
        try:
            pump.join(timeout=5)
        except Exception:
            pass
        with _lock:
            _active_procs.pop(task_id, None)
            store = get_store()
            rec = store.get("tasks", {}).get(task_id)
            if rec is not None:
                cancelled = bool(rec.get("cancel_requested"))
                rec["finished"] = security.now_iso()
                if timed_out:
                    rec["status"] = "timeout"
                    rec["exit_code"] = -9
                elif cancelled:
                    rec["status"] = "cancelled"
                    rec["exit_code"] = proc.returncode if proc.returncode is not None else -15
                else:
                    rec["status"] = "completed" if proc.returncode == 0 else "failed"
                    rec["exit_code"] = proc.returncode
                p = task_output_path(task_id)
                if p.exists():
                    try:
                        raw = p.read_bytes()[:max_bytes]
                        rec["output_summary"] = security.redact(raw.decode("utf-8", errors="replace"))[-600:]
                    except OSError:
                        pass
                security.atomic_write_json(security.TASKS_FILE, store)


def start_task(
    kind: str,
    argv: list[str],
    cwd: Path,
    timeout: int,
    cfg: dict[str, Any],
    summary: str = "",
) -> dict[str, Any]:
    security.check_emergency_stop()
    store = get_store()
    task_map = store.setdefault("tasks", {})
    limits = cfg["limits"]
    task_max = int(limits.get("max_task_output_bytes", 4 * 1024 * 1024))
    with _lock:
        active = sum(1 for r in task_map.values() if r.get("status") in ("queued", "running"))
        if active >= int(limits["max_concurrent_tasks"]):
            raise security.SecurityError("Maximum concurrent tasks reached")
        if len(task_map) >= int(limits["max_tasks"]):
            # Drop oldest finished records.
            finished = sorted(
                (k for k, r in task_map.items() if r.get("status") not in ("queued", "running")),
                key=lambda k: task_map[k].get("created", ""),
            )
            for k in finished[: len(task_map) - int(limits["max_tasks"]) + 1]:
                task_map.pop(k, None)
                try:
                    task_output_path(k).unlink(missing_ok=True)
                except OSError:
                    pass
        task_id = "task_" + uuid.uuid4().hex[:16]
        out_path = task_output_path(task_id)
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        env = security.clean_env()
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                shell=False,
                bufsize=0,
            )
        except Exception:
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        pump = threading.Thread(
            target=_pump_output,
            args=(out_path, proc.stdout, task_max),
            daemon=True,
            name="task-output-" + task_id,
        )
        pump.start()
        record = {
            "id": task_id,
            "kind": kind,
            "status": "running",
            "created": security.now_iso(),
            "started": security.now_iso(),
            "finished": None,
            "cwd": str(cwd),
            "command": security.redact(" ".join(argv))[:400],
            "summary": security.redact(summary)[:400],
            "timeout": timeout,
            "pid": proc.pid,
            "exit_code": None,
        }
        task_map[task_id] = record
        _active_procs[task_id] = proc
        security.atomic_write_json(security.TASKS_FILE, store)
        threading.Thread(
            target=_watch,
            args=(task_id, proc, timeout, task_max, pump),
            daemon=True,
            name="task-watch-" + task_id,
        ).start()
    return record


def get_status(task_id: str, tail_lines: int = 80, max_bytes: int = 32768) -> dict[str, Any] | None:
    if not TASK_ID_RE.match(task_id):
        raise security.SecurityError("Invalid task ID format")
    store = get_store()
    rec = store.get("tasks", {}).get(task_id)
    if rec is None:
        return None
    out = dict(rec)
    out["output_tail"] = read_tail(task_id, max_lines=tail_lines, max_bytes=max_bytes)
    return out


def list_tasks(status: str | None = None, limit: int = 50) -> dict[str, Any]:
    store = get_store()
    records = list(store.get("tasks", {}).values())
    if status:
        if status not in FINAL_STATUSES and status not in ("queued", "running"):
            raise security.SecurityError("Invalid task status filter")
        records = [r for r in records if r.get("status") == status]
    records.sort(key=lambda r: r.get("created", ""), reverse=True)
    limit = max(1, min(int(limit), 200))
    selected = []
    for rec in records[:limit]:
        item = dict(rec)
        item.pop("output_summary", None)
        selected.append(item)
    return {"tasks": selected, "total": len(records), "returned": len(selected)}


def wait_for_task(task_id: str, timeout_seconds: int = 30, tail_lines: int = 80) -> dict[str, Any] | None:
    if not TASK_ID_RE.match(task_id):
        raise security.SecurityError("Invalid task ID format")
    deadline = time.monotonic() + max(0, min(int(timeout_seconds), 60))
    while True:
        rec = get_store().get("tasks", {}).get(task_id)
        if rec is None:
            return None
        if rec.get("status") not in ("queued", "running") or time.monotonic() >= deadline:
            out = dict(rec)
            out["output_tail"] = read_tail(task_id, max_lines=tail_lines)
            out["completed"] = rec.get("status") not in ("queued", "running")
            out["wait_timed_out"] = not out["completed"]
            return out
        time.sleep(0.2)


def cancel_task(task_id: str, tail_lines: int = 80) -> dict[str, Any] | None:
    if not TASK_ID_RE.match(task_id):
        raise security.SecurityError("Invalid task ID format")
    with _lock:
        store = get_store()
        rec = store.get("tasks", {}).get(task_id)
        if rec is None:
            return None
        if rec.get("status") not in ("queued", "running"):
            out = dict(rec)
            out["output_tail"] = read_tail(task_id, max_lines=tail_lines)
            out["cancelled"] = False
            return out
        rec["cancel_requested"] = True
        security.atomic_write_json(security.TASKS_FILE, store)
        proc = _active_procs.get(task_id)
    if proc is not None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 1.0
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            rec2 = get_store().get("tasks", {}).get(task_id)
            if rec2 is not None and rec2.get("status") not in ("queued", "running"):
                out = dict(rec2)
                out["output_tail"] = read_tail(task_id, max_lines=tail_lines)
                out["cancelled"] = rec2.get("status") == "cancelled"
                return out
            time.sleep(0.05)
    rec = get_store().get("tasks", {}).get(task_id)
    if rec is None:
        return None
    out = dict(rec)
    out["output_tail"] = read_tail(task_id, max_lines=tail_lines)
    out["cancelled"] = rec.get("status") == "cancelled"
    return out
