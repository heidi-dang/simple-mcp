"""Cross-era request validation for the dual-era Streamable HTTP endpoint.

The MCP SDK routes HTTP requests solely by the MCP-Protocol-Version header.
Requests with an absent or legacy header therefore reach the legacy transport,
which would otherwise ignore modern per-request metadata. This middleware closes
that gap; all successful requests are still served by the SDK.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pydantic_core
from mcp.server.streamable_http import check_accept_headers
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, TransportSecurityMiddleware
from mcp.shared.inbound import (
    MCP_PROTOCOL_VERSION_HEADER,
    InboundLadderRejection,
    classify_inbound_request,
    unsupported_protocol_version_rejection,
)
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    CLIENT_INFO_META_KEY,
    HEADER_MISMATCH,
    INVALID_PARAMS,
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
    ) -> None:
        self.app = app
        self.mcp_server = mcp_server
        self.path = path
        self.max_body_size = max_body_size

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
        if not duplicate and version_header is not None and version_header not in HANDSHAKE_PROTOCOL_VERSIONS:
            # Modern and unknown headers are fully validated by the SDK.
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

        await self.app(scope, replay, send)
