import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from itr_engine.intake import scan_evidence
from itr_engine.reconcile import (
    Assertion,
    InvariantError,
    build_accessibility_blockers,
    reconcile_assertions,
    validate_equal,
)


class ReconciliationTests(unittest.TestCase):
    def test_conflicting_sources_never_choose_an_implicit_winner(self):
        result = reconcile_assertions(
            fact_type="bank-interest",
            assertions=(
                Assertion("assert:bank", Decimal("100"), "primary-bank"),
                Assertion("assert:tis", Decimal("110"), "government-aggregate"),
            ),
        )

        self.assertEqual(result.status, "open")
        self.assertIsNone(result.selected_assertion_id)
        self.assertEqual(result.delta, Decimal("10"))

    def test_matching_sources_are_matched(self):
        result = reconcile_assertions(
            fact_type="salary-tds",
            assertions=(
                Assertion("assert:form16", Decimal("100"), "employer"),
                Assertion("assert:26as", Decimal("100"), "government-aggregate"),
            ),
        )

        self.assertEqual(result.status, "matched")
        self.assertEqual(result.delta, Decimal("0"))

    def test_equal_values_with_different_scales_have_canonical_zero_delta(self):
        forward = reconcile_assertions(
            "interest",
            (
                Assertion("a", Decimal("1.0"), "bank"),
                Assertion("b", Decimal("1.00"), "tis"),
            ),
        )
        reverse = reconcile_assertions(
            "interest",
            (
                Assertion("b", Decimal("1.00"), "tis"),
                Assertion("a", Decimal("1.0"), "bank"),
            ),
        )

        self.assertEqual(forward, reverse)
        self.assertEqual(forward.delta.as_tuple().exponent, 0)

    def test_invariant_has_named_rule_and_values(self):
        with self.assertRaises(InvariantError) as context:
            validate_equal(
                invariant_id="schedule-os.total",
                left=Decimal("100"),
                right=Decimal("99"),
                tolerance=Decimal("0"),
            )

        self.assertIn("schedule-os.total", str(context.exception))


class AccessibilityBlockerTests(unittest.TestCase):
    def test_unreadable_evidence_creates_named_blocker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ais.json").write_text("7b2261223a317d", encoding="ascii")
            manifest = scan_evidence(root)

            blockers = build_accessibility_blockers(manifest, ay="2026-27")

            self.assertEqual(len(blockers), 1)
            self.assertTrue(blockers[0].blocker_id.startswith("access:encoded-json:evidence:"))
            self.assertTrue(blockers[0].is_blocking)


if __name__ == "__main__":
    unittest.main()
