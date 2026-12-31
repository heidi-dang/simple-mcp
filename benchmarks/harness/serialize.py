"""Canonical serialization for benchmark fixtures (spec v1).

Array order is preserved (prompt-cache stability); object keys are sorted;
volatile fields are normalised per an explicit list. Any change to these
rules must bump SERIALIZATION_VERSION, which invalidates direct baseline
comparison.
"""

from __future__ import annotations

import json
import math
from typing import Any

SERIALIZATION_VERSION = 1

VOLATILE_KEYS = frozenset(
    {
        "id",
        "request_id",
        "requestId",
        "timestamp",
        "created_at",
        "updated_at",
        "duration_ms",
        "elapsed_ms",
        "hostname",
        "pid",
        "port",
        "session_id",
        "sessionId",
        "git_sha",
        "sha",
        "path",
        "cwd",
        "tmp_path",
    }
)



def normalize(value: Any) -> Any:
    """Return a copy with volatile fields replaced by a fixed placeholder."""
    if isinstance(value, dict):
        # Volatile keys are dropped entirely: presence/absence must not
        # change the numbers either.
        return {
            key: normalize(item)
            for key, item in value.items()
            if key not in VOLATILE_KEYS
        }
    if isinstance(value, list):
        return [normalize(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("NaN/Infinity are not allowed in benchmark fixtures")
    return value


def canonical_dumps(value: Any) -> str:
    """Serialize canonically: sorted keys, compact, UTF-8 unescaped."""
    return json.dumps(
        normalize(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_bytes(value: Any) -> bytes:
    return canonical_dumps(value).encode("utf-8")
