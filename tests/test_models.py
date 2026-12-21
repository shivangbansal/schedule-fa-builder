import unittest
from dataclasses import replace
from decimal import Decimal

from itr_engine.models import (
    Blocker,
    BlockerSeverity,
    EvidenceRef,
    Money,
    Provenance,
    ReconciliationItem,
    ReconciliationStatus,
)


class MoneyTests(unittest.TestCase):
    def test_money_requires_finite_decimal_and_currency(self):
        money = Money(amount=Decimal("10.25"), currency="INR")

        self.assertEqual(money.amount, Decimal("10.25"))
        self.assertEqual(money.currency, "INR")

        with self.assertRaises(ValueError):
            Money(amount=Decimal("NaN"), currency="INR")
        with self.assertRaises(ValueError):
            Money(amount=Decimal("1"), currency="")


class ProvenanceTests(unittest.TestCase):
    def test_provenance_requires_source_locator_and_versions(self):
        ref = EvidenceRef(
            evidence_id="evidence:pdf:abc",
            content_sha256="ab" * 32,
            locator="page:2",
        )
        provenance = Provenance(
            source=ref,
            parser_id="form16-pdf",
            parser_version="1.0.0",
            normalization_rule="salary.component",
            normalization_version="2026-27.1",
        )

        self.assertEqual(provenance.source.locator, "page:2")

        with self.assertRaises(ValueError):
            replace(provenance, parser_version="")


class ReviewStateTests(unittest.TestCase):
    def test_missing_evidence_is_a_named_blocker(self):
        blocker = Blocker(
            blocker_id="missing-form16",
            ay="2026-27",
            section="Salary",
            severity=BlockerSeverity.BLOCKING,
            requirement="Readable Form 16 Part B",
            reason="Salary components require primary evidence",
        )

        self.assertTrue(blocker.is_blocking)

    def test_source_conflict_remains_visible_after_resolution(self):
        item = ReconciliationItem(
            reconciliation_id="recon:dividend:1",
            fact_type="domestic-dividend",
            assertion_ids=("assert:a", "assert:b"),
            status=ReconciliationStatus.RESOLVED_BY_POLICY,
            resolution="policy:use-primary-statements",
        )

        self.assertEqual(len(item.assertion_ids), 2)
        self.assertEqual(item.status, ReconciliationStatus.RESOLVED_BY_POLICY)


if __name__ == "__main__":
    unittest.main()
