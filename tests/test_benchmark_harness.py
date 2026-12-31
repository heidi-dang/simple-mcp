"""Harness acceptance tests (spec v1). Stdlib only; fake tokenizer."""

import copy
import unittest

from benchmarks.harness import (
    VersionMismatch,
    canonical_dumps,
    compare_artifacts,
    run_corpus,
)


class FakeTokenizer:
    library_version = "test"

    def encode(self, text):
        return list(text.encode("utf-8"))


def fixture(fid="read.small", text="hello", **extra):
    base = {
        "id": fid,
        "category": "read",
        "tool": "read_file",
        "size_band": "small",
        "lossiness_class": "lossless",
        "request": {"id": 1, "method": "tools/call"},
        "result": {
            "content": [{"type": "text", "text": text}],
            "structuredContent": {"text": text},
            "isError": False,
        },
    }
    base.update(extra)
    return base


class HarnessAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tok = FakeTokenizer()
        self.corpus = [fixture(), fixture("sys.info", "ok", category="system")]

    def test_repeat_run_identical(self):
        a = run_corpus(self.corpus, self.tok, git_sha="abc")
        b = run_corpus(self.corpus, self.tok, git_sha="abc")
        self.assertEqual(canonical_dumps(a), canonical_dumps(b))

    def test_bloated_fixture_flagged(self):
        baseline = run_corpus(self.corpus, self.tok)
        bloated = copy.deepcopy(self.corpus)
        bloated[0]["result"]["content"][0]["text"] = "hello " * 500
        current = run_corpus(bloated, self.tok)
        result = compare_artifacts(baseline, current)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any(r["fixture_id"] == "read.small" for r in result["regressions"])
        )

    def test_volatile_fields_normalise(self):
        a = fixture()
        b = fixture()
        a["request"] = {"id": 1, "method": "tools/call", "timestamp": "2026-01-01"}
        b["request"] = {"id": 1, "method": "tools/call", "timestamp": "2030-01-01"}
        b["result"]["session_id"] = "xyz"
        a["result"]["session_id"] = "abc"
        run_a = run_corpus([a], self.tok)
        run_b = run_corpus([b], self.tok)
        self.assertEqual(
            run_a["fixtures"][0]["scopes"], run_b["fixtures"][0]["scopes"]
        )

    def test_version_mismatch_refuses(self):
        baseline = run_corpus(self.corpus, self.tok, corpus_version=1)
        current = run_corpus(self.corpus, self.tok, corpus_version=2)
        with self.assertRaises(VersionMismatch):
            compare_artifacts(baseline, current)

    def test_handshake_excluded_from_totals(self):
        corpus = self.corpus + [fixture("init.handshake", "hi", category="handshake")]
        artifact = run_corpus(corpus, self.tok)
        self.assertNotIn("handshake", artifact["category_totals"])

    def test_nan_rejected(self):
        bad = fixture()
        bad["result"]["structuredContent"] = {"value": float("nan")}
        with self.assertRaises(ValueError):
            run_corpus([bad], self.tok)


if __name__ == "__main__":
    unittest.main()
