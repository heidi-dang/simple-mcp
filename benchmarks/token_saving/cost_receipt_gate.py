"""Bounded pure-data cost receipt gate for token-saving candidates.

The gate decides whether a candidate result may replace an original
result. It is deliberately not a compressor and not an integration
point: it evaluates a candidate that some other, separately reviewed
transform produced, and it fails open to the original on any doubt.

Acceptance rules (benchmark spec v1):
- Required fields are preserved exactly: every declared required
  field is present in the candidate and semantically unchanged.
- Must-not-truncate results are never transformed.
- Savings are measured on the full envelope, including any metadata
  the candidate carries, with an injected token counter so evaluation
  uses real token counts rather than byte proxies.
- Negative or zero net savings are rejected; the original is sent.
- Inputs and outputs are size-bounded; anything over the bound is
  rejected without further work.
- The gate is deterministic and pure: no handles, no dispatch, no
  side effects, no I/O.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

MUST_NOT_TRUNCATE = "must-not-truncate"

TokenCounter = Callable[[str], int]


@dataclass(frozen=True)
class GateConfig:
    max_input_bytes: int = 1_000_000
    max_output_bytes: int = 1_000_000


@dataclass(frozen=True)
class CostReceipt:
    accepted: bool
    reason: str
    original_bytes: int = 0
    candidate_bytes: int = 0
    original_tokens: Optional[int] = None
    candidate_tokens: Optional[int] = None
    missing_fields: tuple = ()
    changed_fields: tuple = ()

    @property
    def byte_savings(self) -> int:
        return self.original_bytes - self.candidate_bytes

    @property
    def token_savings(self) -> Optional[int]:
        if self.original_tokens is None or self.candidate_tokens is None:
            return None
        return self.original_tokens - self.candidate_tokens


def canonical_dumps(value: Any) -> str:
    """Canonical serialization for accounting: sorted keys, compact,
    UTF-8 text with non-ASCII unescaped, NaN/Infinity rejected.
    Mirrors the harness serialization rules in spec v1."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _resolve(value: Any, dotted_path: str) -> tuple:
    """Return (found, resolved_value) for a dotted path."""
    node = value
    for part in dotted_path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, (list, tuple)) and part.isdigit() \
                and int(part) < len(node):
            node = node[int(part)]
        else:
            return False, None
    return True, node


def evaluate(
    original: Any,
    candidate: Any,
    *,
    required_fields: Sequence[str] = (),
    lossiness_class: str = "lossless",
    token_counter: Optional[TokenCounter] = None,
    config: GateConfig = GateConfig(),
) -> CostReceipt:
    """Evaluate a candidate result against the original.

    ``required_fields`` are dotted paths relative to the result object
    (for example ``structuredContent.ok`` or ``content.0.text``).
    ``token_counter`` counts tokens in one complete canonical string;
    when omitted, the decision is made on wire bytes and token fields
    in the receipt are None. Production evaluation must inject a real
    tokenizer; byte-only mode exists for unit tests and dry runs.
    """
    try:
        original_text = canonical_dumps(original)
        candidate_text = canonical_dumps(candidate)
    except (TypeError, ValueError) as exc:
        return CostReceipt(False, f"unserializable result: {exc}")

    original_bytes = len(original_text.encode("utf-8"))
    candidate_bytes = len(candidate_text.encode("utf-8"))

    if original_bytes > config.max_input_bytes:
        return CostReceipt(False, "original exceeds input bound",
                           original_bytes, candidate_bytes)
    if candidate_bytes > config.max_output_bytes:
        return CostReceipt(False, "candidate exceeds output bound",
                           original_bytes, candidate_bytes)

    if lossiness_class == MUST_NOT_TRUNCATE and candidate != original:
        return CostReceipt(False, "must-not-truncate result transformed",
                           original_bytes, candidate_bytes)

    missing, changed = [], []
    for path in required_fields:
        in_original, original_value = _resolve(original, path)
        in_candidate, candidate_value = _resolve(candidate, path)
        if in_original and not in_candidate:
            missing.append(path)
        elif in_original and candidate_value != original_value:
            changed.append(path)
    if missing or changed:
        return CostReceipt(
            False, "required fields not preserved",
            original_bytes, candidate_bytes,
            missing_fields=tuple(missing),
            changed_fields=tuple(changed))

    original_tokens = candidate_tokens = None
    if token_counter is not None:
        try:
            original_tokens = token_counter(original_text)
            candidate_tokens = token_counter(candidate_text)
        except Exception as exc:  # fail open: never trust a broken counter
            return CostReceipt(False, f"token counter failed: {exc}",
                               original_bytes, candidate_bytes)
        savings = original_tokens - candidate_tokens
        unit = "token"
    else:
        savings = original_bytes - candidate_bytes
        unit = "byte"

    if savings <= 0:
        return CostReceipt(
            False, f"non-positive {unit} savings ({savings})",
            original_bytes, candidate_bytes,
            original_tokens, candidate_tokens)

    return CostReceipt(
        True, f"accepted: {savings} {unit}s saved on full envelope",
        original_bytes, candidate_bytes,
        original_tokens, candidate_tokens)


def decide(
    original: Any,
    candidate: Any,
    **kwargs: Any,
) -> tuple:
    """Return (chosen_result, receipt). The original is chosen unless
    the gate accepts the candidate. Never raises for candidate-side
    problems: evaluation failure means the original is sent."""
    try:
        receipt = evaluate(original, candidate, **kwargs)
    except Exception as exc:  # fail open
        return original, CostReceipt(False, f"gate error: {exc}")
    return (candidate if receipt.accepted else original), receipt
