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
