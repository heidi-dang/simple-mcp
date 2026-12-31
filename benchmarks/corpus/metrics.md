# Metric definitions — benchmark spec v1

Frozen between the corpus and harness owners. The harness implements
these definitions; changing any of them bumps the relevant version and
invalidates direct baseline comparison.

## Scopes

Each scope is tokenized as **one complete string** with tiktoken
`o200k_base` (library version pinned by the harness), ordinary encoding
so fixture text cannot trigger special-token handling, never as a sum
of fragments. UTF-8 wire bytes of the canonical serialization are
reported alongside tokens for every scope.

- **Payload** — the tool result's `content` + `structuredContent` +
  `isError`, excluding the JSON-RPC wrapper and diagnostics. This
  deliberately exposes text/`structuredContent` duplication.
  - `tools/list`: payload is the `tools` array.
  - `initialize`: payload is the whole result; the handshake is its
    own category, excluded from totals, reported but not a programme
    gate (once per session, unlike recurring tool results).
  - Protocol errors (`error.auth`, `error.malformed`): payload is the
    JSON-RPC `error` object.
- **Envelope** — the full JSON-RPC `result` object (or `error` object
  for protocol errors).
- **Transcript** — canonical request + response, fixed request ID,
  excluding HTTP headers and auth. Handshake included only in the
  handshake fixture.

Derived per fixture: envelope − payload and transcript − envelope
overhead, and the `content` vs `structuredContent` duplication
breakdown.

## Canonical serialization (`serialization_version`)

- Array order preserved (tool order matters for prompt-cache
  stability); object keys sorted.
- Compact separators, no extra whitespace, no trailing newline.
- UTF-8, non-ASCII unescaped, only required JSON string escapes,
  string contents preserved codepoint-for-codepoint.
- NaN/Infinity rejected.
- Volatile fields normalised per an explicit list: request IDs,
  timestamps, session IDs, durations, hostnames, PIDs, ports, temp
  paths, git SHAs. Ordering of unordered collections sorted by stable
  key where semantics allow.
- Any change bumps `serialization_version`.

## Artifact schema (`schema_version`)

Header: `commit_sha`, `corpus_version`, `serialization_version`,
tokenizer name + library version, environment ID, `generated_by`
(ci|local). Per fixture: `fixture_id`, `category`, `size_band`,
`lossiness_class`, per-scope `wire_bytes` + `tokens`, derived
overhead, duplication breakdown, and a latency block kept separate
(`report_only: true`, samples, warmup, warm p50/p95, cold).
Totals: unweighted sums by category and scope plus per-tool
`tools/list` breakdown. No single grand total as the gate — it hides
per-fixture regressions.

## Gates

- Deterministic wire bytes and tokens are exact gates per fixture
  against the committed baseline for the same corpus/serialization
  versions. Any increase fails; there is no tolerance band, because a
  tolerance becomes a ratchet.
- Baseline updates only by explicit PR with rationale and other-side
  review, never regenerated silently in the PR that changes output
  size. Decreases pass and are reported.
- Tool name/schema changes are flagged as compatibility-surface
  changes; no breaking renames without a versioned migration.
- Latency is report-only (warm/cold, sample counts), never a CI gate
  until repeated-run data is stable.
- Corpus/serialization version mismatch refuses comparison instead of
  comparing anyway.

## Harness acceptance tests

1. Same corpus + same SHA, two runs: identical deterministic block.
2. Deliberately bloated fixture (`bloated.regression`) flagged.
3. Volatile-field variants (`volatile.fields`) normalise to identical
   numbers.
4. Version mismatch refuses comparison.

## Token-saving evaluation criteria

- Required-field preservation is absolute: schema-valid output, every
  declared required field present and semantically unchanged,
  must-not-truncate fixtures never transformed.
- Full-envelope accounting including gate metadata; negative or zero
  net savings means reject and send the original.
- Bounded pure-data gate: deterministic, idempotent, no handles, no
  dispatch, no side effects, explicit size/time bounds, fail-open to
  the original.
- Preview candidates report refetch rate and total trajectory tokens;
  compression ratio is not savings.
- Additive-only compatibility: new parameters optional, no tool
  name/schema changes as a side effect.
