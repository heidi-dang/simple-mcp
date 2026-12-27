#!/usr/bin/env python3
"""Privileged filesystem helper used by the local MCP server for root-only paths.

Invoked via `sudo -n <venv-python> rootfs.py <action>` with a JSON payload on stdin.
Returns JSON on stdout.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
from pathlib import Path

SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", "dist", "build",
}
SKIP_ROOTS = {"/proc", "/sys", "/dev", "/run"}
MAX_SCAN_FILES = 50000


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


def action_search(payload: dict) -> dict:
    query = str(payload["query"])
    start = Path(str(payload["path"]))
    regex = bool(payload.get("regex", False))
    case_sensitive = bool(payload.get("case_sensitive", False))
    limit = int(payload.get("max_results", 100))
    try:
        pattern = re.compile(
            query if regex else re.escape(query),
            0 if case_sensitive else re.IGNORECASE,
        )
    except re.error as exc:
        return {"ok": False, "error": f"Invalid regex: {exc}"}

    matches: list[dict] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(start, followlinks=False):
        cur = Path(dirpath)
        if str(cur) in SKIP_ROOTS:
            dirnames[:] = []
            continue
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fname in sorted(filenames):
            fpath = cur / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            scanned += 1
            if scanned > MAX_SCAN_FILES or len(matches) >= limit:
                break
            try:
                if fpath.stat().st_size > 512 * 1024:
                    continue
                raw = fpath.read_bytes()
                if b"\x00" in raw:
                    continue
                text = raw.decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for idx, line in enumerate(text.splitlines()[:2000], start=1):
                if pattern.search(line):
                    matches.append({
                        "path": str(fpath),
                        "line": idx,
                        "text": line[:400],
                    })
                    if len(matches) >= limit:
                        break
        if scanned > MAX_SCAN_FILES or len(matches) >= limit:
            break

    return {
        "ok": True,
        "path": str(start.resolve(strict=False)),
        "matches": matches,
        "match_count": len(matches),
        "files_scanned": scanned,
        "truncated": len(matches) >= limit,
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
    "info": action_info,
    "delete": action_delete,
    "move": action_move,
    "mkdir": action_mkdir,
}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ACTIONS:
        print(json.dumps({"ok": False, "error": "Unknown action"}))
        return 2
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        result = ACTIONS[sys.argv[1]](payload)
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
