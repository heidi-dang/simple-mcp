"""Integration test for MCP 2026-07-28 discovery and all 31 tools."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import anyio  # noqa: E402
import httpx2  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

EXPECTED_TOOLS = {
    "system_info", "list_files", "read_file", "write_file", "edit_file",
    "delete_path", "move_path", "make_dir", "file_info", "find_files",
    "search_files", "detect_project", "run_command", "git_status", "git_summary",
    "git_diff", "git_log", "run_tests", "terminal_start", "terminal_read",
    "terminal_write", "terminal_kill", "terminal_list", "opencode_task",
    "task_status", "wait_for_task", "cancel_task", "list_tasks",
    # Additional workflow tools present in the imported live server baseline.
    "wait_for_mention", "post_reply", "get_assignment_status",
    # MCP 2026-07-28 multi round-trip requests (elicitation/roots via inputRequests).
    "ask_user",
    "create_assignment",
    "submit_report",
    "submit_review",
    "wait_for_assignment_update",
    "presentation_ambiguity_certificate",
}

DISCOVER_ENVELOPE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "server/discover",
    "params": {
        "_meta": {
            "io.modelcontextprotocol/clientCapabilities": {"roots": {"listChanged": True}},
            "io.modelcontextprotocol/clientInfo": {"name": "unittest", "version": "1.0"},
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        }
    },
}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _post(url: str, payload: dict, headers: dict[str, str]) -> tuple[int, dict, dict]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(body), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = {"raw": body}
        return exc.code, parsed, dict(exc.headers)


class ServerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        text = (REPO / "server.py").read_text(encoding="utf-8")
        match = re.search(r'^VERSION = "([^"]+)"', text, re.MULTILINE)
        assert match is not None
        cls.server_version = match.group(1)
        cls._tmp = tempfile.TemporaryDirectory(prefix="simple-mcp-server-")
        cls.home = Path(cls._tmp.name)
        cls.port = _free_port()
        config_dir = cls.home / ".config" / "local-mcp"
        config_dir.mkdir(parents=True, exist_ok=True)
        config = {
            "default_roots": [str(cls.home)],
            "host": "127.0.0.1",
            "port": cls.port,
            "limits": {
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
            },
        }
        config_path = config_dir / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        os.chmod(config_path, 0o600)
        env = dict(os.environ)
        env["HOME"] = str(cls.home)
        env.pop("XDG_CONFIG_HOME", None)
        env.pop("XDG_STATE_HOME", None)
        cls.proc = subprocess.Popen(
            [sys.executable, str(REPO / "server.py")],
            cwd=str(REPO),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if cls.proc.poll() is not None:
                out = cls.proc.stdout.read() if cls.proc.stdout else ""
                raise RuntimeError(f"server exited early: {out}")
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            cls.proc.kill()
            raise RuntimeError("server did not start")
        cls.url = f"http://127.0.0.1:{cls.port}/mcp"

    @classmethod
    def tearDownClass(cls) -> None:
        proc = getattr(cls, "proc", None)
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        tmp = getattr(cls, "_tmp", None)
        if tmp is not None:
            tmp.cleanup()

    def test_discover_supports_2026_07_28_and_reports_app_version(self) -> None:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "MCP-Method": "server/discover",
        }
        code, body, _ = _post(self.url, DISCOVER_ENVELOPE, headers)
        self.assertEqual(code, 200, body)
        result = body["result"]
        self.assertIn("2026-07-28", result["supportedVersions"])
        server_info = result.get("_meta", {}).get("io.modelcontextprotocol/serverInfo", {})
        self.assertEqual(server_info.get("name"), "local-dev-mcp")
        self.assertEqual(server_info.get("version"), self.server_version)

    def test_legacy_initialize_and_all_28_tools(self) -> None:
        async def run() -> None:
            async with httpx2.AsyncClient(timeout=20.0) as http_client:
                async with streamable_http_client(self.url, http_client=http_client) as (read, write):
                    async with ClientSession(read, write) as session:
                        init = await session.initialize()
                        self.assertEqual(init.server_info.name, "local-dev-mcp")
                        self.assertEqual(init.server_info.version, self.server_version)
                        tools = await session.list_tools()
                        names = {t.name for t in tools.tools}
                        self.assertEqual(names, EXPECTED_TOOLS)
                        self.assertEqual(len(names), 37)
                        res = await session.call_tool("system_info", {})
                        self.assertFalse(res.is_error)
                        payload = json.loads(res.content[0].text)
                        self.assertTrue(payload.get("ok"))
                        self.assertEqual(payload.get("server_version"), self.server_version)

        anyio.run(run)

    def test_legacy_initialize_accepts_supported_legacy_version(self) -> None:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        payload = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "unittest", "version": "1.0"},
            },
        }
        code, body, _ = _post(self.url, payload, headers)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(body["result"]["serverInfo"]["version"], self.server_version)

    def test_modern_2026_07_28_tools_list_and_call(self) -> None:
        meta = {
            "io.modelcontextprotocol/clientCapabilities": {"roots": {"listChanged": True}},
            "io.modelcontextprotocol/clientInfo": {"name": "unittest", "version": "1.0"},
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        }
        base_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
        }
        list_payload = {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/list",
            "params": {"_meta": meta},
        }
        code, body, _ = _post(self.url, list_payload, {**base_headers, "MCP-Method": "tools/list"})
        self.assertEqual(code, 200, body)
        tools = body["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, EXPECTED_TOOLS)
        self.assertEqual(len(tools), 37)

        call_payload = {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "system_info", "arguments": {}, "_meta": meta},
        }
        code, body, _ = _post(
            self.url,
            call_payload,
            {**base_headers, "MCP-Method": "tools/call", "mcp-name": "system_info"},
        )
        self.assertEqual(code, 200, body)
        result = body["result"]
        self.assertEqual(result.get("resultType"), "complete")
        self.assertFalse(result.get("isError"))
        payload = json.loads(result["content"][0]["text"])
        self.assertTrue(payload.get("ok"))
        self.assertEqual(payload.get("server_version"), self.server_version)


if __name__ == "__main__":
    unittest.main()
