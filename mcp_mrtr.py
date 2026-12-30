"""Multi Round-Trip Requests (MRTR) for the MCP 2026-07-28 era.

In the 2026-07-28 protocol a server no longer sends ``elicitation/create``,
``sampling/createMessage`` or ``roots/list`` requests to the client. Instead a
``tools/call`` (or ``prompts/get`` / ``resources/read``) may answer with an
interim result::

    {"resultType": "input_required",
     "inputRequests": {"answer": {"method": "elicitation/create", "params": {...}}},
     "requestState": "v1.<sealed>"}

and the client retries the *same* request (new JSON-RPC id) with
``params.inputResponses`` keyed like ``inputRequests`` plus the exact
``params.requestState`` it received. The final result has
``resultType: "complete"``.

Wire framing (``resultType``, the ``inputRequests``/``inputResponses`` schemas,
and sealing/verifying ``requestState``) is done by MCP SDK 2.4.1. The SDK's
``RequestStateBoundary`` encrypts every outgoing ``requestState`` with
AES-256-GCM and binds it to the tool name, a digest of the arguments, an expiry,
the server audience and the caller principal; tampered, expired or replayed
state is rejected with ``-32602 "Invalid or expired requestState"`` before any
tool code runs. This module adds what is specific to this server: the principal
binding for static API keys, the plaintext state format, and per-key validation
of ``inputResponses`` against what the server actually asked for.

No server-side session is kept: everything a retry needs travels in the sealed
``requestState``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from typing import Any

from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS, ElicitResult, InputRequiredResult, ListRootsResult
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

import api_auth

STATE_VERSION = 1
STATE_TTL_SECONDS = 600.0
MAX_ROUNDS = 5
ANSWER_KEY = "answer"
ROOTS_KEY = "roots"
KNOWN_KEYS = (ANSWER_KEY, ROOTS_KEY)
MAX_QUESTION_CHARS = 2000
MAX_CHOICES = 20
MAX_CHOICE_CHARS = 200
MAX_ANSWER_CHARS = 4000
MAX_ROOTS = 100


def is_modern(protocol_version: str | None) -> bool:
    """True when the request uses a protocol era that supports MRTR."""
    return protocol_version in MODERN_PROTOCOL_VERSIONS


def api_key_principal(ctx: Any) -> str | None:
    """Bind ``requestState`` to the API key that authenticated the request.

    The static bearer middleware does not populate the SDK's access-token
    context, so the SDK's default principal binding would be ``None``. The
    principal here is the SHA-256 of the presented key (never the key itself);
    it only ever appears inside the encrypted state envelope, where the SDK
    hashes it again with a random salt. Returns ``None`` when no key was sent
    (localhost mode without API-key authentication).
    """
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None)
    raw = getattr(headers, "raw", None)
    if not raw:
        return None
    token, _ = api_auth._bearer_token(list(raw))
    return None if token is None else "api-key:" + api_auth.hash_api_key(token)


def request_state_security() -> RequestStateSecurity:
    """AES-256-GCM protection under a process-local key, bound to the API key.

    State minted before a restart is rejected with -32602; the client simply
    starts the request again. This matches the single-process deployment.
    """
    return RequestStateSecurity(keys=[os.urandom(32)], ttl=STATE_TTL_SECONDS, bind_principal=api_key_principal)


def supports_form_elicitation(capabilities: Any) -> bool:
    """Form elicitation is declared by ``elicitation: {}`` or ``elicitation: {"form": {}}``."""
    elicitation = getattr(capabilities, "elicitation", None)
    if elicitation is None:
        return False
    return getattr(elicitation, "form", None) is not None or getattr(elicitation, "url", None) is None


def supports_roots(capabilities: Any) -> bool:
    return getattr(capabilities, "roots", None) is not None


def invalid_input_responses(key: str | None, detail: str) -> MCPError:
    data: dict[str, Any] = {"reason": "invalid_input_responses", "detail": detail}
    if key is not None:
        data["key"] = key
    return MCPError(code=INVALID_PARAMS, message="Invalid inputResponses", data=data)


def invalid_request_state() -> MCPError:
    # Same wire error the SDK uses for state that fails verification.
    return MCPError(
        code=INVALID_PARAMS,
        message="Invalid or expired requestState",
        data={"reason": "invalid_request_state"},
    )


def elicitation_request(question: str, choices: Sequence[str] | None) -> dict[str, Any]:
    answer: dict[str, Any] = {"type": "string", "title": "Answer", "description": question}
    if choices:
        answer["enum"] = list(choices)
    return {
        "method": "elicitation/create",
        "params": {
            "mode": "form",
            "message": question,
            "requestedSchema": {
                "type": "object",
                "properties": {ANSWER_KEY: answer},
                "required": [ANSWER_KEY],
            },
        },
    }


def roots_request() -> dict[str, Any]:
    return {"method": "roots/list", "params": {}}


def encode_state(tool: str, round_: int, asked: Sequence[str], collected: Mapping[str, Any]) -> str:
    """Plaintext state; the SDK seals it before it leaves the server."""
    return json.dumps(
        {"v": STATE_VERSION, "tool": tool, "round": round_, "asked": list(asked), "collected": dict(collected)},
        separators=(",", ":"),
        sort_keys=True,
    )


def decode_state(state: str, tool: str) -> dict[str, Any]:
    """Parse state the SDK has already verified; reject anything this server would not mint."""
    try:
        data = json.loads(state)
    except (TypeError, ValueError):
        raise invalid_request_state() from None
    if not isinstance(data, dict):
        raise invalid_request_state()
    round_ = data.get("round")
    asked = data.get("asked")
    collected = data.get("collected")
    if (
        data.get("v") != STATE_VERSION
        or data.get("tool") != tool
        or not isinstance(round_, int)
        or isinstance(round_, bool)
        or not 1 <= round_ <= MAX_ROUNDS
        or not isinstance(asked, list)
        or not asked
        or any(key not in KNOWN_KEYS for key in asked)
        or not isinstance(collected, dict)
        or any(key not in KNOWN_KEYS for key in collected)
    ):
        raise invalid_request_state()
    return data


def input_required(requests: Mapping[str, dict[str, Any]], state: str) -> InputRequiredResult:
    return InputRequiredResult.model_validate(
        {"resultType": "input_required", "inputRequests": dict(requests), "requestState": state},
        by_alias=True,
        by_name=False,
    )


def parse_answer(response: Any, choices: Sequence[str] | None) -> dict[str, Any]:
    """Validate the ``answer`` response against the elicitation this server sent."""
    if not isinstance(response, ElicitResult):
        raise invalid_input_responses(ANSWER_KEY, "expected an ElicitResult (elicitation/create response)")
    if response.action != "accept":
        return {"action": response.action}
    content = response.content
    if not isinstance(content, dict) or ANSWER_KEY not in content:
        raise invalid_input_responses(ANSWER_KEY, "an accepted elicitation must include content.answer")
    answer = content[ANSWER_KEY]
    if not isinstance(answer, str):
        raise invalid_input_responses(ANSWER_KEY, "content.answer must be a string")
    if len(answer) > MAX_ANSWER_CHARS:
        raise invalid_input_responses(ANSWER_KEY, f"content.answer must be at most {MAX_ANSWER_CHARS} characters")
    if choices and answer not in choices:
        raise invalid_input_responses(ANSWER_KEY, "content.answer must be one of the offered choices")
    return {"action": "accept", "answer": answer}


def parse_roots(response: Any) -> list[dict[str, Any]]:
    """Validate the ``roots`` response against the roots/list request this server sent."""
    if not isinstance(response, ListRootsResult):
        raise invalid_input_responses(ROOTS_KEY, "expected a ListRootsResult (roots/list response)")
    if len(response.roots) > MAX_ROOTS:
        raise invalid_input_responses(ROOTS_KEY, f"at most {MAX_ROOTS} roots are accepted")
    roots: list[dict[str, Any]] = []
    for root in response.roots:
        entry: dict[str, Any] = {"uri": str(root.uri)}
        if root.name is not None:
            entry["name"] = root.name
        roots.append(entry)
    return roots
