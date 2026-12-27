"""Durable background task registry for opencode_task, run_command and task tools.

Each task runs under a small in-scope runner process that:
  * writes output through a bounded rolling-tail log,
  * periodically records heartbeat/last-output metadata in a sidecar file,
  * records the final exit code in an exit sidecar file.

On hosts with a systemd user session the runner is placed in its own transient
scope (``local-mcp-<task_id>.scope``) so:
  * it survives a restart of ``local-mcp.service``;
  * timeout/cancel can kill the entire cgroup, including children that escaped
    the process group via ``setsid`` or double-forking.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import security

TASK_ID_RE = re.compile(r"^task_[0-9a-f]{16}$")
FINAL_STATUSES = {"completed", "failed", "timeout", "cancelled", "interrupted"}
ACTIVE_STATUSES = {"queued", "running"}
FLUSH_INTERVAL_SECONDS = 2.0
PROGRESS_SYNC_INTERVAL_SECONDS = 0.5
HEARTBEAT_PERSIST_INTERVAL_SECONDS = 10.0
ROLLING_TAIL_SLACK_MAX = 1024 * 1024

_lock = threading.RLock()
_store: dict[str, Any] | None = None
_dirty = False
_last_save_epoch = 0.0
_initialized = False
_flusher_started = False
_active_procs: dict[str, subprocess.Popen[bytes]] = {}
_reconciled_threads: dict[str, threading.Thread] = {}
_scope_checked = False
_scope_enabled = False
_boot_id_cache: str | None = None


# ---------------------------------------------------------------------------
# Process / boot identity helpers
# ---------------------------------------------------------------------------


def _boot_id() -> str | None:
    global _boot_id_cache
    if _boot_id_cache is None:
        try:
            _boot_id_cache = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        except OSError:
            _boot_id_cache = ""
    return _boot_id_cache or None


def _proc_stat(pid: int) -> tuple[str, int, int] | None:
    """Return (state, pgrp, starttime_ticks) for pid, or None if unavailable."""
    try:
        text = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    idx = text.rfind(")")
    if idx < 0:
        return None
    rest = text[idx + 2 :].split()
    if len(rest) < 20:
        return None
    try:
        state = rest[0]
        pgrp = int(rest[2])
        start_ticks = int(rest[19])
    except ValueError:
        return None
    return state, pgrp, start_ticks


def _identity_alive(rec: dict[str, Any]) -> bool:
    """Check that the recorded PID still refers to the exact recorded process."""
    pid = rec.get("pid")
    start_ticks = rec.get("process_start_ticks")
    if not isinstance(pid, int) or pid <= 1 or not isinstance(start_ticks, int):
        return False
    boot = rec.get("boot_id")
    current_boot = _boot_id()
    if not boot or not current_boot or boot != current_boot:
        return False
    info = _proc_stat(pid)
    if info is None:
        return False
    state, _pgrp, actual_start = info
    if state in ("Z", "X", "x"):
        return False
    return actual_start == start_ticks


def _use_systemd_scope() -> bool:
    global _scope_checked, _scope_enabled
    if _scope_checked:
        return _scope_enabled
    _scope_checked = True
    _scope_enabled = False
    if not (shutil.which("systemd-run") and shutil.which("systemctl")):
        return False
    try:
        probe = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
            check=False,
        )
        _scope_enabled = probe.returncode == 0
    except (OSError, subprocess.SubprocessError):
        _scope_enabled = False
    return _scope_enabled


# ---------------------------------------------------------------------------
# Path helpers / small IO helpers
# ---------------------------------------------------------------------------


def task_output_path(task_id: str) -> Path:
    return security.TASK_STATE / (task_id + ".log")


def task_state_path(task_id: str) -> Path:
    return security.TASK_STATE / (task_id + ".state.json")


def task_exit_path(task_id: str) -> Path:
    return security.TASK_STATE / (task_id + ".exit.json")


def task_meta_path(task_id: str) -> Path:
    return security.TASK_STATE / (task_id + ".meta.json")


def _read_json(path: Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _read_exit_sidecar(task_id: str) -> dict[str, Any] | None:
    data = _read_json(task_exit_path(task_id))
    if isinstance(data, dict) and isinstance(data.get("exit_code"), int):
        return data
    return None


def _read_state_sidecar(task_id: str) -> dict[str, Any] | None:
    data = _read_json(task_state_path(task_id))
    return data if isinstance(data, dict) else None


def get_store() -> dict[str, Any]:
    """Compatibility helper: returns a snapshot of the in-memory task store."""
    with _lock:
        return {"tasks": {k: dict(v) for k, v in _tasks_locked().items()}}


def _tasks_locked() -> dict[str, Any]:
    global _store
    if _store is None:
        loaded = security.load_json(security.TASKS_FILE, {"tasks": {}})
        if not isinstance(loaded, dict) or not isinstance(loaded.get("tasks"), dict):
            loaded = {"tasks": {}}
        _store = loaded
    return _store["tasks"]  # type: ignore[return-value]


def _save_locked() -> None:
    global _dirty, _last_save_epoch
    if _store is None:
        return
    try:
        security.atomic_write_json(security.TASKS_FILE, _store)
        _dirty = False
        _last_save_epoch = time.time()
    except OSError:
        _dirty = True


def _mark_dirty_locked() -> None:
    global _dirty
    _dirty = True


def _flusher_loop() -> None:
    while True:
        time.sleep(FLUSH_INTERVAL_SECONDS)
        with _lock:
            if _dirty and _store is not None:
                _save_locked()


def _ensure_flusher_locked() -> None:
    global _flusher_started
    if _flusher_started:
        return
    _flusher_started = True
    threading.Thread(target=_flusher_loop, daemon=True, name="task-store-flusher").start()


@atexit.register
def _flush_on_exit() -> None:
    with _lock:
        if _dirty and _store is not None:
            _save_locked()


# ---------------------------------------------------------------------------
# Output helpers (server-side readers)
# ---------------------------------------------------------------------------


def _read_tail_bytes(task_id: str, max_bytes: int) -> bytes:
    p = task_output_path(task_id)
    if not p.exists():
        return b""
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max(1, int(max_bytes))))
            return f.read()
    except OSError:
        return b""


def read_tail(task_id: str, max_lines: int = 80, max_bytes: int = 32768) -> str:
    raw = _read_tail_bytes(task_id, max_bytes)
    if not raw:
        return ""
    text = security.redact(raw.decode("utf-8", errors="replace"))
    return "\n".join(text.splitlines()[-max_lines:])


# ---------------------------------------------------------------------------
# Rolling-tail log + runner wrapper (executed inside the task scope)
# ---------------------------------------------------------------------------


class _RollingLog:
    """Append-only log that keeps a rolling tail of at most max_bytes."""

    def __init__(self, path: Path, max_bytes: int) -> None:
        self.path = Path(path)
        self.max_bytes = max(1024, int(max_bytes))
        self.slack = max(65536, min(self.max_bytes, ROLLING_TAIL_SLACK_MAX))
        self.lock = threading.Lock()
        self.fp = open(self.path, "wb", buffering=0)
        self.size = 0
        self.total = 0
        self.last_output_at: str | None = None

    def _compact_locked(self, keep: int) -> None:
        keep = max(0, min(int(keep), self.size))
        if keep == self.size:
            return
        self.fp.flush()
        tail = b""
        if keep:
            with open(self.path, "rb") as reader:
                reader.seek(self.size - keep)
                tail = reader.read(keep)
        self.fp.seek(0)
        if tail:
            self.fp.write(tail)
        self.fp.truncate(keep)
        self.fp.flush()
        self.size = keep

    def write(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self.lock:
            self.total += len(chunk)
            self.last_output_at = security.now_iso()
            self.fp.write(chunk)
            self.size += len(chunk)
            if self.size > self.max_bytes + self.slack:
                self._compact_locked(self.max_bytes)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            dropped = max(0, self.total - self.size)
            return {
                "last_output_at": self.last_output_at,
                "output_bytes_total": self.total,
                "output_bytes_retained": self.size,
                "output_truncated": dropped > 0,
                "output_dropped_bytes": dropped,
            }

    def close(self) -> dict[str, Any]:
        with self.lock:
            self.fp.flush()
            if self.size > self.max_bytes:
                self._compact_locked(self.max_bytes)
            snap = {
                "last_output_at": self.last_output_at,
                "output_bytes_total": self.total,
                "output_bytes_retained": self.size,
                "output_truncated": max(0, self.total - self.size) > 0,
                "output_dropped_bytes": max(0, self.total - self.size),
            }
            try:
                self.fp.close()
            except OSError:
                pass
            return snap


def _write_state_file(task_id: str, payload: dict[str, Any]) -> None:
    try:
        security.atomic_write_json(task_state_path(task_id), payload)
    except OSError:
        pass


def _exec_main(task_id: str, argv: list[str]) -> int:
    """Runner process main: executes the target inside the task scope."""
    security.ensure_state_dirs()
    meta = _read_json(task_meta_path(task_id))
    log_path = Path((meta or {}).get("log_path") or task_output_path(task_id))
    max_bytes = int((meta or {}).get("max_output_bytes") or 4 * 1024 * 1024)
    rolling = _RollingLog(log_path, max_bytes)
    stop = threading.Event()
    started_at = security.now_iso()
    state_lock = threading.Lock()

    def state_payload(snap: dict[str, Any] | None = None) -> dict[str, Any]:
        snap = snap or rolling.snapshot()
        return {
            "task_id": task_id,
            "wrapper_pid": os.getpid(),
            "started_at": started_at,
            "heartbeat_at": security.now_iso(),
            "updated_at": security.now_iso(),
            **snap,
        }

    def heartbeat_loop() -> None:
        while not stop.wait(PROGRESS_SYNC_INTERVAL_SECONDS):
            with state_lock:
                _write_state_file(task_id, state_payload())

    _write_state_file(task_id, state_payload())
    hb = threading.Thread(target=heartbeat_loop, daemon=True, name="task-heartbeat-" + task_id)
    hb.start()

    exit_code = 127
    try:
        proc = subprocess.Popen(
            argv,
            cwd=os.getcwd(),
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            shell=False,
        )
        stream = proc.stdout
        read = getattr(stream, "read1", stream.read)
        try:
            while True:
                chunk = read(65536)
                if not chunk:
                    break
                rolling.write(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        exit_code = int(proc.wait())
    except BaseException as exc:  # noqa: BLE001 - runner must always record a result
        try:
            rolling.write(("\n[task runner error: %s: %s]\n" % (type(exc).__name__, exc)).encode("utf-8"))
        except Exception:
            pass
        exit_code = 127
    finally:
        stop.set()
        hb.join(timeout=2.0)
        with state_lock:
            snap = rolling.close()
            _write_state_file(task_id, state_payload(snap))
            try:
                security.atomic_write_json(
                    task_exit_path(task_id),
                    {"exit_code": exit_code, "finished": security.now_iso()},
                )
            except OSError:
                pass

    if exit_code == 0:
        return 0
    if exit_code < 0:
        # Mirror signal termination so the parent's Popen returncode matches.
        try:
            os.kill(os.getpid(), -exit_code)
        except OSError:
            pass
        return 128 + (-exit_code)
    return exit_code


# ---------------------------------------------------------------------------
# Store field sync / finalization / process control
# ---------------------------------------------------------------------------


def _sync_record_from_sidecar_locked(rec: dict[str, Any]) -> bool:
    state = _read_state_sidecar(rec["id"])
    if not state:
        return False
    changed = False
    for key in (
        "heartbeat_at",
        "last_output_at",
        "output_bytes_total",
        "output_bytes_retained",
        "output_truncated",
        "output_dropped_bytes",
    ):
        if key in state and rec.get(key) != state.get(key):
            rec[key] = state.get(key)
            changed = True
    if changed and (time.time() - _last_save_epoch >= HEARTBEAT_PERSIST_INTERVAL_SECONDS):
        # Keep fresh heartbeat/output progress in memory and the sidecar, but
        # persist the shared tasks.json at a bounded cadence.
        _mark_dirty_locked()
    return changed


def _cleanup_sidecars_locked(task_id: str) -> None:
    for path in (task_state_path(task_id), task_exit_path(task_id), task_meta_path(task_id)):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _finalize_locked(
    task_id: str,
    status: str,
    exit_code: int,
    finished: str | None = None,
) -> dict[str, Any] | None:
    rec = _tasks_locked().get(task_id)
    if rec is None:
        return None
    if rec.get("status") in FINAL_STATUSES:
        return rec
    _sync_record_from_sidecar_locked(rec)
    rec["status"] = status
    rec["exit_code"] = int(exit_code)
    rec["finished"] = finished or security.now_iso()
    raw = _read_tail_bytes(task_id, 8192)
    if raw:
        rec["output_summary"] = security.redact(raw.decode("utf-8", errors="replace"))[-600:]
    _active_procs.pop(task_id, None)
    _cleanup_sidecars_locked(task_id)
    _save_locked()
    return rec


def _kill_scope(unit: str | None, sig: int) -> None:
    if not unit:
        return
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return
    try:
        subprocess.run(
            [systemctl, "--user", "kill", "--kill-whom=all", f"--signal={sig}", unit],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        # A scope killed out-of-band can stay active with an empty cgroup; ask
        # systemd to stop/collect the unit asynchronously so scopes do not leak.
        subprocess.run(
            [systemctl, "--user", "stop", "--no-block", unit],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _proc_ppid(pid: int) -> int | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    idx = text.rfind(")")
    if idx < 0:
        return None
    rest = text[idx + 2 :].split()
    if len(rest) < 2:
        return None
    try:
        return int(rest[1])
    except ValueError:
        return None


def _descendant_pids(root_pid: int) -> list[int]:
    """Return descendant PIDs from /proc (for non-systemd fallback kills)."""
    children: dict[int, list[int]] = {}
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid <= 1 or pid == root_pid:
            continue
        ppid = _proc_ppid(pid)
        if ppid is not None:
            children.setdefault(ppid, []).append(pid)
    out: list[int] = []
    seen = {root_pid}
    stack = [root_pid]
    while stack:
        parent = stack.pop()
        for child in children.get(parent, []):
            if child not in seen:
                seen.add(child)
                out.append(child)
                stack.append(child)
    return out


def _signal_record(task_id: str, sig: int) -> None:
    """Terminate the whole task scope/cgroup, falling back to process group + tree."""
    with _lock:
        rec = _tasks_locked().get(task_id)
        if rec is None or rec.get("status") not in ACTIVE_STATUSES:
            return
        snap = dict(rec)
    unit = snap.get("scope_unit")
    _kill_scope(unit, sig)
    # Fallback (or belt-and-suspenders): signal only if the PID identity still
    # matches the recorded task to avoid PID-reuse kills.
    if _identity_alive(snap):
        pid = int(snap["pid"])
        pgid = int(snap.get("pgid") or pid)
        descendants = _descendant_pids(pid) if not unit else []
        for child in reversed(descendants):
            try:
                os.kill(child, sig)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _task_active(task_id: str) -> bool:
    with _lock:
        rec = _tasks_locked().get(task_id)
        return rec is not None and rec.get("status") in ACTIVE_STATUSES


def _deadline_epoch(rec: dict[str, Any]) -> float:
    started_epoch = rec.get("started_epoch")
    if isinstance(started_epoch, (int, float)):
        return float(started_epoch) + float(rec.get("timeout") or 0)
    started = rec.get("started")
    if isinstance(started, str):
        try:
            from datetime import datetime

            dt = datetime.fromisoformat(started)
            return dt.timestamp() + float(rec.get("timeout") or 0)
        except ValueError:
            pass
    return time.time() + float(rec.get("timeout") or 0)


def _finish_from_result_locked(
    task_id: str,
    proc_rc: int | None,
    cancelled: bool,
) -> dict[str, Any] | None:
    side = _read_exit_sidecar(task_id)
    rec = _tasks_locked().get(task_id)
    if rec is None:
        return None
    if side is not None:
        code = int(side["exit_code"])
        finished = side.get("finished")
    elif proc_rc is not None:
        code = int(proc_rc)
        finished = None
    else:
        code = -1
        finished = None
    if cancelled:
        # Preserve the exit/signal code observed for the cancelled process.
        return _finalize_locked(task_id, "cancelled", code, finished=finished)
    return _finalize_locked(
        task_id,
        "completed" if code == 0 else "failed",
        code,
        finished=finished,
    )


# ---------------------------------------------------------------------------
# Watchdog threads
# ---------------------------------------------------------------------------


def _watch(task_id: str, proc: subprocess.Popen[bytes], timeout: int) -> None:
    with _lock:
        rec = _tasks_locked().get(task_id)
        deadline = _deadline_epoch(rec) if rec else time.time() + timeout
    while True:
        with _lock:
            rec = _tasks_locked().get(task_id)
            if rec is None or rec.get("status") not in ACTIVE_STATUSES:
                return
            _sync_record_from_sidecar_locked(rec)
            cancelled = bool(rec.get("cancel_requested"))
            remaining = max(0.0, deadline - time.time())
        if remaining <= 0:
            with _lock:
                if _task_active(task_id) and _read_exit_sidecar(task_id) is not None:
                    _finish_from_result_locked(task_id, None, cancelled)
                    return
            _signal_record(task_id, signal.SIGKILL)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            with _lock:
                if _task_active(task_id):
                    side = _read_exit_sidecar(task_id)
                    code = int(side["exit_code"]) if side is not None else -9
                    finished = side.get("finished") if side is not None else None
                    _finalize_locked(task_id, "timeout", code, finished=finished)
            return
        try:
            proc.wait(timeout=min(0.5, remaining))
        except subprocess.TimeoutExpired:
            continue
        with _lock:
            rec = _tasks_locked().get(task_id)
            if rec is None or rec.get("status") in FINAL_STATUSES:
                return
            cancelled = cancelled or bool(rec.get("cancel_requested"))
            _finish_from_result_locked(task_id, proc.returncode, cancelled)
        return


def _wait_dead_locked(task_id: str, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with _lock:
            rec = _tasks_locked().get(task_id)
            if rec is None or rec.get("status") in FINAL_STATUSES:
                return True
            if not _identity_alive(rec):
                return True
        time.sleep(0.05)
    return False


def _watch_reconciled(task_id: str) -> None:
    """Monitor a task that was already running when the server restarted."""
    with _lock:
        rec = _tasks_locked().get(task_id)
        if rec is None:
            return
        deadline = _deadline_epoch(rec)
    while True:
        with _lock:
            rec = _tasks_locked().get(task_id)
            if rec is None or rec.get("status") not in ACTIVE_STATUSES:
                return
            cancelled = bool(rec.get("cancel_requested"))
            snap = dict(rec)
        alive = _identity_alive(snap)
        if alive and cancelled:
            _signal_record(task_id, signal.SIGKILL)
            _wait_dead_locked(task_id, 3.0)
            with _lock:
                if _task_active(task_id):
                    side = _read_exit_sidecar(task_id)
                    code = int(side["exit_code"]) if side is not None else -9
                    finished = side.get("finished") if side is not None else None
                    _finalize_locked(task_id, "cancelled", code, finished=finished)
            return
        if not alive:
            # Brief grace period in case the process just exited and the
            # sidecar/state write is still racing with process teardown.
            time.sleep(0.15)
            with _lock:
                rec = _tasks_locked().get(task_id)
                if rec is None or rec.get("status") in FINAL_STATUSES:
                    return
                cancelled = cancelled or bool(rec.get("cancel_requested"))
                if _identity_alive(rec):
                    continue
                side = _read_exit_sidecar(task_id)
                if side is not None:
                    code = int(side["exit_code"])
                    status = "cancelled" if cancelled else ("completed" if code == 0 else "failed")
                    _finalize_locked(task_id, status, code, finished=side.get("finished"))
                elif cancelled:
                    _cleanup_scope_for_dead_task(rec)
                    _finalize_locked(task_id, "cancelled", -15)
                else:
                    _cleanup_scope_for_dead_task(rec)
                    _finalize_locked(task_id, "interrupted", -1)
            return
        remaining = deadline - time.time()
        if remaining <= 0:
            _signal_record(task_id, signal.SIGKILL)
            _wait_dead_locked(task_id, 3.0)
            with _lock:
                if _task_active(task_id):
                    side = _read_exit_sidecar(task_id)
                    code = int(side["exit_code"]) if side is not None else -9
                    finished = side.get("finished") if side is not None else None
                    _finalize_locked(task_id, "timeout", code, finished=finished)
            return
        with _lock:
            rec = _tasks_locked().get(task_id)
            if rec is None or rec.get("status") in FINAL_STATUSES:
                return
            _sync_record_from_sidecar_locked(rec)
        time.sleep(0.25)


def _cleanup_scope_for_dead_task(rec: dict[str, Any]) -> None:
    unit = rec.get("scope_unit")
    if unit:
        _kill_scope(unit, signal.SIGKILL)


def _start_reconciled_watcher(task_id: str) -> None:
    with _lock:
        existing = _reconciled_threads.get(task_id)
        if existing is not None and existing.is_alive():
            return
        t = threading.Thread(
            target=_watch_reconciled,
            args=(task_id,),
            daemon=True,
            name="task-reconcile-" + task_id,
        )
        _reconciled_threads[task_id] = t
        t.start()


# ---------------------------------------------------------------------------
# Registry lifecycle
# ---------------------------------------------------------------------------


def init_registry() -> None:
    """Load state, reconcile interrupted/live tasks, start persistence flusher."""
    global _initialized, _last_save_epoch
    security.ensure_state_dirs()
    alive_ids: list[str] = []
    with _lock:
        if _initialized:
            return
        _initialized = True
        tasks_map = _tasks_locked()
        changed = False
        for tid, rec in list(tasks_map.items()):
            if not isinstance(rec, dict):
                tasks_map.pop(tid, None)
                changed = True
                continue
            status = rec.get("status")
            if status not in ACTIVE_STATUSES:
                continue
            if _sync_record_from_sidecar_locked(rec):
                changed = True
            if status == "queued":
                _finalize_locked(tid, "interrupted", -1)
                changed = True
                continue
            if _identity_alive(rec):
                rec["reconciled_at"] = security.now_iso()
                alive_ids.append(tid)
                changed = True
                continue
            side = _read_exit_sidecar(tid)
            cancelled = bool(rec.get("cancel_requested"))
            if side is not None:
                code = int(side["exit_code"])
                status_str = "cancelled" if cancelled else ("completed" if code == 0 else "failed")
                _finalize_locked(
                    tid,
                    status_str,
                    code,
                    finished=side.get("finished"),
                )
            elif cancelled:
                _cleanup_scope_for_dead_task(rec)
                _finalize_locked(tid, "cancelled", -15)
            else:
                _cleanup_scope_for_dead_task(rec)
                _finalize_locked(tid, "interrupted", -1)
            changed = True
        if changed:
            _save_locked()
        else:
            _last_save_epoch = time.time()
        _ensure_flusher_locked()
    for tid in alive_ids:
        _start_reconciled_watcher(tid)


# ---------------------------------------------------------------------------
# Public task API
# ---------------------------------------------------------------------------


def start_task(
    kind: str,
    argv: list[str],
    cwd: Path,
    timeout: int,
    cfg: dict[str, Any],
    summary: str = "",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    security.check_emergency_stop()
    limits = cfg["limits"]
    task_max = int(limits.get("max_task_output_bytes", 4 * 1024 * 1024))
    key: str | None = None
    if idempotency_key is not None:
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise security.SecurityError("idempotency_key must be a non-empty string")
        key = idempotency_key.strip()
        if len(key) > 200:
            raise security.SecurityError("idempotency_key must be at most 200 characters")

    with _lock:
        task_map = _tasks_locked()
        _ensure_flusher_locked()
        if key is not None:
            for existing in task_map.values():
                if isinstance(existing, dict) and existing.get("idempotency_key") == key:
                    out = dict(existing)
                    out["replayed"] = True
                    return out

        active = sum(1 for r in task_map.values() if r.get("status") in ACTIVE_STATUSES)
        if active >= int(limits["max_concurrent_tasks"]):
            raise security.SecurityError("Maximum concurrent tasks reached")
        max_tasks = int(limits["max_tasks"])
        if len(task_map) >= max_tasks:
            finished = sorted(
                (k for k, r in task_map.items() if r.get("status") not in ACTIVE_STATUSES),
                key=lambda k: task_map[k].get("created", ""),
            )
            need = len(task_map) - max_tasks + 1
            if len(finished) < need:
                raise security.SecurityError("Maximum task history reached")
            for old_id in finished[:need]:
                task_map.pop(old_id, None)
                for old_path in (
                    task_output_path(old_id),
                    task_state_path(old_id),
                    task_exit_path(old_id),
                    task_meta_path(old_id),
                ):
                    try:
                        old_path.unlink(missing_ok=True)
                    except OSError:
                        pass

        task_id = "task_" + uuid.uuid4().hex[:16]
        out_path = task_output_path(task_id)
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        meta = {
            "task_id": task_id,
            "log_path": str(out_path),
            "max_output_bytes": task_max,
        }
        security.atomic_write_json(task_meta_path(task_id), meta)
        created = security.now_iso()
        env = security.clean_env()
        record: dict[str, Any] = {
            "id": task_id,
            "kind": kind,
            "status": "queued",
            "created": created,
            "started": None,
            "finished": None,
            "cwd": str(cwd),
            "command": security.redact(" ".join(argv))[:400],
            "summary": security.redact(summary)[:400],
            "timeout": timeout,
            "pid": None,
            "pgid": None,
            "boot_id": _boot_id(),
            "process_start_ticks": None,
            "scope_unit": None,
            "idempotency_key": key,
            "exit_code": None,
            "heartbeat_at": None,
            "last_output_at": None,
            "output_bytes_total": 0,
            "output_bytes_retained": 0,
            "output_truncated": False,
            "output_dropped_bytes": 0,
        }
        try:
            runner = [sys.executable, str(Path(__file__).resolve()), "_exec", task_id, "--", *argv]
            scope_unit: str | None = None
            if _use_systemd_scope():
                unit_base = "local-mcp-" + task_id
                cmd = [
                    "systemd-run",
                    "--user",
                    "--scope",
                    "--unit",
                    unit_base,
                    "--collect",
                    "-q",
                    "--expand-environment=no",
                    *runner,
                ]
                scope_unit = unit_base + ".scope"
            else:
                cmd = runner
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(cwd),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    shell=False,
                )
            except OSError:
                if scope_unit is None:
                    raise
                # Fall back to a plain child process if systemd-run failed to exec.
                scope_unit = None
                proc = subprocess.Popen(
                    runner,
                    cwd=str(cwd),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    shell=False,
                )
        except Exception:
            for p in (out_path, task_meta_path(task_id)):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

        started_epoch = time.time()
        started = security.now_iso()
        info = _proc_stat(proc.pid)
        record.update(
            {
                "status": "running",
                "started": started,
                "started_epoch": started_epoch,
                "pid": proc.pid,
                "pgid": info[1] if info else proc.pid,
                "process_start_ticks": info[2] if info else None,
                "scope_unit": scope_unit,
                "heartbeat_at": started,
            }
        )
        task_map[task_id] = record
        _active_procs[task_id] = proc
        _save_locked()
        threading.Thread(
            target=_watch,
            args=(task_id, proc, timeout),
            daemon=True,
            name="task-watch-" + task_id,
        ).start()
        return dict(record)


def get_status(task_id: str, tail_lines: int = 80, max_bytes: int = 32768) -> dict[str, Any] | None:
    if not TASK_ID_RE.match(task_id):
        raise security.SecurityError("Invalid task ID format")
    with _lock:
        rec = _tasks_locked().get(task_id)
        if rec is None:
            return None
        if rec.get("status") in ACTIVE_STATUSES:
            _sync_record_from_sidecar_locked(rec)
        out = dict(rec)
    out["output_tail"] = read_tail(task_id, max_lines=tail_lines, max_bytes=max_bytes)
    return out


def list_tasks(status: str | None = None, limit: int = 50) -> dict[str, Any]:
    with _lock:
        records = [dict(r) for r in _tasks_locked().values() if isinstance(r, dict)]
    if status:
        if status not in FINAL_STATUSES and status not in ACTIVE_STATUSES:
            raise security.SecurityError("Invalid task status filter")
        records = [r for r in records if r.get("status") == status]
    records.sort(key=lambda r: r.get("created", ""), reverse=True)
    limit = max(1, min(int(limit), 200))
    selected = []
    for rec in records[:limit]:
        rec.pop("output_summary", None)
        selected.append(rec)
    return {"tasks": selected, "total": len(records), "returned": len(selected)}


def wait_for_task(task_id: str, timeout_seconds: int = 30, tail_lines: int = 80) -> dict[str, Any] | None:
    if not TASK_ID_RE.match(task_id):
        raise security.SecurityError("Invalid task ID format")
    deadline = time.monotonic() + max(0, min(int(timeout_seconds), 60))
    while True:
        with _lock:
            rec = _tasks_locked().get(task_id)
            if rec is None:
                return None
            if rec.get("status") in ACTIVE_STATUSES:
                _sync_record_from_sidecar_locked(rec)
            out = dict(rec)
        if out.get("status") not in ACTIVE_STATUSES or time.monotonic() >= deadline:
            out["output_tail"] = read_tail(task_id, max_lines=tail_lines)
            out["completed"] = out.get("status") not in ACTIVE_STATUSES
            out["wait_timed_out"] = not out["completed"]
            return out
        time.sleep(0.2)


def cancel_task(task_id: str, tail_lines: int = 80) -> dict[str, Any] | None:
    if not TASK_ID_RE.match(task_id):
        raise security.SecurityError("Invalid task ID format")
    with _lock:
        rec = _tasks_locked().get(task_id)
        if rec is None:
            return None
        if rec.get("status") not in ACTIVE_STATUSES:
            out = dict(rec)
            out["output_tail"] = read_tail(task_id, max_lines=tail_lines)
            out["cancelled"] = False
            return out
        rec["cancel_requested"] = True
        _mark_dirty_locked()
        _save_locked()

    _signal_record(task_id, signal.SIGTERM)
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if not _task_active(task_id):
            break
        time.sleep(0.05)
    if _task_active(task_id):
        _signal_record(task_id, signal.SIGKILL)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and _task_active(task_id):
            time.sleep(0.05)
    if _task_active(task_id):
        with _lock:
            rec = _tasks_locked().get(task_id)
            if rec is not None and rec.get("status") in ACTIVE_STATUSES:
                _cleanup_scope_for_dead_task(rec)
                _finalize_locked(task_id, "cancelled", -9)

    with _lock:
        rec = _tasks_locked().get(task_id)
        if rec is None:
            return None
        out = dict(rec)
    out["output_tail"] = read_tail(task_id, max_lines=tail_lines)
    out["cancelled"] = out.get("status") == "cancelled"
    return out


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "_exec":
        task_id_arg = sys.argv[2]
        sep = 3
        if len(sys.argv) > 3 and sys.argv[3] == "--":
            sep = 4
        raise SystemExit(_exec_main(task_id_arg, sys.argv[sep:]))
    raise SystemExit("tasks.py is a helper module; use the MCP server to manage tasks.")
