"""Cross-era request validation for the dual-era Streamable HTTP endpoint.

The MCP SDK routes HTTP requests solely by the MCP-Protocol-Version header.
Requests with an absent or legacy header therefore reach the legacy transport,
which would otherwise ignore modern per-request metadata. This middleware closes
that gap; all successful requests are still served by the SDK.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pydantic_core
from mcp.server.streamable_http import check_accept_headers
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, TransportSecurityMiddleware
from mcp.shared.inbound import (
    MCP_PROTOCOL_VERSION_HEADER,
    NAME_BEARING_METHODS,
    InboundLadderRejection,
    classify_inbound_request,
    decode_header_value,
    unsupported_protocol_version_rejection,
)
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    CLIENT_INFO_META_KEY,
    HEADER_MISMATCH,
    INVALID_PARAMS,
    INVALID_REQUEST,
    JSONRPCNotification,
    JSONRPCRequest,
    PROTOCOL_VERSION_META_KEY,
)
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def _rejection(message: dict[str, Any], version_header: str | None, headers: Mapping[str, str]) -> InboundLadderRejection | None:
    """Return a rejection for a request that the SDK would route to legacy HTTP."""
    params = message.get("params")
    params = params if isinstance(params, dict) else {}
    meta = params.get("_meta")
    is_discover = message.get("method") == "server/discover"

    if isinstance(meta, dict) and PROTOCOL_VERSION_META_KEY in meta:
        version = meta[PROTOCOL_VERSION_META_KEY]
        if not isinstance(version, str):
            return InboundLadderRejection(
                code=INVALID_PARAMS,
                message=f"params._meta[{PROTOCOL_VERSION_META_KEY!r}] must be a string",
            )
        if version_header is not None and version_header != version:
            return InboundLadderRejection(
                code=HEADER_MISMATCH,
                message=f"{MCP_PROTOCOL_VERSION_HEADER} header does not match the request envelope's protocol version",
            )
        if version in MODERN_PROTOCOL_VERSIONS or is_discover:
            # The header is absent here, or it is a legacy version that matched
            # the body's legacy version. Let the SDK classifier produce the
            # standard modern error without executing the request.
            verdict = classify_inbound_request(message, headers=headers)
            if isinstance(verdict, InboundLadderRejection):
                return verdict
            return InboundLadderRejection(
                code=HEADER_MISMATCH,
                message="modern MCP requests require a matching MCP-Protocol-Version header",
            )
        if version not in HANDSHAKE_PROTOCOL_VERSIONS:
            return unsupported_protocol_version_rejection(version)
        if version_header is None:
            return InboundLadderRejection(
                code=HEADER_MISMATCH,
                message=f"{MCP_PROTOCOL_VERSION_HEADER} header is required when params._meta declares a protocol version",
            )
        # Consistent legacy metadata remains on the legacy transport.
        return None

    partial_modern = isinstance(meta, dict) and (
        CLIENT_CAPABILITIES_META_KEY in meta or CLIENT_INFO_META_KEY in meta
    )
    if is_discover or (partial_modern and message.get("method") != "initialize"):
        verdict = classify_inbound_request(message, headers=None)
        if isinstance(verdict, InboundLadderRejection):
            return verdict
    return None


# SEP-2663 removed these 2025-11-25 task methods from the tasks extension; a
# 2026-07-28 client calling them MUST get -32601 (Method not found), even when it
# sends the Mcp-Name header it uses for the remaining tasks/* methods.
REMOVED_TASK_METHODS = frozenset({"tasks/result", "tasks/list"})


CACHEABLE_RESPONSE_METHODS = (
    "tools/list",
    "prompts/list",
    "resources/list",
    "resources/templates/list",
    "resources/read",
)


def parse_cache_config(config: Any) -> dict[str, dict[str, Any]]:
    """Validate optional configuration and resolve cache hints for each method."""
    if not isinstance(config, dict):
        raise ValueError("cache configuration must be an object")

    def fields(value: Any, where: str, allowed: set[str]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError(f"{where} must be an object")
        unknown = set(value) - allowed
        if unknown:
            raise ValueError(f"{where} contains unknown fields: {', '.join(sorted(map(str, unknown)))}")
        result: dict[str, Any] = {}
        if "ttlMs" in value:
            ttl = value["ttlMs"]
            if type(ttl) is not int or ttl < 0:
                raise ValueError(f"{where}.ttlMs must be a non-negative integer")
            result["ttlMs"] = ttl
        if "cacheScope" in value:
            scope = value["cacheScope"]
            if not isinstance(scope, str) or scope not in ("private", "public"):
                raise ValueError(f"{where}.cacheScope must be 'private' or 'public'")
            result["cacheScope"] = scope
        return result

    base = {"ttlMs": 0, "cacheScope": "private"}
    base.update(fields(config, "cache", {"ttlMs", "cacheScope", "methods"}))
    overrides = config.get("methods", {})
    if not isinstance(overrides, dict):
        raise ValueError("cache.methods must be an object")
    unknown_methods = set(overrides) - set(CACHEABLE_RESPONSE_METHODS)
    if unknown_methods:
        raise ValueError("cache.methods contains unsupported methods: " + ", ".join(sorted(map(str, unknown_methods))))
    resolved: dict[str, dict[str, Any]] = {}
    for method in CACHEABLE_RESPONSE_METHODS:
        resolved[method] = dict(base)
        if method in overrides:
            resolved[method].update(fields(overrides[method], f"cache.methods[{method!r}]", {"ttlMs", "cacheScope"}))
    return resolved


def _safe_id(message: Any) -> str | int | None:
    if not isinstance(message, dict):
        return None
    value = message.get("id")
    if isinstance(value, bool):
        return None
    return value if isinstance(value, (str, int)) else None


class ProtocolMetadataMiddleware:
    """Validate version metadata on POST requests to the MCP endpoint.

    This must run inside the authentication middleware.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        mcp_server: Any,
        path: str = "/mcp",
        max_body_size: int = DEFAULT_MAX_REQUEST_BODY_SIZE,
        cache: Any = None,
    ) -> None:
        self.app = app
        self.mcp_server = mcp_server
        self.path = path
        self.max_body_size = max_body_size
        self.cache = parse_cache_config({} if cache is None else cache)

    def _routing_rejection(self, message: dict[str, Any], scope: Scope, *, notification: bool = False) -> InboundLadderRejection | None:
        headers: dict[bytes, list[str]] = {b"mcp-method": [], b"mcp-name": []}
        for name, value in scope.get("headers", []):
            key = name.lower()
            if key in headers:
                headers[key].append(value.decode("latin-1"))
        methods = headers[b"mcp-method"]
        names = headers[b"mcp-name"]
        for key, label in ((b"mcp-method", "Mcp-Method"), (b"mcp-name", "Mcp-Name")):
            if len(headers[key]) > 1:
                return InboundLadderRejection(code=HEADER_MISMATCH, message=f"{label} header appears more than once")

        method = message["method"]
        if names and not methods:
            return InboundLadderRejection(code=HEADER_MISMATCH, message="Mcp-Name header requires an Mcp-Method header")
        if not methods and not notification:
            return InboundLadderRejection(code=HEADER_MISMATCH, message="Mcp-Method header is required for modern MCP requests")
        if methods and methods[0] != method:
            return InboundLadderRejection(code=HEADER_MISMATCH, message="Mcp-Method header does not match the request body's method")

        if method in REMOVED_TASK_METHODS:
            # Let the method lookup answer -32601 whatever Mcp-Name a legacy-minded client sent.
            return None
        name_key = NAME_BEARING_METHODS.get(method)
        if name_key is None:
            lowlevel = getattr(self.mcp_server, "_lowlevel_server", self.mcp_server)
            get_method = getattr(lowlevel, "get_method", None)
            declared = get_method(method) if callable(get_method) else None
            custom_key = getattr(declared, "name_param", None)
            if isinstance(custom_key, str):
                name_key = custom_key
        if name_key is None:
            if names:
                return InboundLadderRejection(
                    code=HEADER_MISMATCH,
                    message=f"Mcp-Name header is not applicable to method {method!r}",
                )
            return None

        params = message.get("params")
        expected = params.get(name_key) if isinstance(params, dict) else None
        if names:
            if not isinstance(expected, str) or decode_header_value(names[0]) != expected:
                return InboundLadderRejection(
                    code=HEADER_MISMATCH,
                    message=f"Mcp-Name header does not match the request body's params.{name_key}",
                )
        elif not notification and expected is not None:
            return InboundLadderRejection(code=HEADER_MISMATCH, message=f"Mcp-Name header is required for method {method!r}")
        return None

    def _modern_rejection(self, decoded: Any, scope: Scope, request: Request) -> InboundLadderRejection | None:
        if isinstance(decoded, list):
            return InboundLadderRejection(
                code=INVALID_REQUEST,
                message="Modern MCP requests must be a single JSON-RPC object; batches are not supported",
            )
        if not isinstance(decoded, dict):
            return None  # Preserve the SDK's parse and invalid-request errors.
        notification = "id" not in decoded
        try:
            if notification:
                JSONRPCNotification.model_validate(decoded)
            else:
                JSONRPCRequest.model_validate(decoded)
        except ValidationError:
            return None
        if not isinstance(decoded.get("method"), str):
            return None

        if not notification:
            lowlevel = getattr(self.mcp_server, "_lowlevel_server", self.mcp_server)
            get_method = getattr(lowlevel, "get_method", None)
            declared = get_method(decoded["method"]) if callable(get_method) else None
            custom_key = getattr(declared, "name_param", None)
            # Preserve the existing precedence of envelope and version errors.
            verdict = classify_inbound_request(
                decoded,
                headers=request.headers,
                name_param=custom_key if isinstance(custom_key, str) else None,
            )
            if isinstance(verdict, InboundLadderRejection):
                return verdict
        return self._routing_rejection(decoded, scope, notification=notification)

    def _cache_sender(self, send: Send, message: dict[str, Any]) -> Send:
        method = message["method"]
        params = message.get("params")
        hints = dict(self.cache[method])
        # Multi-round-trip retries depend on inputs outside the cache key.
        if isinstance(params, dict) and any(
            params.get(key) is not None
            for key in ("inputResponses", "requestState", "input_responses", "request_state")
        ):
            hints = {"ttlMs": 0, "cacheScope": "private"}

        start: Message | None = None
        chunks: list[bytes] = []
        buffering = False

        async def wrapped(event: Message) -> None:
            nonlocal start, buffering
            if event["type"] == "http.response.start":
                headers = {key.lower(): value for key, value in event.get("headers", [])}
                content_type = headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
                buffering = (
                    event["status"] == 200
                    and content_type == b"application/json"
                    and headers.get(b"content-encoding", b"identity").lower() == b"identity"
                )
                if buffering:
                    start = event
                    return
                await send(event)
                return
            if buffering and event["type"] == "http.response.body":
                chunks.append(event.get("body", b""))
                if event.get("more_body", False):
                    return
                data = b"".join(chunks)
                try:
                    decoded = json.loads(data)
                except ValueError:
                    decoded = None
                assert start is not None
                if (
                    isinstance(decoded, dict)
                    and isinstance(decoded.get("result"), dict)
                    and "error" not in decoded
                    and decoded["result"].get("resultType", "complete") == "complete"
                ):
                    result = decoded["result"]
                    if any(result.get(key) != value for key, value in hints.items()):
                        result.update(hints)
                        data = json.dumps(decoded, separators=(",", ":")).encode("utf-8")
                        start = dict(start)
                        start["headers"] = [
                            (key, value) for key, value in start.get("headers", [])
                            if key.lower() not in (b"content-length", b"etag", b"content-md5")
                        ] + [(b"content-length", str(len(data)).encode("ascii"))]
                buffering = False
                await send(start)
                await send({**event, "body": data})
                return
            await send(event)

        return wrapped

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        root = scope.get("root_path", "")
        relative = path
        if root and path.startswith(root) and (path == root or path[len(root)] == "/"):
            relative = path[len(root):]
        if path != self.path and relative != self.path:
            await self.app(scope, receive, send)
            return

        versions = [
            value.decode("latin-1")
            for name, value in scope.get("headers", [])
            if name.lower() == b"mcp-protocol-version"
        ]
        version_header = versions[0] if versions else None
        duplicate = len(versions) > 1
        modern = version_header in MODERN_PROTOCOL_VERSIONS
        if not duplicate and version_header is not None and version_header not in HANDSHAKE_PROTOCOL_VERSIONS and not modern:
            # Unknown headers remain the SDK's responsibility.
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        manager = self.mcp_server.session_manager
        security_error = await TransportSecurityMiddleware(manager.security_settings).validate_request(
            request, is_post=True
        )
        try:
            declared = int(request.headers.get("content-length", "0"))
        except ValueError:
            declared = 0
        if declared > self.max_body_size:
            await Response("Request body too large", status_code=413)(scope, receive, send)
            return

        chunks: list[bytes] = []
        size = 0
        disconnect: Message | None = None
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                disconnect = event
                break
            if event["type"] == "http.request":
                chunk = event.get("body", b"")
                size += len(chunk)
                if size > self.max_body_size:
                    await Response("Request body too large", status_code=413)(scope, receive, send)
                    return
                chunks.append(chunk)
                if not event.get("more_body", False):
                    break
        body = b"".join(chunks)

        pending: list[Message] = []
        if disconnect is not None:
            pending.append(disconnect)
        else:
            pending.append({"type": "http.request", "body": body, "more_body": False})

        async def replay() -> Message:
            if pending:
                return pending.pop(0)
            return await receive()

        if disconnect is not None:
            await self.app(scope, replay, send)
            return

        try:
            decoded = pydantic_core.from_json(body)
        except ValueError:
            decoded = None

        rejection: InboundLadderRejection | None = None
        if duplicate:
            rejection = InboundLadderRejection(
                code=HEADER_MISMATCH,
                message=f"{MCP_PROTOCOL_VERSION_HEADER} header appears more than once",
            )
        elif modern:
            # The SDK rejects duplicated routing headers before classifying requests.
            duplicates = [
                label for key, label in ((b"mcp-method", "Mcp-Method"), (b"mcp-name", "Mcp-Name"))
                if sum(1 for name, _ in scope.get("headers", []) if name.lower() == key) > 1
            ]
            valid_message = False
            if duplicates and isinstance(decoded, dict):
                try:
                    if "id" in decoded:
                        JSONRPCRequest.model_validate(decoded)
                    else:
                        JSONRPCNotification.model_validate(decoded)
                    valid_message = True
                except ValidationError:
                    pass
            if duplicates and valid_message:
                rejection = InboundLadderRejection(
                    code=HEADER_MISMATCH,
                    message=f"{duplicates[0]} header appears more than once",
                )
            else:
                rejection = self._modern_rejection(decoded, scope, request)
        elif isinstance(decoded, dict) and "id" in decoded:
            try:
                JSONRPCRequest.model_validate(decoded)
            except ValidationError:
                pass  # The SDK returns the standard invalid-request error.
            else:
                rejection = _rejection(decoded, version_header, request.headers)

        if rejection is not None:
            # Preserve transport-security precedence over metadata errors.
            if security_error is not None:
                await security_error(scope, replay, send)
                return
            has_json, _ = check_accept_headers(request)
            if not has_json:
                await Response(status_code=406)(scope, replay, send)
                return
            error: dict[str, Any] = {"code": rejection.code, "message": rejection.message}
            if rejection.data is not None:
                error["data"] = rejection.data
            response = JSONResponse(
                {"jsonrpc": "2.0", "id": _safe_id(decoded), "error": error},
                status_code=400,
            )
            await response(scope, replay, send)
            return

        response_send = send
        if (
            modern
            and isinstance(decoded, dict)
            and "id" in decoded
            and isinstance(decoded.get("method"), str)
            and decoded["method"] in self.cache
        ):
            response_send = self._cache_sender(send, decoded)
        await self.app(scope, replay, response_send)
