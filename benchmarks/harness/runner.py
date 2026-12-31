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


def adapt_transcript(meta: Any, transcript: dict[str, Any]) -> dict[str, Any]:
    """Adapt a corpus generator transcript to the runner fixture shape.

    meta: registry entry (dataclass or dict) with id/category/size_band/
    lossiness. transcript: {"request": {...}, "response": {"result"|"error": ...}}
    """
    get = (lambda k: meta.get(k)) if isinstance(meta, dict) else (
        lambda k: getattr(meta, k, None)
    )
    request = transcript.get("request", {})
    response = transcript.get("response", {})
    params = request.get("params", {}) if isinstance(request, dict) else {}
    return {
        "id": get("id"),
        "category": get("category"),
        "tool": params.get("name", request.get("method")),
        "size_band": get("size_band"),
        "lossiness_class": get("lossiness"),
        "request": request,
        "result": response.get("result", response.get("error", {})),
        "response": response,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI: corpus JSON -> benchmark artifact JSON."""
    import argparse
    import subprocess
    import sys

    from .metrics import TiktokenTokenizer

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", default="benchmarks/harness/minimal_corpus.json")
    parser.add_argument(
        "--corpus-v1",
        action="store_true",
        help="measure the gate fixtures from benchmarks/corpus instead of a JSON corpus",
    )
    parser.add_argument("--out", default="-")
    parser.add_argument("--git-sha", default=None)
    parser.add_argument("--generated-by", default="local", choices=("local", "ci"))
    args = parser.parse_args(argv)
    sha = args.git_sha
    if not sha:
        try:
            sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True, timeout=5
            ).strip()
        except Exception:
            sha = "unknown"
    if args.corpus_v1:
        from benchmarks.corpus.generators import FIXTURES, generate

        fixtures = [
            adapt_transcript(fixture, generate(fixture.id))
            for fixture in FIXTURES
            if fixture.gate
        ]
    else:
        fixtures = load_corpus_json(args.corpus)
    artifact = run_corpus(
        fixtures,
        TiktokenTokenizer(),
        git_sha=sha,
        generated_by=args.generated_by,
    )
    text = json.dumps(artifact, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if args.out == "-":
        sys.stdout.write(text)
    else:
        Path(args.out).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
