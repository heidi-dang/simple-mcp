"""Tests for the bounded pure-data cost receipt gate."""

import sys
import unittest
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "benchmarks"
           / "token_saving"))

from cost_receipt_gate import GateConfig, decide, evaluate  # noqa: E402


def word_counter(text):
    return len(text.split())


ORIGINAL = {
    "content": [{"type": "text", "text": "x " * 400}],
    "structuredContent": {"ok": True, "total": 3},
    "isError": False,
}
CANDIDATE = {
    "content": [{"type": "text", "text": "3 fixture records"}],
    "structuredContent": {"ok": True, "total": 3},
    "isError": False,
}
REQUIRED = ("structuredContent.ok", "structuredContent.total", "isError")


class CostReceiptGateTest(unittest.TestCase):
    def test_accepts_real_savings_with_required_fields(self):
        receipt = evaluate(ORIGINAL, CANDIDATE,
                           required_fields=REQUIRED,
                           token_counter=word_counter)
        self.assertTrue(receipt.accepted, receipt.reason)
        self.assertGreater(receipt.token_savings, 0)
        self.assertGreater(receipt.byte_savings, 0)

    def test_rejects_negative_and_zero_savings(self):
        bigger = dict(CANDIDATE, diagnostic="padding " * 500)
        self.assertFalse(evaluate(ORIGINAL, bigger,
                                  required_fields=REQUIRED,
                                  token_counter=word_counter).accepted)
        self.assertFalse(evaluate(ORIGINAL, ORIGINAL,
                                  required_fields=REQUIRED,
                                  token_counter=word_counter).accepted)

    def test_rejects_missing_required_field(self):
        candidate = {"content": [], "isError": False}
        receipt = evaluate(ORIGINAL, candidate,
                           required_fields=REQUIRED,
                           token_counter=word_counter)
        self.assertFalse(receipt.accepted)
        self.assertIn("structuredContent.ok", receipt.missing_fields)

    def test_rejects_changed_required_field(self):
        candidate = {
            "content": [{"type": "text", "text": "short"}],
            "structuredContent": {"ok": True, "total": 99},
            "isError": False,
        }
        receipt = evaluate(ORIGINAL, candidate,
                           required_fields=REQUIRED,
                           token_counter=word_counter)
        self.assertFalse(receipt.accepted)
        self.assertIn("structuredContent.total", receipt.changed_fields)

    def test_must_not_truncate_never_transformed(self):
        receipt = evaluate(ORIGINAL, CANDIDATE,
                           required_fields=REQUIRED,
                           lossiness_class="must-not-truncate",
                           token_counter=word_counter)
        self.assertFalse(receipt.accepted)

    def test_bounds_reject_oversize(self):
        config = GateConfig(max_input_bytes=10, max_output_bytes=10)
        self.assertFalse(evaluate(ORIGINAL, CANDIDATE,
                                  config=config).accepted)

    def test_unserializable_candidate_rejected(self):
        self.assertFalse(evaluate(ORIGINAL, {"bad": object()}).accepted)
        self.assertFalse(
            evaluate(ORIGINAL, {"bad": float("nan")}).accepted)

    def test_broken_token_counter_fails_open(self):
        def broken(text):
            raise RuntimeError("counter down")

        chosen, receipt = decide(ORIGINAL, CANDIDATE,
                                 required_fields=REQUIRED,
                                 token_counter=broken)
        self.assertFalse(receipt.accepted)
        self.assertIs(chosen, ORIGINAL)

    def test_decide_returns_candidate_only_when_accepted(self):
        chosen, receipt = decide(ORIGINAL, CANDIDATE,
                                 required_fields=REQUIRED,
                                 token_counter=word_counter)
        self.assertTrue(receipt.accepted)
        self.assertIs(chosen, CANDIDATE)

    def test_deterministic(self):
        first = evaluate(ORIGINAL, CANDIDATE, required_fields=REQUIRED,
                         token_counter=word_counter)
        second = evaluate(ORIGINAL, CANDIDATE, required_fields=REQUIRED,
                          token_counter=word_counter)
        self.assertEqual(first, second)

    def test_byte_mode_without_counter(self):
        receipt = evaluate(ORIGINAL, CANDIDATE,
                           required_fields=REQUIRED)
        self.assertTrue(receipt.accepted, receipt.reason)
        self.assertIsNone(receipt.token_savings)


if __name__ == "__main__":
    unittest.main()
