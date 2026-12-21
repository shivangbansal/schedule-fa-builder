import unittest
from datetime import date
from decimal import Decimal

from itr_engine.ledger import ScheduleFaAssetRecord
from itr_engine.models import EvidenceRef, Provenance
from itr_engine.schedule_fa_bridge import (
    AccountFact,
    ACCOUNT_OPENING_DATE_GAP_CODE,
    FIDELITY_VALUATION_GAP_CODE,
    build_schedule_fa_snapshot,
    schedule_fa_snapshot_to_json,
)


D = Decimal


def provenance(locator="row:1"):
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


def _a3_record(record_id, acquisition_date=date(2024, 6, 1)):
    return ScheduleFaAssetRecord(
        record_id=record_id,
        section="A3",
        country_code="US",
        country_name=None,
        entity_identity="synthetic-fund",
        acquisition_date=acquisition_date,
        initial_value=D("1000"),
        peak_value=D("1500"),
        closing_value=D("1200"),
        gross_income=D("10"),
        gross_proceeds=D("0"),
        provenance=(provenance(record_id),),
    )


def _a2_record(record_id):
    return ScheduleFaAssetRecord(
        record_id=record_id,
        section="A2",
        country_code="US",
        country_name=None,
        entity_identity=None,
        acquisition_date=None,
        initial_value=None,
        peak_value=D("2000"),
        closing_value=D("1800"),
        gross_income=D("5"),
        gross_proceeds=None,
        provenance=(provenance(record_id),),
    )


REVIEWED_US = AccountFact(
    account_id="US",
    opened_on=date(2020, 1, 1),
    status="BENEFICIAL_OWNER",
    nature_of_amount="D",
    nature_of_entity="Listed equity shares",
    institution_name="Synthetic Custodian",
)


class ScheduleFaBridgeTests(unittest.TestCase):
    def test_complete_population_computes_via_pure_calculator(self):
        snapshot = build_schedule_fa_snapshot(
            calendar_year=2025,
            ay="2026-27",
            asset_records=(_a3_record("a3-1"), _a2_record("a2-1")),
            peak_policy_value="closing-price",
            mapping_policy_value="lot-ledger-reversible-aggregation",
            account_facts={"US": REVIEWED_US},
        )
        self.assertTrue(snapshot.complete)
        self.assertEqual(len(snapshot.result.a3_rows), 1)
        self.assertEqual(len(snapshot.result.a2_rows), 1)
        self.assertEqual(snapshot.result.a3_rows[0].peak_value, D("1500"))
        payload = schedule_fa_snapshot_to_json(snapshot)
        self.assertTrue(payload["complete"])
        self.assertEqual(payload["a3_rows"][0]["peak_value"], D("1500"))
        self.assertEqual(
            (payload["a2_rows"][0]["status"], payload["a2_rows"][0]["nature_of_amount"]),
            ("BENEFICIAL_OWNER", "D"),
        )
        self.assertEqual(payload["a3_rows"][0]["nature_of_interest"], "Listed equity shares")

    def test_account_status_nature_and_entity_nature_are_never_defaulted(self):
        snapshot = build_schedule_fa_snapshot(
            calendar_year=2025,
            ay="2026-27",
            asset_records=(_a3_record("a3-1"), _a2_record("a2-1")),
            peak_policy_value="closing-price",
            mapping_policy_value="lot-ledger-reversible-aggregation",
            account_facts={"US": AccountFact(account_id="US", opened_on=date(2020, 1, 1))},
        )
        self.assertFalse(snapshot.complete)
        self.assertEqual(
            sorted(b.blocker_id for b in snapshot.blockers),
            [
                "schedule-fa:schedule-fa-account-fact-missing:US:institution-name",
                "schedule-fa:schedule-fa-account-fact-missing:US:nature-of-amount",
                "schedule-fa:schedule-fa-account-fact-missing:US:status",
                "schedule-fa:schedule-fa-nature-of-entity-missing:a3-1",
            ],
        )

    def test_source_and_typed_account_facts_must_agree(self):
        stated = ScheduleFaAssetRecord(
            **dict(
                _a2_record("a2-1").__dict__,
                account_status="Owner",
                account_opened_on=date(2021, 1, 1),
            )
        )
        snapshot = build_schedule_fa_snapshot(
            calendar_year=2025,
            ay="2026-27",
            asset_records=(_a3_record("a3-1"), stated),
            peak_policy_value="closing-price",
            mapping_policy_value="lot-ledger-reversible-aggregation",
            account_facts={"US": REVIEWED_US},
        )
        self.assertFalse(snapshot.complete)
        self.assertEqual(
            sorted(b.blocker_id for b in snapshot.blockers),
            [
                "schedule-fa:schedule-fa-account-fact-conflict:US:opening date",
                "schedule-fa:schedule-fa-account-fact-conflict:US:status",
            ],
        )

    def test_missing_account_opening_date_blocks_without_fabrication(self):
        snapshot = build_schedule_fa_snapshot(
            calendar_year=2025,
            ay="2026-27",
            asset_records=(_a3_record("a3-1"), _a2_record("a2-1")),
            peak_policy_value="closing-price",
            mapping_policy_value="lot-ledger-reversible-aggregation",
            account_facts={},
        )
        self.assertFalse(snapshot.complete)
        self.assertIsNone(snapshot.result)
        codes = [blocker.blocker_id for blocker in snapshot.blockers]
        self.assertIn("schedule-fa:%s" % ACCOUNT_OPENING_DATE_GAP_CODE, codes)
        account_blocker = next(
            b
            for b in snapshot.blockers
            if b.blocker_id == "schedule-fa:%s" % ACCOUNT_OPENING_DATE_GAP_CODE
        )
        self.assertEqual(account_blocker.resolution_kind, "manual-data-entry")

    def test_incomplete_record_is_excluded_and_named_as_a_blocker(self):
        incomplete_a2 = ScheduleFaAssetRecord(
            record_id="a2-broken",
            section="A2",
            country_code="US",
            country_name=None,
            entity_identity=None,
            acquisition_date=None,
            initial_value=None,
            peak_value=None,
            closing_value=D("1"),
            gross_income=None,
            gross_proceeds=None,
            provenance=(provenance("a2-broken"),),
        )
        snapshot = build_schedule_fa_snapshot(
            calendar_year=2025,
            ay="2026-27",
            asset_records=(_a3_record("a3-1"), incomplete_a2),
            peak_policy_value="closing-price",
            mapping_policy_value="lot-ledger-reversible-aggregation",
            account_facts={"US": AccountFact(account_id="US", opened_on=date(2020, 1, 1))},
        )
        self.assertFalse(snapshot.complete)
        reasons = [b.requirement for b in snapshot.blockers]
        self.assertTrue(any("a2-broken" in r for r in reasons))

    def test_fidelity_lot_events_produce_a_precise_bridge_blocker(self):
        snapshot = build_schedule_fa_snapshot(
            calendar_year=2025,
            ay="2026-27",
            asset_records=(),
            peak_policy_value="closing-price",
            mapping_policy_value="lot-ledger-reversible-aggregation",
            account_facts={},
            fidelity_lot_event_count=82,
        )
        self.assertFalse(snapshot.complete)
        codes = [blocker.blocker_id for blocker in snapshot.blockers]
        self.assertIn("schedule-fa:%s" % FIDELITY_VALUATION_GAP_CODE, codes)
        fidelity_blockers = [
            b for b in snapshot.blockers if b.blocker_id == "schedule-fa:%s" % FIDELITY_VALUATION_GAP_CODE
        ]
        self.assertEqual(fidelity_blockers[0].resolution_kind, "manual-data-entry")
        self.assertIn("82", fidelity_blockers[0].reason)

    def test_empty_population_is_trivially_complete(self):
        snapshot = build_schedule_fa_snapshot(
            calendar_year=2025,
            ay="2026-27",
            asset_records=(),
            peak_policy_value="closing-price",
            mapping_policy_value="lot-ledger-reversible-aggregation",
            account_facts={},
        )
        self.assertTrue(snapshot.complete)
        self.assertEqual(snapshot.result.a2_rows, ())
        self.assertEqual(snapshot.result.a3_rows, ())


if __name__ == "__main__":
    unittest.main()
