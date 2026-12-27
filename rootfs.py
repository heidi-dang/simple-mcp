#!/usr/bin/env python3
"""Privileged filesystem helper used by the local MCP server for root-only paths.

Two modes are supported:
  * Persistent daemon: `sudo -n <venv-python> rootfs.py serve <socket-path>`
  * One-shot CLI:     `sudo -n <venv-python> rootfs.py <action>` (JSON payload on stdin)
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOTFS_VERSION = "2.0.0"

SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", "dist", "build",
}
SKIP_ROOTS = {"/proc", "/sys", "/dev", "/run"}
MAX_SCAN_FILES = 50000
MAX_RG_OUTPUT_LINES = 500000
MAX_REQUEST_BYTES = 512 * 1024 * 1024


def _mtime(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def action_list(payload: dict) -> dict:
    path = str(payload["path"])
    max_entries = int(payload.get("max_entries", 200))
    entries = []
    with os.scandir(path) as it:
        items = sorted(it, key=lambda e: e.name.lower())
    for e in items:
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue
        if e.is_symlink():
            kind = "symlink"
        elif stat.S_ISDIR(st.st_mode):
            kind = "dir"
        else:
            kind = "file"
        entries.append({
            "name": e.name,
            "type": kind,
            "size": st.st_size,
            "modified": _mtime(st.st_mtime),
        })
        if len(entries) >= max_entries:
            break
    return {
        "ok": True,
        "path": str(Path(path).resolve(strict=False)),
        "entries": entries,
        "truncated": len(entries) >= max_entries,
    }


def action_read(payload: dict) -> dict:
    path = str(payload["path"])
    max_bytes = int(payload.get("max_bytes", 104857600))
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        return {"ok": False, "error": "Path is not a regular file"}
    if st.st_size > max_bytes:
        return {"ok": False, "error": f"File exceeds {max_bytes} byte read limit"}
    try:
        raw = Path(path).read_bytes()
    except PermissionError as exc:
        return {"ok": False, "error": f"PermissionError: {exc}"}
    return {
        "ok": True,
        "path": str(Path(path).resolve(strict=False)),
        "size_bytes": len(raw),
        "content_b64": base64.b64encode(raw).decode("ascii"),
    }


def action_write(payload: dict) -> dict:
    path = str(payload["path"])
    append = bool(payload.get("append", False))
    data = base64.b64decode(payload.get("content_b64", ""))
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_dir():
        return {"ok": False, "error": "Target is a directory"}

    existed = False
    mode = 0o600
    try:
        st = os.stat(target)
        existed = True
        mode = stat.S_IMODE(st.st_mode)
        uid, gid = st.st_uid, st.st_gid
    except FileNotFoundError:
        st = os.stat(target.parent)
        uid, gid = st.st_uid, st.st_gid

    if append and existed:
        with open(target, "ab") as f:
            f.write(data)
        os.chown(target, uid, gid)
        digest = _sha256_path(target)
    else:
        tmp = target.parent / (".." + target.name + "." + os.urandom(6).hex() + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chown(tmp, uid, gid)
            os.chmod(tmp, mode)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        digest = hashlib.sha256(data).hexdigest()

    return {
        "ok": True,
        "path": str(target.resolve(strict=False)),
        "created": not existed,
        "bytes_written": len(data),
        "sha256": digest,
    }


def _matches_globs(rel_path: str, name: str, glob: str | None, exclude: str | None) -> bool:
    if glob:
        g = glob.strip()
        if g:
            if "/" in g:
                candidates = [g]
                if g.startswith("**/"):
                    candidates.append(g[3:])
                if not any(fnmatch.fnmatch(rel_path, pat) for pat in candidates):
                    return False
            elif not fnmatch.fnmatch(name, g):
                return False
    if exclude:
        for pat in (p.strip() for p in exclude.split(",")):
            if not pat:
                continue
            if "/" in pat:
                candidates = [pat]
                if pat.startswith("**/"):
                    candidates.append(pat[3:])
                if any(fnmatch.fnmatch(rel_path, c) for c in candidates):
                    return False
            elif fnmatch.fnmatch(name, pat):
                return False
    return True


def _search_python(payload: dict, pattern: re.Pattern[str]) -> dict:
    start = Path(str(payload["path"])).resolve(strict=False)
    limit = int(payload.get("max_results", 100))
    glob = payload.get("glob")
    exclude = payload.get("exclude")
    hidden = bool(payload.get("hidden", False))
    files_only = bool(payload.get("files_only", False))
    context_lines = max(0, min(int(payload.get("context_lines", 0)), 10))
    max_file_size = int(payload.get("max_file_size", 512 * 1024))
    max_matches_per_file = int(payload.get("max_matches_per_file", 0))
    timeout = float(payload.get("timeout", 30))
    deadline = time.monotonic() + max(0.1, timeout)

    matches: list[dict] = []
    scanned = 0
    truncated = False
    timed_out = False

    for dirpath, dirnames, filenames in os.walk(start, followlinks=False):
        if time.monotonic() > deadline:
            timed_out = True
            truncated = True
            break
        cur = Path(dirpath)
        if str(cur) in SKIP_ROOTS:
            dirnames[:] = []
            continue
        keep_dirs = []
        for d in sorted(dirnames):
            if d in SKIP_DIRS:
                continue
            if not hidden and d.startswith("."):
                continue
            keep_dirs.append(d)
        dirnames[:] = keep_dirs
        for fname in sorted(filenames):
            if time.monotonic() > deadline:
                timed_out = True
                truncated = True
                break
            if not hidden and fname.startswith("."):
                continue
            fpath = cur / fname
            try:
                if fpath.is_symlink():
                    continue
                st = fpath.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = os.path.relpath(fpath, start)
            if not _matches_globs(rel, fname, glob, exclude):
                continue
            scanned += 1
            if scanned > MAX_SCAN_FILES:
                truncated = True
                break
            if st.st_size > max_file_size:
                continue
            try:
                raw = fpath.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines()
            per_file = 0
            for idx, line in enumerate(lines, start=1):
                if pattern.search(line):
                    if files_only:
                        matches.append({
                            "path": str(fpath),
                            "relative_path": rel,
                            "files_only": True,
                        })
                        if len(matches) >= limit:
                            truncated = True
                        break
                    entry: dict = {
                        "path": str(fpath),
                        "relative_path": rel,
                        "line": idx,
                        "text": line[:400],
                    }
                    if context_lines > 0:
                        lo = max(1, idx - context_lines)
                        hi = min(len(lines), idx + context_lines)
                        entry["context"] = [
                            {"line": ln, "text": lines[ln - 1][:400]}
                            for ln in range(lo, hi + 1)
                            if ln != idx
                        ]
                    matches.append(entry)
                    per_file += 1
                    if max_matches_per_file > 0 and per_file >= max_matches_per_file:
                        break
                    if len(matches) >= limit:
                        truncated = True
                        break
            if truncated or len(matches) >= limit:
                truncated = True
                break
        if truncated or len(matches) >= limit:
            truncated = True
            break

    return {
        "ok": True,
        "path": str(start),
        "matches": matches,
        "match_count": len(matches),
        "files_scanned": scanned,
        "truncated": truncated or len(matches) >= limit,
        "timed_out": timed_out,
        "backend": "python",
    }


def _search_ripgrep(rg_path: str, payload: dict) -> dict:
    start = Path(str(payload["path"])).resolve(strict=False)
    query = str(payload["query"])
    regex = bool(payload.get("regex", False))
    case_sensitive = bool(payload.get("case_sensitive", False))
    limit = int(payload.get("max_results", 100))
    glob = payload.get("glob")
    exclude = payload.get("exclude")
    hidden = bool(payload.get("hidden", False))
    files_only = bool(payload.get("files_only", False))
    context_lines = max(0, min(int(payload.get("context_lines", 0)), 10))
    max_file_size = int(payload.get("max_file_size", 512 * 1024))
    max_matches_per_file = int(payload.get("max_matches_per_file", 0))
    timeout = max(0.1, float(payload.get("timeout", 30)))

    cmd = [rg_path, "--no-config", "--no-ignore", "--no-messages", "--color", "never"]
    if files_only:
        cmd.append("--files-with-matches")
    else:
        cmd.extend(["--json", "--line-number", "--column"])
    cmd.append("--ignore-case" if not case_sensitive else "--case-sensitive")
    if not regex:
        cmd.append("--fixed-strings")
    if hidden:
        cmd.append("--hidden")
    if glob:
        cmd.extend(["--glob", str(glob)])
    for d in sorted(SKIP_DIRS):
        cmd.extend(["--glob", f"!**/{d}/**"])
    if exclude:
        for pat in (p.strip() for p in str(exclude).split(",")):
            if pat:
                cmd.extend(["--glob", "!" + pat])
    if max_file_size > 0:
        cmd.extend(["--max-filesize", str(max_file_size)])
    if max_matches_per_file > 0 and not files_only:
        cmd.extend(["--max-count", str(max_matches_per_file)])
    if context_lines > 0 and not files_only:
        cmd.extend(["--context", str(context_lines)])
    cmd.extend(["--", query, str(start)])

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    assert proc.stdout is not None and proc.stderr is not None
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    sel.register(proc.stderr, selectors.EVENT_READ, "err")
    out_buf = b""
    err_buf = b""
    matches: list[dict] = []
    context_map: dict[str, dict[int, str]] = {}
    seen_paths: set[str] = set()
    timeout_hit = False
    stop = False

    def handle_line(raw: bytes) -> None:
        nonlocal stop
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if files_only:
            if line:
                matches.append({"path": line, "files_only": True})
                if len(matches) >= limit:
                    stop = True
            return
        try:
            obj = json.loads(line)
        except ValueError:
            return
        typ = obj.get("type")
        data = obj.get("data") or {}
        path_obj = data.get("path") or {}
        path_text = path_obj.get("text") if isinstance(path_obj, dict) else None
        if typ == "begin":
            if path_text:
                seen_paths.add(path_text)
            return
        if typ == "context":
            if path_text and context_lines > 0:
                lines_obj = data.get("lines") or {}
                text = lines_obj.get("text", "") if isinstance(lines_obj, dict) else ""
                ln = data.get("line_number")
                if ln is not None:
                    context_map.setdefault(path_text, {})[int(ln)] = str(text).rstrip("\r\n")[:400]
            return
        if typ != "match":
            return
        if path_text:
            seen_paths.add(path_text)
        line_number = int(data.get("line_number") or 0)
        lines_obj = data.get("lines") or {}
        text = lines_obj.get("text", "") if isinstance(lines_obj, dict) else ""
        text = str(text).rstrip("\r\n")
        if len(text) > 400:
            text = text[:400]
        column = 1
        subs = data.get("submatches")
        if isinstance(subs, list) and subs and isinstance(subs[0], dict):
            try:
                column = int(subs[0].get("start", 0)) + 1
            except (TypeError, ValueError):
                column = 1
        matches.append({
            "path": path_text or str(start),
            "line": line_number,
            "column": column,
            "text": text,
        })
        if len(matches) >= limit:
            stop = True

    deadline = time.monotonic() + timeout
    try:
        while not stop and sel.get_map():
            now = time.monotonic()
            if now >= deadline:
                timeout_hit = True
                break
            wait = min(0.2, max(0.01, deadline - now))
            events = sel.select(wait)
            if not events:
                if proc.poll() is not None:
                    # Allow a short drain for buffered pipe data, then finish.
                    more = sel.select(0.05)
                    if not more:
                        break
                continue
            for key, _mask in events:
                try:
                    chunk = os.read(key.fd, 65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    try:
                        sel.unregister(key.fileobj)
                    except Exception:
                        pass
                    continue
                if key.data == "err":
                    err_buf = (err_buf + chunk)[-8192:]
                    continue
                out_buf += chunk
                while b"\n" in out_buf:
                    line, out_buf = out_buf.split(b"\n", 1)
                    handle_line(line)
                    if stop:
                        break
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        try:
            sel.close()
        except Exception:
            pass
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:
                pass

    if out_buf and not stop:
        for line in out_buf.splitlines():
            handle_line(line)
            if stop:
                break

    rc = proc.returncode
    stderr_text = err_buf.decode("utf-8", errors="replace").strip()
    if rc not in (0, 1, -15, -9, None) and not matches and not timeout_hit:
        return {"ok": False, "error": stderr_text or f"ripgrep exited with code {rc}", "backend": "ripgrep"}

    if context_lines > 0 and not files_only:
        for m in matches:
            ctx = context_map.get(m.get("path", ""), {})
            if not ctx:
                continue
            ln = int(m.get("line", 0))
            m["context"] = [
                {"line": n, "text": ctx[n]}
                for n in range(max(1, ln - context_lines), ln + context_lines + 1)
                if n != ln and n in ctx
            ]

    return {
        "ok": True,
        "path": str(start),
        "matches": matches,
        "match_count": len(matches),
        "files_scanned": len(seen_paths) if not files_only else len(matches),
        "truncated": bool(stop or timeout_hit or len(matches) >= limit),
        "timed_out": timeout_hit,
        "backend": "ripgrep",
    }


def action_search(payload: dict) -> dict:
    query = str(payload["query"])
    start = Path(str(payload["path"]))
    regex = bool(payload.get("regex", False))
    case_sensitive = bool(payload.get("case_sensitive", False))
    try:
        pattern = re.compile(
            query if regex else re.escape(query),
            0 if case_sensitive else re.IGNORECASE,
        )
    except re.error as exc:
        return {"ok": False, "error": f"Invalid regex: {exc}"}

    rg_path = payload.get("rg_path")
    if not rg_path:
        rg_path = shutil.which("rg")
    if not rg_path:
        for cand in ("/usr/bin/rg", "/usr/local/bin/rg"):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                rg_path = cand
                break
    if isinstance(rg_path, str) and os.path.isfile(rg_path) and os.access(rg_path, os.X_OK):
        try:
            res = _search_ripgrep(rg_path, payload)
            if res.get("ok") or res.get("timed_out"):
                return res
        except Exception:
            pass
    return _search_python(payload, pattern)


def action_find(payload: dict) -> dict:
    start = Path(str(payload["path"])).resolve(strict=False)
    glob = payload.get("glob")
    exclude = payload.get("exclude")
    kind_wanted = str(payload.get("type") or "file").lower()
    if kind_wanted not in ("file", "dir", "symlink", "any"):
        return {"ok": False, "error": "type must be file, dir, symlink, or any"}
    max_depth = max(0, min(int(payload.get("max_depth", 10)), 50))
    hidden = bool(payload.get("hidden", False))
    limit = max(1, int(payload.get("max_results", 200)))
    follow_symlinks = bool(payload.get("follow_symlinks", False))

    results: list[dict] = []
    scanned_dirs = 0
    scanned_entries = 0
    truncated = False

    def walk(directory: Path, depth: int) -> None:
        nonlocal scanned_dirs, scanned_entries, truncated
        if truncated or depth >= max_depth:
            return
        if str(directory) in SKIP_ROOTS:
            return
        try:
            with os.scandir(directory) as it:
                items = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            return
        scanned_dirs += 1
        for e in items:
            if len(results) >= limit:
                truncated = True
                return
            if not hidden and e.name.startswith("."):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            scanned_entries += 1
            if e.is_symlink():
                kind = "symlink"
            elif stat.S_ISDIR(st.st_mode):
                kind = "dir"
            else:
                kind = "file"
            if kind == "dir" and e.name in SKIP_DIRS:
                continue
            entry_depth = depth + 1
            if entry_depth > max_depth:
                continue
            rel = os.path.relpath(e.path, start)
            name_ok = _matches_globs(rel, e.name, glob, exclude)
            kind_ok = kind_wanted == "any" or kind == kind_wanted
            if name_ok and kind_ok:
                results.append({
                    "path": e.path,
                    "relative_path": rel,
                    "name": e.name,
                    "type": kind,
                    "size": st.st_size,
                    "modified": _mtime(st.st_mtime),
                })
                if len(results) >= limit:
                    truncated = True
                    return
            if kind == "dir" and entry_depth < max_depth:
                if e.is_symlink() and not follow_symlinks:
                    continue
                walk(Path(e.path), entry_depth)
                if truncated:
                    return

    walk(start, 0)
    return {
        "ok": True,
        "path": str(start),
        "results": results,
        "count": len(results),
        "truncated": truncated or len(results) >= limit,
        "scanned_dirs": scanned_dirs,
        "scanned_entries": scanned_entries,
    }


def action_info(payload: dict) -> dict:
    path = Path(str(payload["path"]))
    include_sha = bool(payload.get("include_sha256", False))
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {"ok": False, "error": f"Path does not exist: {path}"}
    if stat.S_ISREG(st.st_mode):
        kind = "file"
    elif stat.S_ISDIR(st.st_mode):
        kind = "dir"
    elif stat.S_ISLNK(st.st_mode):
        kind = "symlink"
    else:
        kind = "other"
    result = {
        "ok": True,
        "path": str(path.resolve(strict=False)),
        "type": kind,
        "size_bytes": st.st_size,
        "mode": f"{stat.S_IMODE(st.st_mode):04o}",
        "uid": st.st_uid,
        "gid": st.st_gid,
        "modified": _mtime(st.st_mtime),
    }
    if include_sha and kind == "file":
        try:
            result["sha256"] = _sha256_path(path)
        except OSError as exc:
            result["sha256_error"] = f"{type(exc).__name__}: {exc}"
    return result


def action_delete(payload: dict) -> dict:
    path = Path(str(payload["path"]))
    recursive = bool(payload.get("recursive", False))
    resolved = path.resolve(strict=False)
    if resolved == Path("/"):
        return {"ok": False, "error": "Refusing to delete filesystem root"}
    if not os.path.lexists(path):
        return {"ok": False, "error": f"Path does not exist: {path}"}
    is_dir = os.path.isdir(path) and not os.path.islink(path)
    if is_dir and not recursive:
        return {"ok": False, "error": "Path is a directory; set recursive=true to delete it"}
    if is_dir:
        shutil.rmtree(path)
        kind = "dir"
    else:
        os.unlink(path)
        kind = "file"
    return {"ok": True, "path": str(resolved), "deleted": True, "type": kind}


def action_move(payload: dict) -> dict:
    src = Path(str(payload["src"]))
    dst = Path(str(payload["dst"]))
    overwrite = bool(payload.get("overwrite", False))
    src_resolved = src.resolve(strict=False)
    dst_resolved = dst.resolve(strict=False)
    if src_resolved == Path("/") or dst_resolved == Path("/"):
        return {"ok": False, "error": "Refusing to move filesystem root"}
    if not os.path.lexists(src):
        return {"ok": False, "error": f"Source does not exist: {src}"}
    if src_resolved == dst_resolved:
        return {"ok": False, "error": "Source and destination are the same"}
    if os.path.lexists(dst):
        if not overwrite:
            return {"ok": False, "error": f"Destination exists: {dst}"}
        if os.path.isdir(dst) and not os.path.islink(dst):
            return {"ok": False, "error": "Cannot overwrite a directory"}
        os.unlink(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return {"ok": True, "src": str(src_resolved), "dst": str(dst_resolved), "moved": True}


def action_mkdir(payload: dict) -> dict:
    path = Path(str(payload["path"]))
    parents = bool(payload.get("parents", True))
    exist_ok = bool(payload.get("exist_ok", True))
    existed = path.exists()
    if existed and not path.is_dir():
        return {"ok": False, "error": f"Path exists and is not a directory: {path}"}
    if existed and not exist_ok:
        return {"ok": False, "error": f"Directory already exists: {path}"}
    if not existed:
        if parents:
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.mkdir(exist_ok=exist_ok)
    return {"ok": True, "path": str(path.resolve(strict=False)), "created": not existed}


ACTIONS = {
    "list": action_list,
    "read": action_read,
    "write": action_write,
    "search": action_search,
    "find": action_find,
    "info": action_info,
    "delete": action_delete,
    "move": action_move,
    "mkdir": action_mkdir,
}


def dispatch(action: str, payload: dict) -> dict:
    if action == "ping":
        return {
            "ok": True,
            "version": ROOTFS_VERSION,
            "pid": os.getpid(),
            "uid": os.geteuid(),
            "actions": sorted(ACTIONS),
        }
    fn = ACTIONS.get(action)
    if fn is None:
        return {"ok": False, "error": f"Unknown action: {action}"}
    try:
        return fn(payload)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _recv_exact(conn: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _recv_message(conn: socket.socket) -> Any:
    hdr = _recv_exact(conn, 8)
    if hdr is None:
        return None
    (length,) = struct.unpack("!Q", hdr)
    if length > MAX_REQUEST_BYTES:
        raise ValueError("Request too large")
    body = _recv_exact(conn, length)
    if body is None:
        return None
    return json.loads(body.decode("utf-8"))


def _send_message(conn: socket.socket, obj: Any) -> None:
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    conn.sendall(struct.pack("!Q", len(data)) + data)


def _peer_allowed(conn: socket.socket, allowed_uid: int) -> bool:
    if not hasattr(socket, "SO_PEERCRED"):
        return True
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", raw)
        return uid in (0, allowed_uid)
    except OSError:
        return True


def _handle_connection(conn: socket.socket, allowed_uid: int) -> None:
    try:
        conn.settimeout(300)
        if not _peer_allowed(conn, allowed_uid):
            _send_message(conn, {"ok": False, "error": "Permission denied"})
            return
        req = _recv_message(conn)
        if not isinstance(req, dict):
            _send_message(conn, {"ok": False, "error": "Invalid request"})
            return
        action = str(req.get("action", ""))
        payload = req.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        _send_message(conn, dispatch(action, payload))
    except Exception as exc:
        try:
            _send_message(conn, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        except OSError:
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def serve(socket_path: str) -> int:
    sock_path = Path(socket_path)
    pid_path = sock_path.with_suffix(".pid")
    parent = sock_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        pst = os.stat(parent)
        allowed_uid, owner_gid = pst.st_uid, pst.st_gid
    except OSError:
        allowed_uid, owner_gid = os.getuid(), os.getgid()

    try:
        if sock_path.exists() or sock_path.is_symlink():
            sock_path.unlink()
    except OSError:
        pass

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stop = False

    def _stop(_signum: int, _frame: Any) -> None:
        # Only assign a flag: acquiring locks in a signal handler can deadlock
        # if a second signal arrives while the handler is running.
        nonlocal stop
        stop = True

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass

    try:
        srv.bind(str(sock_path))
        os.chown(sock_path, allowed_uid, owner_gid)
        os.chmod(sock_path, 0o600)
        srv.listen(64)
        try:
            pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
            os.chown(pid_path, allowed_uid, owner_gid)
            os.chmod(pid_path, 0o600)
        except OSError:
            pass
        srv.settimeout(0.25)
        while not stop:
            try:
                conn, _addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=_handle_connection,
                args=(conn, allowed_uid),
                daemon=True,
                name="rootfs-conn",
            ).start()
    finally:
        try:
            srv.close()
        except OSError:
            pass
        try:
            if pid_path.exists() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass
        try:
            sock_path.unlink()
        except OSError:
            pass
    return 0


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "serve":
        return serve(sys.argv[2])
    action = sys.argv[1] if len(sys.argv) == 2 else ""
    if action not in ACTIONS and action != "ping":
        print(json.dumps({"ok": False, "error": "Unknown action"}))
        return 2
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"Invalid payload: {exc}"}))
        return 0
    print(json.dumps(dispatch(action, payload), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
