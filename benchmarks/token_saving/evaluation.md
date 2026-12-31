# Cost receipt gate — prior art and evaluation

Status: evaluation prototype on an independent branch. No server
behaviour change. Integration waits until the benchmark corpus and
harness land, so candidates are judged by measured numbers rather
than asserted savings.

## Prior art, and what it rules out

- Tool schemas can dominate the recurring fixed prefix, and duplicated
  `outputSchema` definitions can dominate `tools/list`. Schema
  compaction is a separate candidate; this gate does not touch tool
  definitions.
- Naive truncation can increase total trajectory cost when the caller
  fetches the omitted part back. Compression ratio is not savings, so
  no candidate is accepted on fixture size alone once trajectory
  evaluation exists: refetch rate and total trajectory tokens decide.
- Partial results need a structurally distinct truncation marker plus
  a continuation handle and targeted retrieval (search, line ranges,
  JSON paths), not all-or-nothing expansion. A preview transform that
  lacks those is out of scope for this gate.
- Generic compression, skeletonization and log-clustering proxies
  already exist and are lossy. They belong last, behind this gate and
  trajectory evaluation, not in front of it.

## What the gate does

`cost_receipt_gate.evaluate` compares an original result with a
candidate result and returns a receipt; `decide` returns the original
unless the gate accepts the candidate. Rules, from benchmark spec v1:

- Required-field preservation is absolute: declared required fields
  present and semantically unchanged, tested per lossiness class.
- Must-not-truncate results are never transformed.
- Full-envelope accounting, including any metadata the candidate
  carries, with an injected token counter (real token counts, one
  complete canonical string per scope). Byte-only mode exists for
  unit tests and dry runs; production evaluation injects the pinned
  tokenizer.
- Negative or zero net savings are rejected and the original is sent.
- Bounded pure data: deterministic, no handles, no dispatch, no side
  effects, explicit input/output size bounds, fail-open to the
  original on any error, including a broken token counter.
- Additive-only compatibility: the gate changes no tool names,
  schemas or parameters.

## Candidate order this gate serves

1. Envelope/diagnostic overhead and duplicated fields.
2. `tools/list` schema compaction, preserving selection contrast,
   required fields and enum labels, byte-stable ordering.
3. Text vs `structuredContent` duplication.
4. Additive field-selection, filtering, pagination/range/search.
5. Partial previews with metadata, omitted counts, continuation and
   targeted retrieval.
6. Lossy compression last, trajectory-judged.

The gate sits across candidates 1 and 4 as the measurement layer that
decides whether a saving is real before anything is sent.

## Evaluation still to do

- Wire the gate to the corpus v1 gate fixtures and the harness
  artifact, with the pinned tokenizer injected.
- Report per-fixture receipts, including negative-savings cases, in
  the benchmark artifact rather than a separate summary.
- Trajectory evaluation for any preview candidate: refetch rate,
  total trajectory tokens, task success. A saving that triggers
  fetch-back is counted as a cost.
- Only then consider server integration, behind explicit review, with
  merge and deploy decisions kept separate.
