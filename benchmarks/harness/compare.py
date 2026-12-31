"""Baseline comparison: exact per-fixture gates (spec v1).

Any increase in wire bytes or tokens, in any scope, is a regression.
No tolerance band. Version mismatch refuses comparison.
"""

from __future__ import annotations

from typing import Any

_VERSION_FIELDS = ("schema_version", "corpus_version", "serialization_version")


class VersionMismatch(ValueError):
    pass


def compare_artifacts(
    baseline: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:
    for field in _VERSION_FIELDS:
        if baseline.get(field) != current.get(field):
            raise VersionMismatch(
                f"{field} mismatch: baseline={baseline.get(field)!r} "
                f"current={current.get(field)!r}; refusing comparison"
            )
    if baseline.get("tokenizer", {}).get("name") != current.get(
        "tokenizer", {}
    ).get("name"):
        raise VersionMismatch("tokenizer mismatch; refusing comparison")

    base_by_id = {f["id"]: f for f in baseline.get("fixtures", [])}
    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []
    for entry in current.get("fixtures", []):
        base = base_by_id.get(entry["id"])
        if base is None:
            continue  # new fixture: reported via corpus_version bump
        for scope, values in entry["scopes"].items():
            for metric in ("wire_bytes", "tokens"):
                delta = values[metric] - base["scopes"][scope][metric]
                record = {
                    "fixture_id": entry["id"],
                    "scope": scope,
                    "metric": metric,
                    "baseline": base["scopes"][scope][metric],
                    "current": values[metric],
                    "delta": delta,
                }
                if delta > 0:
                    regressions.append(record)
                elif delta < 0:
                    improvements.append(record)
    return {
        "ok": not regressions,
        "regressions": regressions,
        "improvements": improvements,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI: exact gate of candidate artifact vs committed baseline."""
    import argparse
    import json
    import sys
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="benchmarks/baseline.json")
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args(argv)
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
    candidate = json.loads(Path(args.candidate).read_text(encoding="utf-8"))
    try:
        report = compare_artifacts(baseline, candidate)
    except VersionMismatch as exc:
        print(f"benchmark gate: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    if not report["ok"]:
        print(
            "benchmark gate FAILED: output size increased. If intentional, "
            "land an explicit baseline-update PR with rationale and "
            "other-side review.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
