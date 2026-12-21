import unittest
from datetime import date
from decimal import Decimal

from itr_engine.ledger import (
    CapitalGainRecord,
    EventStatus,
    ForeignTaxRecord,
    NormalizedEvent,
    ScheduleFaAssetRecord,
    canonical_ledger_bytes,
    missing_capital_gain_blockers,
    missing_event_blockers,
    missing_foreign_tax_blockers,
    missing_schedule_fa_blockers,
)
from itr_engine.models import EvidenceRef, Provenance


def provenance(locator="row:2"):
    return Provenance(
        source=EvidenceRef(
            evidence_id="evidence:csv:" + "ab" * 32,
            content_sha256="ab" * 32,
            locator=locator,
        ),
        parser_id="synthetic",
        parser_version="1.0.0",
        normalization_rule="event.synthetic",
        normalization_version="1.0.0",
    )


class LedgerTests(unittest.TestCase):
    def test_income_event_requires_gross_amount_or_named_blocker(self):
        event = NormalizedEvent(
            event_id="event:income:1",
            event_type="income",
            event_date=date(2025, 5, 1),
            reporting_period="FY2025-26",
            institution="synthetic-bank",
            income_asset_type="interest",
            currency="INR",
            gross_amount=None,
            cost_basis=None,
            transfer_expense=None,
            tax_withheld=Decimal("0"),
            quantity=None,
            security_id=None,
            lot_id=None,
            exchange_rate=None,
            exchange_rate_date=None,
            holding_period_days=None,
            indian_tax_classification="other-sources",
            status=EventStatus.NEEDS_REVIEW,
            provenance=(provenance(),),
        )

        blockers = missing_event_blockers((event,), ay="2026-27")

        self.assertEqual(blockers[0].blocker_id, "event:event:income:1:gross_amount")

    def test_canonical_ledger_is_order_independent(self):
        first = NormalizedEvent.synthetic(
            event_id="event:income:b",
            event_date=date(2025, 5, 2),
            gross_amount=Decimal("2"),
            provenance=provenance("row:3"),
        )
        second = NormalizedEvent.synthetic(
            event_id="event:income:a",
            event_date=date(2025, 5, 1),
            gross_amount=Decimal("1"),
            provenance=provenance("row:2"),
        )

        self.assertEqual(
            canonical_ledger_bytes((first, second)),
            canonical_ledger_bytes((second, first)),
        )

    def test_event_cannot_have_duplicate_provenance_links(self):
        with self.assertRaises(ValueError):
            NormalizedEvent.synthetic(
                event_id="event:income:1",
                event_date=date(2025, 5, 1),
                gross_amount=Decimal("1"),
                provenance=(provenance(), provenance()),
            )

    def test_provenance_order_is_canonical(self):
        first = NormalizedEvent.synthetic(
            event_id="event:income:1",
            event_date=date(2025, 5, 1),
            gross_amount=Decimal("1"),
            provenance=(provenance("row:3"), provenance("row:2")),
        )
        second = NormalizedEvent.synthetic(
            event_id="event:income:1",
            event_date=date(2025, 5, 1),
            gross_amount=Decimal("1"),
            provenance=(provenance("row:2"), provenance("row:3")),
        )

        self.assertEqual(first, second)


class CapitalGainRecordTests(unittest.TestCase):
    def test_missing_transfer_expense_produces_named_blocker(self):
        record = CapitalGainRecord(
            record_id="capital-gain:1",
            category="ltcg",
            acquisition_date=date(2023, 1, 2),
            sale_date=None,
            sale_quarter=None,
            gross_sale=Decimal("30"),
            cost_basis=Decimal("20"),
            transfer_expense=None,
            disallowed_losses=None,
            reported_gain=None,
            provenance=(provenance(),),
        )

        blockers = missing_capital_gain_blockers((record,), ay="2026-27")

        blocker_ids = {blocker.blocker_id for blocker in blockers}
        self.assertIn(
            "capital-gain:capital-gain:1:transfer_expense", blocker_ids
        )
        self.assertIn("capital-gain:capital-gain:1:reported_gain", blocker_ids)
        self.assertIn("capital-gain:capital-gain:1:sale_date", blocker_ids)

    def test_complete_capital_gain_row_has_no_blockers(self):
        record = CapitalGainRecord(
            record_id="capital-gain:1",
            category="ltcg",
            acquisition_date=date(2023, 1, 2),
            sale_date=date(2025, 1, 3),
            sale_quarter="Q1",
            gross_sale=Decimal("30"),
            cost_basis=Decimal("20"),
            transfer_expense=Decimal("0"),
            disallowed_losses=None,
            reported_gain=Decimal("10"),
            provenance=(provenance(),),
        )

        self.assertEqual(missing_capital_gain_blockers((record,), ay="2026-27"), ())

    def test_gross_sale_must_be_finite_decimal(self):
        with self.assertRaises(ValueError):
            CapitalGainRecord(
                record_id="capital-gain:1",
                category="ltcg",
                acquisition_date=None,
                sale_date=None,
                sale_quarter=None,
                gross_sale=Decimal("NaN"),
                cost_basis=Decimal("20"),
                transfer_expense=None,
                disallowed_losses=None,
                reported_gain=None,
                provenance=(provenance(),),
            )


class ScheduleFaAssetRecordTests(unittest.TestCase):
    def test_a3_row_missing_entity_identity_produces_named_blocker(self):
        record = ScheduleFaAssetRecord(
            record_id="schedule-fa:1",
            section="A3",
            country_code="US",
            country_name="United States",
            entity_identity=None,
            acquisition_date=date(2024, 1, 1),
            initial_value=Decimal("50"),
            peak_value=Decimal("110"),
            closing_value=Decimal("90"),
            gross_income=Decimal("6"),
            gross_proceeds=Decimal("30"),
            provenance=(provenance(),),
        )

        blockers = missing_schedule_fa_blockers((record,), ay="2026-27")

        self.assertIn(
            "schedule-fa:schedule-fa:1:entity_identity",
            {blocker.blocker_id for blocker in blockers},
        )

    def test_complete_a3_row_has_no_blockers(self):
        record = ScheduleFaAssetRecord(
            record_id="schedule-fa:1",
            section="A3",
            country_code="US",
            country_name="United States",
            entity_identity="Synthetic Issuer",
            acquisition_date=date(2024, 1, 1),
            initial_value=Decimal("50"),
            peak_value=Decimal("110"),
            closing_value=Decimal("90"),
            gross_income=Decimal("6"),
            gross_proceeds=Decimal("30"),
            provenance=(provenance(),),
        )

        self.assertEqual(missing_schedule_fa_blockers((record,), ay="2026-27"), ())

    def test_a2_row_does_not_require_entity_identity_or_proceeds(self):
        record = ScheduleFaAssetRecord(
            record_id="schedule-fa:2",
            section="A2",
            country_code="US",
            country_name="United States",
            entity_identity=None,
            acquisition_date=None,
            initial_value=None,
            peak_value=Decimal("100"),
            closing_value=Decimal("80"),
            gross_income=Decimal("7"),
            gross_proceeds=None,
            provenance=(provenance(),),
        )

        self.assertEqual(missing_schedule_fa_blockers((record,), ay="2026-27"), ())

    def test_missing_country_identity_produces_named_blocker(self):
        record = ScheduleFaAssetRecord(
            record_id="schedule-fa:3",
            section="A2",
            country_code=None,
            country_name=None,
            entity_identity=None,
            acquisition_date=None,
            initial_value=None,
            peak_value=Decimal("100"),
            closing_value=Decimal("80"),
            gross_income=Decimal("7"),
            gross_proceeds=None,
            provenance=(provenance(),),
        )

        blockers = missing_schedule_fa_blockers((record,), ay="2026-27")

        self.assertIn(
            "schedule-fa:schedule-fa:3:country_identity",
            {blocker.blocker_id for blocker in blockers},
        )


class ForeignTaxRecordTests(unittest.TestCase):
    def test_derived_indian_tax_and_relief_are_not_source_blockers(self):
        record = ForeignTaxRecord(
            record_id="foreign-tax:1",
            schedule="Form 67",
            country_code=None,
            country_name="USA",
            income_head="Dividend",
            income=Decimal("1000.00"),
            income_stated_nil=False,
            foreign_tax=Decimal("250.00"),
            foreign_tax_stated_nil=False,
            indian_tax=None,
            indian_tax_stated_nil=False,
            relief_claimed=Decimal("0"),
            relief_claimed_stated_nil=False,
            status=None,
            provenance=(provenance(),),
        )

        blockers = missing_foreign_tax_blockers((record,), ay="2026-27")

        blocker_ids = {blocker.blocker_id for blocker in blockers}
        self.assertNotIn(
            "foreign-tax:foreign-tax:1:indian_tax",
            blocker_ids,
        )
        self.assertNotIn(
            "foreign-tax:foreign-tax:1:relief_claimed",
            blocker_ids,
        )

    def test_stated_nil_satisfies_completeness_without_inventing_a_value(self):
        record = ForeignTaxRecord(
            record_id="foreign-tax:2",
            schedule="Schedule FSI",
            country_code="US",
            country_name="United States",
            income_head="Salary",
            income=None,
            income_stated_nil=True,
            foreign_tax=None,
            foreign_tax_stated_nil=True,
            indian_tax=None,
            indian_tax_stated_nil=True,
            relief_claimed=None,
            relief_claimed_stated_nil=True,
            status=None,
            provenance=(provenance(),),
        )

        self.assertEqual(missing_foreign_tax_blockers((record,), ay="2026-27"), ())

    def test_schedule_tr_row_does_not_require_income_head_or_indian_tax(self):
        record = ForeignTaxRecord(
            record_id="foreign-tax:3",
            schedule="Schedule TR",
            country_code="US",
            country_name="United States",
            income_head=None,
            income=None,
            income_stated_nil=False,
            foreign_tax=Decimal("1"),
            foreign_tax_stated_nil=False,
            indian_tax=None,
            indian_tax_stated_nil=False,
            relief_claimed=Decimal("1"),
            relief_claimed_stated_nil=False,
            status=None,
            provenance=(provenance(),),
        )

        self.assertEqual(missing_foreign_tax_blockers((record,), ay="2026-27"), ())

    def test_missing_country_identity_produces_named_blocker(self):
        record = ForeignTaxRecord(
            record_id="foreign-tax:4",
            schedule="Schedule FSI",
            country_code=None,
            country_name=None,
            income_head="Other Sources",
            income=Decimal("8"),
            income_stated_nil=False,
            foreign_tax=Decimal("1"),
            foreign_tax_stated_nil=False,
            indian_tax=Decimal("0"),
            indian_tax_stated_nil=False,
            relief_claimed=Decimal("1"),
            relief_claimed_stated_nil=False,
            status=None,
            provenance=(provenance(),),
        )

        blockers = missing_foreign_tax_blockers((record,), ay="2026-27")

        self.assertIn(
            "foreign-tax:foreign-tax:4:country_identity",
            {blocker.blocker_id for blocker in blockers},
        )


if __name__ == "__main__":
    unittest.main()
