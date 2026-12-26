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
        final = target.read_bytes()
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
        final = data

    return {
        "ok": True,
        "path": str(target.resolve(strict=False)),
        "created": not existed,
        "bytes_written": len(data),
        "sha256": hashlib.sha256(final).hexdigest(),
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


ACTIONS = {
    "list": action_list,
    "read": action_read,
    "write": action_write,
    "search": action_search,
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
