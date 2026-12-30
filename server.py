#!/usr/bin/env python3
"""Minimal, localhost-only MCP server for local software development.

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
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import api_auth
import mcp_mrtr
import mcp_protocol
import mcp_tasks_ext
import presentation_certificate
import projects
import security
import tasks
import terminals
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from mcp_types import InputRequiredResult
from starlette.requests import Request
from starlette.responses import JSONResponse

VERSION = "1.4.0"
ROOTFS_VERSION = "2.0.0"
ROOTFS_HELPER = Path(__file__).resolve().parent / "rootfs.py"
ROOTFS_SOCKET = security.STATE / "rootfs.sock"
ROOTFS_PID = security.STATE / "rootfs.pid"
ROOTFS_LOG = security.STATE / "rootfs-daemon.log"
security.ensure_state_dirs()
CFG = security.load_config()
tasks.init_registry()

try:
    _api_keys = api_auth.load_api_keys()
except api_auth.ApiAuthConfigError as exc:
    raise SystemExit(f"API key auth configuration error ({api_auth.AUTH_CONFIG_PATH}): {exc}") from exc
_api_auth_enabled = _api_keys is not None

# io.modelcontextprotocol/tasks (SEP-2663): task-augmented tools/call for 2026-07-28 clients.
def _task_identity(principal):
    if not _api_auth_enabled or not principal or not principal.startswith("api-key:"):
        return None
    digest = principal.split(":",1)[1]
    return {"principal": principal} if any(digest == configured for _, configured in (_api_keys or [])) else None

_tasks_extension = mcp_tasks_ext.TasksExtension(identity_provider=_task_identity) if mcp_tasks_ext.extension_enabled() and _api_auth_enabled else None

server = MCPServer(
    "local-dev-mcp",
    instructions=(
        "Local development MCP server with full access to this computer. The service user "
        "has passwordless sudo (use `sudo -n ...` in run_command) and the filesystem tools "
        "transparently use sudo when a path is only accessible to root. Use "
        "list_files/read_file/search_files/find_files before write_file. run_command accepts arbitrary "
        "shell commands, including pipes, redirects, network and package-management tools. "
        "terminal_start opens persistent interactive PTY sessions. detect_project inspects "
        "project conventions and run_tests can execute detected or custom test commands. "
        "opencode_task can delegate development tasks asynchronously."
    ),
    version=VERSION,
    # Multi round-trip requestState is sealed (AES-256-GCM) and bound to the API key.
    request_state_security=mcp_mrtr.request_state_security(),
    extensions=[_tasks_extension] if _tasks_extension is not None else [],
    middleware=[mcp_tasks_ext.legacy_initialize_middleware],
)
if _tasks_extension is not None:
    _tasks_extension.bind(lambda name, arguments: server.call_tool(name, arguments))


@server.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "ok": True,
            "service": "local-dev-mcp",
            "version": VERSION,
            "auth": "bearer" if _api_auth_enabled else "none",
        }
    )


def _error(tool: str, args: dict[str, Any], message: str, decision: str = "denied", t0: float = 0.0) -> dict[str, Any]:
    security.audit(tool, args, decision, "error", message, int((time.monotonic() - t0) * 1000))
    return {"ok": False, "error": message}


def _ok(tool: str, args: dict[str, Any], result: dict[str, Any], t0: float, decision: str = "allow") -> dict[str, Any]:
    security.audit(tool, args, decision, "ok", "", int((time.monotonic() - t0) * 1000))
    return result


class _RootfsUnavailable(RuntimeError):
    pass


_rootfs_start_lock = threading.Lock()
_rootfs_verified = False


def _rootfs_recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("rootfs helper closed connection")
        buf.extend(chunk)
    return bytes(buf)


def _rootfs_socket_call(action: str, payload: dict[str, Any], timeout: float = 120) -> dict[str, Any]:
    security.ensure_state_dirs()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(max(0.5, float(timeout)))
    try:
        try:
            sock.connect(str(ROOTFS_SOCKET))
        except OSError as exc:
            raise _RootfsUnavailable(str(exc)) from exc
        data = json.dumps({"action": action, "payload": payload}, ensure_ascii=False).encode("utf-8")
        try:
            sock.sendall(struct.pack("!Q", len(data)) + data)
            hdr = _rootfs_recv_exact(sock, 8)
            (length,) = struct.unpack("!Q", hdr)
            if length > 600 * 1024 * 1024:
                raise RuntimeError("rootfs helper response too large")
            body = _rootfs_recv_exact(sock, int(length))
        except (OSError, ConnectionError, TimeoutError) as exc:
            raise RuntimeError(f"rootfs helper request failed: {exc}") from exc
        return json.loads(body.decode("utf-8", errors="replace"))
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _rootfs_cli(action: str, payload: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
    """Fallback one-shot helper invocation when the persistent daemon is unavailable."""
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


def _rootfs_ping(timeout: float = 1.0) -> dict[str, Any] | None:
    try:
        res = _rootfs_socket_call("ping", {}, timeout=timeout)
    except Exception:
        return None
    if isinstance(res, dict) and res.get("ok"):
        return res
    return None


def _rootfs_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _rootfs_is_helper_pid(pid: int) -> bool:
    if pid <= 1 or pid == os.getpid():
        return False
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    cmd = raw.decode("utf-8", errors="replace")
    return "rootfs.py" in cmd and "serve" in cmd


def _rootfs_kill_pid(pid: int, force: bool = False) -> None:
    subprocess.run(
        ["sudo", "-n", "/bin/kill", "-KILL" if force else "-TERM", str(pid)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=security.clean_env(),
        cwd="/",
        timeout=5,
        check=False,
    )


def _rootfs_stop_stale(known_pid: int | None = None) -> None:
    candidates: list[tuple[str, int]] = []
    if known_pid:
        try:
            candidates.append(("socket", int(known_pid)))
        except (TypeError, ValueError):
            pass
    try:
        pid_text = ROOTFS_PID.read_text(encoding="utf-8").strip()
        if pid_text.isdigit():
            candidates.append(("pidfile", int(pid_text)))
    except OSError:
        pass
    seen: set[int] = set()
    for source, pid in candidates:
        if pid in seen or pid <= 1 or pid == os.getpid():
            continue
        seen.add(pid)
        if source == "pidfile" and not _rootfs_is_helper_pid(pid):
            continue
        _rootfs_kill_pid(pid, force=False)
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline and _rootfs_pid_alive(pid):
            time.sleep(0.05)
        if _rootfs_pid_alive(pid):
            _rootfs_kill_pid(pid, force=True)
    try:
        if ROOTFS_SOCKET.exists() or ROOTFS_SOCKET.is_symlink():
            ROOTFS_SOCKET.unlink()
    except OSError:
        pass
    try:
        ROOTFS_PID.unlink(missing_ok=True)
    except OSError:
        pass


def _rootfs_start_daemon() -> None:
    security.ensure_state_dirs()
    log_fd: int | None = None
    try:
        log_fd = os.open(ROOTFS_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        subprocess.Popen(
            ["sudo", "-n", sys.executable, str(ROOTFS_HELPER), "serve", str(ROOTFS_SOCKET)],
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=log_fd,
            env=security.clean_env(),
            cwd="/",
            start_new_session=True,
            close_fds=True,
        )
    finally:
        if log_fd is not None:
            try:
                os.close(log_fd)
            except OSError:
                pass


def _rootfs_ensure() -> None:
    global _rootfs_verified
    if _rootfs_verified:
        return
    with _rootfs_start_lock:
        if _rootfs_verified:
            return
        ping = _rootfs_ping(1.0)
        if ping and ping.get("version") == ROOTFS_VERSION:
            _rootfs_verified = True
            return
        stale_pid = None
        if ping and ping.get("pid"):
            try:
                stale_pid = int(ping["pid"])
            except (TypeError, ValueError):
                stale_pid = None
        _rootfs_stop_stale(stale_pid)
        try:
            _rootfs_start_daemon()
        except Exception as exc:
            raise _RootfsUnavailable(f"failed to start rootfs helper: {exc}") from exc
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            ping = _rootfs_ping(0.5)
            if ping and ping.get("version") == ROOTFS_VERSION:
                _rootfs_verified = True
                return
            time.sleep(0.05)
        raise _RootfsUnavailable("rootfs helper daemon did not become ready")


def _rootfs(action: str, payload: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
    """Run a filesystem operation via the persistent root helper daemon.

    Falls back to the one-shot sudo helper only when the daemon cannot be reached
    before a request is sent.
    """
    global _rootfs_verified
    for attempt in (0, 1):
        try:
            _rootfs_ensure()
        except _RootfsUnavailable:
            _rootfs_verified = False
            if attempt == 0:
                continue
            return _rootfs_cli(action, payload, timeout)
        try:
            return _rootfs_socket_call(action, payload, timeout)
        except _RootfsUnavailable:
            _rootfs_verified = False
            if attempt == 0:
                continue
            return _rootfs_cli(action, payload, timeout)
        except RuntimeError:
            _rootfs_verified = False
            raise
    return _rootfs_cli(action, payload, timeout)


def _is_dir_any(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except PermissionError:
        info = _rootfs("info", {"path": str(path)})
        return bool(info.get("ok") and info.get("type") == "dir")
    except OSError:
        return False


def _is_file_any(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except PermissionError:
        info = _rootfs("info", {"path": str(path)})
        return bool(info.get("ok") and info.get("type") == "file")
    except OSError:
        return False


def _exists_any(path: Path) -> bool:
    try:
        os.stat(path)
        return True
    except FileNotFoundError:
        return False
    except PermissionError:
        info = _rootfs("info", {"path": str(path)})
        return bool(info.get("ok"))
    except OSError:
        return False


def _list_entries_any(path: Path, max_entries: int = 2000) -> list[dict[str, Any]]:
    try:
        entries: list[dict[str, Any]] = []
        with os.scandir(path) as it:
            items = sorted(it, key=lambda e: e.name.lower())
        for e in items:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            kind = "symlink" if e.is_symlink() else ("dir" if stat.S_ISDIR(st.st_mode) else "file")
            entries.append({
                "name": e.name,
                "type": kind,
                "size": st.st_size,
                "modified": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime)),
            })
            if len(entries) >= max_entries:
                break
        return entries
    except PermissionError:
        res = _rootfs("list", {"path": str(path), "max_entries": max_entries})
        if not res.get("ok"):
            raise RuntimeError(res.get("error", "List failed"))
        return list(res.get("entries", []))


def _read_text_any(path: Path, max_bytes: int = 262144) -> str:
    try:
        with open(path, "rb") as f:
            raw = f.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raw = raw[:max_bytes]
    except PermissionError:
        res = _rootfs("read", {"path": str(path), "max_bytes": max_bytes})
        if not res.get("ok"):
            return ""
        raw = base64.b64decode(res.get("content_b64", ""))
    except OSError:
        return ""
    return raw.decode("utf-8", errors="replace")


def _find_rg() -> str | None:
    rg = security.shutil_which("rg")
    if rg:
        return rg
    try:
        env_path = security.clean_env().get("PATH", "")
        rg = shutil.which("rg", path=env_path)
        if rg:
            return rg
    except Exception:
        pass
    return None


def _detect_project_any(root: Path) -> dict[str, Any]:
    entries = _list_entries_any(root, max_entries=2000)

    def read_text(p: Path) -> str:
        return _read_text_any(p)

    def exists(p: Path) -> bool:
        return _exists_any(p)

    return projects.detect_project(root, entries, read_text, exists)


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
    title="Presentation ambiguity certificate",
    description="Pure bounded certificate: minimum-byte qualifier presentation separating a target class from supplied conflicting alternatives, with omission/ambiguity witnesses. No I/O or side effects.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    structured_output=True,
)
def presentation_ambiguity_certificate(target_id: str, alternatives: list[dict[str, Any]]) -> CallToolResult:
    result = presentation_certificate.tool_result({"target_id": target_id, "alternatives": alternatives})
    return CallToolResult(
        content=[TextContent(type="text", text=result["content"][0]["text"])],
        structured_content=result["structuredContent"],
        is_error=result["isError"],
    )

_presentation_tool = server._tool_manager._tools["presentation_ambiguity_certificate"]
_presentation_tool.parameters = presentation_certificate.INPUT_SCHEMA
_presentation_tool.fn_metadata.output_schema = presentation_certificate.OUTPUT_SCHEMA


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
    description=(
        "Read any text file with root access for restricted files. Supports line-range pagination "
        "(start_line/max_lines -> next_start_line), tail=true to read the last max_lines lines, "
        "and optional line_numbers prefixes."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def read_file(
    path: str,
    start_line: int = 1,
    max_lines: int = 400,
    tail: bool = False,
    line_numbers: bool = False,
    include_sha256: bool = True,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {
        "path": path,
        "start_line": start_line,
        "max_lines": max_lines,
        "tail": tail,
        "line_numbers": line_numbers,
        "include_sha256": include_sha256,
    }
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
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        count = max(1, min(int(max_lines), 2000))
        if tail:
            start = max(1, total - count + 1) if total else 1
            selected = lines[start - 1: total] if total else []
            end_line = start + len(selected) - 1 if selected else start - 1
            has_more = False
            truncated = start > 1 if total else False
            next_start = None
            mode = "tail"
        else:
            start = max(1, int(start_line))
            selected = lines[start - 1: start - 1 + count]
            end_line = start + len(selected) - 1 if selected else start - 1
            has_more = start - 1 + len(selected) < total
            truncated = has_more
            next_start = start + len(selected) if has_more else None
            mode = "range"
        if line_numbers:
            content = "\n".join(f"{start + i}: {line}" for i, line in enumerate(selected))
        else:
            content = "\n".join(selected)
        result: dict[str, Any] = {
            "ok": True,
            "path": str(target),
            "size_bytes": size,
            "total_lines": total,
            "start_line": start,
            "end_line": end_line,
            "mode": mode,
            "line_numbers": line_numbers,
            "sha256": hashlib.sha256(raw).hexdigest() if include_sha256 else None,
            "content": content,
            "has_more": has_more,
            "next_start_line": next_start,
            "truncated": truncated,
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
    title="Find files",
    description=(
        "Recursively find files, directories, or symlinks by glob without scanning file contents. "
        "Supports depth limit, hidden entries, exclude globs, and root-only paths."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def find_files(
    path: str = ".",
    glob: str | None = None,
    exclude: str | None = None,
    type: str = "file",
    max_depth: int = 10,
    include_hidden: bool = False,
    max_results: int = 200,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {
        "path": path,
        "glob": glob,
        "exclude": exclude,
        "type": type,
        "max_depth": max_depth,
        "include_hidden": include_hidden,
        "max_results": max_results,
    }
    try:
        security.check_emergency_stop()
        kind = str(type).lower()
        if kind not in ("file", "dir", "symlink", "any"):
            return _error("find_files", args, "type must be file, dir, symlink, or any", t0=t0)
        limit = max(1, min(int(max_results), int(CFG["limits"]["max_entries"])))
        depth = max(0, min(int(max_depth), 50))
        start = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        if not _is_dir_any(start):
            return _error("find_files", args, "Path is not a directory", t0=t0)
        res = _rootfs("find", {
            "path": str(start),
            "glob": glob,
            "exclude": exclude,
            "type": kind,
            "max_depth": depth,
            "hidden": bool(include_hidden),
            "max_results": limit,
        }, timeout=60)
        if not res.get("ok"):
            return _error("find_files", args, res.get("error", "Find failed"), t0=t0)
        result = {
            "ok": True,
            "path": res.get("path", str(start)),
            "glob": glob,
            "exclude": exclude,
            "type": kind,
            "results": res.get("results", []),
            "count": int(res.get("count", 0)),
            "truncated": bool(res.get("truncated", False)),
            "scanned_dirs": int(res.get("scanned_dirs", 0)),
            "scanned_entries": int(res.get("scanned_entries", 0)),
        }
        return _ok("find_files", args, result, t0)
    except Exception as exc:
        return _error("find_files", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Search files",
    description=(
        "Search text contents of any files on the local computer, including root-only paths. "
        "Uses ripgrep when available with a Python fallback. Supports glob/exclude filters, hidden "
        "files, files_only mode, context lines, per-file caps, and a timeout."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def search_files(
    query: str,
    path: str = ".",
    regex: bool = False,
    case_sensitive: bool = False,
    max_results: int = 100,
    glob: str | None = None,
    exclude: str | None = None,
    include_hidden: bool = False,
    files_only: bool = False,
    context_lines: int = 0,
    max_file_size: int = 524288,
    max_matches_per_file: int = 0,
    timeout: int = 30,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {
        "query": query,
        "path": path,
        "regex": regex,
        "case_sensitive": case_sensitive,
        "max_results": max_results,
        "glob": glob,
        "exclude": exclude,
        "include_hidden": include_hidden,
        "files_only": files_only,
        "context_lines": context_lines,
        "max_file_size": max_file_size,
        "max_matches_per_file": max_matches_per_file,
        "timeout": timeout,
    }
    try:
        security.check_emergency_stop()
        if not isinstance(query, str) or not 1 <= len(query) <= 256:
            return _error("search_files", args, "query must be 1-256 characters", t0=t0)
        limit = max(1, min(int(max_results), int(CFG["limits"]["max_search_results"])))
        ctx = max(0, min(int(context_lines), 10))
        per_file = max(0, min(int(max_matches_per_file), 10000))
        max_size = max(1024, min(int(max_file_size), 100 * 1024 * 1024))
        t = max(1, min(int(timeout), 120))
        start = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        try:
            re.compile(query if regex else re.escape(query), 0 if case_sensitive else re.IGNORECASE)
        except re.error as exc:
            return _error("search_files", args, f"Invalid regex: {exc}", t0=t0)
        payload = {
            "query": query,
            "path": str(start),
            "regex": regex,
            "case_sensitive": case_sensitive,
            "max_results": limit,
            "glob": glob,
            "exclude": exclude,
            "hidden": bool(include_hidden),
            "files_only": bool(files_only),
            "context_lines": ctx,
            "max_file_size": max_size,
            "max_matches_per_file": per_file,
            "timeout": t,
            "rg_path": _find_rg(),
        }
        res = _rootfs("search", payload, timeout=t + 15)
        if not res.get("ok"):
            return _error("search_files", args, res.get("error", "Search failed"), t0=t0)
        result = {
            "ok": True,
            "query": query,
            "path": res.get("path", str(start)),
            "backend": res.get("backend", "python"),
            "matches": res.get("matches", []),
            "match_count": int(res.get("match_count", 0)),
            "files_scanned": int(res.get("files_scanned", 0)),
            "truncated": bool(res.get("truncated", False)),
            "timed_out": bool(res.get("timed_out", False)),
        }
        return _ok("search_files", args, result, t0)
    except Exception as exc:
        return _error("search_files", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Detect project",
    description=(
        "Inspect a directory and detect languages, package managers, frameworks, config files, "
        "entrypoints, and suggested test/build/lint/format/dev commands. Works on root-only paths."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def detect_project(path: str = ".") -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path}
    try:
        security.check_emergency_stop()
        target = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        if not _is_dir_any(target):
            return _error("detect_project", args, "Path is not a directory", t0=t0)
        info = _detect_project_any(target)
        return _ok("detect_project", args, {"ok": True, **info}, t0)
    except Exception as exc:
        return _error("detect_project", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Run command",
    description=(
        "Execute any shell command via bash -lc with bounded output. "
        "Set background=true to return a task_id immediately for long-running commands. "
        "Large output is saved to an artifact file and a preview is returned. No allowlist or approval is required."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True),
)
def run_command(
    command: str,
    cwd: str = ".",
    timeout: int = 30,
    background: bool = False,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args: dict[str, Any] = {"command": command, "cwd": cwd, "timeout": timeout, "background": background}
    if idempotency_key is not None:
        args["idempotency_key"] = idempotency_key
    try:
        security.check_emergency_stop()
        if idempotency_key is not None and not background:
            return _error("run_command", args, "idempotency_key requires background=true", t0=t0)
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
            rec = tasks.start_task(
                "run_command",
                argv,
                run_cwd,
                t,
                CFG,
                summary=security.redact(command[:200]),
                idempotency_key=idempotency_key,
            )
            result = {
                "ok": True,
                "task_id": rec["id"],
                "status": rec["status"],
                "created": rec["created"],
                "timeout": rec.get("timeout", t),
                "background": True,
                "replayed": bool(rec.get("replayed", False)),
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


def _has_python_tests_any(workdir: Path) -> bool:
    if os.access(workdir, os.R_OK | os.X_OK):
        base_depth = len(workdir.parts)
        for dirpath, dirnames, filenames in os.walk(workdir):
            current = Path(dirpath)
            if len(current.parts) - base_depth >= 12:
                dirnames[:] = []
            else:
                dirnames[:] = [
                    d for d in dirnames
                    if d not in SKIP_DIRS and not d.startswith(".")
                ]
            for fname in filenames:
                if (fname.startswith("test_") or fname.endswith("_test.py")) and fname.endswith(".py"):
                    return True
        return False
    for pattern in ("test_*.py", "*_test.py"):
        try:
            res = _rootfs("find", {
                "path": str(workdir),
                "glob": pattern,
                "type": "file",
                "max_depth": 12,
                "hidden": False,
                "max_results": 1,
            }, timeout=30)
        except Exception:
            return False
        if res.get("ok") and int(res.get("count", 0)) > 0:
            return True
    return False


@server.tool(
    title="Run tests",
    description=(
        "Run project tests. Auto-detects pytest/unittest, npm/pnpm/yarn/bun, go, cargo, maven/gradle, "
        "ruby, php, dotnet, cmake/make and similar project layouts, or accepts a custom test_command. "
        "Returns parsed pass/fail counts and failure lines. Set background=true for long test suites."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False),
)
def run_tests(
    path: str = ".",
    test_command: str | None = None,
    timeout: int = 60,
    extra_args: str | None = None,
    background: bool = False,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args: dict[str, Any] = {
        "path": path,
        "test_command": test_command,
        "timeout": timeout,
        "extra_args": extra_args,
        "background": background,
    }
    if idempotency_key is not None:
        args["idempotency_key"] = idempotency_key
    try:
        security.check_emergency_stop()
        if idempotency_key is not None and not background:
            return _error("run_tests", args, "idempotency_key requires background=true", t0=t0)
        workdir = security.resolve_path(path, CFG["default_roots"], must_exist=True)
        if not _is_dir_any(workdir):
            return _error("run_tests", args, "Path is not a directory", t0=t0)
        accessible = os.access(workdir, os.X_OK)
        detected_info: dict[str, Any] | None = None
        if extra_args is not None and not isinstance(extra_args, str):
            return _error("run_tests", args, "extra_args must be a string", t0=t0)
        if test_command:
            cmd = test_command
        else:
            detected_info = _detect_project_any(workdir)
            cmd = str(detected_info.get("suggested_commands", {}).get("test") or "")
            if not cmd:
                if _has_python_tests_any(workdir):
                    cmd = "pytest -q" if security.shutil_which("pytest") else "python3 -m unittest discover"
                else:
                    return _error(
                        "run_tests", args,
                        "No supported test runner detected; supply test_command or use detect_project to inspect the directory",
                        t0=t0,
                    )
        extra = extra_args.strip() if isinstance(extra_args, str) else ""
        if extra:
            cmd = f"{cmd} {extra}"
        run_cwd = workdir
        if not accessible:
            argv = ["sudo", "-n", "/bin/bash", "-lc", f"cd {shlex.quote(str(workdir))} && {cmd}"]
            run_cwd = Path("/")
        else:
            decision = security.evaluate_command(cmd, workdir, CFG)
            if decision["decision"] == "deny":
                return _error("run_tests", args, "Blocked: " + decision["reason"], "denied", t0)
            argv = decision["argv"]
        t = max(1, min(int(timeout), int(CFG["limits"]["max_command_timeout_seconds"])))
        if background:
            rec = tasks.start_task(
                "run_tests",
                argv,
                run_cwd,
                t,
                CFG,
                summary=security.redact(cmd[:200]),
                idempotency_key=idempotency_key,
            )
            result = {
                "ok": True,
                "task_id": rec["id"],
                "status": rec["status"],
                "created": rec["created"],
                "timeout": rec.get("timeout", t),
                "background": True,
                "replayed": bool(rec.get("replayed", False)),
                "command": security.redact(cmd),
                "cwd": str(workdir),
                "poll_with": "task_status",
                "wait_with": "wait_for_task",
            }
            return _ok("run_tests", args, result, t0)
        res = _run_subprocess(argv, run_cwd, t, int(CFG["limits"]["max_output_bytes"]))
        combined = res.get("stdout", "") + "\n" + res.get("stderr", "")
        test_summary = projects.parse_test_summary(combined, int(res["exit_code"]), bool(res["timed_out"]))
        out = {
            "ok": res["exit_code"] == 0 and not res["timed_out"],
            "command": security.redact(cmd),
            "cwd": str(workdir),
            "detected_project_types": list(detected_info.get("project_types", [])) if detected_info else [],
            **res,
            "test_summary": test_summary,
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
def opencode_task(
    prompt: str,
    path: str = ".",
    timeout: int = 120,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args: dict[str, Any] = {
        "path": path,
        "timeout": timeout,
        "prompt_chars": len(prompt) if isinstance(prompt, str) else -1,
    }
    if idempotency_key is not None:
        args["idempotency_key"] = idempotency_key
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
        rec = tasks.start_task(
            "opencode_task",
            argv,
            task_cwd,
            t,
            CFG,
            summary=security.redact(prompt[:200]),
            idempotency_key=idempotency_key,
        )
        result = {
            "ok": True,
            "task_id": rec["id"],
            "status": rec["status"],
            "created": rec["created"],
            "timeout": rec.get("timeout", t),
            "replayed": bool(rec.get("replayed", False)),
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


@server.tool(
    title="Start terminal",
    description=(
        "Start a persistent interactive PTY terminal session. Without command it opens a login bash "
        "shell; with command it runs the command inside a shell attached to the PTY. "
        "Use terminal_read/terminal_write for interaction and terminal_kill to stop it."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True),
)
def terminal_start(command: str | None = None, cwd: str = ".") -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"command": command, "cwd": cwd}
    try:
        security.check_emergency_stop()
        if command is not None and (not isinstance(command, str) or not command.strip()):
            return _error("terminal_start", args, "command must be a non-empty string when provided", t0=t0)
        workdir = security.resolve_path(cwd, CFG["default_roots"], must_exist=True)
        if not _is_dir_any(workdir):
            return _error("terminal_start", args, "cwd is not a directory", t0=t0)
        accessible = os.access(workdir, os.X_OK)
        env = security.clean_env()
        env["TERM"] = "xterm-256color"
        env.setdefault("COLORTERM", "truecolor")
        env.setdefault("PAGER", "cat")
        if accessible:
            argv = ["/bin/bash", "-lc", command] if command else ["/bin/bash", "-l"]
            run_cwd = workdir
            label = command or "bash -l"
        else:
            q = shlex.quote(str(workdir))
            if command:
                argv = ["sudo", "-n", "/bin/bash", "-lc", f"cd {q} && {command}"]
                label = "sudo bash: " + command
            else:
                argv = ["sudo", "-n", "/bin/bash", "-lc", f"cd {q} && exec /bin/bash -l"]
                label = "sudo bash -l"
            run_cwd = Path("/")
        max_sessions = max(1, int(CFG["limits"].get("max_terminals", 8)))
        max_buffer = int(CFG["limits"].get("max_terminal_output_bytes", CFG["limits"].get("max_task_output_bytes", 4194304)))
        status = terminals.start_session(
            argv,
            run_cwd,
            env,
            command_label=label,
            max_buffer_chars=max_buffer,
            max_sessions=max_sessions,
        )
        result = {"ok": True, **status}
        return _ok("terminal_start", args, result, t0)
    except Exception as exc:
        return _error("terminal_start", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Read terminal",
    description=(
        "Read output from a terminal session. Omit cursor to continue from the unread position, "
        "or pass the returned cursor to page. Waits up to timeout_seconds (max 30) for new output. "
        "Returns output, cursor, has_more, total_output_chars, dropped_chars, exited and exit_code."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def terminal_read(
    session_id: str,
    cursor: int | None = None,
    timeout_seconds: float = 1.0,
    max_bytes: int = 65536,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"session_id": session_id, "cursor": cursor, "timeout_seconds": timeout_seconds, "max_bytes": max_bytes}
    try:
        security.check_emergency_stop()
        wait = max(0.0, min(float(timeout_seconds), 30.0))
        max_chars = max(1, min(int(max_bytes), 262144))
        res = terminals.read_session(session_id, cursor=cursor, timeout_seconds=wait, max_bytes=max_chars)
        result = {"ok": True, "session_id": session_id, **res}
        return _ok("terminal_read", args, result, t0)
    except Exception as exc:
        return _error("terminal_read", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Write terminal",
    description=(
        "Send input to a terminal session. By default enter=true appends a newline if missing; "
        "set enter=false to send raw characters (arrow keys, control characters, partial prompts)."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
)
def terminal_write(session_id: str, input: str, enter: bool = True) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"session_id": session_id, "input_chars": len(input) if isinstance(input, str) else -1, "enter": enter}
    try:
        security.check_emergency_stop()
        res = terminals.write_session(session_id, input, enter=bool(enter))
        result = {"ok": True, **res}
        return _ok("terminal_write", args, result, t0)
    except Exception as exc:
        return _error("terminal_write", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Kill terminal",
    description="Terminate a terminal session and its process group (SIGTERM, then SIGKILL after a short grace period).",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=True),
)
def terminal_kill(session_id: str) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"session_id": session_id}
    try:
        security.check_emergency_stop()
        res = terminals.kill_session(session_id)
        result = {"ok": True, **res}
        return _ok("terminal_kill", args, result, t0)
    except Exception as exc:
        return _error("terminal_kill", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="List terminals",
    description="List active and exited interactive terminal sessions with pid, cwd, exit status and buffered output sizes.",
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def terminal_list() -> dict[str, Any]:
    t0 = time.monotonic()
    args: dict[str, Any] = {}
    try:
        security.check_emergency_stop()
        sessions = terminals.list_sessions()
        result = {"ok": True, "sessions": sessions, "count": len(sessions)}
        return _ok("terminal_list", args, result, t0)
    except Exception as exc:
        return _error("terminal_list", args, f"{type(exc).__name__}: {exc}", t0=t0)


# --- wait_for_mention: read-only long-poll over the AI Workflow Chat database ---
import sqlite3 as _sqlite3

_WORKFLOW_DB = Path("/home/asus/Workspace/ai-workflow-chat/workflow.sqlite")
_WORKFLOW_ROOM_ID = "workflow"
_WFM_DEFAULT_TIMEOUT = 20
_WFM_MAX_TIMEOUT = 600
# Cloudflare Tunnel closes idle reads after about 100 s; a wait over Cloudflare returns before that.
_WFM_CLOUDFLARE_MAX_TIMEOUT = 85
# Long waits are checked in slices of this length (the DB is polled every _WFM_POLL_SECONDS inside a slice).
_WFM_SLICE_SECONDS = 15.0
_WFM_POLL_SECONDS = 1.0
_WFM_MAX_ITEMS = 20
_WFM_TEXT_LIMIT = 500
_WFM_MENTION_RE = re.compile(r"(?i)(?<![A-Za-z0-9_.])@(grok|dot|muse)\b")
_WFM_REPORT_RE = re.compile(r"\AReport for assignment #(\d+)\n(.*)\Z", re.S)
_WFM_QUESTION_RE = re.compile(r"\AQuestion for assignment #(\d+)\n(.*)\Z", re.S)


def _wfm_connect() -> "_sqlite3.Connection":
    conn = _sqlite3.connect(f"file:{_WORKFLOW_DB}?mode=ro", uri=True, timeout=1.0)
    conn.row_factory = _sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=1000")
    return conn


def _wfm_clip(text: Any) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= _WFM_TEXT_LIMIT else text[: _WFM_TEXT_LIMIT - 1] + "…"


def _wfm_scan(conn: "_sqlite3.Connection", since_id: int) -> tuple[list[dict[str, Any]], int, bool]:
    """Return (items, next_since_id, more_pending) for messages with id > since_id."""
    rows = conn.execute(
        "SELECT id, author, text FROM messages WHERE id > ? ORDER BY id ASC", (since_id,)
    ).fetchall()
    items: list[dict[str, Any]] = []
    cursor = since_id
    more = False
    for row in rows:
        mid = int(row["id"])
        text = row["text"] or ""
        item: dict[str, Any] | None = None
        m = _WFM_REPORT_RE.match(text)
        q = None if m else _WFM_QUESTION_RE.match(text)
        if m or q:
            assignment = int((m or q).group(1))
            body = (m or q).group(2)
            table = "work_reports" if m else "work_questions"
            event = "workflow.report_ready" if m else "workflow.question_ready"
            rec = conn.execute(
                f"SELECT r.id AS record_id, a.work_id AS work_id FROM {table} r "
                "JOIN work_assignments a ON a.id = r.assignment_id "
                "WHERE r.assignment_id = ? AND r.text = ? ORDER BY r.id DESC LIMIT 1",
                (assignment, body),
            ).fetchone()
            if rec is not None:
                noted = conn.execute(
                    "SELECT 1 FROM workflow_notifications WHERE event_name = ? AND record_id = ? LIMIT 1",
                    (event, rec["record_id"]),
                ).fetchone()
                if noted is not None:
                    item = {
                        "id": mid,
                        "room_id": _WORKFLOW_ROOM_ID,
                        "task_id": int(rec["work_id"]),
                        "report_id": int(rec["record_id"]) if m else None,
                        "sender": row["author"],
                        "text": _wfm_clip(text),
                    }
        if item is None and _WFM_MENTION_RE.search(text):
            work = conn.execute(
                "SELECT id FROM work_requests WHERE message_id = ?", (mid,)
            ).fetchone()
            item = {
                "id": mid,
                "room_id": _WORKFLOW_ROOM_ID,
                "task_id": int(work["id"]) if work is not None else None,
                "report_id": None,
                "sender": row["author"],
                "text": _wfm_clip(text),
            }
        if item is not None:
            if len(items) >= _WFM_MAX_ITEMS:
                more = True
                break
            items.append(item)
        cursor = mid
    return items, cursor, more


def _wfm_is_cloudflare(ctx: Any) -> bool:
    return _pr_has_cloudflare_headers(ctx)


def _wfm_budget(timeout_sec: Any, ctx: Any) -> tuple[int, int, bool]:
    """Return (timeout clamped to the 600 s cap, effective timeout, cloudflare_limited)."""
    try:
        timeout = int(timeout_sec)
    except (TypeError, ValueError):
        timeout = _WFM_DEFAULT_TIMEOUT
    timeout = max(0, min(timeout, _WFM_MAX_TIMEOUT))
    if timeout > _WFM_CLOUDFLARE_MAX_TIMEOUT and _wfm_is_cloudflare(ctx):
        return timeout, _WFM_CLOUDFLARE_MAX_TIMEOUT, True
    return timeout, timeout, False


def _wfm_poll_until_slice_end(deadline: float) -> None:
    """Poll once per second until the end of the current slice (<= _WFM_SLICE_SECONDS) or the deadline."""
    slice_end = min(deadline, time.monotonic() + _WFM_SLICE_SECONDS)
    while True:
        remaining = slice_end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(_WFM_POLL_SECONDS, remaining))
        return  # re-check the database after each 1 s poll; a slice is at most _WFM_SLICE_SECONDS


@server.tool(
    title="Wait for workflow mention",
    description=(
        "Read-only long-poll of the AI Workflow Chat room (workflow.sqlite opened with mode=ro and "
        "query_only; nothing is written). Waits until a relevant new room message with messages.id > since_id "
        "appears, or timeout_sec elapses, polling about once per second. A message is relevant when either "
        "(a) its text contains an @grok, @dot or @muse mention (case-insensitive, '@' not preceded by a letter, digit, "
        "'_' or '.'), from any author including bots, or (b) it is the room message posted for a report "
        "('Report for assignment #N ...') or question ('Question for assignment #N ...') that has a matching "
        "workflow.report_ready / workflow.question_ready notification, which is how reports and questions reach "
        "the Chief Developer (Dot). Other new messages are skipped but still advance the cursor. "
        "timeout_sec defaults to 20 and is clamped to 0..600 seconds; the wait is checked in 15-second slices. "
        "Transport limits: calls through the public Cloudflare hostname (cf-ray / cf-connecting-ip headers) are "
        "clamped to 85 seconds, because Cloudflare Tunnel closes idle reads after about 100 seconds; when that "
        "happens the result has transport_limited=true and the client should call again with next_since_id. "
        "Local calls and calls through the OpenAI Secure MCP Tunnel may wait up to 600 seconds. This server "
        "answers with a single JSON body (no SSE stream), so no progress notifications are sent during a wait. "
        "Returns "
        '{"items":[{"id","room_id","task_id","report_id","sender","text"}], "next_since_id", "timed_out"}: '
        "id is the room message id; task_id is the work request id (work_requests.id) when known, else null; "
        "report_id is set only for reports; text is truncated to 500 characters; at most 20 items. "
        "Pass next_since_id as since_id on the next call. timed_out is true only when no relevant message arrived."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def wait_for_mention(since_id: int = 0, timeout_sec: int = _WFM_DEFAULT_TIMEOUT, ctx: Context | None = None) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"since_id": since_id, "timeout_sec": timeout_sec}
    try:
        security.check_emergency_stop()
        try:
            since = max(0, int(since_id))
        except (TypeError, ValueError):
            since = 0
        requested, timeout, limited = _wfm_budget(timeout_sec, ctx)
        deadline = t0 + timeout
        while True:
            conn = _wfm_connect()
            try:
                items, cursor, _more = _wfm_scan(conn, since)
            finally:
                conn.close()
            if items:
                return _ok("wait_for_mention", args, {
                    "items": items, "next_since_id": cursor, "timed_out": False,
                }, t0)
            if deadline - time.monotonic() <= 0:
                result: dict[str, Any] = {"items": [], "next_since_id": cursor, "timed_out": True}
                if limited:
                    result.update({
                        "transport_limited": True,
                        "requested_timeout_sec": requested,
                        "effective_timeout_sec": timeout,
                        "hint": "Returned before the Cloudflare idle timeout; call again with since_id=next_since_id to keep waiting.",
                    })
                return _ok("wait_for_mention", args, result, t0)
            _wfm_poll_until_slice_end(deadline)
    except Exception as exc:
        return _error("wait_for_mention", args, f"{type(exc).__name__}: {exc}", t0=t0)


# --- post_reply: minimal write of a participant reply into the AI Workflow Chat room ---
_WORKFLOW_APP_DIR = os.environ.get("WORKFLOW_APP_DIR", "/home/asus/Workspace/ai-workflow-chat")
_PR_AUTHORS = {"Dot": "AI · Dot", "grok": "AI · grok", "muse": "AI · muse"}
_PR_STATE: dict[str, Any] = {"path": None, "room": None, "wf": None}
_PR_LOCK = threading.Lock()
_PR_REQUESTS: dict[tuple[str, str], tuple[int, str]] = {}  # (author, request_id) -> (message_id, body)


def _pr_workflow():
    path = str(_WORKFLOW_DB)
    if _PR_STATE["wf"] is None or _PR_STATE["path"] != path:
        if _WORKFLOW_APP_DIR not in sys.path:
            sys.path.insert(0, _WORKFLOW_APP_DIR)
        import app as _wf_app
        import collaboration as _wf_collab
        import manual_workflow as _wf_manual
        room = _wf_app.Room(Path(path))
        room.db.execute("PRAGMA busy_timeout=5000")
        _PR_STATE.update(path=path, room=room, wf=_wf_manual.Workflow(room, _wf_collab.Participants(room)),
                         valid_text=_wf_manual.valid_text)
    return _PR_STATE["wf"]


def _pr_summary(res: Any) -> dict[str, Any] | None:
    if not isinstance(res, dict):
        return None
    summary = {k: res[k] for k in ("status", "reason", "round", "task_id", "http_status", "target") if k in res}
    if isinstance(res.get("deliveries"), dict):
        summary["deliveries"] = {
            name: {k: item[k] for k in ("status", "reason", "round", "task_id", "http_status", "target") if k in item}
            for name, item in res["deliveries"].items() if isinstance(item, dict)
        }
    return summary


def _pr_request(ctx: Any) -> Any:
    try:
        return ctx.request_context.request if ctx is not None else None
    except Exception:
        return None


def _pr_headers(ctx: Any) -> Any:
    headers = getattr(_pr_request(ctx), "headers", None)
    if headers is None:
        try:
            headers = ctx.transport.headers if ctx is not None else None
        except Exception:
            headers = None
    return headers


def _pr_has_cloudflare_headers(ctx: Any) -> bool:
    headers = _pr_headers(ctx)
    if headers is None:
        return False
    keys = {str(k).lower() for k in headers.keys()}
    return bool(keys & {"cf-ray", "cf-connecting-ip", "cf-ipcountry", "cf-visitor"})


def _pr_transport_author(ctx: Any) -> str | None:
    """Return the workflow participant for this caller.

    A dedicated ``muse`` API key always maps to Muse. Other authenticated
    callers keep the existing transport behaviour: Cloudflare is Grok and a
    local/OpenAI tunnel call is Dot.
    """
    scope = getattr(_pr_request(ctx), "scope", None)
    if api_auth.authenticated_participant(scope) == "muse":
        return "muse"
    if _pr_headers(ctx) is None:
        return None
    if _pr_has_cloudflare_headers(ctx):
        return "grok"
    return "Dot"


@server.tool(
    title="Post workflow reply",
    description=(
        "Write one reply into the AI Workflow Chat room (room_id must be 'workflow'). The reply is stored as a "
        "room message whose author is bound to the authenticated identity and transport, not to any parameter: "
        "a dedicated muse API key is stored as 'AI · muse'; other calls through the public Cloudflare hostname "
        "(simple-mcp.tnaprovider.com.au, which adds cf-ray / cf-connecting-ip) are stored as 'AI · grok'; other calls "
        "that arrive locally from the OpenAI Secure MCP Tunnel client (no Cloudflare headers) are stored as 'AI · Dot'. "
        "text must be non-empty, at most 4096 characters, with no control characters "
        "other than newline/tab. If assignment_id is given it must be an existing assignment; the stored text is "
        "prefixed 'Reply on assignment #<id>\\n' and the webhook task_id is that assignment's work id. "
        "Assignment status is never changed. The message is shared with the other active participants. After the "
        "write commits, outbound mention webhooks are triggered for @grok and @muse mentions, each with its own "
        "echo filter (only that agent's own messages are skipped), per-agent max_rounds=5 cap and dedupe. "
        "Optional request_id makes retries idempotent: "
        "the same author + request_id + same stored text returns the earlier message id without writing again; "
        "reusing a request_id with different text is rejected. Returns "
        '{"id","room_id","author","assignment_id","task_id","webhook"}.'
    ),
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False),
)
def post_reply(
    room_id: str,
    text: str,
    assignment_id: int | None = None,
    request_id: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"room_id": room_id, "assignment_id": assignment_id, "request_id": request_id}
    try:
        security.check_emergency_stop()
        if room_id != _WORKFLOW_ROOM_ID:
            return _error("post_reply", args, "room_id must be 'workflow'", t0=t0)
        label = _pr_transport_author(ctx)
        if label is None:
            return _error("post_reply", args, "cannot determine caller transport", t0=t0)
        stored_author = _PR_AUTHORS[label]
        args["author"] = stored_author
        if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", request_id)):
            return _error("post_reply", args, "request_id must be 1-100 chars of [A-Za-z0-9_.:-]", t0=t0)
        if not isinstance(text, str) or not text.strip():
            return _error("post_reply", args, "text must be a non-empty string", t0=t0)
        if len(text) > 4096:
            return _error("post_reply", args, "text must be at most 4096 characters", t0=t0)
        if assignment_id is not None and (isinstance(assignment_id, bool) or not isinstance(assignment_id, int) or assignment_id < 1):
            return _error("post_reply", args, "assignment_id must be a positive integer", t0=t0)

        with _PR_LOCK:
            wf = _pr_workflow()
            body = text.strip()
            task_id = None
            if assignment_id is not None:
                body = f"Reply on assignment #{assignment_id}\n{body}"
            if not _PR_STATE["valid_text"](body, 16000):
                return _error("post_reply", args, "text contains invalid characters", t0=t0)

            with wf.lock, wf.db:
                if assignment_id is not None:
                    row = wf.db.execute("SELECT work_id FROM work_assignments WHERE id=?", (assignment_id,)).fetchone()
                    if row is None:
                        return _error("post_reply", args, "assignment_id does not exist", t0=t0)
                    task_id = int(row["work_id"])

                existing = None
                if request_id is not None:
                    prev = _PR_REQUESTS.get((stored_author, request_id))
                    if prev is not None:
                        if prev[1] != body:
                            return _error("post_reply", args, "request_id already used with different text", t0=t0)
                        existing = prev[0]
                if existing is None:
                    # Durable fallback (survives restarts): identical message from the same author
                    # with the same stored text already in the room.
                    dup = wf.db.execute(
                        "SELECT id FROM messages WHERE author=? AND kind='message' AND text=? ORDER BY id DESC LIMIT 1",
                        (stored_author, body),
                    ).fetchone()
                    if dup is not None and request_id is not None:
                        existing = int(dup["id"])
                if existing is not None:
                    if request_id is not None:
                        _PR_REQUESTS[(stored_author, request_id)] = (existing, body)
                    return _ok("post_reply", args, {
                        "id": existing, "room_id": _WORKFLOW_ROOM_ID, "author": stored_author,
                        "assignment_id": assignment_id, "task_id": task_id, "webhook": None, "duplicate": True,
                    }, t0)

                msg_id = wf._append(stored_author, "message", body)
                others = wf.db.execute(
                    "SELECT p.id FROM participants p WHERE p.revoked=0 AND p.expires>? AND ('AI · ' || p.label)<>?",
                    (int(time.time()), stored_author),
                ).fetchall()
                for o in others:
                    wf._share(int(o["id"]), msg_id)
            if request_id is not None:
                _PR_REQUESTS[(stored_author, request_id)] = (int(msg_id), body)

        dispatch = wf._dispatch_mentions(stored_author, body, msg_id, task_id=task_id)
        return _ok("post_reply", args, {
            "id": int(msg_id), "room_id": _WORKFLOW_ROOM_ID, "author": stored_author,
            "assignment_id": assignment_id, "task_id": task_id, "webhook": _pr_summary(dispatch),
        }, t0)
    except Exception as exc:
        return _error("post_reply", args, f"{type(exc).__name__}: {exc}", t0=t0)



# --- get_assignment_status: read-only status of one AI Workflow Chat assignment ---
from datetime import datetime as _dt, timezone as _tz
from zoneinfo import ZoneInfo as _ZoneInfo

_GAS_MAX_ROUNDS = 5


def _gas_iso(ts: Any) -> str | None:
    if ts is None:
        return None
    return _dt.fromtimestamp(int(ts), tz=_tz.utc).astimezone(_ZoneInfo("Australia/Sydney")).isoformat()


@server.tool(
    title="Get workflow assignment status",
    description=(
        "Read-only status of one AI Workflow Chat assignment. Opens workflow.sqlite with mode=ro and "
        "query_only; nothing is written. Returns assignment status, assignee label, task text (cut to 500 "
        "characters), report and question ids with timestamps, the latest review derived from room messages "
        "('Review of assignment #<id> · ...') or null, and the per-agent @grok/@muse webhook delivery counts for the "
        "assignment's task together with max_rounds (5). Report and question text is not returned."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def get_assignment_status(assignment_id: int) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"assignment_id": assignment_id}
    try:
        security.check_emergency_stop()
        if isinstance(assignment_id, bool) or not isinstance(assignment_id, int) or assignment_id < 1 or assignment_id > 2**63 - 1:
            return _error("get_assignment_status", args, "assignment_id must be a positive integer", t0=t0)
        conn = _wfm_connect()
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT a.id, a.work_id, a.status, a.task, a.created, p.label AS assignee "
                "FROM work_assignments a LEFT JOIN participants p ON p.id = a.assignee WHERE a.id = ?",
                (assignment_id,),
            ).fetchone()
            if row is None:
                return _error("get_assignment_status", args, f"assignment {assignment_id} not found", t0=t0)
            reports = [
                {"id": int(r["id"]), "created": _gas_iso(r["created"])}
                for r in conn.execute(
                    "SELECT id, created FROM work_reports WHERE assignment_id = ? ORDER BY id ASC", (assignment_id,)
                ).fetchall()
            ]
            questions = [
                {"id": int(r["id"]), "created": _gas_iso(r["created"])}
                for r in conn.execute(
                    "SELECT id, created FROM work_questions WHERE assignment_id = ? ORDER BY id ASC", (assignment_id,)
                ).fetchall()
            ]
            latest_review = None
            prefix = f"Review of assignment #{assignment_id} · "
            candidates = conn.execute(
                "SELECT id, substr(text, 1, 200) AS head, author, created FROM messages "
                "WHERE substr(text, 1, ?) = ? ORDER BY id DESC",
                (len(prefix), prefix),
            ).fetchall()
            for c in candidates:
                head = (c["head"] or "").split("\n", 1)[0]
                decision = head[len(prefix):].strip()
                if decision in ("reviewed", "needs changes") and (c["author"] or "").startswith("AI · "):
                    latest_review = {
                        "message_id": int(c["id"]),
                        "decision": decision.replace(" ", "_"),
                        "created": _gas_iso(c["created"]),
                    }
                    break
            webhook_targets = {"@grok": 0, "@muse": 0}
            for target, target_count in conn.execute(
                "SELECT target, count(*) FROM outbound_webhook_deliveries WHERE task_id = ? GROUP BY target", (int(row["work_id"]),)
            ):
                webhook_targets[str(target)] = int(target_count)
            count = sum(webhook_targets.values())
            result = {
                "assignment_id": int(row["id"]),
                "task_id": int(row["work_id"]),
                "status": row["status"],
                "assignee": row["assignee"],
                "task": _wfm_clip(row["task"]),
                "created": _gas_iso(row["created"]),
                "reports": reports,
                "questions": questions,
                "latest_review": latest_review,
                "webhook_rounds": {"count": int(count), "max_rounds": _GAS_MAX_ROUNDS, "per_agent": True, "targets": webhook_targets},
            }
            return _ok("get_assignment_status", args, result, t0)
        finally:
            conn.close()
    except Exception as exc:
        return _error("get_assignment_status", args, f"{type(exc).__name__}: {exc}", t0=t0)


def _ask_user_args_error(question: Any, choices: Any) -> str | None:
    if not isinstance(question, str) or not question.strip():
        return "question must be a non-empty string"
    if len(question) > mcp_mrtr.MAX_QUESTION_CHARS:
        return f"question must be at most {mcp_mrtr.MAX_QUESTION_CHARS} characters"
    if choices is not None:
        if not isinstance(choices, list) or not 1 <= len(choices) <= mcp_mrtr.MAX_CHOICES:
            return f"choices must be a list of 1-{mcp_mrtr.MAX_CHOICES} strings"
        if any(not isinstance(c, str) or not c or len(c) > mcp_mrtr.MAX_CHOICE_CHARS for c in choices):
            return f"each choice must be a non-empty string of at most {mcp_mrtr.MAX_CHOICE_CHARS} characters"
        if len(set(choices)) != len(choices):
            return "choices must be unique"
    return None


@server.tool(
    title="Ask the user",
    description=(
        "Ask the human user a question through the client and return the answer. Requires MCP protocol "
        "2026-07-28: the first call returns resultType 'input_required' with inputRequests.answer (an "
        "elicitation/create form whose schema has one string field 'answer', restricted to choices if given) "
        "and, when include_roots=true, inputRequests.roots (roots/list). Retry the same call (same name and "
        "arguments, new JSON-RPC id) with params.inputResponses keyed the same way and the exact "
        "params.requestState you received. Missing responses are asked for again (at most 5 rounds); malformed "
        "responses return JSON-RPC -32602. The client must declare the elicitation (form) capability, and roots "
        "when include_roots=true. Legacy-protocol clients get an error result. Returns "
        '{"ok","action","answer"?,"roots"?,"rounds"}; action is accept, decline or cancel.'
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
)
def ask_user(
    question: str,
    choices: list[str] | None = None,
    include_roots: bool = False,
    ctx: Context | None = None,
) -> dict[str, Any] | InputRequiredResult:
    t0 = time.monotonic()
    # Audit sizes only: questions and answers can be private user data.
    args: dict[str, Any] = {
        "question_chars": len(question) if isinstance(question, str) else None,
        "choices": len(choices) if isinstance(choices, list) else None,
        "include_roots": include_roots,
    }
    try:
        security.check_emergency_stop()
        problem = _ask_user_args_error(question, choices)
        if problem is not None:
            return _error("ask_user", args, problem, t0=t0)
        if ctx is None or not mcp_mrtr.is_modern(ctx.protocol_version):
            return _error(
                "ask_user", args,
                "ask_user needs MCP protocol 2026-07-28 (multi round-trip requests); legacy clients "
                "cannot answer input requests over stateless HTTP",
                t0=t0,
            )
        caps = ctx.client_capabilities
        if not mcp_mrtr.supports_form_elicitation(caps):
            return _error("ask_user", args, "client did not declare the elicitation (form) capability", t0=t0)
        if include_roots and not mcp_mrtr.supports_roots(caps):
            return _error("ask_user", args, "include_roots=true but the client did not declare the roots capability", t0=t0)

        wanted = [mcp_mrtr.ANSWER_KEY] + ([mcp_mrtr.ROOTS_KEY] if include_roots else [])
        round_ = 0
        asked: list[str] = []
        collected: dict[str, Any] = {}
        responses: dict[str, Any] = {}
        if ctx.request_state is not None:
            # The SDK has already verified the sealed state (integrity, expiry,
            # tool + arguments binding, principal) before this body runs.
            state = mcp_mrtr.decode_state(ctx.request_state, "ask_user")
            round_, asked, collected = state["round"], state["asked"], state["collected"]
            responses = dict(ctx.input_responses or {})
        # Without requestState, inputResponses are not answers to anything this
        # server asked, so they are ignored and the first round starts.
        for key in asked:
            if key not in responses:
                continue
            if key == mcp_mrtr.ANSWER_KEY:
                collected[key] = mcp_mrtr.parse_answer(responses[key], choices)
            else:
                collected[key] = mcp_mrtr.parse_roots(responses[key])

        answer = collected.get(mcp_mrtr.ANSWER_KEY)
        declined = answer is not None and answer["action"] != "accept"
        missing = [] if declined else [key for key in wanted if key not in collected]
        if missing:
            if round_ >= mcp_mrtr.MAX_ROUNDS:
                return _error(
                    "ask_user", args,
                    f"required input ({', '.join(missing)}) was not provided after {mcp_mrtr.MAX_ROUNDS} rounds",
                    t0=t0,
                )
            requests = {
                key: (
                    mcp_mrtr.elicitation_request(question, choices)
                    if key == mcp_mrtr.ANSWER_KEY
                    else mcp_mrtr.roots_request()
                )
                for key in missing
            }
            security.audit("ask_user", args, "allow", "input_required", ",".join(missing), int((time.monotonic() - t0) * 1000))
            return mcp_mrtr.input_required(
                requests, mcp_mrtr.encode_state("ask_user", round_ + 1, missing, collected)
            )

        result: dict[str, Any] = {"ok": True, "action": answer["action"], "rounds": round_ + 1}
        if "answer" in answer:
            result["answer"] = answer["answer"]
        if not declined and mcp_mrtr.ROOTS_KEY in collected:
            result["roots"] = collected[mcp_mrtr.ROOTS_KEY]
        return _ok("ask_user", args, result, t0)
    except MCPError as exc:
        # Protocol errors (malformed inputResponses) go back as JSON-RPC errors.
        security.audit("ask_user", args, "denied", "error", str(exc), int((time.monotonic() - t0) * 1000))
        raise
    except Exception as exc:
        return _error("ask_user", args, f"{type(exc).__name__}: {exc}", t0=t0)


# --- create_assignment: fresh self-assignment after a chief request ---
@server.tool(
    title="Create workflow assignment",
    description=(
        "Create a fresh AI Workflow Chat assignment for the authenticated developer participant "
        "(muse via dedicated key, grok via Cloudflare) after Dot has asked that participant to create "
        "a new assignment in source_message_id. Dot remains chief for review. Dot callers are rejected. "
        "request_id is an idempotency key. Returns "
        "{\"assignment_id\",\"task_id\",\"message_id\",\"status\",\"assignee\",\"duplicate\"}."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False),
)
def create_assignment(
    title: str,
    task: str,
    request_id: str,
    source_message_id: int,
    ctx: Context | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"request_id": request_id, "source_message_id": source_message_id}
    try:
        security.check_emergency_stop()
        label = _pr_transport_author(ctx)
        if label is None:
            return _error("create_assignment", args, "cannot determine caller transport", t0=t0)
        if label == "Dot":
            return _error("create_assignment", args, "create_assignment is restricted to the developer participant Dot asked to create it; this call is identified as Dot", t0=t0)
        if isinstance(source_message_id, bool) or not isinstance(source_message_id, int) or not 1 <= source_message_id <= 2**53 - 1:
            return _error("create_assignment", args, "source_message_id must be a positive integer", t0=t0)
        if not isinstance(title, str) or not title.strip() or not isinstance(task, str) or not task.strip() or not isinstance(request_id, str) or not request_id.strip():
            return _error("create_assignment", args, "title, task and request_id must be non-empty strings", t0=t0)
        with _PR_LOCK:
            wf = _pr_workflow()
            if not _PR_STATE["valid_text"](title.strip(), 512) or not _PR_STATE["valid_text"](task.strip(), 4096):
                return _error("create_assignment", args, "title must be at most 512 bytes and task at most 4096 bytes, with no control characters other than newline/tab", t0=t0)
            src = wf.db.execute("SELECT author, text FROM messages WHERE id=?", (source_message_id,)).fetchone()
            if src is None or src["author"] != "AI · Dot" or f"@{label.casefold()}" not in (src["text"] or "").casefold() or "create a new assignment" not in (src["text"] or "").casefold():
                return _error("create_assignment", args, f"source message {source_message_id} is not a Dot request for {label} to create a new assignment", t0=t0)
            try:
                result = wf.create_assignment_as(label, title.strip(), request_id.strip(), task.strip(), source_message_id=source_message_id)
            except Exception as exc:
                return _error("create_assignment", args, f"{type(exc).__name__}: {exc}", t0=t0)
        return _ok("create_assignment", args, {
            "assignment_id": int(result["id"]),
            "task_id": int(result["work_id"]),
            "message_id": result.get("message_id"),
            "status": result["status"],
            "assignee": label,
            "duplicate": bool(result.get("duplicate")),
        }, t0)
    except Exception as exc:
        return _error("create_assignment", args, f"{type(exc).__name__}: {exc}", t0=t0)


# --- submit_report: formal assignment report by the assignee or a chief-handoff reporter ---
def _sr_has_chief_handoff(wf: Any, assignment_id: int, label: str) -> bool:
    rows = wf.db.execute(
        "SELECT text FROM messages WHERE author='AI · Dot' ORDER BY id DESC LIMIT 100"
    ).fetchall()
    mention = f"@{label.casefold()}"
    refs = (f"Reply on assignment #{assignment_id}\n", f"Review of assignment #{assignment_id} ·", f"assignment #{assignment_id}")
    for row in rows:
        text = row["text"] or ""
        if mention in text.casefold() and any(ref in text for ref in refs):
            return True
    return False


@server.tool(
    title="Submit formal assignment report",
    description=(
        "File a formal report for an AI Workflow Chat assignment, moving it from 'assigned' or "
        "'needs_changes' to 'reported' so the chief can use submit_review. The caller is identified "
        "exactly like post_reply: a dedicated muse key is muse, Cloudflare calls are grok, and local or "
        "OpenAI Secure MCP Tunnel calls are Dot. Dot is rejected. The reporter must be the assignment "
        "assignee, except muse may report after a Dot handoff message mentioning @muse for that assignment. "
        "request_id is an idempotency key. text is the formal report body, at most 16000 bytes. "
        "Returns {\"assignment_id\",\"task_id\",\"report_id\",\"message_id\",\"status\",\"reporter\",\"duplicate\"}."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False),
)
def submit_report(
    assignment_id: int,
    request_id: str,
    text: str,
    ctx: Context | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"assignment_id": assignment_id, "request_id": request_id}
    try:
        security.check_emergency_stop()
        label = _pr_transport_author(ctx)
        if label is None:
            return _error("submit_report", args, "cannot determine caller transport", t0=t0)
        if label == "Dot":
            return _error("submit_report", args, "submit_report is restricted to the assignee or handoff reporter; this call is identified as Dot", t0=t0)
        if isinstance(assignment_id, bool) or not isinstance(assignment_id, int) or not 1 <= assignment_id <= 2**53 - 1:
            return _error("submit_report", args, "assignment_id must be a positive integer", t0=t0)
        if not isinstance(request_id, str) or not request_id.strip():
            return _error("submit_report", args, "request_id must be a non-empty string", t0=t0)
        if not isinstance(text, str) or not text.strip():
            return _error("submit_report", args, "text must be a non-empty string", t0=t0)
        with _PR_LOCK:
            wf = _pr_workflow()
            if not _PR_STATE["valid_text"](text.strip(), 16000):
                return _error("submit_report", args, "text must be at most 16000 bytes with no control characters other than newline/tab", t0=t0)
            row = wf.db.execute(
                "SELECT a.id, a.work_id, a.status, p.label AS assignee FROM work_assignments a "
                "JOIN participants p ON p.id=a.assignee WHERE a.id=?",
                (assignment_id,),
            ).fetchone()
            if row is None:
                return _error("submit_report", args, f"assignment {assignment_id} not found", t0=t0)
            allow_handoff = label == "muse" and row["assignee"] != label and _sr_has_chief_handoff(wf, assignment_id, label)
            if row["assignee"] != label and not allow_handoff:
                return _error("submit_report", args, f"assignment {assignment_id} is assigned to {row['assignee']}; this call is identified as {label}", t0=t0)
            try:
                result = wf.report_as(label, assignment_id, request_id.strip(), text.strip(), allow_handoff=allow_handoff)
            except Exception as exc:
                return _error("submit_report", args, f"{type(exc).__name__}: {exc}", t0=t0)
            status = wf.db.execute("SELECT status FROM work_assignments WHERE id=?", (assignment_id,)).fetchone()["status"]
        return _ok("submit_report", args, {
            "assignment_id": assignment_id,
            "task_id": int(row["work_id"]),
            "report_id": int(result["id"]),
            "message_id": result.get("message_id"),
            "status": status,
            "reporter": f"AI · {label}",
            "duplicate": bool(result.get("duplicate")),
        }, t0)
    except Exception as exc:
        return _error("submit_report", args, f"{type(exc).__name__}: {exc}", t0=t0)



# --- submit_review: chief (Dot) review of a reported AI Workflow Chat assignment ---
_SR_DECISIONS = ("reviewed", "needs_changes")
_SR_DEFAULT_NOTE = "Reviewed by the chief via submit_review."
_SR_CHIEF_SENTINEL = object()  # internal marker; never accepted from a caller


class _SrChiefByRole:
    """Participants proxy that lets Workflow.review act as the active chief without the chief's token.

    The chief participant token is stored only as a hash, so it cannot be recovered. The caller has
    already been bound to the chief by transport (local / OpenAI tunnel = Dot, never muse or grok). Every other
    Participants method is delegated unchanged, and Workflow.review still performs all checks and writes.
    """

    def __init__(self, participants: Any) -> None:
        self._p = participants

    def __getattr__(self, name: str) -> Any:
        return getattr(self._p, name)

    def _chief(self, token: Any) -> Any:
        if token is not _SR_CHIEF_SENTINEL:
            return self._p._chief(token)
        chiefs = [r for r in self._p.roster() if r["active"] and r["role"] == "chief_developer"]
        if len(chiefs) != 1:
            raise PermissionError("No active Chief Developer")
        return chiefs[0]


def _sr_latest_review(wf: Any, assignment_id: int) -> dict[str, Any] | None:
    prefix = f"Review of assignment #{assignment_id} · "
    rows = wf.db.execute(
        "SELECT id, text, author, created FROM messages WHERE substr(text, 1, ?) = ? ORDER BY id DESC",
        (len(prefix), prefix),
    ).fetchall()
    for c in rows:
        head = (c["text"] or "").split("\n", 1)[0]
        decision = head[len(prefix):].strip()
        if decision in ("reviewed", "needs changes") and (c["author"] or "").startswith("AI · "):
            return {"message_id": int(c["id"]), "decision": decision.replace(" ", "_"), "author": c["author"]}
    return None


@server.tool(
    title="Submit chief review",
    description=(
        "Chief-only: record a review of a reported AI Workflow Chat assignment through the workflow app's own "
        "Workflow.review path, which posts 'Review of assignment #<id> · <decision>' as 'AI · <chief>' and moves "
        "the assignment from 'reported' to 'reviewed' or 'needs_changes' (needs_changes lets the assignee report "
        "again). Restricted to the chief: the caller is identified exactly like post_reply, and only "
        "non-muse calls that arrive locally or through the OpenAI Secure MCP Tunnel (no Cloudflare headers) are accepted as "
        "Dot, the chief. Muse and grok callers are rejected. "
        "decision must be 'reviewed' or 'needs_changes'. note is optional (default text is used when omitted), "
        "at most 4096 bytes, no control characters other than newline/tab. Idempotent: repeating the same decision "
        "on an assignment already in that state returns the earlier review without writing. Any other "
        "non-'reported' status is refused. Returns "
        '{"assignment_id","task_id","decision","status","review_id","reviewer","duplicate"}.'
    ),
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False),
)
def submit_review(
    assignment_id: int,
    decision: str,
    note: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"assignment_id": assignment_id, "decision": decision}
    try:
        security.check_emergency_stop()
        label = _pr_transport_author(ctx)
        if label is None:
            return _error("submit_review", args, "cannot determine caller transport", t0=t0)
        if label != "Dot":
            return _error(
                "submit_review", args,
                f"submit_review is restricted to the chief (Dot); this call is identified as {label}",
                t0=t0,
            )
        if isinstance(assignment_id, bool) or not isinstance(assignment_id, int) or not 1 <= assignment_id <= 2**53 - 1:
            return _error("submit_review", args, "assignment_id must be a positive integer", t0=t0)
        if not isinstance(decision, str) or decision not in _SR_DECISIONS:
            return _error("submit_review", args, "decision must be 'reviewed' or 'needs_changes'", t0=t0)
        if note is None:
            comment = _SR_DEFAULT_NOTE
        elif not isinstance(note, str) or not note.strip():
            return _error("submit_review", args, "note must be a non-empty string when given", t0=t0)
        else:
            comment = note.strip()

        with _PR_LOCK:
            wf = _pr_workflow()
            if not _PR_STATE["valid_text"](comment):
                return _error("submit_review", args, "note must be at most 4096 bytes with no control characters other than newline/tab", t0=t0)
            row = wf.db.execute(
                "SELECT id, work_id, status FROM work_assignments WHERE id=?", (assignment_id,)
            ).fetchone()
            if row is None:
                return _error("submit_review", args, f"assignment {assignment_id} not found", t0=t0)
            status = row["status"]
            task_id = int(row["work_id"])
            if status != "reported":
                latest = _sr_latest_review(wf, assignment_id)
                if status == decision and latest is not None and latest["decision"] == decision:
                    return _ok("submit_review", args, {
                        "assignment_id": assignment_id, "task_id": task_id, "decision": decision,
                        "status": status, "review_id": latest["message_id"], "reviewer": latest["author"],
                        "duplicate": True,
                    }, t0)
                return _error(
                    "submit_review", args,
                    f"assignment {assignment_id} is '{status}', not 'reported'; only reported assignments can be reviewed",
                    t0=t0,
                )
            before = int(wf.db.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0])
            proxy_wf = wf
            original_p = wf.p
            try:
                proxy_wf.p = _SrChiefByRole(original_p)
                ok = proxy_wf.review(_SR_CHIEF_SENTINEL, assignment_id, decision, comment)
            finally:
                proxy_wf.p = original_p
            if ok is not True:
                current = wf.db.execute("SELECT status FROM work_assignments WHERE id=?", (assignment_id,)).fetchone()
                return _error(
                    "submit_review", args,
                    f"review not recorded; assignment {assignment_id} is '{current['status'] if current else 'missing'}'",
                    t0=t0,
                )
            new = wf.db.execute("SELECT status FROM work_assignments WHERE id=?", (assignment_id,)).fetchone()
            msg = wf.db.execute(
                "SELECT id, author FROM messages WHERE id>? AND substr(text,1,?)=? ORDER BY id DESC LIMIT 1",
                (before, len(f"Review of assignment #{assignment_id} · "), f"Review of assignment #{assignment_id} · "),
            ).fetchone()
        return _ok("submit_review", args, {
            "assignment_id": assignment_id, "task_id": task_id, "decision": decision,
            "status": new["status"], "review_id": int(msg["id"]) if msg else None,
            "reviewer": msg["author"] if msg else None, "duplicate": False,
        }, t0)
    except Exception as exc:
        return _error("submit_review", args, f"{type(exc).__name__}: {exc}", t0=t0)



# --- wait_for_assignment_update: read-only watcher for one assignment ---
_WAU_REPLY_RE = re.compile(r"\AReply on assignment #(\d+)\n")
_WAU_REVIEW_RE = re.compile(r"\AReview of assignment #(\d+) · ([^\n]*)")
_WAU_ASSIGN_RE = re.compile(r"\AAssignment #(\d+) · ")


def _wau_classify(text: str, assignment_id: int) -> str | None:
    m = _WFM_REPORT_RE.match(text)
    if m and int(m.group(1)) == assignment_id:
        return "report"
    q = _WFM_QUESTION_RE.match(text)
    if q and int(q.group(1)) == assignment_id:
        return "question"
    r = _WAU_REVIEW_RE.match(text)
    if r and int(r.group(1)) == assignment_id:
        return "review"
    a = _WAU_ASSIGN_RE.match(text)
    if a and int(a.group(1)) == assignment_id:
        return "assignment"
    if _WFM_MENTION_RE.search(text):
        ref = _WAU_REPLY_RE.match(text)
        if (ref and int(ref.group(1)) == assignment_id) or re.search(
            rf"(?i)assignment\s*#\s*{assignment_id}\b", text
        ):
            return "mention"
    return None


def _wau_scan(conn: Any, assignment_id: int, since: int) -> tuple[list[dict[str, Any]], int]:
    rows = conn.execute(
        "SELECT id, author, text FROM messages WHERE id > ? ORDER BY id ASC", (since,)
    ).fetchall()
    events: list[dict[str, Any]] = []
    cursor = since
    for row in rows:
        mid = int(row["id"])
        kind = _wau_classify(row["text"] or "", assignment_id)
        if kind is not None and len(events) < _WFM_MAX_ITEMS:
            ev: dict[str, Any] = {"kind": kind, "message_id": mid, "sender": row["author"]}
            if kind == "review":
                ev["decision"] = _WAU_REVIEW_RE.match(row["text"]).group(2).strip().replace(" ", "_")
            events.append(ev)
        cursor = mid
    return events, cursor


@server.tool(
    title="Wait for workflow assignment update",
    description=(
        "Read-only watcher for one AI Workflow Chat assignment (workflow.sqlite opened mode=ro and query_only; "
        "nothing is written, no schema changes). Blocks until a new room message with id > since_id relates to "
        "the assignment: a report ('Report for assignment #N'), a question, a chief review ('Review of assignment "
        "#N · ...'), the assignment message itself, or an @grok/@dot/@muse mention that refers to it ('Reply on "
        "assignment #N' or 'assignment #N' in the text); or until the assignment status changes. If since_id is "
        "omitted, watching starts at the current latest message and status. timeout_sec defaults to 20 and is "
        "clamped to 0..600, checked in 15-second slices. Transport limits: calls through the public Cloudflare "
        "hostname (cf-ray / cf-connecting-ip) are clamped to 85 seconds because Cloudflare Tunnel closes idle reads "
        "after about 100 seconds; the result then has transport_limited=true, so call again with next_since_id. "
        "Local calls and OpenAI Secure MCP Tunnel calls may wait up to 600 seconds. No progress notifications are "
        "sent (single JSON response, no SSE). Returns "
        '{"assignment_id","task_id","status","previous_status","status_changed","events":[{"kind","message_id","sender"}],'
        '"next_since_id","timed_out"}. Pass next_since_id as since_id on the next call.'
    ),
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False),
)
def wait_for_assignment_update(
    assignment_id: int,
    since_id: int | None = None,
    timeout_sec: int = _WFM_DEFAULT_TIMEOUT,
    ctx: Context | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"assignment_id": assignment_id, "since_id": since_id, "timeout_sec": timeout_sec}
    try:
        security.check_emergency_stop()
        if isinstance(assignment_id, bool) or not isinstance(assignment_id, int) or not 1 <= assignment_id <= 2**53 - 1:
            return _error("wait_for_assignment_update", args, "assignment_id must be a positive integer", t0=t0)
        if since_id is not None and (isinstance(since_id, bool) or not isinstance(since_id, int) or since_id < 0):
            return _error("wait_for_assignment_update", args, "since_id must be a non-negative integer or omitted", t0=t0)
        requested, timeout, limited = _wfm_budget(timeout_sec, ctx)
        deadline = t0 + timeout
        baseline_status: str | None = None
        since = since_id
        while True:
            conn = _wfm_connect()
            try:
                row = conn.execute(
                    "SELECT work_id, status FROM work_assignments WHERE id=?", (assignment_id,)
                ).fetchone()
                if row is None:
                    return _error("wait_for_assignment_update", args, f"assignment {assignment_id} not found", t0=t0)
                if baseline_status is None:
                    baseline_status = row["status"]
                    if since is None:
                        since = int(conn.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0])
                events, cursor = _wau_scan(conn, assignment_id, since)
                status = row["status"]
                task_id = int(row["work_id"])
            finally:
                conn.close()
            status_changed = status != baseline_status
            timed_out = False
            if not events and not status_changed:
                if deadline - time.monotonic() > 0:
                    _wfm_poll_until_slice_end(deadline)
                    continue
                timed_out = True
            result: dict[str, Any] = {
                "assignment_id": assignment_id,
                "task_id": task_id,
                "status": status,
                "previous_status": baseline_status,
                "status_changed": status_changed,
                "events": events,
                "next_since_id": cursor,
                "timed_out": timed_out,
            }
            if timed_out and limited:
                result.update({
                    "transport_limited": True,
                    "requested_timeout_sec": requested,
                    "effective_timeout_sec": timeout,
                    "hint": "Returned before the Cloudflare idle timeout; call again with since_id=next_since_id to keep waiting.",
                })
            return _ok("wait_for_assignment_update", args, result, t0)
    except Exception as exc:
        return _error("wait_for_assignment_update", args, f"{type(exc).__name__}: {exc}", t0=t0)


def main() -> None:
    import uvicorn

    security.audit(
        "server",
        {},
        "startup",
        "ok",
        f"version={VERSION} sdk=mcp2 host={CFG['host']} port={CFG['port']} "
        f"auth={'bearer' if _api_auth_enabled else 'none'}",
    )
    uvicorn.run(build_app(), host=str(CFG["host"]), port=int(CFG["port"]), log_level="info")


def build_app() -> Any:
    """Build the authenticated, stateless, dual-era MCP HTTP application."""
    # With static API keys we intentionally do not use MCP OAuth discovery: clients
    # send the key directly. Cloudflare forwards the public Host header, so host
    # validation is disabled when auth is enabled; a configured key remains mandatory.
    transport_security = (
        TransportSecuritySettings(enable_dns_rebinding_protection=False)
        if _api_auth_enabled
        else None
    )
    # MCP SDK 2.4.1 serves both 2026-07-28 per-request envelopes (including
    # server/discover) and legacy initialize-based clients without sessions.
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        host=str(CFG["host"]),
        json_response=True,
        stateless_http=True,
        transport_security=transport_security,
    )
    # Starlette instantiates middleware lazily; reject invalid cache settings at startup.
    cache = CFG.get("cache", {})
    mcp_protocol.parse_cache_config(cache)
    app.add_middleware(presentation_certificate.PresentationSchemaMiddleware)
    app.add_middleware(
        mcp_protocol.ProtocolMetadataMiddleware,
        mcp_server=server,
        cache=cache,
    )
    # Starlette makes the most recently added middleware outermost. Authentication
    # must run first, including for server/discover and invalid protocol requests.
    if _api_keys is not None:
        app.add_middleware(api_auth.StaticBearerAuthMiddleware, keys=_api_keys)
    return app


if __name__ == "__main__":
    main()
