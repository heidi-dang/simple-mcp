#!/usr/bin/env python3
"""End-to-end smoke test harness for the local MCP tools (operator use only)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL = os.environ.get("SIMPLE_MCP_URL", "http://127.0.0.1:8765/mcp")
PROJ = os.environ.get("SIMPLE_MCP_TEST_PROJECT", str(Path.home() / "Workspace" / "demo-project"))


def show(label: str, resp) -> dict:
    data = json.loads(resp.content[0].text)
    flag = "PASS" if data.get("ok") else "FAIL"
    print(f"[{flag}] {label}: {json.dumps(data, ensure_ascii=False)[:420]}")
    return data


async def call(session: ClientSession, name: str, args: dict) -> dict:
    resp = await session.call_tool(name, args)
    return show(f"{name}({', '.join(f'{k}={str(v)[:60]}' for k, v in args.items())})", resp)


async def main() -> None:
    async with streamable_http_client(URL) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            print("INIT:", init.server_info.name, init.server_info.version, init.protocol_version)
            print("INSTRUCTIONS:", (init.instructions or "")[:200])
            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            print("TOOLS:", names)
            expected = {
                "system_info", "list_files", "read_file", "write_file", "edit_file",
                "delete_path", "move_path", "make_dir", "file_info", "find_files",
                "search_files", "detect_project", "run_command", "git_status", "git_summary",
                "git_diff", "git_log", "run_tests", "terminal_start", "terminal_read",
                "terminal_write", "terminal_kill", "terminal_list", "opencode_task",
                "task_status", "wait_for_task", "cancel_task", "list_tasks",
            }
            assert expected <= set(names), f"Missing tools: {expected - set(names)}"
            assert len(names) == len(expected), f"Unexpected tools: {set(names) - expected}"

            await call(session, "system_info", {})
            await call(session, "list_files", {"path": PROJ})
            await call(session, "read_file", {"path": f"{PROJ}/calc.py"})
            await call(session, "read_file", {
                "path": f"{PROJ}/calc.py", "tail": True, "max_lines": 20, "line_numbers": True,
            })
            await call(session, "find_files", {"path": PROJ, "glob": "*.py", "max_depth": 3, "max_results": 20})
            await call(session, "search_files", {"query": "def add", "path": PROJ})
            await call(session, "search_files", {
                "query": "def ", "path": PROJ, "files_only": True, "glob": "*.py",
            })
            await call(session, "detect_project", {"path": PROJ})

            await call(session, "write_file", {"path": f"{PROJ}/scratch_note.txt", "content": "hello from mcp\n"})
            await call(session, "read_file", {"path": f"{PROJ}/scratch_note.txt"})
            await call(session, "edit_file", {"path": f"{PROJ}/scratch_note.txt", "old_text": "hello", "new_text": "goodbye"})
            await call(session, "file_info", {"path": f"{PROJ}/scratch_note.txt", "include_sha256": True})
            await call(session, "make_dir", {"path": f"{PROJ}/scratch_dir"})
            await call(session, "move_path", {"src": f"{PROJ}/scratch_note.txt", "dst": f"{PROJ}/scratch_dir/note.txt"})
            await call(session, "delete_path", {"path": f"{PROJ}/scratch_dir", "recursive": True})
            await call(session, "run_command", {"command": "rm -f scratch_note.txt && rm -rf scratch_dir", "cwd": PROJ})

            await call(session, "run_command", {"command": "python3 --version && sudo -n true && echo root-ok"})
            await call(session, "run_command", {"command": "git -C . status --short --branch", "cwd": PROJ})
            await call(session, "git_status", {"path": PROJ})
            await call(session, "git_summary", {"path": PROJ})
            await call(session, "git_diff", {"path": PROJ, "max_lines": 20})
            await call(session, "git_log", {"path": PROJ, "count": 3})
            await call(session, "run_tests", {"path": PROJ})

            term = await call(session, "terminal_start", {"cwd": PROJ})
            if term.get("ok"):
                sid = term["session_id"]
                await call(session, "terminal_write", {"session_id": sid, "input": "echo terminal-smoke-ok"})
                deadline = time.monotonic() + 8
                seen = ""
                while time.monotonic() < deadline and "terminal-smoke-ok" not in seen:
                    out = await call(session, "terminal_read", {
                        "session_id": sid, "timeout_seconds": 0.5, "max_bytes": 16384,
                    })
                    seen += out.get("output", "")
                await call(session, "terminal_list", {})
                await call(session, "terminal_kill", {"session_id": sid})

            bg = await call(session, "run_command", {"command": "sleep 1; echo bg-done", "background": True, "timeout": 30})
            if bg.get("ok"):
                await call(session, "wait_for_task", {"task_id": bg["task_id"], "timeout_seconds": 10})
            long_bg = await call(session, "run_command", {"command": "sleep 60", "background": True, "timeout": 120})
            if long_bg.get("ok"):
                await call(session, "cancel_task", {"task_id": long_bg["task_id"]})
            await call(session, "list_tasks", {"limit": 5})

            ocr = await call(session, "opencode_task", {"prompt": "Reply with exactly OK", "path": PROJ, "timeout": 90})
            if ocr.get("ok"):
                print("TASK_ID:", ocr.get("task_id"))
                await call(session, "wait_for_task", {"task_id": ocr["task_id"], "timeout_seconds": 60})


if __name__ == "__main__":
    asyncio.run(main())
