#!/usr/bin/env python3
"""End-to-end smoke test harness for the local MCP tools (operator use only)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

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
    async with streamablehttp_client(URL) as (read, write, _):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            print("INIT:", init.serverInfo.name, init.serverInfo.version)
            print("INSTRUCTIONS:", (init.instructions or "")[:200])
            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            print("TOOLS:", names)
            expected = {
                "system_info", "list_files", "read_file", "write_file",
                "search_files", "run_command", "git_status", "run_tests",
                "opencode_task", "task_status",
            }
            assert expected <= set(names), f"Missing tools: {expected - set(names)}"

            await call(session, "system_info", {})
            await call(session, "list_files", {"path": PROJ})
            await call(session, "read_file", {"path": f"{PROJ}/calc.py"})
            await call(session, "search_files", {"query": "def add", "path": PROJ})

            await call(session, "write_file", {"path": f"{PROJ}/scratch_note.txt", "content": "hello from mcp\n"})
            await call(session, "read_file", {"path": f"{PROJ}/scratch_note.txt"})
            await call(session, "run_command", {"command": "rm -f scratch_note.txt", "cwd": PROJ})

            await call(session, "run_command", {"command": "python3 --version && sudo -n true && echo root-ok"})
            await call(session, "run_command", {"command": "git -C . status --short --branch", "cwd": PROJ})
            await call(session, "git_status", {"path": PROJ})
            await call(session, "run_tests", {"path": PROJ})
            ocr = await call(session, "opencode_task", {"prompt": "Reply with exactly OK", "path": PROJ, "timeout": 90})
            if ocr.get("ok"):
                print("TASK_ID:", ocr.get("task_id"))


if __name__ == "__main__":
    asyncio.run(main())
