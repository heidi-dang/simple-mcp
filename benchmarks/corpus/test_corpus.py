"""Corpus v1 tests. Stdlib unittest, no third-party dependencies.

Run directly until the harness CI workflow wires this in:
    python -m unittest discover -s benchmarks/corpus -v
"""

import json
import re
import unittest
from pathlib import Path

import generators as corpus

HERE = Path(__file__).parent

# Broad payload-character bounds per declared size band. The harness
# reports exact token counts; these bounds only catch generator drift
# that would silently move a fixture out of its band.
BAND_BOUNDS = {
    "tiny": (0, 1200),
    "small": (300, 6000),
    "medium": (6000, 40000),
    "large": (25000, 200000),
}

BANNED = ("/home/", "/Users/", "smcp_", "Bearer ", "api_key", "password")


def payload_of(transcript, fixture_id):
    response = transcript["response"]
    if fixture_id.startswith("tools-list"):
        return {"tools": response["result"]["tools"]}
    if fixture_id == "init.handshake":
        return response["result"]
    if "error" in response:
        return response["error"]
    result = response["result"]
    return {key: result[key]
            for key in ("content", "structuredContent", "isError")
            if key in result}


def resolve(transcript, dotted):
    node = transcript["response"]
    for part in dotted.split("."):
        if part in ("result", "error") and isinstance(node, dict) \
                and part in node:
            node = node[part]
        else:
            node = node[part]
    return node


class CorpusRegistryTest(unittest.TestCase):
    def test_counts(self):
        self.assertEqual(len(corpus.FIXTURES), 38)
        self.assertEqual(
            sum(1 for f in corpus.FIXTURES if f.gate), 35)
        self.assertEqual(
            sum(1 for f in corpus.FIXTURES if f.acceptance_only), 2)
        self.assertEqual(
            sum(1 for f in corpus.FIXTURES if f.derived), 1)

    def test_ids_unique_and_lossiness_valid(self):
        ids = [f.id for f in corpus.FIXTURES]
        self.assertEqual(len(ids), len(set(ids)))
        for fixture in corpus.FIXTURES:
            self.assertIn(fixture.lossiness, corpus.LOSSINESS_CLASSES)
            self.assertIn(fixture.size_band, corpus.SIZE_TARGETS)

    def test_manifest_matches_registry(self):
        text = (HERE / "fixtures.yaml").read_text()
        manifest_ids = re.findall(r"^  - id: (\S+)$", text, re.M)
        self.assertEqual(manifest_ids, [f.id for f in corpus.FIXTURES])
        self.assertIn(f"corpus_version: {corpus.CORPUS_VERSION}", text)
        self.assertIn(f"seed: {corpus.SEED}", text)


class CorpusGenerationTest(unittest.TestCase):
    def test_deterministic(self):
        for fixture in corpus.FIXTURES:
            self.assertEqual(corpus.generate(fixture.id),
                             corpus.generate(fixture.id), fixture.id)

    def test_size_bands(self):
        for fixture in corpus.FIXTURES:
            payload = payload_of(corpus.generate(fixture.id), fixture.id)
            chars = len(json.dumps(payload, ensure_ascii=False))
            low, high = BAND_BOUNDS[fixture.size_band]
            self.assertTrue(low <= chars <= high,
                            f"{fixture.id}: {chars} chars outside "
                            f"{fixture.size_band} band")

    def test_required_fields_present(self):
        for fixture in corpus.FIXTURES:
            transcript = corpus.generate(fixture.id)
            for field in fixture.required_fields:
                resolve(transcript, field)  # raises if missing

    def test_no_real_world_data(self):
        for fixture in corpus.FIXTURES:
            blob = json.dumps(corpus.generate(fixture.id),
                              ensure_ascii=False)
            for banned in BANNED:
                self.assertNotIn(banned, blob, fixture.id)

    def test_volatile_variants_differ_only_in_volatile_fields(self):
        first = corpus.generate("volatile.fields", volatile_variant=0)
        second = corpus.generate("volatile.fields", volatile_variant=1)
        self.assertNotEqual(first, second)
        for transcript in (first, second):
            transcript["request"]["id"] = 0
            transcript["response"]["id"] = 0
            structured = transcript["response"]["result"][
                "structuredContent"]
            for key in ("timestamp", "path", "pid", "duration_ms"):
                structured[key] = None
        self.assertEqual(first, second)

    def test_bloated_fixture_is_inflated(self):
        bloated = payload_of(corpus.generate("bloated.regression"),
                             "bloated.regression")
        small = payload_of(corpus.generate("exec.success-small"),
                           "exec.success-small")
        self.assertGreater(len(json.dumps(bloated)),
                           10 * len(json.dumps(small)))


if __name__ == "__main__":
    unittest.main()
