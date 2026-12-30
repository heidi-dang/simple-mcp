"""Tests for static Bearer/API-key auth and the Cloudflare launcher."""

from __future__ import annotations

import hashlib
import json
import os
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

import api_auth  # noqa: E402

DISCOVER_ENVELOPE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "server/discover",
    "params": {
        "_meta": {
            "io.modelcontextprotocol/clientCapabilities": {"roots": {"listChanged": True}},
            "io.modelcontextprotocol/clientInfo": {"name": "auth-unittest", "version": "1.0"},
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
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, dict(resp.headers), json.loads(body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = {"raw": body}
        return exc.code, dict(exc.headers), parsed


def _header(headers: dict, name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


class ApiKeyConfigTests(unittest.TestCase):
    def test_load_api_keys_missing_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(api_auth.load_api_keys(Path(tmp) / "auth.json"))

    def test_load_api_keys_accepts_hashed_key_and_ignores_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.json"
            digest = api_auth.hash_api_key("test-api-key-value-123456")
            path.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "keys": [
                            {"name": "grok", "sha256": digest},
                            {"name": "duplicate", "sha256": digest.upper()},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            keys = api_auth.load_api_keys(path)
            self.assertEqual(keys, [("grok", digest)])

    def test_load_api_keys_fails_closed_on_bad_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.json"
            path.write_text('{"enabled": true, "keys": []}', encoding="utf-8")
            with self.assertRaises(api_auth.ApiAuthConfigError):
                api_auth.load_api_keys(path)
            path.write_text('{"enabled": true, "keys": [{"name": "x", "sha256": "short"}]}', encoding="utf-8")
            with self.assertRaises(api_auth.ApiAuthConfigError):
                api_auth.load_api_keys(path)
            path.write_text("not json", encoding="utf-8")
            with self.assertRaises(api_auth.ApiAuthConfigError):
                api_auth.load_api_keys(path)

    def test_disabled_config_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.json"
            path.write_text('{"enabled": false, "keys": []}', encoding="utf-8")
            self.assertIsNone(api_auth.load_api_keys(path))

    def test_valid_api_key_shape(self) -> None:
        self.assertTrue(api_auth.valid_api_key_shape("a" * 20))
        self.assertFalse(api_auth.valid_api_key_shape("short"))
        self.assertFalse(api_auth.valid_api_key_shape("a" * 19 + " "))
        self.assertFalse(api_auth.valid_api_key_shape("REPLACE-" + "a" * 30))


class ParticipantIdentityTests(unittest.TestCase):
    def test_muse_key_maps_to_participant_and_other_keys_do_not(self) -> None:
        self.assertEqual(api_auth.participant_for_key_name("muse"), "muse")
        self.assertEqual(api_auth.participant_for_key_name(" Muse "), "muse")
        self.assertIsNone(api_auth.participant_for_key_name("grok"))
        self.assertIsNone(api_auth.participant_for_key_name(None))

    def test_middleware_records_muse_participant_in_scope(self) -> None:
        captured = {}

        async def app(scope, receive, send):
            captured.update(scope)

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            raise AssertionError(f"unexpected response: {message}")

        keys = [
            ("grok", api_auth.hash_api_key("grok-test-api-key-0123456789abcdef")),
            ("muse", api_auth.hash_api_key("muse-test-api-key-0123456789abcdef")),
        ]
        middleware = api_auth.StaticBearerAuthMiddleware(app, keys=keys)
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [
                (b"authorization", b"Bearer muse-test-api-key-0123456789abcdef"),
                (b"cf-ray", b"test-ray"),
            ],
        }
        anyio.run(middleware, scope, receive, send)
        self.assertEqual(captured["api_key_name"], "muse")
        self.assertEqual(captured["api_key_participant"], "muse")
        self.assertEqual(api_auth.authenticated_participant(captured), "muse")


class StaticBearerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="simple-mcp-auth-")
        cls.home = Path(cls._tmp.name)
        cls.port = _free_port()
        cls.api_key = "grok-test-api-key-0123456789abcdef"
        cls.muse_api_key = "muse-test-api-key-0123456789abcdef"
        config_dir = cls.home / ".config" / "local-mcp"
        config_dir.mkdir(parents=True, exist_ok=True)
        config = {
            "default_roots": [str(cls.home)],
            "host": "127.0.0.1",
            "port": cls.port,
        }
        (config_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
        os.chmod(config_dir / "config.json", 0o600)
        auth = {
            "enabled": True,
            "keys": [
                {"name": "grok", "sha256": hashlib.sha256(cls.api_key.encode()).hexdigest()},
                {"name": "muse", "sha256": hashlib.sha256(cls.muse_api_key.encode()).hexdigest()},
            ],
        }
        (config_dir / "auth.json").write_text(json.dumps(auth), encoding="utf-8")
        os.chmod(config_dir / "auth.json", 0o600)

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
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.url = f"{cls.base}/mcp"
        cls.headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "MCP-Method": "server/discover",
        }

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

    def test_healthz_is_public_and_reports_bearer(self) -> None:
        with urllib.request.urlopen(f"{self.base}/healthz", timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read())
        self.assertTrue(body["ok"])
        self.assertEqual(body["auth"], "bearer")

    def test_unauthenticated_mcp_is_401_without_oauth_redirect(self) -> None:
        code, headers, body = _post(self.url, DISCOVER_ENVELOPE, self.headers)
        self.assertEqual(code, 401)
        self.assertTrue(_header(headers, "www-authenticate").startswith("Bearer "))
        self.assertIn("realm=\"mcp\"", _header(headers, "www-authenticate"))
        self.assertEqual(_header(headers, "location"), "")
        self.assertEqual(body.get("error"), "unauthorized")

    def test_wrong_bearer_is_401(self) -> None:
        headers = {**self.headers, "Authorization": "Bearer wrong-key-0123456789abcdef"}
        code, headers_out, body = _post(self.url, DISCOVER_ENVELOPE, headers)
        self.assertEqual(code, 401)
        self.assertIn("invalid_token", _header(headers_out, "www-authenticate"))
        self.assertEqual(body.get("error"), "invalid_token")

    def test_oauth_discovery_paths_are_not_public(self) -> None:
        for path in (
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-authorization-server",
            "/authorize",
            "/register",
            "/token",
        ):
            req = urllib.request.Request(f"{self.base}{path}", method="GET")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(ctx.exception.code, 401, path)

    def test_bearer_works_and_accepts_public_host_header(self) -> None:
        headers = {
            **self.headers,
            "Authorization": f"Bearer {self.api_key}",
            "Host": "mcp.example.com",
        }
        code, _, body = _post(self.url, DISCOVER_ENVELOPE, headers)
        self.assertEqual(code, 200, body)
        self.assertIn("2026-07-28", body["result"]["supportedVersions"])

    def test_muse_bearer_works_through_cloudflare_headers(self) -> None:
        headers = {
            **self.headers,
            "Authorization": f"Bearer {self.muse_api_key}",
            "Host": "simple-mcp.tnaprovider.com.au",
            "cf-ray": "test-ray",
            "cf-connecting-ip": "1.2.3.4",
        }
        code, _, body = _post(self.url, DISCOVER_ENVELOPE, headers)
        self.assertEqual(code, 200, body)

    def test_x_api_key_header_works(self) -> None:
        code, _, body = _post(self.url, DISCOVER_ENVELOPE, {**self.headers, "X-API-Key": self.api_key})
        self.assertEqual(code, 200, body)
        self.assertIn("2026-07-28", body["result"]["supportedVersions"])

    def test_authenticated_mcp_client_session(self) -> None:
        async def run() -> None:
            async with httpx2.AsyncClient(
                timeout=20.0,
                headers={"Authorization": f"Bearer {self.api_key}"},
            ) as http_client:
                async with streamable_http_client(self.url, http_client=http_client) as (read, write):
                    async with ClientSession(read, write) as session:
                        init = await session.initialize()
                        self.assertEqual(init.server_info.name, "local-dev-mcp")
                        self.assertRegex(init.server_info.version, r"^\d+\.\d+\.\d+$")
                        tools = await session.list_tools()
                        self.assertEqual(len(tools.tools), 35)
                        res = await session.call_tool("system_info", {})
                        self.assertFalse(res.is_error)
                        payload = json.loads(res.content[0].text)
                        self.assertTrue(payload.get("ok"))

        anyio.run(run)


class CloudflareHelperTests(unittest.TestCase):
    def test_cloudflared_run_prefers_token_and_requires_credentials(self) -> None:
        script = REPO / "cloudflared-run"
        with tempfile.TemporaryDirectory(prefix="simple-mcp-cf-") as tmp:
            home = Path(tmp)
            env = dict(os.environ, HOME=str(home))
            env.pop("CLOUDFLARE_TUNNEL_TOKEN", None)
            env.pop("CLOUDFLARE_TUNNEL_CONFIG", None)
            env.pop("CLOUDFLARED_BIN", None)
            proc = subprocess.run([str(script)], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 2)

            fake_bin = home / "fake-cloudflared"
            fake_bin.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$*\"\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            env["CLOUDFLARED_BIN"] = str(fake_bin)
            env["CLOUDFLARE_TUNNEL_TOKEN"] = "test-tunnel-token-value"
            proc = subprocess.run([str(script)], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "tunnel --no-autoupdate run")

            (home / ".cloudflared").mkdir()
            (home / ".cloudflared" / "config.yml").write_text("tunnel: test\n", encoding="utf-8")
            env.pop("CLOUDFLARE_TUNNEL_TOKEN")
            proc = subprocess.run([str(script)], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("--config", proc.stdout)
            self.assertIn("run", proc.stdout)


if __name__ == "__main__":
    unittest.main()
