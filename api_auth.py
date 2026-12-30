"""Static Bearer / API-key authentication for the Simple MCP HTTP endpoint.

``~/.config/local-mcp/auth.json`` stores only SHA-256 digests of API keys:

    {
      "enabled": true,
      "keys": [
        {"name": "grok", "sha256": "<64 lowercase hex characters>"},
        {"name": "muse", "sha256": "<64 lowercase hex characters>"}
      ]
    }

When the file is absent (or ``enabled`` is false) authentication is disabled and
the server stays localhost-only by convention. When enabled, every route except
``/healthz`` requires ``Authorization: Bearer <key>`` (or ``X-API-Key: <key>``).
There is no OAuth flow or login redirect: anyone with a configured key is allowed.
A key named ``muse`` is a dedicated participant identity and is recorded in the
ASGI scope for workflow author mapping. Other key names keep the existing
transport-based Grok/Dot behaviour in ``server.py``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import Path
from typing import Any

import security

AUTH_CONFIG_PATH = security.CONFIG_PATH.parent / "auth.json"
MIN_KEY_LENGTH = 20
PUBLIC_PATHS = frozenset({"/healthz"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PARTICIPANT_BY_KEY_NAME = {"muse": "muse"}


class ApiAuthConfigError(ValueError):
    """Raised when auth.json exists but is invalid (fail closed)."""


def hash_api_key(token: str) -> str:
    """Return the lowercase SHA-256 hex digest stored in auth.json."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def valid_api_key_shape(token: str) -> bool:
    return (
        isinstance(token, str)
        and len(token) >= MIN_KEY_LENGTH
        and "REPLACE" not in token
        and not any(ch.isspace() or ord(ch) < 32 for ch in token)
    )


def participant_for_key_name(name: str | None) -> str | None:
    """Return the dedicated participant for a key name, if one is mapped."""
    if not isinstance(name, str):
        return None
    return PARTICIPANT_BY_KEY_NAME.get(name.strip().lower())


def authenticated_participant(scope: Any) -> str | None:
    """Return the participant recorded by the auth middleware for this scope."""
    if not isinstance(scope, dict):
        return None
    participant = scope.get("api_key_participant")
    return participant if participant == "muse" else None


def load_api_keys(path: Path | None = None) -> list[tuple[str, str]] | None:
    """Return ``[(name, sha256), ...]`` or ``None`` when auth is disabled."""
    config_path = path or AUTH_CONFIG_PATH
    try:
        raw = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ApiAuthConfigError(f"cannot read {config_path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ApiAuthConfigError(f"invalid JSON in {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ApiAuthConfigError("auth.json must contain a JSON object")
    if not data.get("enabled", False):
        return None
    keys = data.get("keys")
    if not isinstance(keys, list) or not keys:
        raise ApiAuthConfigError("auth.json requires a non-empty 'keys' array")
    result: list[tuple[str, str]] = []
    seen_digests: set[str] = set()
    for index, item in enumerate(keys):
        if not isinstance(item, dict):
            raise ApiAuthConfigError(f"keys[{index}] must be an object")
        name = str(item.get("name") or "").strip()
        digest = str(item.get("sha256") or "").strip().lower()
        if not name:
            raise ApiAuthConfigError(f"keys[{index}].name is required")
        if not _SHA256_RE.fullmatch(digest):
            raise ApiAuthConfigError(
                f"keys[{index}].sha256 must be a 64-character lowercase hex SHA-256 digest"
            )
        if digest in seen_digests:
            continue
        seen_digests.add(digest)
        result.append((name, digest))
    if not result:
        raise ApiAuthConfigError("auth.json requires at least one usable API key")
    return result


def _bearer_token(headers: list[tuple[bytes, bytes]]) -> tuple[str | None, bool]:
    """Extract a token from Authorization: Bearer or X-API-Key headers."""
    authorization: str | None = None
    api_key: str | None = None
    for raw_name, raw_value in headers:
        name = raw_name.decode("latin-1").lower()
        if name == "authorization":
            authorization = raw_value.decode("latin-1").strip()
        elif name == "x-api-key":
            api_key = raw_value.decode("latin-1").strip()
    if authorization:
        scheme, sep, value = authorization.partition(" ")
        if sep and scheme.lower() == "bearer":
            return value.strip() or None, True
        return None, True
    if api_key:
        return api_key, True
    return None, False


class StaticBearerAuthMiddleware:
    """Require a configured static Bearer/API key on every non-public route."""

    def __init__(
        self,
        app: Any,
        *,
        keys: list[tuple[str, str]],
        public_paths: frozenset[str] = PUBLIC_PATHS,
    ) -> None:
        self.app = app
        self._keys = tuple(keys)
        self._public_paths = public_paths

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        method = (scope.get("method") or "GET").upper()
        if path in self._public_paths and method in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return

        token, had_auth_header = _bearer_token(list(scope.get("headers") or []))
        if token is not None:
            digest = hash_api_key(token)
            matched_name: str | None = None
            for name, expected in self._keys:
                if hmac.compare_digest(digest, expected) and matched_name is None:
                    matched_name = name
            if matched_name is not None:
                scope["api_key_name"] = matched_name
                participant = participant_for_key_name(matched_name)
                if participant is not None:
                    scope["api_key_participant"] = participant
                await self.app(scope, receive, send)
                return

        challenge = 'Bearer realm="mcp"'
        body: dict[str, str] = {
            "error": "invalid_token" if had_auth_header else "unauthorized",
            "error_description": "Valid API key required",
        }
        if had_auth_header:
            challenge += ', error="invalid_token"'
        payload = json.dumps(body).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                    (b"www-authenticate", challenge.encode("latin-1")),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})
