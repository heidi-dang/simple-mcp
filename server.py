#!/usr/bin/env python3
"""Minimal, localhost-only FastMCP server for local software development.

Bound strictly to 127.0.0.1. All filesystem and command access is confined to
explicitly approved workspace directories and governed by security.py.
"""

from __future__ import annotations

import base64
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
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import security
import tasks
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

VERSION = "1.0.0"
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


def _run_subprocess(argv: list[str], cwd: Path, timeout: int, max_bytes: int) -> dict[str, Any]:
    fd, _ = None, None
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=security.clean_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        shell=False,
    )
    timed_out = False
    t0 = time.monotonic()
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = proc.communicate(timeout=5)
    duration_ms = int((time.monotonic() - t0) * 1000)
    stdout, trunc_out = security.bounded_output(out, max_bytes)
    stderr, trunc_err = security.bounded_output(err, max_bytes)
    return {
        "exit_code": -9 if timed_out else proc.returncode,
        "timed_out": timed_out,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": trunc_out or trunc_err,
        "duration_ms": duration_ms,
    }


@server.tool(
    title="System information",
    description="Report OS, CPU, RAM, disk and uptime of the local host, plus approved workspace roots.",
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
        target = security.resolve_approved_path(path, CFG["default_roots"], must_exist=True)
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
        target = security.resolve_approved_path(path, CFG["default_roots"], must_exist=True)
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
    description="Create or update any file on the local computer, with root access for restricted paths.",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False),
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
        target = security.resolve_approved_path(path, CFG["default_roots"])
        root = security.root_for(target, CFG["default_roots"])
        if target == root:
            return _error("write_file", args, "Cannot overwrite a root directory", t0=t0)
        existed = False
        try:
            if target.is_dir():
                return _error("write_file", args, "Target is a directory", t0=t0)
            existed = target.exists()
            target.parent.mkdir(parents=True, exist_ok=True)
            target = security.resolve_approved_path(path, CFG["default_roots"])
            if append and existed:
                with open(target, "ab") as f:
                    f.write(data)
                os.chmod(target, 0o600)
                written = len(data)
                final = target.read_bytes()
            else:
                tmp = target.parent / (".." + target.name + "." + os.urandom(6).hex() + ".tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, target)
                written = len(data)
                final = data
            result = {
                "ok": True,
                "path": str(target),
                "created": not existed,
                "bytes_written": written,
                "sha256": hashlib.sha256(final).hexdigest(),
            }
        except PermissionError:
            res = _rootfs("write", {
                "path": str(target),
                "content_b64": base64.b64encode(data).decode("ascii"),
                "append": append,
            })
            if not res.get("ok"):
                return _error("write_file", args, res.get("error", "Write failed"), t0=t0)
            result = {
                "ok": True,
                "path": res.get("path", str(target)),
                "created": bool(res.get("created", not existed)),
                "bytes_written": int(res.get("bytes_written", len(data))),
                "sha256": res.get("sha256", ""),
            }
        return _ok("write_file", args, result, t0)
    except Exception as exc:
        return _error("write_file", args, f"{type(exc).__name__}: {exc}", t0=t0)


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
        start = security.resolve_approved_path(path, CFG["default_roots"], must_exist=True)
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
    description="Execute any shell command with timeout and bounded output. No allowlist or approval is required.",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True, destructiveHint=True),
)
def run_command(command: str, cwd: str = ".", timeout: int = 30) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"command": command, "cwd": cwd, "timeout": timeout}
    try:
        security.check_emergency_stop()
        workdir = security.resolve_approved_path(cwd, CFG["default_roots"], must_exist=True)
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
        res = _run_subprocess(argv, run_cwd, t, int(CFG["limits"]["max_output_bytes"]))
        out = {"ok": res["exit_code"] == 0 and not res["timed_out"], "command": security.redact(command), "cwd": str(workdir), **res}
        security.audit("run_command", args, "allow", "ok", f"exit={res['exit_code']} timed_out={res['timed_out']}", int((time.monotonic() - t0) * 1000))
        return out
    except Exception as exc:
        return _error("run_command", args, f"{type(exc).__name__}: {exc}", t0=t0)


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
        target = security.resolve_approved_path(path, CFG["default_roots"], must_exist=True)
        if not _is_dir_any(target):
            return _error("git_status", args, "Path is not a directory", t0=t0)
        git = security.shutil_which("git")
        if git is None:
            return _error("git_status", args, "git executable not found", t0=t0)

        def _git(where: Path, *git_args: str, max_bytes: int = 16384) -> dict[str, Any]:
            if os.access(where, os.X_OK):
                return _run_subprocess([git, "-C", str(where), *git_args], where, 10, max_bytes)
            return _run_subprocess(["sudo", "-n", git, "-C", str(where), *git_args], Path("/"), 10, max_bytes)

        rev = _git(target, "rev-parse", "--show-toplevel", max_bytes=8192)
        if rev["exit_code"] != 0:
            return _error("git_status", args, "Not a git repository", t0=t0)
        repo_root = Path(rev["stdout"].strip())
        st = _git(repo_root, "status", "--porcelain=v1", "--branch")
        log = _git(repo_root, "log", "-1", "--pretty=%h %s", max_bytes=4096)
        lines = [l for l in st["stdout"].splitlines() if l.strip()]
        branch = lines[0].replace("## ", "").split("...")[0] if lines and lines[0].startswith("## ") else "unknown"
        changes = [
            l for l in lines
            if not l.startswith("## ") and not any(security.is_sensitive_name(part) for part in Path(l[3:].strip().split(" -> ")[-1]).parts)
        ]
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
    title="Run tests",
    description="Run project tests (pytest or Python unittest) inside any directory.",
    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False, destructiveHint=False),
)
def run_tests(path: str = ".", test_command: str | None = None, timeout: int = 60) -> dict[str, Any]:
    t0 = time.monotonic()
    args = {"path": path, "test_command": test_command, "timeout": timeout}
    try:
        security.check_emergency_stop()
        workdir = security.resolve_approved_path(path, CFG["default_roots"], must_exist=True)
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
        workdir = security.resolve_approved_path(path, CFG["default_roots"], must_exist=True)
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
        result = {"ok": True, "task_id": rec["id"], "status": rec["status"], "created": rec["created"], "poll_with": "task_status"}
        return _ok("opencode_task", args, result, t0)
    except Exception as exc:
        return _error("opencode_task", args, f"{type(exc).__name__}: {exc}", t0=t0)


@server.tool(
    title="Task status",
    description="Retrieve execution progress and output for a background task created by opencode_task.",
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


def main() -> None:
    security.audit("server", {}, "startup", "ok", f"version={VERSION} host={CFG['host']} port={CFG['port']}")
    server.run(transport="streamable-http")


if __name__ == "__main__":
    main()
