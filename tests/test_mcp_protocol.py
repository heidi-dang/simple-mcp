"""Dual-era MCP protocol tests: stateless 2026-07-28 and legacy clients."""

from __future__ import annotations

import copy
import hashlib
import http.client
import json
import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import anyio
import httpx2
import socket
import time
from concurrent.futures import ThreadPoolExecutor

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp_types._v2026_07_28 import DiscoverResult

MODERN = "2026-07-28"
LEGACY = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPS_KEY = "io.modelcontextprotocol/clientCapabilities"
INFO_KEY = "io.modelcontextprotocol/clientInfo"
MISSING = object()
WORKFLOW_TOOLS = {"wait_for_mention", "post_reply", "get_assignment_status"}


def envelope(method: str = "server/discover", **params):
    meta = {
        VERSION_KEY: MODERN,
        CAPS_KEY: {},
        INFO_KEY: {"name": "protocol-test", "version": "1.0"},
    }
    return {"jsonrpc": "2.0", "id": "req-1", "method": method, "params": {"_meta": meta, **params}}


def legacy(method: str = "tools/list", **params):
    return {"jsonrpc": "2.0", "id": 2, "method": method, "params": params}


class IsolatedServer:
    def __init__(self, authenticated: bool, *, cache=MISSING, fixtures=False, extra_keys=0, extra_env=None):
        self.tmp = tempfile.TemporaryDirectory(prefix="simple-mcp-protocol-")
        self.home = Path(self.tmp.name)
        self.key = secrets.token_urlsafe(32)
        self.extra_keys = [secrets.token_urlsafe(32) for _ in range(extra_keys)]
        self.proc = None
        try:
            while True:
                with socket.socket() as s:
                    s.bind(("127.0.0.1", 0))
                    self.port = int(s.getsockname()[1])
                if self.port not in (8765, 8766):
                    break
            config_dir = self.home / ".config" / "local-mcp"
            config_dir.mkdir(parents=True)
            config = {"default_roots": [str(self.home)], "host": "127.0.0.1", "port": self.port}
            if cache is not MISSING:
                config["cache"] = cache
            (config_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
            if authenticated:
                (config_dir / "auth.json").write_text(
                    json.dumps({
                        "enabled": True,
                        "keys": [
                            {"name": f"test{i}", "sha256": hashlib.sha256(key.encode()).hexdigest()}
                            for i, key in enumerate([self.key, *self.extra_keys])
                        ],
                    }),
                    encoding="utf-8",
                )
            env = dict(os.environ, HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1", **(extra_env or {}))
            env.pop("XDG_CONFIG_HOME", None)
            env.pop("XDG_STATE_HOME", None)
            self.log = open(self.home / "server.log", "w+b")
            command = [sys.executable, "-B", str(REPO / "server.py")]
            if fixtures:
                launcher = (
                    f"import sys; sys.path.insert(0, {str(REPO)!r})\n"
                    "import server\n"
                    "@server.server.resource('test://café')\n"
                    "def fixture_resource() -> str:\n"
                    "    return 'fixture content'\n"
                    "@server.server.prompt(name='fixture-prompt')\n"
                    "def fixture_prompt() -> str:\n"
                    "    return 'fixture prompt'\n"
                    "server.main()\n"
                )
                command = [sys.executable, "-B", "-c", launcher]
            self.proc = subprocess.Popen(
                command,
                cwd=str(REPO), env=env, stdout=self.log, stderr=subprocess.STDOUT,
            )
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    self.log.seek(0)
                    raise RuntimeError("server exited: " + self.log.read().decode(errors="replace"))
                try:
                    with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                        return
                except OSError:
                    time.sleep(0.1)
            raise RuntimeError("server did not start")
        except BaseException:
            self.close()
            raise

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/mcp"

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if hasattr(self, "log"):
            self.log.close()
        self.tmp.cleanup()

    def request(
        self,
        payload,
        *,
        version=MODERN,
        auth=None,
        headers=None,
        extra_headers=(),
        http_method="POST",
        path="/mcp",
        chunked=False,
    ):
        h = {
            "Host": f"127.0.0.1:{self.port}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if version is not None:
            h["MCP-Protocol-Version"] = version
        if version == MODERN and isinstance(payload, dict) and isinstance(payload.get("method"), str):
            h["Mcp-Method"] = payload["method"]
            if payload["method"] == "tools/call":
                name = payload.get("params", {}).get("name")
                if isinstance(name, str):
                    h["Mcp-Name"] = name
        if auth is not None:
            h.update(auth)
        for key, value in (headers or {}).items():
            existing = next((k for k in h if k.lower() == key.lower()), key)
            if value is None:
                h.pop(existing, None)
            else:
                h[existing] = value
        if isinstance(payload, bytes):
            raw = payload
        else:
            raw = json.dumps(payload).encode()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.putrequest(http_method, path, skip_host=True, skip_accept_encoding=True)
            for key, value in [*h.items(), *extra_headers]:
                conn.putheader(key, value)
            if chunked:
                conn.putheader("Transfer-Encoding", "chunked")
                conn.endheaders()
                middle = max(1, len(raw) // 2)
                for part in (raw[:middle], raw[middle:]):
                    if part:
                        conn.send(f"{len(part):X}\r\n".encode() + part + b"\r\n")
                conn.send(b"0\r\n\r\n")
            else:
                conn.putheader("Content-Length", str(len(raw)))
                conn.endheaders(raw)
            resp = conn.getresponse()
            data = resp.read()
            response_headers = {k.lower(): v for k, v in resp.getheaders()}
            try:
                body = json.loads(data) if data else None
            except ValueError:
                body = {"raw": data.decode(errors="replace")}
            return resp.status, response_headers, body
        finally:
            conn.close()


class ProtocolAssertions:
    srv: IsolatedServer

    def auth(self):
        return {"Authorization": f"Bearer {self.srv.key}"}

    def post(self, payload, **kwargs):
        kwargs.setdefault("auth", self.auth())
        return self.srv.request(payload, **kwargs)

    def assert_rpc_error(self, response, code, status=400, request_id="req-1"):
        actual_status, headers, body = response
        self.assertEqual(actual_status, status, body)
        self.assertEqual(body["jsonrpc"], "2.0")
        self.assertEqual(body["id"], request_id)
        self.assertNotIn("result", body)
        self.assertEqual(body["error"]["code"], code, body)
        self.assertIsInstance(body["error"]["message"], str)
        self.assertNotIn("mcp-session-id", headers)
        return body["error"]


class ModernProtocolTests(ProtocolAssertions, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = IsolatedServer(authenticated=True)

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def test_discover_matches_sdk_schema(self):
        status, headers, body = self.post(envelope())
        self.assertEqual(status, 200, body)
        self.assertEqual(body["jsonrpc"], "2.0")
        self.assertEqual(body["id"], "req-1")
        result = body["result"]
        parsed = DiscoverResult.model_validate(result, by_alias=True, by_name=False)
        self.assertEqual(parsed.supported_versions, [MODERN])
        self.assertEqual(result["resultType"], "complete")
        self.assertIn("tools", result["capabilities"])
        self.assertIn("prompts", result["capabilities"])
        self.assertIn("resources", result["capabilities"])
        info = result["_meta"]["io.modelcontextprotocol/serverInfo"]
        self.assertEqual(info["name"], "local-dev-mcp")
        self.assertEqual(info["version"], "1.4.0")
        self.assertTrue(result["instructions"])
        self.assertEqual(result["cacheScope"], "private")
        self.assertEqual(result["ttlMs"], 0)
        self.assertNotIn("mcp-session-id", headers)

    def test_direct_requests_need_neither_initialize_nor_session(self):
        for session in (None, "previous-session", "another-session"):
            headers = {} if session is None else {"Mcp-Session-Id": session}
            with self.subTest(session=session):
                status, response_headers, body = self.post(envelope("tools/list"), headers=headers)
                self.assertEqual(status, 200, body)
                names = {tool["name"] for tool in body["result"]["tools"]}
                self.assertTrue(WORKFLOW_TOOLS <= names)
                self.assertEqual(body["result"]["resultType"], "complete")
                self.assertNotIn("mcp-session-id", response_headers)

    def test_client_info_and_discovery_are_optional(self):
        payload = envelope("tools/call", name="system_info", arguments={})
        del payload["params"]["_meta"][INFO_KEY]
        payload["id"] = 0
        status, _, body = self.post(payload)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["id"], 0)
        self.assertFalse(body["result"].get("isError"))
        self.assertTrue(json.loads(body["result"]["content"][0]["text"])["ok"])

    def test_concurrent_modern_and_legacy_requests_are_independent(self):
        def call(index):
            if index % 2:
                return True, self.post(envelope("tools/list"))
            return False, self.post(legacy(), version="2025-11-25")

        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(call, range(12)))
        tool_sets = []
        for modern, (status, headers, body) in responses:
            self.assertEqual(status, 200, body)
            self.assertNotIn("mcp-session-id", headers)
            self.assertEqual("resultType" in body["result"], modern)
            tool_sets.append({tool["name"] for tool in body["result"]["tools"]})
        self.assertTrue(all(names == tool_sets[0] for names in tool_sets))

    def test_legacy_versions_initialize_and_list_tools(self):
        for version in LEGACY:
            with self.subTest(version=version):
                init = legacy(
                    "initialize",
                    protocolVersion=version,
                    capabilities={},
                    clientInfo={"name": "legacy-test", "version": "1"},
                )
                status, headers, body = self.post(init, version=None)
                self.assertEqual(status, 200, body)
                self.assertEqual(body["result"]["protocolVersion"], version)
                self.assertEqual(body["result"]["serverInfo"]["name"], "local-dev-mcp")
                self.assertNotIn("mcp-session-id", headers)

                status, _, _ = self.post(
                    {"jsonrpc": "2.0", "method": "notifications/initialized"}, version=version
                )
                self.assertEqual(status, 202)

                for params in ({}, {"_meta": {"progressToken": "legacy-progress"}}):
                    status, headers, body = self.post(legacy("tools/list", **params), version=version)
                    self.assertEqual(status, 200, body)
                    self.assertTrue(WORKFLOW_TOOLS <= {t["name"] for t in body["result"]["tools"]})
                    self.assertNotIn("mcp-session-id", headers)

                status, _, body = self.post(
                    legacy("tools/call", name="system_info", arguments={}), version=version
                )
                self.assertEqual(status, 200, body)
                self.assertFalse(body["result"].get("isError"))

    def test_unknown_initialize_version_negotiates_latest_legacy(self):
        for offered in (MODERN, "2099-01-01"):
            with self.subTest(offered=offered):
                init = legacy(
                    "initialize", protocolVersion=offered, capabilities={},
                    clientInfo={"name": "legacy-test", "version": "1"},
                )
                status, _, body = self.post(init, version=None)
                self.assertEqual(status, 200, body)
                self.assertEqual(body["result"]["protocolVersion"], "2025-11-25")

    def test_legacy_request_without_version_header(self):
        status, _, body = self.post(legacy(), version=None)
        self.assertEqual(status, 200, body)
        self.assertIn("tools", body["result"])

    def test_legacy_sdk_client(self):
        async def run():
            async with httpx2.AsyncClient(headers=self.auth(), timeout=20) as client:
                async with streamable_http_client(self.srv.url, http_client=client) as (read, write):
                    async with ClientSession(read, write) as session:
                        init = await session.initialize()
                        self.assertEqual(init.server_info.name, "local-dev-mcp")
                        tools = await session.list_tools()
                        self.assertTrue(WORKFLOW_TOOLS <= {tool.name for tool in tools.tools})

        anyio.run(run)

    def test_unsupported_versions(self):
        for version in ("2099-01-01", "invalid", "2025-11-25"):
            with self.subTest(version=version):
                payload = envelope()
                payload["params"]["_meta"][VERSION_KEY] = version
                error = self.assert_rpc_error(
                    self.post(payload, version=version, headers={"Mcp-Method": "server/discover"}), -32022
                )
                self.assertEqual(error["data"], {"supported": [MODERN], "requested": version})

        payload = envelope("tools/list")
        payload["params"]["_meta"][VERSION_KEY] = "2099-01-01"
        error = self.assert_rpc_error(self.post(payload, version=None), -32022)
        self.assertEqual(error["data"]["requested"], "2099-01-01")

    def test_missing_or_mismatched_version_headers(self):
        target = self.srv.home / "must-not-be-written.txt"
        for method in ("server/discover", "tools/list", "tools/call"):
            for header in (None, "", "2025-11-25", "2025-06-18", "2099-01-01"):
                with self.subTest(method=method, header=header):
                    params = {"name": "write_file", "arguments": {"path": str(target), "content": "unexpected"}}
                    payload = envelope(method, **(params if method == "tools/call" else {}))
                    self.assert_rpc_error(self.post(payload, version=header), -32020)
        self.assertFalse(target.exists())

        payload = envelope("tools/list")
        payload["params"]["_meta"][VERSION_KEY] = "2025-11-25"
        self.assert_rpc_error(self.post(payload), -32020)
        self.assert_rpc_error(self.post(payload, version="2025-06-18"), -32020)

    def test_duplicate_version_headers(self):
        for first, second in (
            (MODERN, MODERN),
            (MODERN, "2025-11-25"),
            ("2025-11-25", MODERN),
            ("2025-11-25", "2025-11-25"),
        ):
            with self.subTest(first=first, second=second):
                payload = envelope("tools/list")
                if first in LEGACY and second in LEGACY:
                    payload = legacy()
                self.assert_rpc_error(
                    self.post(payload, version=first, extra_headers=[("mcp-protocol-version", second)]),
                    -32020,
                    request_id=payload["id"],
                )

    def test_invalid_request_metadata(self):
        cases = [
            ("missing meta", MISSING),
            ("null meta", None),
            ("array meta", []),
            ("string meta", "bad"),
            ("empty meta", {}),
            ("missing version", {CAPS_KEY: {}}),
            ("missing capabilities", {VERSION_KEY: MODERN}),
            ("invalid capabilities", {VERSION_KEY: MODERN, CAPS_KEY: []}),
            ("null capabilities", {VERSION_KEY: MODERN, CAPS_KEY: None}),
            ("invalid client info", {VERSION_KEY: MODERN, CAPS_KEY: {}, INFO_KEY: "bad"}),
            ("incomplete client info", {VERSION_KEY: MODERN, CAPS_KEY: {}, INFO_KEY: {}}),
        ]
        for label, meta in cases:
            with self.subTest(label=label):
                payload = envelope()
                if meta is MISSING:
                    del payload["params"]["_meta"]
                else:
                    payload["params"]["_meta"] = copy.deepcopy(meta)
                self.assert_rpc_error(self.post(payload), -32602)

    def test_missing_or_malformed_metadata_cannot_fall_back_to_legacy(self):
        for header in (None, "2025-11-25"):
            with self.subTest(header=header):
                self.assert_rpc_error(self.post(legacy("server/discover"), version=header), -32602, request_id=2)
                self.assert_rpc_error(
                    self.post(legacy("tools/list", _meta={CAPS_KEY: {}}), version=header), -32602, request_id=2
                )
                for value in (None, 20260728, True, [], {}):
                    payload = envelope("tools/list")
                    payload["params"]["_meta"][VERSION_KEY] = value
                    self.assert_rpc_error(self.post(payload, version=header), -32602)
                    self.assert_rpc_error(self.post(payload, version=MODERN), -32020)

    def test_method_and_name_routing_headers(self):
        self.assert_rpc_error(self.post(envelope(), headers={"Mcp-Method": None}), -32020)
        self.assert_rpc_error(self.post(envelope(), headers={"Mcp-Method": "tools/list"}), -32020)
        call = envelope("tools/call", name="system_info", arguments={})
        self.assert_rpc_error(self.post(call, headers={"Mcp-Name": None}), -32020)
        self.assert_rpc_error(self.post(call, headers={"Mcp-Name": "write_file"}), -32020)

    def test_malformed_json_and_batches(self):
        for version in (MODERN, "2025-11-25"):
            with self.subTest(version=version):
                self.assert_rpc_error(self.post(b"{", version=version), -32700, request_id=None)
                self.assert_rpc_error(self.post([envelope()], version=version), -32600, request_id=None)

    def test_chunked_requests_preserve_body(self):
        for version, payload in ((None, legacy()), ("2025-11-25", legacy()), (MODERN, envelope("tools/list"))):
            with self.subTest(version=version):
                status, _, body = self.post(payload, version=version, chunked=True)
                self.assertEqual(status, 200, body)
                self.assertIn("tools", body["result"])
        self.assert_rpc_error(self.post(envelope(), version=None, chunked=True), -32020)

    def test_body_limit_is_preserved(self):
        for version in (None, MODERN):
            with self.subTest(version=version):
                conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=10)
                try:
                    conn.putrequest("POST", "/mcp")
                    conn.putheader("Content-Type", "application/json")
                    conn.putheader("Accept", "application/json, text/event-stream")
                    conn.putheader("Authorization", f"Bearer {self.srv.key}")
                    if version:
                        conn.putheader("MCP-Protocol-Version", version)
                    conn.putheader("Content-Length", str(4 * 1024 * 1024 + 1))
                    conn.endheaders()
                    response = conn.getresponse()
                    self.assertEqual(response.status, 413)
                    response.read()
                finally:
                    conn.close()

    def test_auth_gates_modern_and_legacy_requests(self):
        credentials = [
            {},
            {"Authorization": "Bearer invalid-test-key-0123456789"},
            {"X-API-Key": "invalid-test-key-0123456789"},
            {"Authorization": f"Basic {self.srv.key}"},
        ]
        requests = [
            (envelope(), MODERN),
            (envelope("tools/list"), MODERN),
            (envelope("tools/call", name="system_info", arguments={}), MODERN),
            (legacy("initialize", protocolVersion="2025-11-25", capabilities={},
                    clientInfo={"name": "test", "version": "1"}), None),
            (legacy(), "2025-11-25"),
            (envelope(), None),  # Authentication takes precedence over validation.
            (b"{", MODERN),
        ]
        for index, credential in enumerate(credentials):
            for payload, version in requests:
                with self.subTest(credential=index, version=version):
                    status, headers, body = self.post(payload, version=version, auth=credential)
                    self.assertEqual(status, 401, body)
                    self.assertIn("Bearer", headers.get("www-authenticate", ""))
                    self.assertNotIn("result", body)

    def test_valid_bearer_and_api_key(self):
        for credential in (self.auth(), {"X-API-Key": self.srv.key}):
            status, _, body = self.post(
                envelope(), auth=credential, headers={"Host": "mcp.example.com"}
            )
            self.assertEqual(status, 200, body)
            self.assertEqual(body["result"]["supportedVersions"], [MODERN])

    def test_only_health_is_public(self):
        status, _, body = self.srv.request(b"", version=None, http_method="GET", path="/healthz")
        self.assertEqual(status, 200, body)
        status, _, body = self.srv.request(b"", http_method="GET")
        self.assertEqual(status, 401, body)
        status, headers, _ = self.post(b"", http_method="GET")
        self.assertEqual(status, 405)
        self.assertIn("POST", headers.get("allow", ""))


class UnauthenticatedLocalTransportTests(ProtocolAssertions, unittest.TestCase):
    """The existing localhost-only mode when no API-key configuration is present."""

    @classmethod
    def setUpClass(cls):
        cls.srv = IsolatedServer(authenticated=False)

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def auth(self):
        return {}

    def test_local_modern_and_legacy_requests(self):
        for payload, version in ((envelope(), MODERN), (legacy(), None)):
            status, _, body = self.post(payload, version=version)
            self.assertEqual(status, 200, body)

    def test_dns_rebinding_protection_precedes_metadata_errors(self):
        for payload in (envelope(), legacy()):
            for version in (MODERN, None, "2025-11-25"):
                with self.subTest(version=version):
                    status, _, _ = self.post(payload, version=version, headers={"Host": "evil.example"})
                    self.assertEqual(status, 421)
                    status, _, _ = self.post(payload, version=version, headers={"Origin": "http://evil.example"})
                    self.assertEqual(status, 403)

    def test_invalid_transport_headers_keep_sdk_errors(self):
        status, _, _ = self.post(envelope(), version=None, headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 400)
        status, _, _ = self.post(envelope(), version=None, headers={"Accept": "text/plain"})
        self.assertEqual(status, 406)


if __name__ == "__main__":
    unittest.main()
