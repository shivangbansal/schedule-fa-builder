import sqlite3
import tempfile
import unittest
from pathlib import Path

from itr_engine.store import EngineStore


class StoreTests(unittest.TestCase):
    def test_upserts_are_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EngineStore(Path(directory) / "engine.sqlite3")
            store.initialize()
            record = {
                "evidence_id": "evidence:csv:" + "ab" * 32,
                "content_sha256": "ab" * 32,
                "source_type": "broker-csv",
                "size_bytes": 10,
                "accessibility": "readable",
            }

            store.upsert_evidence(record)
            store.upsert_evidence(record)

            self.assertEqual(store.count("evidence_files"), 1)

    def test_two_assertions_link_to_one_economic_event(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EngineStore(Path(directory) / "engine.sqlite3")
            store.initialize()
            store.upsert_event(
                {
                    "event_id": "event:income:1",
                    "event_type": "dividend",
                    "event_date": "2025-05-10",
                    "currency": "USD",
                    "gross_amount": "100.00",
                    "status": "verified",
                }
            )

            store.link_assertion("event:income:1", "assert:a")
            store.link_assertion("event:income:1", "assert:b")

            self.assertEqual(store.count("economic_events"), 1)
            self.assertEqual(store.count("event_assertions"), 2)

    def test_event_store_preserves_normalized_ledger_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EngineStore(Path(directory) / "engine.sqlite3")
            store.initialize()
            store.upsert_event(
                {
                    "event_id": "event:capital:1",
                    "event_type": "capital-disposal",
                    "event_date": "2025-05-01",
                    "reporting_period": "FY2025-26",
                    "institution": "synthetic-broker",
                    "income_asset_type": "stcg",
                    "currency": "INR",
                    "gross_amount": "100",
                    "cost_basis": "60",
                    "transfer_expense": "5",
                    "tax_withheld": "0",
                    "quantity": "1",
                    "security_id": "synthetic-security",
                    "lot_id": "synthetic-lot",
                    "exchange_rate": None,
                    "exchange_rate_date": None,
                    "holding_period_days": 100,
                    "indian_tax_classification": "111A",
                    "status": "verified",
                }
            )

            exported = store.canonical_export().decode("utf-8")

            self.assertIn('"transfer_expense":"5"', exported)
            self.assertIn('"security_id":"synthetic-security"', exported)

    def test_canonical_export_does_not_depend_on_insert_order(self):
        with tempfile.TemporaryDirectory() as first_dir, tempfile.TemporaryDirectory() as second_dir:
            first = EngineStore(Path(first_dir) / "engine.sqlite3")
            second = EngineStore(Path(second_dir) / "engine.sqlite3")
            first.initialize()
            second.initialize()
            records = [
                {
                    "evidence_id": "evidence:csv:" + "01" * 32,
                    "content_sha256": "01" * 32,
                    "source_type": "broker-csv",
                    "size_bytes": 1,
                    "accessibility": "readable",
                },
                {
                    "evidence_id": "evidence:pdf:" + "02" * 32,
                    "content_sha256": "02" * 32,
                    "source_type": "form16-pdf",
                    "size_bytes": 2,
                    "accessibility": "encrypted",
                },
            ]

            for record in records:
                first.upsert_evidence(record)
            for record in reversed(records):
                second.upsert_evidence(record)

            self.assertEqual(first.canonical_export(), second.canonical_export())

    def test_blockers_and_source_records_are_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EngineStore(Path(directory) / "engine.sqlite3")
            store.initialize()
            store.upsert_evidence(
                {
                    "evidence_id": "evidence:csv:" + "ab" * 32,
                    "content_sha256": "ab" * 32,
                    "source_type": "broker-csv",
                    "size_bytes": 10,
                    "accessibility": "readable",
                }
            )
            source_record = {
                "assertion_id": "assert:1",
                "evidence_id": "evidence:csv:" + "ab" * 32,
                "locator": "row:2",
                "fact_type": "gross-income",
                "value_json": '{"amount":"100"}',
                "parser_id": "synthetic",
                "parser_version": "1.0.0",
            }
            blocker = {
                "blocker_id": "missing:salary",
                "ay": "2026-27",
                "section": "Salary",
                "severity": "blocking",
                "requirement": "Readable salary evidence",
                "reason": "Encrypted",
                "status": "open",
            }

            store.upsert_source_record(source_record)
            store.upsert_source_record(source_record)
            store.upsert_blocker(blocker)
            store.upsert_blocker(blocker)

            self.assertEqual(store.count("source_records"), 1)
            self.assertEqual(store.count("blockers"), 1)

    def test_capital_gain_records_are_idempotent_and_exported(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EngineStore(Path(directory) / "engine.sqlite3")
            store.initialize()
            record = {
                "record_id": "capital-gain:1",
                "category": "ltcg",
                "acquisition_date": "2023-01-02",
                "sale_date": "2025-01-03",
                "sale_quarter": "Q1",
                "gross_sale": "30",
                "cost_basis": "20",
                "transfer_expense": "0",
                "disallowed_losses": None,
                "reported_gain": "10",
            }

            store.upsert_capital_gain_record(record)
            store.upsert_capital_gain_record(record)

            self.assertEqual(store.count("capital_gain_records"), 1)
            exported = store.canonical_export().decode("utf-8")
            self.assertIn('"record_id":"capital-gain:1"', exported)
            self.assertIn('"reported_gain":"10"', exported)

    def test_schedule_fa_asset_records_are_idempotent_and_exported(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EngineStore(Path(directory) / "engine.sqlite3")
            store.initialize()
            record = {
                "record_id": "schedule-fa:1",
                "section": "A3",
                "country_code": "US",
                "country_name": "United States",
                "entity_identity": "Synthetic Issuer",
                "acquisition_date": "2024-01-01",
                "initial_value": "50",
                "peak_value": "110",
                "closing_value": "90",
                "gross_income": "6",
                "gross_proceeds": "30",
            }

            store.upsert_schedule_fa_asset_record(record)
            store.upsert_schedule_fa_asset_record(record)

            self.assertEqual(store.count("schedule_fa_asset_records"), 1)
            exported = store.canonical_export().decode("utf-8")
            self.assertIn('"entity_identity":"Synthetic Issuer"', exported)

    def test_foreign_tax_records_are_idempotent_and_exported(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EngineStore(Path(directory) / "engine.sqlite3")
            store.initialize()
            record = {
                "record_id": "foreign-tax:1",
                "schedule": "Schedule FSI",
                "country_code": "US",
                "country_name": "United States",
                "income_head": "Other Sources",
                "income": "8",
                "income_stated_nil": False,
                "foreign_tax": "1",
                "foreign_tax_stated_nil": False,
                "indian_tax": "0",
                "indian_tax_stated_nil": False,
                "relief_claimed": "1",
                "relief_claimed_stated_nil": False,
                "status": None,
            }

            store.upsert_foreign_tax_record(record)
            store.upsert_foreign_tax_record(record)

            self.assertEqual(store.count("foreign_tax_records"), 1)
            exported = store.canonical_export().decode("utf-8")
            self.assertIn('"income_head":"Other Sources"', exported)


if __name__ == "__main__":
    unittest.main()
