# Benchmark corpus v1

Deterministic, synthetic corpus for measuring simple-mcp token costs
under benchmark spec v1. See `metrics.md` for the frozen metric
definitions the harness implements.

## Contents

- `generators.py` — fixture registry and deterministic generation.
  Stdlib only; no new dependencies. `generate(fixture_id)` returns one
  canonical JSON-RPC transcript; `generate_all()` returns the corpus.
- `fixtures.yaml` — manifest mirroring the registry (IDs, categories,
  size bands, lossiness classes, gate/derived/acceptance flags,
  required fields). Tests keep it in sync with `generators.py`.
- `metrics.md` — scopes, canonical serialization, artifact schema,
  gates, harness acceptance tests, token-saving evaluation criteria.
- `test_corpus.py` — registry, determinism, size-band, required-field
  and no-real-world-data tests.

## Corpus shape

38 listed fixtures: 35 in the gate corpus, one derived per-tool
`tools/list` breakdown, and two acceptance-only fixtures
(`volatile.fields`, `bloated.regression`). Categories cover
tools/list, handshake, system info, read/directory/search, exec
(success, failure, stdout+stderr, long lines, no trailing newline,
binary-ish, ANSI/control, large log), git status/diff/log, test
pass/fail, structured JSON and text/`structuredContent` duplication,
validation/not-found/auth/timeout/malformed errors, empty results and
Unicode/escapes.

Each fixture declares a size band (tiny/small/medium/large) and a
lossiness class (`lossless`, `previewable`, `must-not-truncate`) so
token-saving candidates cannot silently truncate protected output.

## Rules

- Synthetic/redacted only: fixed seed, fixture paths and timestamps,
  no real hostnames, usernames, secrets or user data.
- Fixture IDs are stable across corpus versions; additions never
  renumber existing fixtures.
- Content is varied rather than pure repetition, which would flatter
  compression candidates; large fixtures include a high-entropy
  segment.
- Any fixture change bumps `CORPUS_VERSION` in `generators.py` and
  `fixtures.yaml`, and invalidates direct baseline comparison.

## Running the corpus tests

```sh
python -m unittest discover -s benchmarks/corpus -v
```

The harness branch wires these into CI; until then they run standalone.
