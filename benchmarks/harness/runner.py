"""Corpus runner: deterministic artifact emission (spec v1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .metrics import TOKENIZER_NAME, Tokenizer, measure_fixture
from .serialize import SERIALIZATION_VERSION

SCHEMA_VERSION = 1
CORPUS_VERSION = 1


def run_corpus(
    fixtures: list[dict[str, Any]],
    tokenizer: Tokenizer,
    *,
    git_sha: str = "unknown",
    environment_id: str = "local",
    generated_by: str = "local",
    corpus_version: int = CORPUS_VERSION,
) -> dict[str, Any]:
    measured = [measure_fixture(f, tokenizer) for f in fixtures]
    totals: dict[str, dict[str, dict[str, int]]] = {}
    for entry in measured:
        if entry["category"] == "handshake":
            continue  # own category, excluded from totals
        bucket = totals.setdefault(entry["category"], {})
        for scope, values in entry["scopes"].items():
            agg = bucket.setdefault(scope, {"wire_bytes": 0, "tokens": 0})
            agg["wire_bytes"] += values["wire_bytes"]
            agg["tokens"] += values["tokens"]
    return {
        "schema_version": SCHEMA_VERSION,
        "git_sha": git_sha,
        "corpus_version": corpus_version,
        "serialization_version": SERIALIZATION_VERSION,
        "tokenizer": {
            "name": TOKENIZER_NAME,
            "library_version": getattr(tokenizer, "library_version", "test"),
        },
        "environment_id": environment_id,
        "generated_by": generated_by,
        "fixtures": measured,
        "category_totals": totals,
        # Latency is report-only and never part of the deterministic gate.
        "latency": {"report_only": True, "fixtures": {}},
    }


def load_corpus_json(path: str | Path) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return data["fixtures"]
    return data
