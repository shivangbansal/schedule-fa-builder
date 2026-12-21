import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openpyxl import Workbook

from itr_engine.intake import (
    Accessibility,
    EvidenceFile,
    EvidenceManifest,
    scan_evidence,
)
from itr_engine.normalization import normalize_evidence
from itr_engine.parsers.common import make_provenance
from itr_engine.parsers.fidelity import (
    FidelityDistribution,
    FidelityStatementResult,
)
from itr_engine.rules import load_ay_rules


ROOT = Path(__file__).resolve().parents[1]


class NormalizationTests(unittest.TestCase):
    def test_prefill_and_bank_sources_create_events_and_visible_conflict(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "prefill.json").write_text(
                json.dumps(
                    {
                        "form24q": {
                            "TotalAllwncExemptUs10": 0,
                            "incomeDeductions": {
                                "salary": 100,
                                "perquisitesValue": 20,
                                "profitsInSalary": 0,
                                "deductionUs16Ia": 10,
                                "entertainmentAlw16Ii": 0,
                                "professionalTaxUs16Iii": 0,
                            },
                            "intrstFrmSavingBank": 5,
                            "salaries": {
                                "salary": [
                                    {
                                        "salarys": {
                                            "salary": 100,
                                            "valueOfPerquisites": 20,
                                            "natureOfSalary": {
                                                "othersIncDtls": [
                                                    {"natureDesc": "basic", "othAmount": 100}
                                                ]
                                            },
                                            "natureOfPerquisites": {
                                                "othersIncDtls": [
                                                    {"natureDesc": "stock", "othAmount": 20}
                                                ]
                                            },
                                            "natureOfProfitInLieuOfSalary": {
                                                "othersIncDtls": [
                                                    {"natureDesc": "none", "othAmount": 0}
                                                ]
                                            },
                                        }
                                    }
                                ]
                            },
                        },
                        "form26as": {
                            "tdsOnSalaries": {
                                "tdsOnSalary": [{"totalTDSSal": 10}]
                            },
                            "tdsOnOthThanSals": {"tdSonOthThanSal": []},
                            "scheduleOS": {
                                "incOthThanOwnRaceHorse": {"dividendGross": 3}
                            },
                        },
                        "insights": {"cumulativeSalary": {"salary": 100}},
                        "form67": None,
                    }
                ),
                encoding="utf-8",
            )
            (root / "bank.csv").write_text(
                "Date,Description,Credit,Debit\n"
                "2025-06-30,Interest credit,4,\n",
                encoding="utf-8",
            )
            manifest = scan_evidence(root)

            result = normalize_evidence(
                root,
                manifest,
                load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml"),
            )

            self.assertTrue(any(event.income_asset_type == "salary" for event in result.events))
            self.assertTrue(any(event.income_asset_type == "bank-interest" for event in result.events))
            self.assertEqual(result.reconciliations[0].status, "open")
            self.assertTrue(any(blocker.section == "Other Sources" for blocker in result.blockers))

    def test_readable_but_unsupported_file_creates_blocker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "unknown.txt").write_text("unrecognized", encoding="utf-8")
            manifest = scan_evidence(root)

            result = normalize_evidence(
                root,
                manifest,
                load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml"),
            )

            self.assertEqual(result.blockers[0].blocker_id.split(":")[0], "parser")
            self.assertEqual(result.blockers[0].resolution_kind, "new-parser")

    def test_unregistered_bank_and_broker_layouts_create_named_blockers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "unknown-bank.csv").write_text(
                "Unsupported Header,Value\nSynthetic row,1\n",
                encoding="utf-8",
            )
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Unknown Broker"
            sheet.append(["Unsupported Header", "Value"])
            sheet.append(["Synthetic row", 1])
            workbook.save(root / "unknown-broker.xlsx")

            result = normalize_evidence(
                root,
                scan_evidence(root),
                load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml"),
            )

            self.assertGreaterEqual(len(result.blockers), 2)
            self.assertTrue(
                all(blocker.blocker_id.startswith("parser:") for blocker in result.blockers)
            )
            self.assertTrue(
                all(
                    blocker.resolution_kind
                    in {"new-parser", "human-review"}
                    for blocker in result.blockers
                )
            )

    def test_zerodha_dividend_without_date_creates_named_blocker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Equity Dividends"
            sheet.append(["Dividend details"])
            sheet.append(["Date", "Dividend Amount"])
            sheet.append([None, 5])
            workbook.save(root / "zerodha.xlsx")
            manifest = scan_evidence(root)

            result = normalize_evidence(
                root,
                manifest,
                load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml"),
            )

            blockers = [
                blocker
                for blocker in result.blockers
                if blocker.blocker_id.startswith(
                    "parser:dividend-date-missing:"
                )
            ]
            self.assertEqual(len(blockers), 1)
            self.assertEqual(blockers[0].section, "Other Sources")
            self.assertEqual(
                blockers[0].reason,
                "Zerodha dividend row lacks transaction date",
            )
            self.assertFalse(
                any(
                    event.income_asset_type == "domestic-dividend"
                    for event in result.events
                )
            )

    def test_fidelity_distribution_without_gross_creates_named_blocker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "statement.pdf"
            path.write_bytes(b"%PDF-1.4 synthetic")
            evidence = EvidenceFile(
                evidence_id="evidence:pdf:synthetic",
                relative_path=path.name,
                content_sha256="a" * 64,
                source_type="pdf",
                size_bytes=path.stat().st_size,
                accessibility=Accessibility.READABLE,
            )
            manifest = EvidenceManifest(
                files=(evidence,),
                content_sha256="b" * 64,
            )
            provenance = make_provenance(
                "fidelity-statement-text",
                "1.0.0",
                line=2,
            )
            statement = FidelityStatementResult(
                period_provenance=provenance,
                period_start=date(2025, 1, 1),
                period_end=date(2025, 3, 31),
                participant_marker_present=True,
                transactions=(
                    FidelityDistribution(
                        provenance=provenance,
                        transaction_date=date(2025, 2, 1),
                        distribution_type="dividend",
                        gross=None,
                        withholding=Decimal("1"),
                        net=Decimal("4"),
                    ),
                ),
                unknown_rows=(),
            )

            with patch(
                "itr_engine.normalization.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0,
                    stdout=b"synthetic statement",
                    stderr=b"",
                ),
            ), patch(
                "itr_engine.normalization.parse_fidelity_statement_text",
                return_value=statement,
            ):
                result = normalize_evidence(
                    root,
                    manifest,
                    load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml"),
                )

            blockers = [
                blocker
                for blocker in result.blockers
                if blocker.blocker_id.startswith(
                    "parser:fidelity-distribution-gross-missing:"
                )
            ]
            self.assertEqual(len(blockers), 1)
            self.assertEqual(blockers[0].section, "Other Sources")
            self.assertEqual(
                blockers[0].reason,
                "Fidelity distribution row lacks gross amount",
            )

    def test_indmoney_records_are_normalized_with_precise_field_level_blockers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workbook = Workbook()
            workbook.remove(workbook.active)

            ltcg = workbook.create_sheet("LTCG")
            ltcg.append(
                [
                    "Date of acquisition",
                    "Date of sale",
                    "Sale value",
                    "Cost of acquisition",
                    "Capital gain",
                ]
            )
            ltcg.append(["2023-01-02", "2025-01-03", 30, 20, 10])

            fno = workbook.create_sheet("F&O")
            fno.append(["No transactions"])
            fno.append(["Account Head", "Amount"])
            fno.append(["Brokerage", 3])

            dividend = workbook.create_sheet("Dividend")
            dividend.append(["Date", "Gross amount"])
            dividend.append(["2025-02-01", 9])

            schedule_fa = workbook.create_sheet("Schedule FA")
            schedule_fa.append(["A3"])
            schedule_fa.append(
                [
                    "Country Name",
                    "Country Code",
                    "Name of the entity",
                    "Address of the entity",
                    "ZIP Code",
                    "Nature of entity",
                    "Date of acquiring interest",
                    "Initial value of investment",
                    "Peak value of investment",
                    "Closing Balance",
                    "Total gross amount paid/credited to the holding during the period",
                    "Total gross proceeds from sale or redemption of investment during the period",
                    "Broker Name",
                ]
            )
            schedule_fa.append(
                [
                    "United States",
                    "US",
                    "Synthetic Issuer",
                    "Synthetic Address",
                    "00000",
                    "Listed equity",
                    "2024-01-01",
                    50,
                    110,
                    90,
                    6,
                    30,
                    "Synthetic Broker",
                ]
            )

            schedule_fsi = workbook.create_sheet("Schedule FSI")
            schedule_fsi.append(
                [
                    "Country code",
                    "Country name",
                    "Income outside India",
                    "Tax withheld",
                ]
            )
            schedule_fsi.append(["US", "United States", 8, 1])
            workbook.save(root / "indmoney.xlsx")
            manifest = scan_evidence(root)

            result = normalize_evidence(
                root,
                manifest,
                load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml"),
            )

            # The blanket "not normalized" blockers are gone: these facts are now
            # represented losslessly in the typed ledger instead.
            blocker_ids = {blocker.blocker_id for blocker in result.blockers}
            self.assertFalse(
                any(
                    "indmoney-capital-gains-not-normalized" in blocker_id
                    or "indmoney-foreign-assets-not-normalized" in blocker_id
                    for blocker_id in blocker_ids
                )
            )
            # Trading rows still have no typed representation, so this blocker
            # must remain fail-loud.
            self.assertTrue(
                any(
                    "indmoney-trading-not-normalized" in blocker_id
                    for blocker_id in blocker_ids
                )
            )

            self.assertEqual(len(result.capital_gain_records), 1)
            gain_record = result.capital_gain_records[0]
            self.assertEqual(gain_record.gross_sale, Decimal("30"))
            self.assertEqual(gain_record.cost_basis, Decimal("20"))
            self.assertEqual(gain_record.reported_gain, Decimal("10"))
            # The source never supplied a transfer-expense column: a precise,
            # per-field blocker is required instead of an invented zero.
            self.assertTrue(
                any(
                    blocker_id.endswith(":transfer_expense")
                    and blocker_id.startswith("capital-gain:")
                    for blocker_id in blocker_ids
                )
            )

            self.assertEqual(len(result.schedule_fa_asset_records), 1)
            fa_record = result.schedule_fa_asset_records[0]
            self.assertEqual(fa_record.entity_identity, "Synthetic Issuer")
            self.assertEqual(fa_record.gross_proceeds, Decimal("30"))
            self.assertFalse(
                any(
                    blocker_id.startswith("schedule-fa:")
                    for blocker_id in blocker_ids
                )
            )

            self.assertEqual(len(result.foreign_tax_records), 1)
            tax_record = result.foreign_tax_records[0]
            self.assertEqual(tax_record.income, Decimal("8"))
            self.assertEqual(tax_record.foreign_tax, Decimal("1"))
            # The income head is a source fact and must block when absent.
            # Indian-attributable tax and relief are derived downstream.
            for missing_field in ("income_head",):
                self.assertTrue(
                    any(
                        blocker_id.endswith(":%s" % missing_field)
                        and blocker_id.startswith("foreign-tax:")
                        for blocker_id in blocker_ids
                    ),
                    "expected a blocker for %s" % missing_field,
                )

    def test_complete_indmoney_schedule_fsi_row_has_no_ledger_blockers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workbook = Workbook()
            workbook.remove(workbook.active)

            schedule_fsi = workbook.create_sheet("Schedule FSI")
            schedule_fsi.append(
                [
                    "Country code",
                    "Country name",
                    "Head of Income",
                    "Income outside India",
                    "Tax withheld",
                    "Indian tax",
                    "Tax relief",
                ]
            )
            schedule_fsi.append(["US", "United States", "Other Sources", 8, 1, 1, 1])
            workbook.save(root / "indmoney.xlsx")
            manifest = scan_evidence(root)

            result = normalize_evidence(
                root,
                manifest,
                load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml"),
            )

            self.assertEqual(len(result.foreign_tax_records), 1)
            record = result.foreign_tax_records[0]
            self.assertEqual(record.income_head, "Other Sources")
            self.assertEqual(record.indian_tax, Decimal("1"))
            self.assertEqual(record.relief_claimed, Decimal("1"))
            self.assertFalse(
                any(
                    blocker.blocker_id.startswith("foreign-tax:")
                    for blocker in result.blockers
                )
            )


if __name__ == "__main__":
    unittest.main()
