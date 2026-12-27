"""Interactive PTY terminal sessions for local-mcp."""

from __future__ import annotations

import errno
import os
import pty
import re
import signal
import threading
import time
import uuid
from pathlib import Path
from typing import Any

TERMINAL_ID_RE = re.compile(r"^term_[0-9a-f]{12}$")
_sessions: dict[str, "TerminalSession"] = {}
_sessions_lock = threading.Lock()


class TerminalSession:
    def __init__(
        self,
        session_id: str,
        pid: int,
        fd: int,
        command: str,
        cwd: str,
        max_buffer_chars: int,
    ) -> None:
        self.id = session_id
        self.pid = pid
        self.fd = fd
        self.command = command
        self.cwd = cwd
        self.created = time.time()
        self.last_activity = self.created
        self.max_buffer_chars = max(1024, int(max_buffer_chars))
        self.buffer = ""
        self.buffer_start = 0
        self.total_written = 0
        self.last_cursor = 0
        self.exited = False
        self.exit_code: int | None = None
        self.lock = threading.Condition()
        self.reader = threading.Thread(
            target=self._reader_loop,
            daemon=True,
            name="terminal-reader-" + session_id,
        )
        self.reader.start()

    def _reader_loop(self) -> None:
        while True:
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            text = chunk.decode("utf-8", errors="replace")
            with self.lock:
                self.buffer += text
                self.total_written += len(text)
                overflow = len(self.buffer) - self.max_buffer_chars
                if overflow > 0:
                    self.buffer = self.buffer[overflow:]
                    self.buffer_start += overflow
                self.last_activity = time.time()
                self.lock.notify_all()
        exit_code: int | None = None
        try:
            _, status = os.waitpid(self.pid, 0)
            if os.WIFEXITED(status):
                exit_code = os.WEXITSTATUS(status)
            elif os.WIFSIGNALED(status):
                exit_code = -os.WTERMSIG(status)
        except (ChildProcessError, OSError):
            pass
        with self.lock:
            self.exited = True
            self.exit_code = exit_code
            self.last_activity = time.time()
            self.lock.notify_all()
        try:
            os.close(self.fd)
        except OSError:
            pass

    def write(self, data: str) -> int:
        raw = data.encode("utf-8")
        written = 0
        while written < len(raw):
            try:
                n = os.write(self.fd, raw[written:])
            except OSError as exc:
                raise RuntimeError(f"Terminal write failed: {exc}") from exc
            if n <= 0:
                raise RuntimeError("Terminal write failed")
            written += n
        self.last_activity = time.time()
        with self.lock:
            self.last_activity = time.time()
        return written

    def read(self, cursor: int | None, timeout_seconds: float, max_bytes: int) -> dict[str, Any]:
        if cursor is None:
            cursor = self.last_cursor
        cursor = max(0, int(cursor))
        max_chars = max(1, int(max_bytes))
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        dropped = 0
        with self.lock:
            if cursor < self.buffer_start:
                dropped = self.buffer_start - cursor
                cursor = self.buffer_start
            while True:
                if cursor < self.total_written or self.exited:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.lock.wait(timeout=min(0.2, remaining))
            total = self.total_written
            if cursor > total:
                cursor = total
            end = min(total, cursor + max_chars)
            start_idx = cursor - self.buffer_start
            end_idx = end - self.buffer_start
            output = self.buffer[start_idx:end_idx] if end > cursor else ""
            self.last_cursor = end
            return {
                "output": output,
                "cursor": end,
                "total_output_chars": total,
                "dropped_chars": dropped,
                "has_more": end < total,
                "exited": self.exited,
                "exit_code": self.exit_code,
                "pid": self.pid,
                "cwd": self.cwd,
            }

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {
                "session_id": self.id,
                "pid": self.pid,
                "command": self.command,
                "cwd": self.cwd,
                "created": self.created,
                "last_activity": self.last_activity,
                "exited": self.exited,
                "exit_code": self.exit_code,
                "total_output_chars": self.total_written,
                "buffered_chars": len(self.buffer),
                "cursor": self.last_cursor,
            }

    def terminate(self, timeout_seconds: float = 2.0) -> dict[str, Any]:
        with self.lock:
            already_exited = self.exited
        if not already_exited:
            try:
                os.killpg(self.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            deadline = time.monotonic() + min(1.0, timeout_seconds)
            with self.lock:
                while not self.exited and time.monotonic() < deadline:
                    self.lock.wait(timeout=0.05)
            if not self.exited:
                try:
                    os.killpg(self.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                deadline = time.monotonic() + max(0.5, timeout_seconds)
                with self.lock:
                    while not self.exited and time.monotonic() < deadline:
                        self.lock.wait(timeout=0.05)
        result = self.status()
        result["already_exited"] = already_exited
        result["killed"] = not already_exited
        return result


def _prune_locked(max_sessions: int) -> None:
    exited = sorted(
        (s for s in _sessions.values() if s.exited),
        key=lambda s: s.last_activity,
    )
    while len(_sessions) >= max_sessions and exited:
        victim = exited.pop(0)
        _sessions.pop(victim.id, None)
        try:
            os.killpg(victim.pid, signal.SIGKILL)
        except OSError:
            pass


def start_session(
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    command_label: str,
    max_buffer_chars: int = 4 * 1024 * 1024,
    max_sessions: int = 8,
) -> dict[str, Any]:
    max_sessions = max(1, int(max_sessions))
    with _sessions_lock:
        _prune_locked(max_sessions)
        active = sum(1 for s in _sessions.values() if not s.exited)
        if len(_sessions) >= max_sessions and active >= max_sessions:
            raise RuntimeError("Maximum concurrent terminal sessions reached")
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.chdir(str(cwd))
                os.execvpe(argv[0], argv, env)
            except BaseException:
                os._exit(127)
        session_id = "term_" + uuid.uuid4().hex[:12]
        session = TerminalSession(
            session_id=session_id,
            pid=pid,
            fd=fd,
            command=command_label,
            cwd=str(cwd),
            max_buffer_chars=max_buffer_chars,
        )
        _sessions[session_id] = session
        return session.status()


def get_session(session_id: str) -> TerminalSession:
    if not isinstance(session_id, str) or not TERMINAL_ID_RE.match(session_id):
        raise RuntimeError("Invalid terminal session_id")
    with _sessions_lock:
        session = _sessions.get(session_id)
    if session is None:
        raise RuntimeError("Unknown terminal session_id")
    return session


def read_session(
    session_id: str,
    cursor: int | None = None,
    timeout_seconds: float = 1.0,
    max_bytes: int = 65536,
) -> dict[str, Any]:
    return get_session(session_id).read(cursor, timeout_seconds, max_bytes)


def write_session(session_id: str, data: str, enter: bool = True) -> dict[str, Any]:
    session = get_session(session_id)
    if not isinstance(data, str):
        raise RuntimeError("input must be a string")
    payload = data
    if enter and not payload.endswith(("\n", "\r")):
        payload += "\n"
    written = session.write(payload)
    return {
        "session_id": session_id,
        "bytes_written": written,
        "sent_enter": enter and payload.endswith(("\n", "\r")),
    }


def kill_session(session_id: str, timeout_seconds: float = 2.0) -> dict[str, Any]:
    if not isinstance(session_id, str) or not TERMINAL_ID_RE.match(session_id):
        raise RuntimeError("Invalid terminal session_id")
    with _sessions_lock:
        session = _sessions.pop(session_id, None)
    if session is None:
        raise RuntimeError("Unknown terminal session_id")
    return session.terminate(timeout_seconds=timeout_seconds)


def list_sessions() -> list[dict[str, Any]]:
    with _sessions_lock:
        sessions = list(_sessions.values())
    sessions.sort(key=lambda s: s.created, reverse=True)
    return [s.status() for s in sessions]
