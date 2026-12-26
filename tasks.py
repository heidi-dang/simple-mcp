"""Background task registry for opencode_task and task_status."""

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


def read_tail(task_id: str, max_lines: int = 80, max_bytes: int = 32768) -> str:
    p = task_output_path(task_id)
    if not p.exists():
        return ""
    raw = p.read_bytes()[-max_bytes:]
    text = security.redact(raw.decode("utf-8", errors="replace"))
    return "\n".join(text.splitlines()[-max_lines:])


def _watch(task_id: str, proc: subprocess.Popen[bytes], timeout: int, max_bytes: int) -> None:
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
        with _lock:
            _active_procs.pop(task_id, None)
        store = get_store()
        rec = store.get("tasks", {}).get(task_id)
        if rec is not None:
            rec["finished"] = security.now_iso()
            rec["status"] = "timeout" if timed_out else ("completed" if proc.returncode == 0 else "failed")
            rec["exit_code"] = -9 if timed_out else proc.returncode
            p = task_output_path(task_id)
            if p.exists():
                raw = p.read_bytes()[:max_bytes]
                rec["output_summary"] = security.redact(raw.decode("utf-8", errors="replace"))[-600:]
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
    tasks = store.setdefault("tasks", {})
    limits = cfg["limits"]
    with _lock:
        active = sum(1 for r in tasks.values() if r.get("status") == "running")
        if active >= int(limits["max_concurrent_tasks"]):
            raise security.SecurityError("Maximum concurrent tasks reached")
        if len(tasks) >= int(limits["max_tasks"]):
            # Drop oldest finished records.
            finished = sorted(
                (k for k, r in tasks.items() if r.get("status") not in ("queued", "running")),
                key=lambda k: tasks[k].get("created", ""),
            )
            for k in finished[: len(tasks) - int(limits["max_tasks"]) + 1]:
                tasks.pop(k, None)
                try:
                    task_output_path(k).unlink(missing_ok=True)
                except OSError:
                    pass
        task_id = "task_" + uuid.uuid4().hex[:16]
        out_path = task_output_path(task_id)
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        env = security.clean_env()
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=fd,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            shell=False,
        )
        os.close(fd)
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
        tasks[task_id] = record
        _active_procs[task_id] = proc
        security.atomic_write_json(security.TASKS_FILE, store)
        threading.Thread(
            target=_watch,
            args=(task_id, proc, timeout, int(limits["max_output_bytes"])),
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
