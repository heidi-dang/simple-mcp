"""Integration tests for the GitHub-backed OAuth gateway and Cloudflare helper."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

REDIRECT_URI = "http://127.0.0.1:59999/callback"
CLIENT_STATE = "client-state-123"
DISCOVER_ENVELOPE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "server/discover",
    "params": {
        "_meta": {
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "oauth-unittest", "version": "1.0"},
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        }
    },
}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _request(
    method: str,
    url: str,
    *,
    json_body: dict | None = None,
    form_body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, bytes]:
    hdrs = dict(headers or {})
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _OPENER.open(req, timeout=15) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def _header(headers: dict, name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


def _json_request(*args, **kwargs) -> tuple[int, dict, dict | list]:
    status, headers, body = _request(*args, **kwargs)
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        parsed = {"raw": body.decode("utf-8", errors="replace")}
    return status, headers, parsed


class _FakeGitHub(BaseHTTPRequestHandler):
    codes = {
        "good-code": ("gh-good", {"id": 101, "login": "heidi-dang"}, []),
        "denied-code": ("gh-denied", {"id": 202, "login": "mallory"}, []),
        "org-code": ("gh-org", {"id": 303, "login": "orgmember"}, [{"login": "acme"}, {"login": "other"}]),
    }
    tokens: dict[str, tuple[dict, list]] = {}

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return None

    def _send_json(self, status: int, payload: object) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
        if self.path != "/login/oauth/access_token":
            self._send_json(404, {"error": "not_found"})
            return
        if form.get("client_id") != ["cid"] or form.get("client_secret") != ["csecret"]:
            self._send_json(200, {"error": "bad_credentials"})
            return
        code = (form.get("code") or [""])[0]
        if code not in self.codes:
            self._send_json(200, {"error": "bad_verification_code"})
            return
        token, user, orgs = self.codes[code]
        self.tokens[token] = (user, orgs)
        self._send_json(200, {"access_token": token, "token_type": "bearer", "scope": "read:user,read:org"})

    def do_GET(self) -> None:
        auth = self.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
        if token not in self.tokens:
            self._send_json(401, {"message": "Bad credentials"})
            return
        user, orgs = self.tokens[token]
        if self.path == "/user":
            self._send_json(200, user)
        elif self.path == "/user/orgs":
            self._send_json(200, orgs)
        else:
            self._send_json(404, {"message": "Not Found"})


class GitHubOAuthIntegrationTests(unittest.TestCase):
    server_script = "remote_server.py"
    auth_filename = "remote-auth.json"
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="simple-mcp-oauth-")
        cls.home = Path(cls._tmp.name)
        cls.github = ThreadingHTTPServer(("127.0.0.1", 0), _FakeGitHub)
        cls.github_port = cls.github.server_address[1]
        cls.github_thread = threading.Thread(target=cls.github.serve_forever, daemon=True)
        cls.github_thread.start()

        cls.port = _free_port()
        cls.public_url = f"http://127.0.0.1:{cls.port}"
        config_dir = cls.home / ".config" / "local-mcp"
        config_dir.mkdir(parents=True, exist_ok=True)
        cls.project = cls.home / "fixture-project"
        cls.project.mkdir()
        config = {
            "remote_dev_roots": [str(cls.project)],
            "remote_dev_port": cls.port,
            "default_roots": [str(cls.home)],
            "host": "127.0.0.1",
            "port": cls.port,
        }
        (config_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
        os.chmod(config_dir / "config.json", 0o600)
        gh = f"http://127.0.0.1:{cls.github_port}"
        auth = {
            "enabled": True,
            "public_url": cls.public_url,
            "access_token_ttl": 3600,
            "github": {
                "client_id": "cid",
                "client_secret": "csecret",
                "allowed_users": ["heidi-dang"],
                "allowed_orgs": ["acme"],
                "authorize_url": f"{gh}/login/oauth/authorize",
                "token_url": f"{gh}/login/oauth/access_token",
                "user_url": f"{gh}/user",
                "orgs_url": f"{gh}/user/orgs",
            },
        }
        (config_dir / cls.auth_filename).write_text(json.dumps(auth), encoding="utf-8")
        os.chmod(config_dir / cls.auth_filename, 0o600)

        env = dict(os.environ)
        env["HOME"] = str(cls.home)
        env.pop("XDG_CONFIG_HOME", None)
        env.pop("XDG_STATE_HOME", None)
        cls.proc = subprocess.Popen(
            [sys.executable, str(REPO / cls.server_script)],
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
        github = getattr(cls, "github", None)
        if github is not None:
            github.shutdown()
            github.server_close()
        tmp = getattr(cls, "_tmp", None)
        if tmp is not None:
            tmp.cleanup()

    def _register(self, redirect_uri: str = REDIRECT_URI) -> tuple[int, dict]:
        status, _, body = _json_request(
            "POST",
            f"{self.public_url}/register",
            json_body={
                "client_name": "oauth-unittest",
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        return status, body if isinstance(body, dict) else {}

    def _pkce(self) -> tuple[str, str]:
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        return verifier, challenge

    def _authorize(self, client_id: str, challenge: str) -> tuple[int, dict, str]:
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT_URI,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": CLIENT_STATE,
                "scope": "mcp",
                "resource": f"{self.public_url}/mcp",
            }
        )
        status, headers, _ = _request("GET", f"{self.public_url}/authorize?{query}")
        return status, headers, _header(headers, "Location")

    def _callback(self, github_code: str, state: str) -> tuple[int, dict, bytes]:
        query = urllib.parse.urlencode({"code": github_code, "state": state})
        return _request("GET", f"{self.public_url}/auth/github/callback?{query}")

    def _mcp_discover(self, token: str | None) -> tuple[int, dict, dict]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "MCP-Method": "server/discover",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        status, resp_headers, body = _json_request(
            "POST", f"{self.public_url}/mcp", json_body=DISCOVER_ENVELOPE, headers=headers
        )
        return status, resp_headers, body if isinstance(body, dict) else {}

    def _full_login(self, github_code: str = "good-code") -> dict:
        status, client = self._register()
        self.assertEqual(status, 201, client)
        verifier, challenge = self._pkce()
        status, _, github_url = self._authorize(client["client_id"], challenge)
        self.assertEqual(status, 302, github_url)
        parsed = urllib.parse.urlsplit(github_url)
        query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(query["client_id"], ["cid"])
        self.assertEqual(query["redirect_uri"], [f"{self.public_url}/auth/github/callback"])
        status, headers, body = self._callback(github_code, query["state"][0])
        if status != 302:
            return {"callback_status": status, "callback_body": body.decode("utf-8", errors="replace")}
        redirect = urllib.parse.urlsplit(_header(headers, "Location"))
        returned = urllib.parse.parse_qs(redirect.query)
        self.assertEqual(returned["state"], [CLIENT_STATE])
        self.assertEqual(returned["iss"], [self.public_url])
        self.assertTrue(redirect.geturl().startswith(REDIRECT_URI))
        status, _, token = _json_request(
            "POST",
            f"{self.public_url}/token",
            form_body={
                "grant_type": "authorization_code",
                "code": returned["code"][0],
                "redirect_uri": REDIRECT_URI,
                "client_id": client["client_id"],
                "code_verifier": verifier,
            },
        )
        self.assertEqual(status, 200, token)
        return token if isinstance(token, dict) else {}

    def test_health_and_discovery(self) -> None:
        status, _, body = _json_request("GET", f"{self.public_url}/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(body["auth"], "github_oauth")

        status, _, metadata = _json_request(
            "GET", f"{self.public_url}/.well-known/oauth-protected-resource/mcp"
        )
        self.assertEqual(status, 200)
        self.assertEqual(metadata["resource"], f"{self.public_url}/mcp")
        self.assertEqual(metadata["authorization_servers"], [self.public_url])
        self.assertEqual(metadata["scopes_supported"], ["mcp"])

        status, _, as_metadata = _json_request(
            "GET", f"{self.public_url}/.well-known/oauth-authorization-server"
        )
        self.assertEqual(status, 200)
        self.assertEqual(as_metadata["authorization_endpoint"], f"{self.public_url}/authorize")
        self.assertEqual(as_metadata["token_endpoint"], f"{self.public_url}/token")
        self.assertEqual(as_metadata["registration_endpoint"], f"{self.public_url}/register")
        self.assertEqual(as_metadata["revocation_endpoint"], f"{self.public_url}/revoke")

    def test_unauthenticated_mcp_is_rejected_with_challenge(self) -> None:
        status, headers, body = self._mcp_discover(None)
        self.assertEqual(status, 401)
        challenge = headers.get("WWW-Authenticate", "") or headers.get("www-authenticate", "")
        self.assertIn("Bearer", challenge)
        self.assertIn("resource_metadata=", challenge)
        self.assertIn("/.well-known/oauth-protected-resource/mcp", challenge)
        self.assertNotIn("result", body)

    def test_registration_rejects_insecure_redirect_uri(self) -> None:
        status, body = self._register("http://example.com/callback")
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("error"), "invalid_redirect_uri")

    def test_full_oauth_flow_mcp_access_refresh_and_revoke(self) -> None:
        token = self._full_login("good-code")
        access = token["access_token"]
        self.assertEqual(token["token_type"], "Bearer")
        self.assertEqual(token["scope"], "mcp")

        status, _, discovered = self._mcp_discover(access)
        self.assertEqual(status, 200, discovered)
        self.assertIn("2026-07-28", discovered["result"]["supportedVersions"])

        # Perform a fresh login with a known client ID to test refresh + revoke end-to-end.
        status, client = self._register()
        self.assertEqual(status, 201, client)
        verifier, challenge = self._pkce()
        status, _, github_url = self._authorize(client["client_id"], challenge)
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(github_url).query)["state"][0]
        status, headers, _ = self._callback("good-code", state)
        self.assertEqual(status, 302)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(_header(headers, "Location")).query)["code"][0]
        status, _, token = _json_request(
            "POST",
            f"{self.public_url}/token",
            form_body={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": client["client_id"],
                "code_verifier": verifier,
            },
        )
        self.assertEqual(status, 200, token)
        old_access = token["access_token"]
        old_refresh = token["refresh_token"]

        status, _, refreshed = _json_request(
            "POST",
            f"{self.public_url}/token",
            form_body={
                "grant_type": "refresh_token",
                "refresh_token": old_refresh,
                "client_id": client["client_id"],
            },
        )
        self.assertEqual(status, 200, refreshed)
        new_access = refreshed["access_token"]
        self.assertNotEqual(new_access, old_access)
        status, _, _ = self._mcp_discover(old_access)
        self.assertEqual(status, 401)
        status, _, _ = self._mcp_discover(new_access)
        self.assertEqual(status, 200)

        # The old refresh token is single-use.
        status, _, _ = _json_request(
            "POST",
            f"{self.public_url}/token",
            form_body={
                "grant_type": "refresh_token",
                "refresh_token": old_refresh,
                "client_id": client["client_id"],
            },
        )
        self.assertEqual(status, 400)

        status, _, _ = _json_request(
            "POST",
            f"{self.public_url}/revoke",
            form_body={"token": new_access, "client_id": client["client_id"]},
        )
        self.assertEqual(status, 200)
        status, _, _ = self._mcp_discover(new_access)
        self.assertEqual(status, 401)

    def test_denied_user_is_rejected_and_audited(self) -> None:
        result = self._full_login("denied-code")
        self.assertEqual(result.get("callback_status"), 403, result)
        self.assertIn("mallory", result.get("callback_body", ""))
        self.assertNotIn("access_token", result)
        audit = (self.home / ".local" / "state" / "local-mcp" / "audit.jsonl").read_text(encoding="utf-8")
        self.assertIn("github_oauth", audit)
        self.assertIn("mallory", audit)

    def test_org_member_is_allowed(self) -> None:
        token = self._full_login("org-code")
        status, _, _ = self._mcp_discover(token["access_token"])
        self.assertEqual(status, 200)

    def test_invalid_callback_state_is_rejected(self) -> None:
        status, _, body = self._callback("good-code", "not-a-real-state")
        self.assertEqual(status, 400)
        self.assertIn(b"expired", body)


class RemoteOAuthIntegrationTests(GitHubOAuthIntegrationTests):
    server_script = "remote_server.py"
    auth_filename = "remote-auth.json"

    def test_independent_token_storage(self):
        self._full_login()
        state = self.home / ".local" / "state" / "local-mcp"
        self.assertTrue((state / "remote-oauth.json").is_file())
        self.assertFalse((state / "oauth.json").exists())
        self.assertFalse((self.home / ".config" / "local-mcp" / "auth.json").exists())

    def test_authenticated_source_editing(self):
        token = self._full_login()["access_token"]
        def call(name, args, access=token):
            headers = {"Accept": "application/json, text/event-stream",
                       "MCP-Protocol-Version": "2026-07-28", "MCP-Method": "tools/call",
                       "mcp-name": name}
            if access:
                headers["Authorization"] = "Bearer " + access
            payload = {"jsonrpc": "2.0", "id": 12, "method": "tools/call",
                       "params": {"name": name, "arguments": args,
                                  "_meta": DISCOVER_ENVELOPE["params"]["_meta"]}}
            status, _, body = _json_request("POST", self.public_url + "/mcp", json_body=payload, headers=headers)
            if status != 200:
                return status, body
            return status, json.loads(body["result"]["content"][0]["text"])
        args = {"workspace": str(self.project), "path": "app.py", "content": "print(1)\n"}
        self.assertEqual(call("write_file", args, None)[0], 401)
        self.assertFalse((self.project / "app.py").exists())
        status, result = call("write_file", args)
        self.assertEqual(status, 200, result)
        self.assertTrue(result["ok"], result)
        status, result = call("edit_file", {"workspace": str(self.project), "path": "app.py", "old_text": "1", "new_text": "2"})
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.project / "app.py").read_text(), "print(2)\n")
        status, result = call("read_file", {"workspace": str(self.project), "path": "app.py"})
        self.assertEqual(result["content"], "print(2)\n")
        status, result = call("read_file", {"workspace": str(self.project), "path": "../outside.txt"})
        self.assertFalse(result["ok"], result)


class CloudflareHelperTests(unittest.TestCase):
    def test_cloudflared_run_prefers_token_and_requires_credentials(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        script = repo / "cloudflared-run"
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
