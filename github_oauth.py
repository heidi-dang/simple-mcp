"""GitHub-backed OAuth 2.1 authorization for the remote Simple MCP endpoint.

The MCP server acts as its own OAuth authorization server and delegates user
identity to GitHub. Standard MCP clients discover the server through
``/.well-known/oauth-protected-resource/mcp``, register with Dynamic Client
Registration, complete Authorization Code + PKCE, and are redirected to GitHub
for login. Only GitHub users / organization members explicitly allowed in
``~/.config/local-mcp/auth.json`` receive an access token.

The GitHub access token is used once to read the user's profile (and optional
organization memberships) and is never stored. Locally issued access/refresh
tokens are stored hashed in ``~/.local/state/local-mcp/oauth.json`` (mode 600).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

import security

SCOPE = "mcp"
AUTH_CONFIG_PATH = security.CONFIG_PATH.parent / "auth.json"
OAUTH_STATE_PATH = security.STATE / "oauth.json"

DEFAULT_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
DEFAULT_TOKEN_URL = "https://github.com/login/oauth/access_token"
DEFAULT_USER_URL = "https://api.github.com/user"
DEFAULT_ORGS_URL = "https://api.github.com/user/orgs"

MAX_REDIRECT_URIS = 10
MAX_STORED_CLIENTS = 2000


class OAuthConfigError(ValueError):
    """Raised when ~/.config/local-mcp/auth.json is present but invalid."""


class OAuthFlowError(RuntimeError):
    """User-facing OAuth callback failure (message is safe to display)."""


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        raise OAuthConfigError("expected a list or comma-separated string")
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
    return result


def _normalize_public_url(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise OAuthConfigError("public_url must be a non-empty URL")
    url = raw.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("https", "http"):
        raise OAuthConfigError("public_url must use https (or http for loopback tests)")
    if not parsed.hostname or parsed.query or parsed.fragment:
        raise OAuthConfigError("public_url must be an origin without query or fragment")
    if parsed.path not in ("", "/"):
        raise OAuthConfigError("public_url must not include a path (the tunnel must map the host root)")
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise OAuthConfigError("public_url must use https for non-loopback hosts")
    return url


def load_auth_config(config_path: Path | None = None) -> dict[str, Any] | None:
    """Return validated auth config, or None when GitHub OAuth is disabled."""
    config_path = config_path or AUTH_CONFIG_PATH
    try:
        raw = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OAuthConfigError(f"cannot read {config_path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise OAuthConfigError(f"invalid JSON in {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise OAuthConfigError("auth.json must contain a JSON object")
    if not data.get("enabled", False):
        return None

    public_url = _normalize_public_url(data.get("public_url"))
    github = data.get("github")
    if not isinstance(github, dict):
        raise OAuthConfigError("auth.json requires a 'github' object")
    client_id = str(github.get("client_id") or "").strip()
    client_secret = str(github.get("client_secret") or "").strip()
    if not client_id or not client_secret:
        raise OAuthConfigError("github.client_id and github.client_secret are required")

    allowed_users = [u.casefold() for u in _as_str_list(github.get("allowed_users"))]
    allowed_orgs = [o.casefold() for o in _as_str_list(github.get("allowed_orgs"))]
    allowed_user_ids: list[int] = []
    for item in _as_str_list(github.get("allowed_user_ids")):
        try:
            allowed_user_ids.append(int(item))
        except ValueError as exc:
            raise OAuthConfigError(f"invalid GitHub user id: {item}") from exc
    if not (allowed_users or allowed_orgs or allowed_user_ids):
        raise OAuthConfigError(
            "configure at least one of github.allowed_users, github.allowed_user_ids, or github.allowed_orgs"
        )

    def _ttl(name: str, default: int, minimum: int) -> int:
        try:
            value = int(data.get(name, default))
        except (TypeError, ValueError) as exc:
            raise OAuthConfigError(f"{name} must be an integer") from exc
        if value < minimum:
            raise OAuthConfigError(f"{name} must be >= {minimum}")
        return value

    normalized = dict(data)
    normalized.update(
        {
            "enabled": True,
            "public_url": public_url,
            "access_token_ttl": _ttl("access_token_ttl", 3600, 60),
            "refresh_token_ttl": _ttl("refresh_token_ttl", 30 * 24 * 3600, 300),
            "auth_code_ttl": _ttl("auth_code_ttl", 300, 30),
            "pending_ttl": _ttl("pending_ttl", 600, 60),
            "github": {
                **github,
                "client_id": client_id,
                "client_secret": client_secret,
                "allowed_users": allowed_users,
                "allowed_orgs": allowed_orgs,
                "allowed_user_ids": allowed_user_ids,
                "authorize_url": str(github.get("authorize_url") or DEFAULT_AUTHORIZE_URL),
                "token_url": str(github.get("token_url") or DEFAULT_TOKEN_URL),
                "user_url": str(github.get("user_url") or DEFAULT_USER_URL),
                "orgs_url": str(github.get("orgs_url") or DEFAULT_ORGS_URL),
            },
        }
    )
    return normalized


def _http_json(
    url: str,
    *,
    data: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> Any:
    body = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
    request_headers = {
        "Accept": "application/json",
        "User-Agent": "simple-mcp-github-oauth",
        **(headers or {}),
    }
    req = urllib.request.Request(url, data=body, headers=request_headers, method="POST" if body else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2_000_000)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(512).decode("utf-8", errors="replace").strip()
        except OSError:
            pass
        raise OAuthFlowError(f"GitHub request failed with HTTP {exc.code}{': ' + detail if detail else ''}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OAuthFlowError(f"Could not reach GitHub: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise OAuthFlowError("GitHub returned a non-JSON response") from exc


class GitHubOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """OAuth authorization server that authenticates users through GitHub."""

    def __init__(self, cfg: dict[str, Any], state_path: Path | None = None) -> None:
        self.cfg = cfg
        self.public_url = cfg["public_url"]
        self.resource_url = f"{self.public_url}/mcp"
        self.state_path = state_path or OAUTH_STATE_PATH
        self._lock = threading.RLock()
        self._state = self._load_state()

    # ------------------------------------------------------------------ state

    def _empty_state(self) -> dict[str, Any]:
        return {"clients": {}, "pending": {}, "codes": {}, "access_tokens": {}, "refresh_tokens": {}}

    def _load_state(self) -> dict[str, Any]:
        data = security.load_json(self.state_path, None)
        state = self._empty_state()
        if isinstance(data, dict):
            for key in state:
                if isinstance(data.get(key), dict):
                    state[key] = data[key]
        return state

    def _prune_locked(self) -> None:
        now = time.time()
        for section in ("pending", "codes", "access_tokens", "refresh_tokens"):
            bucket = self._state[section]
            for key in list(bucket):
                expires_at = bucket[key].get("expires_at")
                if expires_at is not None and float(expires_at) < now:
                    bucket.pop(key, None)
        clients = self._state["clients"]
        if len(clients) > MAX_STORED_CLIENTS:
            # Drop the oldest dynamic registrations if the store grows unbounded.
            ordered = sorted(clients.items(), key=lambda item: int(item[1].get("client_id_issued_at") or 0))
            for client_id, _ in ordered[: len(clients) - MAX_STORED_CLIENTS]:
                clients.pop(client_id, None)

    def _save_locked(self) -> None:
        self._prune_locked()
        security.atomic_write_json(self.state_path, self._state)

    # ---------------------------------------------------------------- clients

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._lock:
            raw = self._state["clients"].get(client_id)
            if not raw:
                return None
            try:
                return OAuthClientInformationFull.model_validate(raw)
            except ValueError:
                return None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = list(client_info.redirect_uris or [])
        if not uris or len(uris) > MAX_REDIRECT_URIS:
            raise RegistrationError("invalid_redirect_uri", "one to ten redirect_uris are required")
        for uri in uris:
            parsed = urllib.parse.urlsplit(str(uri))
            if parsed.fragment:
                raise RegistrationError("invalid_redirect_uri", "redirect URIs must not contain fragments")
            if parsed.scheme not in ("https", "http"):
                raise RegistrationError("invalid_redirect_uri", "redirect URIs must use https")
            if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
                raise RegistrationError(
                    "invalid_redirect_uri", "http redirect URIs are only allowed for loopback clients"
                )
        with self._lock:
            self._state["clients"][client_info.client_id] = client_info.model_dump(mode="json")
            self._save_locked()

    # -------------------------------------------------------------- authorize

    def _callback_url(self) -> str:
        return f"{self.public_url}/auth/github/callback"

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and str(params.resource).rstrip("/") != self.resource_url:
            raise AuthorizeError("invalid_target", "resource does not match this MCP server")
        state = secrets.token_urlsafe(32)
        pending = {
            "client_id": client.client_id,
            "params": params.model_dump(mode="json"),
            "expires_at": time.time() + int(self.cfg["pending_ttl"]),
        }
        with self._lock:
            self._state["pending"][_hash(state)] = pending
            self._save_locked()
        github = self.cfg["github"]
        scope = "read:user"
        if github["allowed_orgs"]:
            scope += " read:org"
        query = urllib.parse.urlencode(
            {
                "client_id": github["client_id"],
                "redirect_uri": self._callback_url(),
                "scope": scope,
                "state": state,
                "allow_signup": "false",
            }
        )
        separator = "&" if "?" in github["authorize_url"] else "?"
        return f"{github['authorize_url']}{separator}{query}"

    def _is_user_allowed(self, login: str, user_id: int, orgs: list[str] | None) -> bool:
        github = self.cfg["github"]
        if login.casefold() in github["allowed_users"]:
            return True
        if user_id in github["allowed_user_ids"]:
            return True
        if github["allowed_orgs"] and orgs:
            if any(org.casefold() in github["allowed_orgs"] for org in orgs):
                return True
        return False

    def _github_identity(self, github_code: str) -> tuple[dict[str, Any], list[str]]:
        github = self.cfg["github"]
        token_response = _http_json(
            github["token_url"],
            data={
                "client_id": github["client_id"],
                "client_secret": github["client_secret"],
                "code": github_code,
                "redirect_uri": self._callback_url(),
            },
        )
        if not isinstance(token_response, dict):
            raise OAuthFlowError("GitHub token exchange returned an invalid response")
        if token_response.get("error"):
            description = str(token_response.get("error_description") or token_response.get("error"))
            raise OAuthFlowError(f"GitHub rejected the authorization: {description}")
        github_token = str(token_response.get("access_token") or "")
        if not github_token:
            raise OAuthFlowError("GitHub did not return an access token")
        auth_headers = {"Authorization": f"Bearer {github_token}", "Accept": "application/vnd.github+json"}
        user = _http_json(github["user_url"], headers=auth_headers)
        if not isinstance(user, dict) or not user.get("login") or user.get("id") is None:
            raise OAuthFlowError("GitHub returned an invalid user profile")
        orgs: list[str] = []
        if github["allowed_orgs"]:
            try:
                org_data = _http_json(github["orgs_url"], headers=auth_headers)
            except OAuthFlowError:
                org_data = []
            if isinstance(org_data, list):
                orgs = [str(item.get("login")) for item in org_data if isinstance(item, dict) and item.get("login")]
        return user, orgs

    def _complete_callback_sync(self, github_code: str, state: str) -> str:
        now = time.time()
        with self._lock:
            pending = self._state["pending"].pop(_hash(state), None)
            self._save_locked()
        if not pending or float(pending.get("expires_at") or 0) < now:
            raise OAuthFlowError("Login session expired or was not started by this server. Please retry from your MCP client.")
        params = pending.get("params") or {}
        client_id = str(pending.get("client_id") or "")
        try:
            user, orgs = self._github_identity(github_code)
        except OAuthFlowError:
            security.audit("github_oauth", {"client_id": client_id}, "deny", "error", "GitHub identity exchange failed")
            raise
        login = str(user["login"])
        try:
            user_id = int(user["id"])
        except (TypeError, ValueError) as exc:
            raise OAuthFlowError("GitHub returned an invalid user id") from exc
        allowed = self._is_user_allowed(login, user_id, orgs)
        security.audit(
            "github_oauth",
            {"client_id": client_id, "login": login, "github_user_id": user_id, "orgs": orgs},
            "allow" if allowed else "deny",
            "ok" if allowed else "denied",
            "" if allowed else "GitHub user is not allowed",
        )
        if not allowed:
            raise PermissionError(login)

        code = secrets.token_urlsafe(32)
        scopes = list(params.get("scopes") or [SCOPE])
        record = {
            "client_id": client_id,
            "scopes": scopes,
            "expires_at": now + int(self.cfg["auth_code_ttl"]),
            "code_challenge": params.get("code_challenge", ""),
            "redirect_uri": params.get("redirect_uri"),
            "redirect_uri_provided_explicitly": bool(params.get("redirect_uri_provided_explicitly")),
            "resource": params.get("resource") or self.resource_url,
            "subject": f"github:{user_id}:{login}",
            "github_login": login,
            "github_user_id": user_id,
        }
        with self._lock:
            self._state["codes"][_hash(code)] = record
            self._save_locked()
        redirect = construct_redirect_uri(
            str(params["redirect_uri"]),
            code=code,
            state=params.get("state"),
            iss=self.public_url,
        )
        return redirect

    async def handle_callback(self, request: Any) -> Any:
        """Starlette route handler for GET /auth/github/callback."""
        from starlette.responses import HTMLResponse, RedirectResponse

        def page(message: str, status: int) -> HTMLResponse:
            body = (
                "<!doctype html><html><head><meta charset='utf-8'><title>Simple MCP authorization</title></head>"
                f"<body><h1>Simple MCP authorization</h1><p>{html.escape(message)}</p></body></html>"
            )
            return HTMLResponse(body, status_code=status, headers={"Cache-Control": "no-store"})

        params = request.query_params
        if params.get("error"):
            description = params.get("error_description") or params.get("error") or "authorization was cancelled"
            return page(f"GitHub authorization failed: {description}", 400)
        github_code = params.get("code") or ""
        state = params.get("state") or ""
        if not github_code or not state:
            return page("Missing OAuth code or state.", 400)
        try:
            redirect_url = await asyncio.to_thread(self._complete_callback_sync, github_code, state)
        except PermissionError as exc:
            login = str(exc)
            return page(
                f"The GitHub account '{login}' is not authorized to use this MCP server. "
                "Ask the operator to add it to github.allowed_users or an allowed organization.",
                403,
            )
        except OAuthFlowError as exc:
            return page(str(exc), 400)
        except Exception:
            security.audit("github_oauth", {"stage": "callback"}, "deny", "error", "unexpected callback failure")
            return page("Authorization failed due to an internal error.", 500)
        response = RedirectResponse(redirect_url, status_code=302)
        response.headers["Cache-Control"] = "no-store"
        return response

    # ------------------------------------------------------ authorization code

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._lock:
            record = self._state["codes"].get(_hash(authorization_code))
            if not record:
                return None
            try:
                return AuthorizationCode(
                    code=authorization_code,
                    scopes=list(record.get("scopes") or [SCOPE]),
                    expires_at=float(record["expires_at"]),
                    client_id=str(record["client_id"]),
                    code_challenge=str(record["code_challenge"]),
                    redirect_uri=record["redirect_uri"],
                    redirect_uri_provided_explicitly=bool(record.get("redirect_uri_provided_explicitly", True)),
                    resource=record.get("resource"),
                    subject=record.get("subject"),
                )
            except (KeyError, ValueError):
                return None

    def _issue_tokens_locked(
        self,
        *,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        subject: str | None,
        github_login: str | None,
        family: str | None = None,
    ) -> OAuthToken:
        now = time.time()
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(48)
        family = family or secrets.token_hex(16)
        access_record = {
            "client_id": client_id,
            "scopes": scopes,
            "expires_at": now + int(self.cfg["access_token_ttl"]),
            "resource": resource or self.resource_url,
            "subject": subject,
            "github_login": github_login,
            "family": family,
        }
        refresh_record = {
            "client_id": client_id,
            "scopes": scopes,
            "expires_at": now + int(self.cfg["refresh_token_ttl"]),
            "resource": resource or self.resource_url,
            "subject": subject,
            "github_login": github_login,
            "family": family,
        }
        self._state["access_tokens"][_hash(access_token)] = access_record
        self._state["refresh_tokens"][_hash(refresh_token)] = refresh_record
        self._save_locked()
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=int(self.cfg["access_token_ttl"]),
            scope=" ".join(scopes),
            refresh_token=refresh_token,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._lock:
            record = self._state["codes"].pop(_hash(authorization_code.code), None)
            if not record:
                raise TokenError("invalid_grant", "authorization code does not exist")
            try:
                return self._issue_tokens_locked(
                    client_id=client.client_id,
                    scopes=list(record.get("scopes") or [SCOPE]),
                    resource=record.get("resource"),
                    subject=record.get("subject"),
                    github_login=record.get("github_login"),
                )
            except Exception:
                self._save_locked()
                raise

    # ----------------------------------------------------------- refresh tokens

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        with self._lock:
            record = self._state["refresh_tokens"].get(_hash(refresh_token))
            if not record:
                return None
            try:
                return RefreshToken(
                    token=refresh_token,
                    client_id=str(record["client_id"]),
                    scopes=list(record.get("scopes") or [SCOPE]),
                    expires_at=int(record["expires_at"]) if record.get("expires_at") is not None else None,
                    resource=record.get("resource"),
                    subject=record.get("subject"),
                )
            except (KeyError, ValueError):
                return None

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        with self._lock:
            record = self._state["refresh_tokens"].pop(_hash(refresh_token.token), None)
            if not record or record.get("client_id") != client.client_id:
                raise TokenError("invalid_grant", "refresh token does not exist")
            old_family = record.get("family")
            if old_family:
                # Rotate the whole family: revoke the paired access token as well.
                for section in ("access_tokens", "refresh_tokens"):
                    bucket = self._state[section]
                    for key in [k for k, v in bucket.items() if v.get("family") == old_family]:
                        bucket.pop(key, None)
            return self._issue_tokens_locked(
                client_id=client.client_id,
                scopes=list(scopes or record.get("scopes") or [SCOPE]),
                resource=record.get("resource"),
                subject=record.get("subject"),
                github_login=record.get("github_login"),
            )

    # ------------------------------------------------------------- access tokens

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self._lock:
            record = self._state["access_tokens"].get(_hash(token))
            if not record:
                return None
            expires_at = record.get("expires_at")
            if expires_at is not None and int(float(expires_at)) < int(time.time()):
                return None
            return AccessToken(
                token=token,
                client_id=str(record.get("client_id") or ""),
                scopes=list(record.get("scopes") or [SCOPE]),
                expires_at=int(float(expires_at)) if expires_at is not None else None,
                resource=record.get("resource"),
                subject=record.get("subject"),
                claims={
                    "iss": self.public_url,
                    "github_login": record.get("github_login"),
                    **({"sub": record["subject"]} if record.get("subject") else {}),
                },
            )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        raw = getattr(token, "token", None)
        if not raw:
            return
        with self._lock:
            record = None
            for section in ("access_tokens", "refresh_tokens"):
                record = self._state[section].pop(_hash(raw), None)
                if record:
                    break
            family = (record or {}).get("family")
            if family:
                for section in ("access_tokens", "refresh_tokens"):
                    bucket = self._state[section]
                    for key in [k for k, v in bucket.items() if v.get("family") == family]:
                        bucket.pop(key, None)
            self._save_locked()


def load_github_oauth(config_path: Path | None = None, state_path: Path | None = None) -> tuple[AuthSettings, GitHubOAuthProvider] | None:
    """Build AuthSettings + provider when GitHub OAuth is enabled in auth.json."""
    cfg = load_auth_config(config_path)
    if cfg is None:
        return None
    provider = GitHubOAuthProvider(cfg, state_path)
    settings = AuthSettings(
        issuer_url=cfg["public_url"],
        resource_server_url=f"{cfg['public_url']}/mcp",
        service_documentation_url=None,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=[SCOPE],
            default_scopes=[SCOPE],
        ),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[SCOPE],
        scopes_supported=[SCOPE],
        validate_token_resource=True,
    )
    return settings, provider
