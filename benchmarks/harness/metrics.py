"""Metric scopes and measurement (spec v1).

Each scope is tokenized as one complete string with tiktoken o200k_base,
never as a sum of fragments. Wire bytes are reported alongside tokens.
"""

from __future__ import annotations

from typing import Any, Protocol

from .serialize import canonical_dumps

TOKENIZER_NAME = "o200k_base"


class Tokenizer(Protocol):
    def encode(self, text: str) -> list[int]: ...


class TiktokenTokenizer:
    """Lazy tiktoken wrapper so unit tests need no third-party dependency."""

    def __init__(self, name: str = TOKENIZER_NAME) -> None:
        import tiktoken

        self._encoding = tiktoken.get_encoding(name)
        self.library_version = getattr(tiktoken, "__version__", "unknown")

    def encode(self, text: str) -> list[int]:
        return self._encoding.encode_ordinary(text)


def payload_scope(result: dict[str, Any], category: str | None = None) -> Any:
    """Payload per spec v1.

    tools/list: the tools array only. Protocol error: the error object
    itself. Otherwise content + structuredContent + isError, excluding
    the JSON-RPC wrapper and diagnostics.
    """
    if category == "handshake":
        return result
    if "tools" in result:
        return result["tools"]
    if "code" in result and "message" in result:
        return result
    return {
        key: result[key]
        for key in ("content", "structuredContent", "isError")
        if key in result
    }


def measure(value: Any, tokenizer: Tokenizer) -> dict[str, int]:
    text = canonical_dumps(value)
    return {
        "wire_bytes": len(text.encode("utf-8")),
        "tokens": len(tokenizer.encode(text)),
    }


def measure_fixture(fixture: dict[str, Any], tokenizer: Tokenizer) -> dict[str, Any]:
    """Measure one fixture: {request, result} plus manifest metadata."""
    result = fixture["result"]
    request = fixture.get("request", {})
    payload = measure(payload_scope(result, fixture.get("category")), tokenizer)
    envelope = measure(result, tokenizer)
    response = fixture.get("response") or {"jsonrpc": "2.0", "id": 1, "result": result}
    transcript = measure({"request": request, "response": response}, tokenizer)
    duplication = {
        "content_tokens": measure(result.get("content", []), tokenizer)["tokens"],
        "structured_tokens": measure(
            result.get("structuredContent", {}), tokenizer
        )["tokens"],
    }
    return {
        "id": fixture["id"],
        "category": fixture.get("category", "uncategorized"),
        "tool": fixture.get("tool"),
        "variant": fixture.get("variant"),
        "size_band": fixture.get("size_band"),
        "lossiness_class": fixture.get("lossiness_class", "lossless"),
        "scopes": {
            "payload": payload,
            "envelope": envelope,
            "transcript": transcript,
        },
        "derived_overhead": {
            "envelope_minus_payload_tokens": envelope["tokens"] - payload["tokens"],
            "transcript_minus_envelope_tokens": transcript["tokens"]
            - envelope["tokens"],
        },
        "duplication": duplication,
    }
