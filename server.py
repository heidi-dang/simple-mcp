#!/usr/bin/env python3
"""Minimal, localhost-only FastMCP server for local software development.

Bound strictly to 127.0.0.1. Provides unrestricted filesystem and shell access
on the local machine, with passwordless sudo for root-only operations.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import security
import tasks
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

VERSION = "1.1.0"
ROOTFS_HELPER = Path(__file__).resolve().parent / "rootfs.py"
security.ensure_state_dirs()
CFG = security.load_config()
tasks.init_registry()

server = FastMCP(
    "local-dev-mcp",
    instructions=(
        "Local development MCP server with full access to this computer. The service user "
        "has passwordless sudo (use `sudo -n ...` in run_command) and the filesystem tools "
        "transparently use sudo when a path is only accessible to root. Use "
        "list_files/read_file/search_files before write_file. run_command accepts arbitrary "
        "shell commands, including pipes, redirects, network and package-management tools. "
        "opencode_task can delegate development tasks asynchronously."
    ),
    host=CFG["host"],
    port=int(CFG["port"]),
    stateless_http=True,
    json_response=True,
)


def _error(tool: str, args: dict[str, Any], message: str, decision: str = "denied", t0: float = 0.0) -> dict[str, Any]:
    security.audit(tool, args, decision, "error", message, int((time.monotonic() - t0) * 1000))
    return {"ok": False, "error": message}


def _ok(tool: str, args: dict[str, Any], result: dict[str, Any], t0: float, decision: str = "allow") -> dict[str, Any]:
    security.audit(tool, args, decision, "ok", "", int((time.monotonic() - t0) * 1000))
    return result


def _rootfs(action: str, payload: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
    """Run a filesystem operation as root via the passwordless sudo helper."""
    proc = subprocess.run(
        ["sudo", "-n", sys.executable, str(ROOTFS_HELPER), action],
        input=json.dumps(payload).encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=security.clean_env(),
        cwd="/",
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(msg or f"root helper failed with exit code {proc.returncode}")
    return json.loads(proc.stdout.decode("utf-8", errors="replace"))


def _is_dir_any(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except PermissionError:
        chk = subprocess.run(
            ["sudo", "-n", "test", "-d", str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=security.clean_env(),
            cwd="/",
            check=False,
        )
        return chk.returncode == 0
    except OSError:
        return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _spool_to_artifact(label: str, spool: Any) -> str:
    security.ensure_state_dirs()
    path = security.ARTIFACTS / f"{label}_{uuid.uuid4().hex[:12]}.log"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            spool.seek(0)
            while True:
                chunk = spool.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return str(path)


def _stream_to_spool(
    stream: Any,
    spool: Any,
    capture_limit: int,
    stats: dict[str, int],
) -> None:
    written = 0
    total = 0
    try:
        read = getattr(stream, "read1", stream.read)
        while True:
            chunk = read(65536)
            if not chunk:
                break
            total += len(chunk)
            if written < capture_limit:
                take = chunk[: capture_limit - written]
                spool.write(take)
                written += len(take)
    except (OSError, ValueError):
        pass
    finally:
        stats["total_bytes"] = total
        stats["captured_bytes"] = written
        try:
            stream.close()
        except OSError:
            pass


def _output_from_spool(
    label: str,
    spool: Any,
    stats: dict[str, int],
    max_bytes: int,
) -> tuple[str, bool, str | None]:
    total = int(stats.get("total_bytes", 0))
    captured = int(stats.get("captured_bytes", 0))
    spool.seek(0)
    preview = spool.read(max_bytes)
    truncated = total > max_bytes
    artifact = None
    if truncated and captured > max_bytes:
        artifact = _spool_to_artifact(label, spool)
        if total > captured:
            with open(artifact, "ab") as f:
                f.write(f"\n[CAPTURE TRUNCATED at {captured} bytes of {total} total bytes]\n".encode("utf-8"))
    text = security.redact(preview.decode("utf-8", errors="replace"))
    if truncated:
        if artifact:
            text += f"\n[OUTPUT TRUNCATED: showing first {max_bytes} of {total} bytes; full output saved to {artifact}]"
        else:
            text += f"\n[OUTPUT TRUNCATED at {max_bytes} bytes of {total} bytes]"
    return text, truncated, artifact


def _run_subprocess(argv: list[str], cwd: Path, timeout: int, max_bytes: int) -> dict[str, Any]:
    max_capture = max(int(CFG["limits"].get("max_capture_bytes", 33554432)), max_bytes)
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=security.clean_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        shell=False,
        bufsize=0,
    )
    spools = [
        tempfile.SpooledTemporaryFile(max_size=1024 * 1024),
        tempfile.SpooledTemporaryFile(max_size=1024 * 1024),
    ]
    stats: list[dict[str, int]] = [
        {"total_bytes": 0, "captured_bytes": 0},
        {"total_bytes": 0, "captured_bytes": 0},
    ]
    streams = [proc.stdout, proc.stderr]
    threads = [
        threading.Thread(
            target=_stream_to_spool,
            args=(streams[i], spools[i], max_capture, stats[i]),
            daemon=True,
            name=f"subprocess-reader-{i}",
        )
        for i in range(2)
    ]
    for t in threads:
        t.start()
    timed_out = False
    t0 = time.monotonic()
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
    for i, t in enumerate(threads):
        t.join(timeout=3)
        if t.is_alive():
            try:
                streams[i].close()
            except OSError:
                pass
            t.join(timeout=1)
    duration_ms = int((time.monotonic() - t0) * 1000)
    stdout, trunc_out, art_out = _output_from_spool("stdout", spools[0], stats[0], max_bytes)
    stderr, trunc_err, art_err = _output_from_spool("stderr", spools[1], stats[1], max_bytes)
    for spool in spools:
        try:
            spool.close()
        except OSError:
            pass
    artifacts: dict[str, str] = {}
    if art_out:
        artifacts["stdout"] = art_out
    if art_err:
        artifacts["stderr"] = art_err
    return {
        "exit_code": -9 if timed_out else proc.returncode,
        "timed_out": timed_out,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": trunc_out or trunc_err,
        "stdout_bytes": int(stats[0].get("total_bytes", 0)),
        "stderr_bytes": int(stats[1].get("total_bytes", 0)),
        "artifacts": artifacts,
        "duration_ms": duration_ms,
    }


def _read_bytes_any(target: Path) -> bytes:
    max_bytes = int(CFG["limits"]["max_read_bytes"])
    try:
        st = os.stat(target)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError("Path is not a regular file")
        if st.st_size > max_bytes:
            raise RuntimeError(f"File exceeds {max_bytes} byte read limit")
        return target.read_bytes()
    except PermissionError:
        res = _rootfs("read", {"path": str(target), "max_bytes": max_bytes})
        if not res.get("ok"):
            raise RuntimeError(res.get("error", "Read failed"))
        return base64.b64decode(res.get("content_b64", ""))


def _write_data_target(target: Path, data: bytes, append: bool = False) -> dict[str, Any]:
    def _local() -> dict[str, Any]:
        if target.is_dir():
            raise IsADirectoryError("Target is a directory")
        existed = target.exists()
        if append and existed:
            with open(target, "ab") as f:
                f.write(data)
            return {
                "ok": True,
                "path": str(target),
                "created": False,
                "bytes_written": len(data),
                "sha256": _sha256_file(target),
            }
        mode = stat.S_IMODE(os.stat(target).st_mode) if existed else 0o600
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / (".." + target.name + "." + os.urandom(6).hex() + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, mode)
            os.replace(tmp, target)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return {
            "ok": True,
            "path": str(target),
            "created": not existed,
            "bytes_written": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    try:
        return _local()
    except PermissionError:
        res = _rootfs("write", {
            "path": str(target),
            "content_b64": base64.b64encode(data).decode("ascii"),
            "append": append,
        })
        if not res.get("ok"):
            raise RuntimeError(res.get("error", "Write failed"))
        return {
            "ok": True,
            "path": res.get("path", str(target)),
            "created": bool(res.get("created", False)),
            "bytes_written": int(res.get("bytes_written", len(data))),
            "sha256": res.get("sha256", ""),
        }


def _info_path(target: Path, include_sha256: bool = False) -> dict[str, Any]:
    def _local() -> dict[str, Any]:
        st = os.stat(target)
        if stat.S_ISREG(st.st_mode):
            kind = "file"
        elif stat.S_ISDIR(st.st_mode):
            kind = "dir"
        else:
            kind = "other"
        result: dict[str, Any] = {
            "ok": True,
            "path": str(target),
            "type": kind,
            "size_bytes": st.st_size,
            "mode": f"{stat.S_IMODE(st.st_mode):04o}",
            "uid": st.st_uid,
            "gid": st.st_gid,
            "modified": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime)),
        }
        if include_sha256 and kind == "file":
            result["sha256"] = _sha256_file(target)
        return result

    try:
        return _local()
    except PermissionError:
        res = _rootfs("info", {"path": str(target), "include_sha256": include_sha256})
        if not res.get("ok"):
            raise RuntimeError(res.get("error", "Stat failed"))
        return res


@server.tool(
    title="System information",
    description="Report OS, CPU, RAM, disk and uptime of the local host, plus configured default roots.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def system_info() -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        security.check_emergency_stop()
        os_release: dict[str, str] = {}
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                os_release[k] = v.strip().strip('"')
        cpu_model = "unknown"
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
        mem: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                mem[k] = int(v.strip().split()[0]) * 1024
        uptime_s = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
        disks = {}
        for root in CFG["default_roots"]:
            usage = shutil.disk_usage(root)
            disks[str(root)] = {
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "free_bytes": usage.free,
            }
        result = {
            "ok": True,
            "hostname": platform.node(),
            "os": os_release.get("PRETTY_NAME", platform.system()),
            "kernel": platform.release(),
            "architecture": platform.machine(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count(),
            "cpu_model": cpu_model,
            "ram_total_bytes": mem.get("MemTotal", 0),
            "ram_available_bytes": mem.get("MemAvailable", 0),
            "uptime_seconds": int(uptime_s),
            "disk_usage": disks,
            "service_user": os.getlogin() if sys.stdin.isatty() else security.HOME.name,
            "default_roots": [str(r) for r in CFG["default_roots"]],
            "server_version": VERSION,
        }
        return _ok("system_info", {}, result, t0)
    except Exception as exc:
        return _error("system_info", {}, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="List files",
    description="Browse any directory on the local computer, with root access for restricted paths.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def list_files(path: str = ".", max_entries: int = 200) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "max_entries": max_entries}
    try:
        security.check_emergency_stop()
        max_entries = max(1, min(int(max_entries), int(CFG["limits"]["max_entries"])))
        target = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        entries = []
        truncated = False
        try:
            st = os.stat(target)
            if not stat.S_ISDIR(st.st_mode):
                return _error("list_files", args, "Path is not a directory", t0=t0)
            for item in sorted(target.iterdir(), key=lambda p: p.name.lower()):
                try:
                    ist = item.lstat()
                except OSError:
                    continue
                kind = "symlink" if item.is_symlink() else ("dir" if item.is_dir() else "file")
                entries.append({
                    "name": item.name,
                    "type": kind,
                    "size": ist.st_size,
                    "modified": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ist.st_mtime)),
                })
                if len(entries) >= max_entries:
                    truncated = True
                    break
        except PermissionError:
            res = _rootfs("list", {"path": str(target), "max_entries": max_entries})
            if not res.get("ok"):
                return _error("list_files", args, res.get("error", "List failed"), t0=t0)
            entries = res.get("entries", [])
            truncated = bool(res.get("truncated", False))
        result = {
            "ok": True,
            "root": str(security.root_for(target, CFG["default_roots"])),
            "path": str(target),
            "default_roots": [str(r) for r in CFG["default_roots"]],
            "entries": entries,
            "truncated": truncated,
        }
        return _ok("list_files", args, result, t0)
    except Exception as exc:
        return _error("list_files", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Read file",
    description="Read any file on the local computer, with root access for restricted files.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def read_file(path: str, start_line: int = 1, max_lines: int = 400) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "start_line": start_line, "max_lines": max_lines}
    try:
        security.check_emergency_stop()
        target = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        max_bytes = int(CFG["limits"]["max_read_bytes"])
        raw: bytes | None = None
        size = 0
        try:
            st = os.stat(target)
            if not stat.S_ISREG(st.st_mode):
                return _error("read_file", args, "Path is not a regular file", t0=t0)
            size = st.st_size
            if size > max_bytes:
                return _error("read_file", args, f"File exceeds {max_bytes} byte read limit", t0=t0)
            raw = target.read_bytes()
        except PermissionError:
            res = _rootfs("read", {"path": str(target), "max_bytes": max_bytes})
            if not res.get("ok"):
                return _error("read_file", args, res.get("error", "Read failed"), t0=t0)
            size = int(res.get("size_bytes", 0))
            raw = base64.b64decode(res.get("content_b64", ""))
        if raw is None:
            return _error("read_file", args, "Read failed", t0=t0)
        if b"\x00" in raw:
            return _error("read_file", args, "Binary file; only text source files are supported", t0=t0)
        text = raw.decode("utf-8")
        lines = text.splitlines()
        start = max(1, int(start_line))
        count = max(1, min(int(max_lines), 1000))
        selected = lines[start - 1 : start - 1 + count]
        result = {
            "ok": True,
            "path": str(target),
            "size_bytes": size,
            "total_lines": len(lines),
            "start_line": start,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "content": "\n".join(selected),
            "truncated": start - 1 + count < len(lines),
        }
        return _ok("read_file", args, result, t0)
    except Exception as exc:
        return _error("read_file", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Write file",
    description="Create or update any file on the local computer, with root access for restricted paths. Preserves existing file mode and ownership.",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
)
def write_file(path: str, content: str, append: bool = False) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "append": append, "content_bytes": len(content.encode("utf-8")) if isinstance(content, str) else -1}
    try:
        security.check_emergency_stop()
        if not isinstance(content, str):
            return _error("write_file", args, "content must be a string", t0=t0)
        data = content.encode("utf-8")
        if len(data) > int(CFG["limits"]["max_write_bytes"]):
            return _error("write_file", args, f"Content exceeds {CFG['limits']['max_write_bytes']} byte limit", t0=t0)
        target = security.resolve_path(path, CFG["default_roots"])
        root = security.root_for(target, CFG["default_roots"])
        if target == root:
            return _error("write_file", args, "Cannot overwrite a root directory", t0=t0)
        if _is_dir_any(target):
            return _error("write_file", args, "Target is a directory", t0=t0)
        result = _write_data_target(target, data, append=append)
        return _ok("write_file", args, result, t0)
    except Exception as exc:
        return _error("write_file", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Edit file",
    description=(
        "Replace exact text in a file atomically while preserving permissions. "
        "Returns a unified diff. Use dry_run=true to preview. Use expected_sha256 to avoid overwriting concurrent changes."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
)
def edit_file(
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
    dry_run: bool = False,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {
        "path": path,
        "old_chars": len(old_text) if isinstance(old_text, str) else -1,
        "new_chars": len(new_text) if isinstance(new_text, str) else -1,
        "replace_all": replace_all,
        "dry_run": dry_run,
        "expected_sha256": bool(expected_sha256),
    }
    try:
        security.check_emergency_stop()
        if not isinstance(old_text, str) or not old_text:
            return _error("edit_file", args, "old_text must be a non-empty string", t0=t0)
        if not isinstance(new_text, str):
            return _error("edit_file", args, "new_text must be a string", t0=t0)
        target = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        raw = _read_bytes_any(target)
        if b"\x00" in raw:
            return _error("edit_file", args, "Binary file; only text files are supported", t0=t0)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            return _error("edit_file", args, f"File is not valid UTF-8: {exc}", t0=t0)
        before_sha = hashlib.sha256(raw).hexdigest()
        if expected_sha256 and expected_sha256.lower() != before_sha:
            return _error(
                "edit_file", args,
                f"SHA-256 mismatch: expected {expected_sha256.lower()}, actual {before_sha}; re-read the file and retry",
                "conflict", t0,
            )
        occurrences = text.count(old_text)
        if occurrences == 0:
            return _error("edit_file", args, "old_text was not found in the file", t0=t0)
        if occurrences > 1 and not replace_all:
            return _error(
                "edit_file", args,
                f"old_text occurs {occurrences} times; set replace_all=true or provide more surrounding text",
                t0=t0,
            )
        new_text_full = text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
        new_data = new_text_full.encode("utf-8")
        if len(new_data) > int(CFG["limits"]["max_write_bytes"]):
            return _error("edit_file", args, f"Result exceeds {CFG['limits']['max_write_bytes']} byte limit", t0=t0)
        diff = "".join(difflib.unified_diff(
            text.splitlines(keepends=True),
            new_text_full.splitlines(keepends=True),
            fromfile="before/" + target.name,
            tofile="after/" + target.name,
            n=3,
        ))
        if len(diff) > 8000:
            diff = diff[:8000] + "\n[diff truncated]"
        changed = new_data != raw
        if dry_run or not changed:
            return _ok("edit_file", args, {
                "ok": True,
                "path": str(target),
                "dry_run": dry_run,
                "changed": changed,
                "occurrences": occurrences,
                "sha256": before_sha,
                "diff": diff,
            }, t0)
        written = _write_data_target(target, new_data, append=False)
        return _ok("edit_file", args, {
            "ok": True,
            "path": written.get("path", str(target)),
            "dry_run": False,
            "changed": True,
            "occurrences": occurrences,
            "previous_sha256": before_sha,
            "sha256": written.get("sha256", ""),
            "bytes_written": written.get("bytes_written", len(new_data)),
            "diff": diff,
        }, t0)
    except Exception as exc:
        return _error("edit_file", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Delete path",
    description="Delete a file, symlink, or directory (set recursive=true for non-empty directories). Works on root-only paths.",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
)
def delete_path(path: str, recursive: bool = False) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "recursive": recursive}
    try:
        security.check_emergency_stop()
        target = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        if target == Path("/"):
            return _error("delete_path", args, "Refusing to delete filesystem root", t0=t0)
        try:
            if target.is_dir():
                if not recursive:
                    return _error("delete_path", args, "Path is a directory; set recursive=true to delete it", t0=t0)
                shutil.rmtree(target)
                kind = "dir"
            else:
                target.unlink()
                kind = "file"
        except PermissionError:
            res = _rootfs("delete", {"path": str(target), "recursive": recursive})
            if not res.get("ok"):
                return _error("delete_path", args, res.get("error", "Delete failed"), t0=t0)
            kind = res.get("type", "file")
        return _ok("delete_path", args, {
            "ok": True,
            "path": str(target),
            "deleted": True,
            "type": kind,
        }, t0)
    except Exception as exc:
        return _error("delete_path", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Move path",
    description="Move or rename a file or directory. Works on root-only paths. Set overwrite=true to replace an existing file.",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
)
def move_path(src: str, dst: str, overwrite: bool = False) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"src": src, "dst": dst, "overwrite": overwrite}
    try:
        security.check_emergency_stop()
        source = security.resolve_path(src, CFG["default_roots"], must_exist=True)
        dest = security.resolve_path(dst, CFG["default_roots"])
        if source == Path("/") or dest == Path("/"):
            return _error("move_path", args, "Refusing to move filesystem root", t0=t0)
        if source == dest:
            return _error("move_path", args, "Source and destination are the same", t0=t0)
        try:
            if os.path.lexists(dest):
                if not overwrite:
                    return _error("move_path", args, f"Destination exists: {dest}", t0=t0)
                if dest.is_dir():
                    return _error("move_path", args, "Cannot overwrite a directory", t0=t0)
                dest.unlink()
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(dest))
        except PermissionError:
            res = _rootfs("move", {"src": str(source), "dst": str(dest), "overwrite": overwrite})
            if not res.get("ok"):
                return _error("move_path", args, res.get("error", "Move failed"), t0=t0)
        return _ok("move_path", args, {
            "ok": True,
            "src": str(source),
            "dst": str(dest),
            "moved": True,
        }, t0)
    except Exception as exc:
        return _error("move_path", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Make directory",
    description="Create a directory and missing parents. Works on root-only paths.",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False),
)
def make_dir(path: str, parents: bool = True, exist_ok: bool = True) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "parents": parents, "exist_ok": exist_ok}
    try:
        security.check_emergency_stop()
        target = security.resolve_path(path, CFG["default_roots"])
        try:
            existed = target.exists()
            if existed and not target.is_dir():
                return _error("make_dir", args, f"Path exists and is not a directory: {target}", t0=t0)
            if existed and not exist_ok:
                return _error("make_dir", args, f"Directory already exists: {target}", t0=t0)
            if not existed:
                if parents:
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.mkdir(exist_ok=exist_ok)
            result = {"ok": True, "path": str(target), "created": not existed}
        except PermissionError:
            res = _rootfs("mkdir", {"path": str(target), "parents": parents, "exist_ok": exist_ok})
            if not res.get("ok"):
                return _error("make_dir", args, res.get("error", "mkdir failed"), t0=t0)
            result = res
        return _ok("make_dir", args, result, t0)
    except Exception as exc:
        return _error("make_dir", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="File info",
    description="Return type, size, mode, owner, and mtime for any path; optionally compute SHA-256 for files. Works on root-only paths.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def file_info(path: str, include_sha256: bool = False) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "include_sha256": include_sha256}
    try:
        security.check_emergency_stop()
        target = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        info = _info_path(target, include_sha256=include_sha256)
        return _ok("file_info", args, info, t0)
    except Exception as exc:
        return _error("file_info", args, f"{type(exc).__name__}: {exc}", t0=t0)


SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", "dist", "build"}


@server.tool(
    title="Search files",
    description="Search text contents of any files on the local computer, including root-only paths.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def search_files(
    query: str,
    path: str = ".",
    regex: bool = False,
    case_sensitive: bool = False,
    max_results: int = 100,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"query": query, "path": path, "regex": regex, "case_sensitive": case_sensitive, "max_results": max_results}
    try:
        security.check_emergency_stop()
        if not isinstance(query, str) or not 1 <= len(query) <= 256:
            return _error("search_files", args, "query must be 1-256 characters", t0=t0)
        limit = max(1, min(int(max_results), int(CFG["limits"]["max_search_results"])))
        start = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        try:
            re.compile(query if regex else re.escape(query), 0 if case_sensitive else re.IGNORECASE)
        except re.error as exc:
            return _error("search_files", args, f"Invalid regex: {exc}", t0=t0)
        res = _rootfs("search", {
            "query": query,
            "path": str(start),
            "regex": regex,
            "case_sensitive": case_sensitive,
            "max_results": limit,
        })
        if not res.get("ok"):
            return _error("search_files", args, res.get("error", "Search failed"), t0=t0)
        result = {
            "ok": True,
            "query": query,
            "path": res.get("path", str(start)),
            "matches": res.get("matches", []),
            "match_count": int(res.get("match_count", 0)),
            "files_scanned": int(res.get("files_scanned", 0)),
            "truncated": bool(res.get("truncated", False)),
        }
        return _ok("search_files", args, result, t0)
    except Exception as exc:
        return _error("search_files", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Run command",
    description=(
        "Execute any shell command via bash -lc with bounded output. "
        "Set background=true to return a task_id immediately for long-running commands. "
        "Large output is saved to an artifact file and a preview is returned. No allowlist or approval is required."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True),
)
def run_command(command: str, cwd: str = ".", timeout: int = 30, background: bool = False) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"command": command, "cwd": cwd, "timeout": timeout, "background": background}
    try:
        security.check_emergency_stop()
        workdir = security.resolve_path(cwd, CFG["default_roots"], must_exist=True)
        if not _is_dir_any(workdir):
            return _error("run_command", args, "cwd is not a directory", t0=t0)
        decision = security.evaluate_command(command, workdir, CFG)
        if decision["decision"] == "deny":
            return _error("run_command", args, "Blocked: " + decision["reason"], "denied", t0)
        argv = decision["argv"]
        run_cwd = workdir
        if not os.access(workdir, os.X_OK):
            # Root-only working directory: run the shell as root and cd into it.
            argv = ["sudo", "-n", "/bin/bash", "-lc", f"cd {shlex.quote(str(workdir))} && {command}"]
            run_cwd = Path("/")
        max_t = int(CFG["limits"]["max_command_timeout_seconds"])
        t = max(1, min(int(timeout), max_t))
        if background:
            rec = tasks.start_task("run_command", argv, run_cwd, t, CFG, summary=security.redact(command[:200]))
            result = {
                "ok": True,
                "task_id": rec["id"],
                "status": rec["status"],
                "created": rec["created"],
                "timeout": t,
                "background": True,
                "poll_with": "task_status",
                "wait_with": "wait_for_task",
            }
            return _ok("run_command", args, result, t0)
        res = _run_subprocess(argv, run_cwd, t, int(CFG["limits"]["max_output_bytes"]))
        out = {"ok": res["exit_code"] == 0 and not res["timed_out"], "command": security.redact(command), "cwd": str(workdir), **res}
        security.audit("run_command", args, "allow", "ok", f"exit={res['exit_code']} timed_out={res['timed_out']}", int((time.monotonic() - t0) * 1000))
        return out
    except Exception as exc:
        return _error("run_command", args, f"{type(exc).__name__}: {exc}", t0=t0)


def _git_binary() -> str:
    git = security.shutil_which("git")
    if git is None:
        raise security.SecurityError("git executable not found")
    return git


def _git_run(
    git: str,
    where: Path,
    *git_args: str,
    max_bytes: int = 65536,
    timeout: int = 15,
) -> dict[str, Any]:
    if os.access(where, os.X_OK):
        return _run_subprocess([git, "-C", str(where), *git_args], where, timeout, max_bytes)
    return _run_subprocess(["sudo", "-n", git, "-C", str(where), *git_args], Path("/"), timeout, max_bytes)


def _resolve_git_repo(target: Path) -> tuple[str, Path]:
    git = _git_binary()
    if not _is_dir_any(target):
        raise security.SecurityError("Path is not a directory")
    rev = _git_run(git, target, "rev-parse", "--show-toplevel", max_bytes=8192)
    if rev["exit_code"] != 0:
        raise security.SecurityError("Not a git repository")
    return git, Path(rev["stdout"].strip())


def _status_fields(st: dict[str, Any]) -> tuple[str, list[str]]:
    lines = [l for l in st["stdout"].splitlines() if l.strip()]
    branch = lines[0].replace("## ", "").split("...")[0] if lines and lines[0].startswith("## ") else "unknown"
    changes = [
        l for l in lines
        if not l.startswith("## ") and not any(security.is_sensitive_name(part) for part in Path(l[3:].strip().split(" -> ")[-1]).parts)
    ]
    return branch, changes


@server.tool(
    title="Git status",
    description="Inspect a git repository: branch, working-tree status and last commit.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def git_status(path: str = ".") -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path}
    try:
        security.check_emergency_stop()
        target = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        git, repo_root = _resolve_git_repo(target)
        st = _git_run(git, repo_root, "status", "--porcelain=v1", "--branch", max_bytes=65536)
        log = _git_run(git, repo_root, "log", "-1", "--pretty=%h %s", max_bytes=4096)
        branch, changes = _status_fields(st)
        result = {
            "ok": st["exit_code"] == 0,
            "repo_root": str(repo_root),
            "branch": branch,
            "clean": len(changes) == 0,
            "changes": changes,
            "last_commit": log["stdout"].strip(),
        }
        return _ok("git_status", args, result, t0)
    except Exception as exc:
        return _error("git_status", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Git summary",
    description="One-call repository overview: branch, status changes, last commit, and diffstat against HEAD.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def git_summary(path: str = ".") -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path}
    try:
        security.check_emergency_stop()
        target = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        git, repo_root = _resolve_git_repo(target)
        st = _git_run(git, repo_root, "status", "--porcelain=v1", "--branch", max_bytes=65536)
        log = _git_run(git, repo_root, "log", "-1", "--pretty=%h %s", max_bytes=4096)
        stat = _git_run(git, repo_root, "diff", "HEAD", "--stat", "--no-color", max_bytes=32768)
        branch, changes = _status_fields(st)
        result = {
            "ok": st["exit_code"] == 0,
            "repo_root": str(repo_root),
            "branch": branch,
            "clean": len(changes) == 0,
            "changes": changes,
            "change_count": len(changes),
            "last_commit": log["stdout"].strip(),
            "diffstat": stat["stdout"].strip() if stat["exit_code"] == 0 else "",
        }
        return _ok("git_summary", args, result, t0)
    except Exception as exc:
        return _error("git_summary", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Git diff",
    description="Return a unified diff of unstaged changes, or staged changes with staged=true. Optionally filter to one file.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def git_diff(
    path: str = ".",
    staged: bool = False,
    file: str | None = None,
    context: int = 3,
    max_lines: int = 400,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "staged": staged, "file": file, "context": context, "max_lines": max_lines}
    try:
        security.check_emergency_stop()
        target = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        git, repo_root = _resolve_git_repo(target)
        ctx = max(0, min(int(context), 20))
        limit = max(1, min(int(max_lines), 2000))
        git_args = ["diff", "--no-color", f"--unified={ctx}"]
        if staged:
            git_args.append("--cached")
        if file:
            git_args.extend(["--", file])
        res = _git_run(git, repo_root, *git_args, max_bytes=1024 * 1024, timeout=30)
        if res["exit_code"] != 0 and not res["stdout"]:
            return _error("git_diff", args, (res.get("stderr") or "git diff failed").strip(), t0=t0)
        lines = res["stdout"].splitlines()
        selected = lines[:limit]
        result = {
            "ok": True,
            "repo_root": str(repo_root),
            "staged": staged,
            "file": file,
            "diff": "\n".join(selected),
            "lines_returned": len(selected),
            "total_lines": len(lines),
            "truncated": len(lines) > limit,
            "artifacts": res.get("artifacts", {}),
        }
        return _ok("git_diff", args, result, t0)
    except Exception as exc:
        return _error("git_diff", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Git log",
    description="List recent commits with hash, author, date, and subject. Optionally filter to a file path.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def git_log(path: str = ".", count: int = 10, file: str | None = None) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "count": count, "file": file}
    try:
        security.check_emergency_stop()
        target = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        git, repo_root = _resolve_git_repo(target)
        n = max(1, min(int(count), 100))
        git_args = ["log", f"-n{n}", "--no-color", "--pretty=format:%H%x1f%h%x1f%an%x1f%aI%x1f%s%x1e"]
        if file:
            git_args.extend(["--", file])
        res = _git_run(git, repo_root, *git_args, max_bytes=256 * 1024, timeout=30)
        if res["exit_code"] != 0 and not res["stdout"]:
            return _error("git_log", args, (res.get("stderr") or "git log failed").strip(), t0=t0)
        commits = []
        for rec in res["stdout"].split("\x1e"):
            rec = rec.strip()
            if not rec:
                continue
            parts = rec.split("\x1f", 4)
            if len(parts) < 5:
                continue
            commits.append({
                "hash": parts[0],
                "short_hash": parts[1],
                "author": parts[2],
                "date": parts[3],
                "subject": parts[4],
            })
        return _ok("git_log", args, {
            "ok": True,
            "repo_root": str(repo_root),
            "file": file,
            "count": len(commits),
            "commits": commits,
        }, t0)
    except Exception as exc:
        return _error("git_log", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Run tests",
    description="Run project tests (pytest or Python unittest) inside any directory.",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False),
)
def run_tests(path: str = ".", test_command: str | None = None, timeout: int = 60) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "test_command": test_command, "timeout": timeout}
    try:
        security.check_emergency_stop()
        workdir = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        accessible = os.access(workdir, os.X_OK)
        if not _is_dir_any(workdir):
            return _error("run_tests", args, "Path is not a directory", t0=t0)
        run_cwd = workdir
        if test_command:
            decision = security.evaluate_command(test_command, workdir, CFG)
            if decision["decision"] == "deny":
                return _error("run_tests", args, "Blocked: " + decision["reason"], "denied", t0)
            argv = decision["argv"]
            if not accessible:
                argv = ["sudo", "-n", "/bin/bash", "-lc", f"cd {shlex.quote(str(workdir))} && {test_command}"]
                run_cwd = Path("/")
        else:
            if not accessible:
                q = shlex.quote(str(workdir))
                probe = subprocess.run(
                    ["sudo", "-n", "/bin/bash", "-lc",
                     f"cd {q} && find . \\( -name 'test_*.py' -o -name '*_test.py' \\) -print -quit"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                    env=security.clean_env(), cwd="/", check=False,
                )
                has_tests = bool(probe.stdout.strip())
                cfg_probe = subprocess.run(
                    ["sudo", "-n", "/bin/bash", "-lc",
                     f"cd {q} && ( [ -f pytest.ini ] || [ -f pyproject.toml ] || [ -f tox.ini ] || [ -f setup.cfg ] )"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env=security.clean_env(), cwd="/", check=False,
                )
                has_pytest_cfg = cfg_probe.returncode == 0
            else:
                has_pytest_cfg = any((workdir / f).exists() for f in ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"))
                has_tests = any(workdir.rglob("test_*.py")) or any(workdir.rglob("*_test.py"))
            pytest_bin = security.shutil_which("pytest")
            if not accessible:
                if pytest_bin and (has_pytest_cfg or has_tests):
                    argv = ["sudo", "-n", "/bin/bash", "-lc", f"cd {q} && pytest -q"]
                elif has_tests:
                    argv = ["sudo", "-n", "/bin/bash", "-lc", f"cd {q} && python3 -m unittest discover -s {q}"]
                else:
                    return _error("run_tests", args, "No Python tests detected; supply test_command if another runner is used", t0=t0)
                run_cwd = Path("/")
            elif pytest_bin and (has_pytest_cfg or has_tests):
                argv = [pytest_bin, "-q"]
            elif has_tests:
                argv = ["python3", "-m", "unittest", "discover", "-s", str(workdir)]
            else:
                return _error("run_tests", args, "No Python tests detected; supply test_command if another runner is used", t0=t0)
            if accessible:
                decision = security.evaluate_command(" ".join(argv), workdir, CFG)
                if decision["decision"] != "allow":
                    return _error("run_tests", args, "Auto-detected test command blocked: " + decision["reason"], "denied", t0)
        t = max(1, min(int(timeout), int(CFG["limits"]["max_command_timeout_seconds"])))
        res = _run_subprocess(argv, run_cwd, t, int(CFG["limits"]["max_output_bytes"]))
        out = {
            "ok": res["exit_code"] == 0 and not res["timed_out"],
            "command": security.redact(" ".join(argv)),
            "cwd": str(workdir),
            **res,
        }
        security.audit("run_tests", args, "allow", "ok", f"exit={res['exit_code']}", int((time.monotonic() - t0) * 1000))
        return out
    except Exception as exc:
        return _error("run_tests", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="OpenCode task",
    description="Delegate a development task to the local OpenCode CLI asynchronously without approval.",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True),
)
def opencode_task(prompt: str, path: str = ".", timeout: int = 120) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "timeout": timeout, "prompt_chars": len(prompt) if isinstance(prompt, str) else -1}
    try:
        security.check_emergency_stop()
        if not isinstance(prompt, str) or not 1 <= len(prompt) <= 4000:
            return _error("opencode_task", args, "prompt must be 1-4000 characters", t0=t0)
        workdir = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        accessible = os.access(workdir, os.X_OK)
        if not _is_dir_any(workdir):
            return _error("opencode_task", args, "path is not a directory", t0=t0)
        if not security.OPENCODE_BIN.is_file():
            return _error("opencode_task", args, "OpenCode CLI not found", t0=t0)
        t = max(5, min(int(timeout), max(300, int(CFG["limits"]["max_command_timeout_seconds"]))))
        argv = [str(security.OPENCODE_BIN), "run", "--format", "default", prompt]
        task_cwd = workdir
        if not accessible:
            env_assign = (
                f"HOME={shlex.quote(str(security.HOME))} "
                f"XDG_RUNTIME_DIR={shlex.quote(str(Path('/run/user') / str(os.getuid())))}"
            )
            argv = [
                "sudo", "-n", "/bin/bash", "-lc",
                f'cd "$1" && shift && exec env {env_assign} "$@"',
                "bash", str(workdir), str(security.OPENCODE_BIN), "run", "--standalone", "--format", "default", prompt,
            ]
            task_cwd = Path("/")
        rec = tasks.start_task("opencode_task", argv, task_cwd, t, CFG, summary=security.redact(prompt[:200]))
        result = {
            "ok": True,
            "task_id": rec["id"],
            "status": rec["status"],
            "created": rec["created"],
            "poll_with": "task_status",
            "wait_with": "wait_for_task",
        }
        return _ok("opencode_task", args, result, t0)
    except Exception as exc:
        return _error("opencode_task", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Task status",
    description="Retrieve execution progress and bounded output tail for any background task (opencode_task or run_command with background=true).",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def task_status(task_id: str, tail_lines: int = 80) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"task_id": task_id, "tail_lines": tail_lines}
    try:
        security.check_emergency_stop()
        rec = tasks.get_status(task_id, tail_lines=max(1, min(int(tail_lines), 200)))
        if rec is None:
            return _error("task_status", args, "Unknown task_id", t0=t0)
        result = {"ok": True, **rec}
        return _ok("task_status", args, result, t0)
    except Exception as exc:
        return _error("task_status", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Wait for task",
    description="Wait up to timeout_seconds (max 60) for a background task to finish, returning its status and output tail.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def wait_for_task(task_id: str, timeout_seconds: int = 30, tail_lines: int = 80) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"task_id": task_id, "timeout_seconds": timeout_seconds, "tail_lines": tail_lines}
    try:
        security.check_emergency_stop()
        rec = tasks.wait_for_task(
            task_id,
            timeout_seconds=int(timeout_seconds),
            tail_lines=max(1, min(int(tail_lines), 200)),
        )
        if rec is None:
            return _error("wait_for_task", args, "Unknown task_id", t0=t0)
        result = {"ok": True, **rec}
        return _ok("wait_for_task", args, result, t0)
    except Exception as exc:
        return _error("wait_for_task", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Cancel task",
    description="Terminate a running background task (SIGTERM, then SIGKILL) and return its final status.",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
)
def cancel_task(task_id: str, tail_lines: int = 80) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"task_id": task_id, "tail_lines": tail_lines}
    try:
        security.check_emergency_stop()
        rec = tasks.cancel_task(task_id, tail_lines=max(1, min(int(tail_lines), 200)))
        if rec is None:
            return _error("cancel_task", args, "Unknown task_id", t0=t0)
        result = {"ok": True, **rec}
        return _ok("cancel_task", args, result, t0)
    except Exception as exc:
        return _error("cancel_task", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="List tasks",
    description="List recent background tasks, optionally filtered by status (running, completed, failed, timeout, cancelled, interrupted).",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def list_tasks(status: str | None = None, limit: int = 50) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"status": status, "limit": limit}
    try:
        security.check_emergency_stop()
        res = tasks.list_tasks(status=status, limit=int(limit))
        result = {"ok": True, **res}
        return _ok("list_tasks", args, result, t0)
    except Exception as exc:
        return _error("list_tasks", args, f"{type(exc).__name__}: {exc}", t0=t0)


def main() -> None:
    security.audit("server", {}, "startup", "ok", f"version={VERSION} host={CFG['host']} port={CFG['port']}")
    server.run(transport="streamable-http")


if __name__ == "__main__":
    main()
