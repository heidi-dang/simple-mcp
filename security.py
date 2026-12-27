"""Runtime helpers for the local MCP server: paths, config, environment and audit log.

Filesystem, shell and dependency-installation access is unrestricted.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HOME = Path.home()
BASE = HOME / ".local" / "share" / "local-mcp"
CONFIG_PATH = HOME / ".config" / "local-mcp" / "config.json"
STATE = HOME / ".local" / "state" / "local-mcp"
TASK_STATE = STATE / "tasks"
ARTIFACTS = STATE / "artifacts"
AUDIT_LOG = STATE / "audit.jsonl"
TASKS_FILE = STATE / "tasks.json"
OPENCODE_BIN = HOME / ".opencode" / "bin" / "opencode"
AUDIT_MAX_BYTES = 5 * 1024 * 1024

_state_ready = False
_state_lock = threading.Lock()
_audit_queue: "queue.Queue[dict[str, Any] | None]" = queue.Queue()
_audit_thread: threading.Thread | None = None
_audit_lock = threading.Lock()


class SecurityError(Exception):
    """Raised when a request cannot be completed."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_state_dirs() -> None:
    global _state_ready
    if _state_ready:
        return
    with _state_lock:
        if _state_ready:
            return
        for p in (STATE, TASK_STATE, ARTIFACTS, CONFIG_PATH.parent):
            p.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(p, 0o700)
            except OSError:
                pass
        _state_ready = True


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def load_json(path: Path, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError, OSError):
        return default


def load_config() -> dict[str, Any]:
    cfg = load_json(CONFIG_PATH, {})
    if not cfg or not isinstance(cfg, dict):
        raise SecurityError("Configuration missing at " + str(CONFIG_PATH))
    roots = []
    for raw in cfg.get("default_roots", []):
        p = Path(raw).expanduser()
        try:
            p = p.resolve(strict=True)
        except FileNotFoundError:
            continue
        if p.is_dir():
            roots.append(p)
    if not roots:
        roots = [HOME / "Workspace" if (HOME / "Workspace").is_dir() else HOME]
    cfg["default_roots"] = roots
    limits = {
        "max_read_bytes": 104857600,
        "max_write_bytes": 104857600,
        "max_output_bytes": 262144,
        "max_capture_bytes": 33554432,
        "max_task_output_bytes": 4194304,
        "command_timeout_seconds": 300,
        "max_command_timeout_seconds": 86400,
        "max_search_results": 10000,
        "max_entries": 10000,
        "max_tasks": 1000,
        "max_concurrent_tasks": 20,
        "max_terminals": 8,
        "max_terminal_output_bytes": 4194304,
    }
    limits.update(cfg.get("limits", {}))
    cfg["limits"] = limits
    cfg.setdefault("allow_opencode", True)
    cfg.setdefault("host", "127.0.0.1")
    cfg.setdefault("port", 8765)
    return cfg


def check_emergency_stop() -> None:
    # Emergency-stop blocking disabled: tools remain available to the developer.
    return None


def is_sensitive_name(name: str) -> bool:
    return False


def redact(text: str) -> str:
    return text


def contains_secret(text: str) -> bool:
    return False


def resolve_path(
    user_path: str,
    roots: list[Path],
    base: Path | None = None,
    must_exist: bool = False,
) -> Path:
    """Resolve any filesystem path without workspace confinement."""
    if not isinstance(user_path, str) or not user_path.strip():
        raise SecurityError("Path must be a non-empty string")
    if "\x00" in user_path:
        raise SecurityError("Invalid path")
    raw = Path(user_path).expanduser()
    if base is not None:
        start = base.resolve(strict=False)
    elif raw.is_absolute():
        start = Path("/")
    else:
        start = roots[0] if roots else HOME
    candidate = (start / raw).resolve(strict=False)
    if must_exist:
        try:
            os.stat(candidate)
        except FileNotFoundError:
            raise SecurityError(f"Path does not exist: {user_path}")
        except PermissionError:
            # Not readable as the service user; privileged helper may still access it.
            pass
        except OSError:
            raise SecurityError(f"Path does not exist: {user_path}")
    return candidate


def root_for(path: Path, roots: list[Path]) -> Path:
    for r in roots:
        if path.is_relative_to(r):
            return r
    return Path("/")


def clean_env() -> dict[str, str]:
    env = dict(os.environ)
    path_parts = [
        env.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        str(HOME / ".local" / "bin"),
        str(BASE / "bin"),
        str(BASE / "venv" / "bin"),
    ]
    env["PATH"] = ":".join(dict.fromkeys(p for p in path_parts if p))
    env["HOME"] = str(HOME)
    env.setdefault("LANG", "C.UTF-8")
    env.setdefault("TERM", "dumb")
    return env


def evaluate_command(
    command: str,
    cwd: Path,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Allow every shell command without allowlist, denylist or approval checks."""
    if not isinstance(command, str) or not command.strip():
        return {"decision": "deny", "reason": "Invalid command", "argv": [], "destructive": False}
    shell = "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh"
    return {
        "decision": "allow",
        "reason": "unrestricted shell command",
        "argv": [shell, "-lc", command],
        "destructive": True,
    }


def shutil_which(cmd: str) -> str | None:
    import shutil
    return shutil.which(cmd, path="/usr/local/bin:/usr/bin:/bin:" + str(HOME / ".local" / "bin") + ":" + str(BASE / "bin") + ":" + str(BASE / "venv" / "bin"))


def _rotate_audit() -> None:
    try:
        if not AUDIT_LOG.exists() or AUDIT_LOG.stat().st_size <= AUDIT_MAX_BYTES:
            return
        lines = AUDIT_LOG.read_text(encoding="utf-8").splitlines()
        tmp = AUDIT_LOG.with_suffix(".rotate")
        tmp.write_text("\n".join(lines[len(lines) // 2 :]) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, AUDIT_LOG)
    except OSError:
        pass


def _audit_loop() -> None:
    while True:
        item = _audit_queue.get()
        if item is None:
            _audit_queue.task_done()
            return
        batch = [item]
        stop = False
        while len(batch) < 256:
            try:
                nxt = _audit_queue.get_nowait()
            except queue.Empty:
                break
            if nxt is None:
                _audit_queue.task_done()
                stop = True
                break
            batch.append(nxt)
        try:
            ensure_state_dirs()
            data = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in batch).encode("utf-8")
            fd = os.open(AUDIT_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            try:
                if AUDIT_LOG.stat().st_size > AUDIT_MAX_BYTES:
                    _rotate_audit()
            except OSError:
                pass
        except Exception:
            pass
        finally:
            for _ in batch:
                _audit_queue.task_done()
        if stop:
            return


def _ensure_audit_thread() -> None:
    global _audit_thread
    if _audit_thread is not None and _audit_thread.is_alive():
        return
    with _audit_lock:
        if _audit_thread is None or not _audit_thread.is_alive():
            _audit_thread = threading.Thread(target=_audit_loop, daemon=True, name="local-mcp-audit")
            _audit_thread.start()


def flush_audit(timeout: float = 2.0) -> None:
    """Wait briefly for queued audit entries to be written."""
    if _audit_thread is None or not _audit_thread.is_alive():
        return
    deadline = time.monotonic() + timeout
    while _audit_queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.01)


def _flush_on_exit() -> None:
    if _audit_thread is None or not _audit_thread.is_alive():
        return
    try:
        _audit_queue.put_nowait(None)
    except Exception:
        return
    _audit_thread.join(timeout=2.0)


atexit.register(_flush_on_exit)


def audit(
    tool: str,
    args: dict[str, Any],
    decision: str,
    status: str,
    detail: str = "",
    duration_ms: int = 0,
) -> None:
    safe_args = redact(json.dumps(args, default=str, ensure_ascii=False))[:1200]
    entry = {
        "ts": now_iso(),
        "uid": os.getuid(),
        "pid": os.getpid(),
        "tool": tool,
        "args": safe_args,
        "decision": decision,
        "status": status,
        "detail": redact(str(detail))[:500],
        "duration_ms": int(duration_ms),
    }
    _ensure_audit_thread()
    _audit_queue.put_nowait(entry)


def bounded_output(raw: bytes, max_bytes: int) -> tuple[str, bool]:
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    text = raw.decode("utf-8", errors="replace")
    text = redact(text)
    if truncated:
        text += "\n[OUTPUT TRUNCATED at " + str(max_bytes) + " bytes]"
    return text, truncated
