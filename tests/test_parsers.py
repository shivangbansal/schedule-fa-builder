import io
import json
import unittest
from dataclasses import FrozenInstanceError, asdict
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from openpyxl import Workbook

from itr_engine.canonical import canonical_json_bytes
from itr_engine.parsers.banks import parse_bank_csv, parse_legacy_bank_xls
from itr_engine.parsers.common import ArtifactRejected, RowStatus, UnknownRowsError
from itr_engine.parsers.fidelity import (
    parse_fidelity_closed_lots_csv,
    parse_fidelity_open_lots_csv,
    parse_fidelity_statement_text,
)
from itr_engine.parsers.form1042s import _extract_page
from itr_engine.parsers.indmoney import parse_indmoney_xlsx
from itr_engine.parsers.prefill import parse_prefill_json
from itr_engine.parsers.zerodha import parse_zerodha_xlsx


def workbook_bytes(sheets):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets:
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


class FidelityParserTests(unittest.TestCase):
    def test_open_lots_clean_bom_and_html_headers_and_are_immutable(self):
        source = (
            "\ufeffQuantity,<span>Date acquired</span>,Value,"
            "Cost basis/share,Cost basis,Sale availability date,Gain/loss\n"
            "2,Jun-01-2026,24,10,20,-,4\n"
        )

        result = parse_fidelity_open_lots_csv(source)

        self.assertEqual(len(result.lots), 1)
        self.assertEqual(len(result.unknown_rows), 0)
        self.assertEqual(result.lots[0].cost_basis, Decimal("20"))
        self.assertEqual(result.lots[0].provenance.locator.row, 2)
        with self.assertRaises(FrozenInstanceError):
            result.lots[0].quantity = Decimal("3")

    def test_lots_reject_missing_keys_but_preserve_identical_rows(self):
        missing = (
            "Date acquired,Quantity,Cost basis,Cost basis/share,Value,Gain/loss,"
            "Sale availability date\n"
            ",2,20,10,24,4,2025-01-03\n"
        )
        duplicate = (
            "\ufeffQuantity,Date acquired,Cost basis,Cost basis/share,Value,Gain/loss,"
            "Sale availability date\n"
            "1,Jun-01-2026,20,10,24,4,-\n"
            "1,Jun-01-2026,20,10,24,4,-\n"
            "The values are displayed in USD\n"
        )

        with self.assertRaisesRegex(ValueError, "lot key"):
            parse_fidelity_open_lots_csv(missing)
        duplicate_result = parse_fidelity_open_lots_csv(duplicate)
        self.assertEqual(len(duplicate_result.lots), 2)
        self.assertEqual(len(duplicate_result.unknown_rows), 0)

    def test_lots_support_export_date_formats_and_optional_dash(self):
        source = (
            "Date acquired,Quantity,Cost basis,Cost basis/share,Value,Gain/loss,"
            "Sale availability date\n"
            "JUN-01-2020,2,20,10,24,4,-\n"
        )

        lot = parse_fidelity_open_lots_csv(source).lots[0]

        self.assertEqual(lot.acquired_date.isoformat(), "2020-06-01")
        self.assertIsNone(lot.sale_availability_date)

    def test_closed_lot_accepts_html_style_residue_and_sold_date_alias(self):
        source = (
            "Date acquired,Quantity,<span style=\"color: rgb(0, 0, 51); background-color: rgb(255, 255, 255);\">Date sold or transferred</span>,"
            "Proceeds,Cost basis,Gain/loss,Term\n"
            "JUN/01/2020,2,JUL/02/2025,30,20,10,LONG\n"
            "The values are displayed in USD\n"
        )

        result = parse_fidelity_closed_lots_csv(source)

        self.assertEqual(result.lots[0].sale_date.isoformat(), "2025-07-02")
        self.assertEqual(len(result.unknown_rows), 0)

    def test_closed_lot_preserves_sale_fields(self):
        source = (
            "Date acquired,Date sold,Quantity,Cost basis,Proceeds,Transfer fee\n"
            "2024-01-02,2025-02-03,2,20,30,1\n"
        )

        lot = parse_fidelity_closed_lots_csv(source).lots[0]

        self.assertEqual(lot.sale_date.isoformat(), "2025-02-03")
        self.assertEqual(lot.proceeds, Decimal("30"))
        self.assertEqual(lot.transfer_fee, Decimal("1"))

    def test_statement_parses_period_and_distributions_without_identifier(self):
        text = "\n".join(
            [
                "Statement Period: 01/01/2025 - 01/31/2025",
                "Participant Account: SYNTHETIC-MARKER",
                "01/10/2025 | Dividend | 12 | 3 | 9",
                "01/20/2025 | Cash Distribution | 8 | 0 | 8",
            ]
        )

        result = parse_fidelity_statement_text(text)

        self.assertTrue(result.participant_marker_present)
        self.assertEqual(len(result.transactions), 2)
        self.assertNotIn("SYNTHETIC-MARKER", canonical_json_bytes(result).decode("ascii"))


class Form1042SParserTests(unittest.TestCase):
    def test_fixed_layout_extracts_box_2_and_box_7a(self):
        words = (
            {"text": "Gross", "x0": 90, "top": 70},
            {"text": "income", "x0": 120, "top": 70},
            {"text": "06", "x0": 55, "top": 95},
            {"text": "100.00", "x0": 125, "top": 95},
            {"text": "Federal", "x0": 60, "top": 140},
            {"text": "tax", "x0": 100, "top": 140},
            {"text": "withheld", "x0": 120, "top": 140},
            {"text": "25.00", "x0": 280, "top": 140},
            {"text": "Total", "x0": 60, "top": 200},
            {"text": "withholding", "x0": 90, "top": 200},
            {"text": "credit", "x0": 145, "top": 200},
            {"text": "25.00", "x0": 280, "top": 210},
        )

        result = _extract_page(words, page_number=3)

        self.assertEqual(result[0], "06")
        self.assertEqual(result[1], Decimal("100.00"))
        self.assertEqual(result[2], Decimal("25.00"))
        self.assertEqual(result[3].locator.page, 3)


class ZerodhaParserTests(unittest.TestCase):
    def test_dividend_table_with_descriptive_headers_preserves_events(self):
        source = workbook_bytes(
            [
                (
                    "Equity Dividend",
                    [
                        ["Equity dividend report"],
                        [
                            "Security Name",
                            "Security Identifier",
                            "Payment Date",
                            "Dividend Type",
                            "Gross Dividend Amount",
                        ],
                        [
                            "Synthetic Security",
                            "SYNTHETIC-ID",
                            "2025-02-05",
                            "Cash",
                            5,
                        ],
                        ["Computed summary", 5],
                        ["Note: synthetic fixture"],
                    ],
                )
            ]
        )

        result = parse_zerodha_xlsx(source)

        self.assertEqual(len(result.dividends), 1)
        self.assertEqual(result.dividends[0].transaction_date.isoformat(), "2025-02-05")
        self.assertEqual(result.dividends[0].amount, Decimal("5"))
        self.assertEqual(len(result.unknown_rows), 0)

    def test_tradewise_debits_and_dividends_are_label_located(self):
        source = workbook_bytes(
            [
                (
                    "Tradewise Exits from Equity",
                    [
                        ["Tax P&L report"],
                        ["Equity Short Term"],
                        [
                            "Symbol",
                            "ISIN",
                            "Entry Date",
                            "Exit Date",
                            "Quantity",
                            "Buy Value",
                            "Sell Value",
                            "Profit",
                            "Period of Holding",
                            "Fair Market Value",
                            "Taxable Profit",
                            "Turnover",
                            "Brokerage",
                            "Exchange Transaction Charges",
                            "IPFT",
                            "SEBI Charges",
                            "CGST",
                            "SGST",
                            "IGST",
                            "Stamp Duty",
                            "STT",
                        ],
                        [
                            "Synthetic Equity",
                            "SYNTHETIC-ISIN",
                            "2024-02-01",
                            "2025-02-01",
                            2,
                            10,
                            13,
                            3,
                            366,
                            11,
                            3,
                            23,
                            1,
                            1,
                            1,
                            1,
                            1,
                            1,
                            0,
                            1,
                            1,
                        ],
                        ["Total", "", "", "", "", "", "", 3],
                    ],
                ),
                (
                    "Other Debits and Credits",
                    [
                        ["Date", "Particulars", "Debit", "Credit"],
                        ["2025-02-02", "DP charge for Synthetic Equity", 2, None],
                        ["2025-02-03", "Delayed payment charge", 3, None],
                        ["2025-02-04", "Bank modification charge", 4, None],
                    ],
                ),
                (
                    "Equity Dividends",
                    [
                        ["Dividend details"],
                        ["Date", "Dividend Amount"],
                        ["2025-02-05", 5],
                        ["Total", 5],
                        ["Disclaimer: synthetic fixture"],
                    ],
                ),
            ]
        )

        result = parse_zerodha_xlsx(source)

        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].category, "stcg")
        self.assertEqual(result.trades[0].taxable_profit, Decimal("3"))
        self.assertEqual(
            [item.category for item in result.debit_credits],
            ["dp_charge", "non_deductible_charge", "non_deductible_charge"],
        )
        self.assertTrue(result.debit_credits[0].deductible_candidate)
        self.assertEqual(len(result.dividends), 1)
        self.assertEqual(len(result.unknown_rows), 0)
        self.assertGreaterEqual(len(result.classified_rows), 10)

    def test_tables_are_label_located_and_stt_is_separate(self):
        source = workbook_bytes(
            [
                (
                    "Equity",
                    [
                        ["Synthetic Tax P&L"],
                        ["Long Term Capital Gains", "Nil"],
                        ["inserted explanatory row"],
                        ["Short Term Capital Gains", 21],
                        [],
                        ["Charges", "Amount"],
                        ["STT", 2],
                        ["Brokerage", 3],
                    ],
                ),
                ("F&O", [["F&O", "Nil"], ["Intraday", "Nil"]]),
            ]
        )

        result = parse_zerodha_xlsx(source, strict=False)

        summaries = {item.category: item for item in result.summaries}
        self.assertTrue(summaries["ltcg"].stated_nil)
        self.assertTrue(summaries["fno"].stated_nil)
        self.assertTrue(summaries["intraday"].stated_nil)
        charges = {item.name: item for item in result.charges}
        self.assertTrue(charges["stt"].is_stt)
        self.assertFalse(charges["stt"].deductible_candidate)
        self.assertTrue(charges["brokerage"].deductible_candidate)
        self.assertEqual(result.unknown_rows[0].provenance.locator.row, 3)

    def test_unknown_non_empty_rows_fail_loudly(self):
        source = workbook_bytes([("Equity", [["Unrecognized section"]])])

        with self.assertRaises(UnknownRowsError) as caught:
            parse_zerodha_xlsx(source)

        self.assertNotIn("Unrecognized section", str(caught.exception))

    def test_real_summary_labels_and_fno_components_are_preserved(self):
        source = workbook_bytes(
            [
                (
                    "Equity and Non Equity",
                    [
                        ["Realized Profit Breakdown"],
                        ["Intraday / Speculative Profit", 0],
                        ["Short Term Profit", 21],
                        ["Long Term Profit", 34],
                        [],
                        ["Charges"],
                        ["Account Head", "Amount"],
                        ["Securities Transaction Tax (Z)", 2],
                    ],
                ),
                (
                    "F&O",
                    [
                        ["Realized Profit Breakdown"],
                        ["Options Realized Profit", 0],
                        ["Futures Realized Profit", 0],
                    ],
                ),
            ]
        )

        result = parse_zerodha_xlsx(source, strict=False)
        categories = {item.category for item in result.summaries}

        self.assertTrue(
            {"intraday", "stcg", "ltcg", "fno-options", "fno-futures"}
            <= categories
        )
        self.assertTrue(result.charges[0].is_stt)


class INDMoneyParserTests(unittest.TestCase):
    def test_descriptive_capital_gain_headers_and_layout_rows_are_classified(self):
        source = workbook_bytes(
            [
                (
                    "LTCG",
                    [
                        ["Long term capital gain report"],
                        ["Assessment Year", "Synthetic period"],
                        ["Capital gain calculation"],
                        [
                            "Security Name",
                            "Purchase Date",
                            "Transfer Date",
                            "Full Value of Consideration",
                            "Cost of Acquisition",
                            "Capital Gain",
                        ],
                        [
                            "Synthetic Security",
                            "2023-01-02",
                            "2025-01-03",
                            30,
                            20,
                            10,
                        ],
                        ["Computed capital gain summary", 10],
                        ["Disclaimer: synthetic fixture"],
                    ],
                )
            ]
        )

        result = parse_indmoney_xlsx(source)

        self.assertEqual(len(result.capital_gains), 1)
        self.assertEqual(result.capital_gains[0].gross_sale, Decimal("30"))
        self.assertEqual(result.capital_gains[0].cost_basis, Decimal("20"))
        self.assertEqual(result.capital_gains[0].sale_quarter, "Q1")
        self.assertEqual(len(result.unknown_rows), 0)

    def test_capital_gain_detail_infers_sale_from_pre_cost_value(self):
        source = workbook_bytes(
            [
                (
                    "STCG",
                    [
                        [
                            "Security Name",
                            "Sale Date",
                            "Purchase Date",
                            "Fair Market Value",
                            "Gross Amount",
                            "Cost of Acquisition",
                            "Capital Gain",
                        ],
                        [
                            "Synthetic Security",
                            "2025-01-03",
                            "2023-01-02",
                            8,
                            30,
                            20,
                            10,
                        ],
                    ],
                )
            ]
        )

        result = parse_indmoney_xlsx(source)

        self.assertEqual(len(result.capital_gains), 1)
        self.assertEqual(result.capital_gains[0].gross_sale, Decimal("30"))
        self.assertEqual(result.capital_gains[0].cost_basis, Decimal("20"))
        self.assertEqual(result.capital_gains[0].gain, Decimal("10"))

    def test_current_sheet_roles_parse_without_fixed_row_numbers(self):
        source = workbook_bytes(
            [
                (
                    "LTCG",
                    [
                        ["INDMoney report"],
                        ["Data current as of", "2025-03-31"],
                        [
                            "Date of acquisition",
                            "Date of sale",
                            "Sale value",
                            "Cost of acquisition",
                            "Capital gain",
                        ],
                        ["2023-01-02", "2025-01-03", 30, 20, 10],
                        ["Total", "", 30, 20, 10],
                        ["Note: synthetic fixture"],
                    ],
                ),
                (
                    "F&O",
                    [
                        ["F&O statement"],
                        ["No transactions"],
                        ["Account Head", "Amount"],
                        ["STT", 2],
                        ["Brokerage", 3],
                        ["Total", 5],
                    ],
                ),
                (
                    "Intraday",
                    [
                        ["Intraday statement"],
                        ["Net Profit / Loss", "Nil"],
                        ["Account Head", "Amount"],
                        ["STT", 0],
                    ],
                ),
                (
                    "Dividend",
                    [
                        ["Date", "Gross amount", "Withholding", "Net amount"],
                        ["2025-02-01", 9, 1, 8],
                        ["Total", 9, 1, 8],
                    ],
                ),
                (
                    "Interest",
                    [
                        ["Data current as of", "2025-03-31"],
                        ["Date", "Amount"],
                        ["2025-02-02", 4],
                        ["Total", 4],
                    ],
                ),
                (
                    "Schedule FA",
                    [
                        ["Report date", "2025-12-31"],
                        ["Report scope", "Broker-linked holdings"],
                        ["A2"],
                        ["Country code", "US"],
                        ["Country name", "United States"],
                        ["Institution", "Synthetic Custodian"],
                        ["Peak value", 100],
                        ["Closing value", 80],
                        ["Gross income", 7],
                        ["Gross proceeds from sale", 25],
                        ["A3"],
                        [
                            "Country code",
                            "Country name",
                            "Entity",
                            "Date of acquisition",
                            "Initial value",
                            "Peak value",
                            "Closing value",
                            "Gross income",
                            "Gross sale consideration",
                        ],
                        [
                            "US",
                            "United States",
                            "Synthetic Issuer",
                            "2024-01-01",
                            50,
                            110,
                            90,
                            6,
                            30,
                        ],
                        ["Disclaimer: synthetic fixture"],
                    ],
                ),
                (
                    "Schedule FSI",
                    [
                        ["Country code", "Country name", "Income outside India", "Tax withheld"],
                        ["US", "United States", 8, 1],
                    ],
                ),
                (
                    "Form 67",
                    [
                        ["Country code", "Income outside India", "Tax paid outside India", "Tax relief"],
                        ["US", 8, 1, 1],
                    ],
                ),
                (
                    "Schedule TR",
                    [
                        ["Country code", "Country name", "Tax relief"],
                        ["US", "United States", 1],
                    ],
                ),
            ]
        )

        result = parse_indmoney_xlsx(source)

        self.assertEqual(result.report_cutoff.isoformat(), "2025-03-31")
        self.assertEqual(result.capital_gains[0].sale_quarter, "Q1")
        self.assertEqual(
            [(item.category, item.stated_nil) for item in result.trading_summaries],
            [("fno", True), ("intraday", True)],
        )
        self.assertEqual(
            [(item.category, item.is_stt) for item in result.trading_charges],
            [("fno", True), ("fno", False), ("intraday", True)],
        )
        self.assertEqual(len(result.income_rows), 2)
        self.assertEqual([item.section for item in result.foreign_assets], ["A2", "A3"])
        self.assertEqual(len(result.foreign_tax_rows), 3)
        self.assertEqual(len(result.unknown_rows), 0)
        self.assertGreaterEqual(len(result.classified_rows), 20)

    def test_unrecognized_structural_row_has_a_named_blocker(self):
        source = workbook_bytes([("LTCG", [["Unexpected structural row"]])])

        result = parse_indmoney_xlsx(source, strict=False)

        self.assertEqual(result.blockers[0].code, "unrecognized-indmoney-row")
        self.assertEqual(len(result.unknown_rows), 1)

    def test_cutoff_and_a2_a3_fields_are_preserved(self):
        source = workbook_bytes(
            [
                (
                    "Schedule FA",
                    [
                        ["INDMoney consolidated report"],
                        ["Report scope", "Broker-linked holdings"],
                        ["Report date", "2025-12-31"],
                        ["Transactions till", "2025-03-31"],
                        [],
                        [
                            "A2",
                            "Country code",
                            "Country name",
                            "Institution",
                            "Peak value",
                            "Closing value",
                            "Gross income",
                            "Gross proceeds from sale",
                        ],
                        ["", "US", "United States", "Synthetic Custodian", 100, 80, 7, 25],
                        [],
                        [
                            "A3",
                            "Country code",
                            "Country name",
                            "Entity",
                            "Initial value",
                            "Peak value",
                            "Closing value",
                            "Gross income",
                            "Gross sale consideration",
                        ],
                        ["", "US", "United States", "Synthetic Issuer", 50, 110, 90, 6, 30],
                    ],
                ),
                (
                    "Dividend",
                    [
                        ["Date", "Gross amount", "Withholding", "Net amount"],
                        ["2025-02-01", 9, 1, 8],
                    ],
                ),
            ]
        )

        result = parse_indmoney_xlsx(source)

        self.assertEqual(result.report_cutoff.isoformat(), "2025-03-31")
        self.assertEqual(result.report_date.isoformat(), "2025-12-31")
        self.assertFalse(result.whole_portfolio_complete)
        self.assertEqual([item.section for item in result.foreign_assets], ["A2", "A3"])
        self.assertEqual(result.foreign_assets[0].gross_income, Decimal("7"))
        self.assertEqual(result.foreign_assets[0].gross_proceeds, Decimal("25"))
        self.assertEqual(result.foreign_assets[1].gross_proceeds, Decimal("30"))
        self.assertEqual(len(result.income_rows), 1)

    def test_real_schedule_fa_a3_headers_preserve_every_numeric_field(self):
        source = workbook_bytes(
            [
                (
                    "Schedule FA",
                    [
                        ["A3"],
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
                        ],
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
                        ],
                    ],
                )
            ]
        )

        result = parse_indmoney_xlsx(source)

        self.assertEqual(len(result.foreign_assets), 1)
        asset = result.foreign_assets[0]
        self.assertEqual(asset.acquisition_date.isoformat(), "2024-01-01")
        self.assertEqual(asset.initial_value, Decimal("50"))
        self.assertEqual(asset.peak_value, Decimal("110"))
        self.assertEqual(asset.closing_value, Decimal("90"))
        self.assertEqual(asset.gross_income, Decimal("6"))
        self.assertEqual(asset.gross_proceeds, Decimal("30"))

    def test_inserted_unknown_row_is_not_lost(self):
        source = workbook_bytes(
            [
                (
                    "LTCG",
                    [
                        ["Date of acquisition", "Date of sale", "Gross sale", "Cost", "Gain"],
                        ["2024-01-01", "2025-01-01", 10, 6, 4],
                        ["new unsupported footer"],
                    ],
                )
            ]
        )

        result = parse_indmoney_xlsx(source, strict=False)

        self.assertEqual(len(result.capital_gains), 1)
        self.assertEqual(len(result.unknown_rows), 1)

    def test_capital_gain_summary_rows_are_explicit_even_when_zero(self):
        source = workbook_bytes(
            [
                (
                    "LTCG",
                    [
                        [
                            "Asset Category",
                            "Sell Value (A)",
                            "Buy Value (B)",
                            "Expense (C)",
                            "Disallowed Losses u/s 94(8) (D)",
                            "Taxable Gains/Losses (A-B-C-D)",
                        ],
                        ["Equity", 0, 0, 0, 0, 0],
                        ["Total", 0, 0, 0, 0, 0],
                    ],
                )
            ]
        )

        result = parse_indmoney_xlsx(source, strict=True)

        self.assertEqual(len(result.capital_gains), 1)
        self.assertEqual(result.capital_gains[0].gain, Decimal("0"))
        self.assertFalse(
            any(blocker.code == "unmapped-capital-gain-detail" for blocker in result.blockers)
        )

    def test_real_schedule_fsi_two_row_header_carries_forward_country(self):
        source = workbook_bytes(
            [
                (
                    "Schedule FSI",
                    [
                        [
                            "Sl. No.",
                            "Country Code",
                            "Tax Identification Number",
                            "Sl. No.",
                            "Head of Income",
                            "Income (INR)",
                            "Tax paid outside India (INR)",
                            "Tax payable in India (INR)",
                            "Tax relief [Lower of (c) or (d)]",
                            "Relevant article of DTAA where relief is claimed",
                        ],
                        ["", "", "", "", "(a)", "(b)", "(c)", "(d)", "(e)", "(f)"],
                        [
                            "1",
                            "002\nSynthetic Country",
                            "Synthetic TIN",
                            "i",
                            "Salary",
                            "-",
                            "-",
                            "-",
                            "-",
                            "",
                        ],
                        [None, None, None, "ii", "House Property", "-", "-", "-", "-", ""],
                        [
                            None,
                            None,
                            None,
                            "iii",
                            "Capital Gains",
                            100,
                            "-",
                            "#",
                            "-",
                            "",
                        ],
                        [
                            None,
                            None,
                            None,
                            "iv",
                            "Other Sources",
                            50,
                            10,
                            5,
                            1,
                            "Article 25",
                        ],
                    ],
                )
            ]
        )

        result = parse_indmoney_xlsx(source)

        self.assertEqual(len(result.foreign_tax_rows), 4)
        self.assertEqual(
            [row.country_code for row in result.foreign_tax_rows],
            ["002"] * 4,
        )
        self.assertEqual(
            [row.country_name for row in result.foreign_tax_rows],
            ["Synthetic Country"] * 4,
        )
        self.assertEqual(
            [row.income_head for row in result.foreign_tax_rows],
            ["Salary", "House Property", "Capital Gains", "Other Sources"],
        )
        salary_row, house_property_row, capital_gains_row, other_sources_row = (
            result.foreign_tax_rows
        )
        self.assertIsNone(salary_row.income)
        self.assertTrue(salary_row.income_stated_nil)
        self.assertIsNone(salary_row.indian_tax)
        self.assertTrue(salary_row.indian_tax_stated_nil)

        self.assertEqual(capital_gains_row.income, Decimal("100"))
        self.assertFalse(capital_gains_row.income_stated_nil)
        self.assertTrue(capital_gains_row.foreign_tax_stated_nil)
        # "#" is a footnote marker, not a stated nil: the source never provided a
        # number, so this must surface as an unavailable fact, not an invented zero.
        self.assertIsNone(capital_gains_row.indian_tax)
        self.assertFalse(capital_gains_row.indian_tax_stated_nil)

        self.assertEqual(other_sources_row.income, Decimal("50"))
        self.assertEqual(other_sources_row.foreign_tax, Decimal("10"))
        self.assertEqual(other_sources_row.indian_tax, Decimal("5"))
        self.assertEqual(other_sources_row.relief_claimed, Decimal("1"))
        self.assertFalse(other_sources_row.relief_claimed_stated_nil)

    def test_real_form67_two_row_header_distinguishes_amount_from_rate(self):
        source = workbook_bytes(
            [
                (
                    "Form 67",
                    [
                        [
                            "Sr No",
                            "Name of the country",
                            "Source of income",
                            "Income from outside India",
                            "Tax paid outside India",
                            "",
                            "Tax payable on such income under normal\nprovisions in India",
                            "Tax payable on such income\nunder section 115JB/JC",
                            "Credit claimed under section 90/90A",
                            "",
                            "",
                            "Credit claimed under section 91 amount",
                            "Total foreign tax credit claimed",
                        ],
                        [
                            "",
                            "",
                            "",
                            "",
                            "Amount",
                            "Rate",
                            "(To be filled by user basis Individual slab rates)",
                            "(To be filled by user basis Individual slab rates)",
                            "Article No. of Double Taxation Avoidance Agreements",
                            "Rate of tax as per\n Double Taxation\n Avoidance Agreements",
                            "Amount",
                            "",
                            "",
                        ],
                        [
                            1,
                            "Synthetic Country",
                            "Dividend",
                            "$10.00/₹840.00",
                            "$2.50/₹210.00",
                            "25%",
                            "Please contact your tax advisor",
                            "Not applicable",
                            "",
                            "",
                            "",
                            0,
                            "Please contact your tax advisor",
                        ],
                    ],
                )
            ]
        )

        result = parse_indmoney_xlsx(source)

        self.assertEqual(len(result.foreign_tax_rows), 1)
        row = result.foreign_tax_rows[0]
        self.assertIsNone(row.country_code)
        self.assertEqual(row.country_name, "Synthetic Country")
        self.assertEqual(row.income_head, "Dividend")
        self.assertEqual(row.income, Decimal("840.00"))
        self.assertFalse(row.income_stated_nil)
        # Only the "Amount" sub-column must be picked up, never the "Rate" one.
        self.assertEqual(row.foreign_tax, Decimal("210.00"))
        self.assertFalse(row.foreign_tax_stated_nil)
        # INDMoney leaves this as boilerplate guidance text, not a real number: the
        # engine must not invent an Indian-tax-attributable figure.
        self.assertIsNone(row.indian_tax)
        self.assertFalse(row.indian_tax_stated_nil)
        self.assertEqual(row.relief_claimed, Decimal("0"))
        self.assertFalse(row.relief_claimed_stated_nil)


class BankParserTests(unittest.TestCase):
    def test_every_bank_row_is_classified(self):
        source = (
            "Account Statement\n"
            "Customer Name\n"
            "Period\n"
            "Transaction Date,Value Date,Description,Chq / Ref No.,Debit,Credit,Balance,Dr / Cr\n"
            "01-04-2025 03:23:49,31-03-2025,Int.Pd:0000000001:01-01-2025 to 31-03-2025,, ,100.00,10100.00,CR\n"
            "02-04-2025 10:00:00,02-04-2025,Card purchase,REF,100,,10000.00,DR\n"
            "03-04-2025 09:00:00,03-04-2025,EXAMPLECO2NDINTDIV2425-000000001,REF,,5.00,10005.00,CR\n"
            "Closing balance as on 31/03/2025   INR 10,005.00\n"
            "You may call our 24-hour Customer Contact Centre at our number 1800 4100\n"
        )

        result = parse_bank_csv(source)

        self.assertEqual(len(result.interest_credits), 2)
        self.assertEqual(len(result.unknown_rows), 0)
        self.assertEqual(
            [row.status for row in result.rows],
            [
                RowStatus.IGNORED,
                RowStatus.IGNORED,
                RowStatus.IGNORED,
                RowStatus.PARSED,
                RowStatus.IGNORED,
                RowStatus.PARSED,
                RowStatus.IGNORED,
                RowStatus.IGNORED,
            ],
        )

    def test_missing_xlrd_returns_named_blocker(self):
        with patch.dict("sys.modules", {"xlrd": None}):
            result = parse_legacy_bank_xls(b"synthetic", strict=False)

        self.assertEqual(result.blockers[0].code, "missing-xlrd")

    def test_legacy_xls_preamble_summary_and_footer_rows_are_ignored(self):
        rows = [
            ["SYNTHETIC BANK Ltd.", "", "", "", "", "", ""],
            ["TEST CUSTOMER", "", "", "", "", "", ""],
            ["Statement From : 01/04/2025 To : 31/03/2026", "", "", "", "", "", ""],
            ["********************************************************************************************************************************************************************************************", "", "", "", "", "", ""],
            ["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"],
            ["********", "**********************************", "************", "********", "******************", "******************", "******************"],
            ["01/04/25", "INTEREST PAID TILL 30-MAR-2025", "000000000000000", "31/03/25", "", 50.0, 2050.0],
            ["02/04/25", "UPI-SOMETHING", "000000000000001", "02/04/25", 200.0, "", 1850.0],
            ["STATEMENT SUMMARY :-", "", "", "", "", "", ""],
            ["Opening Balance", "", "", "", "Debits", "Credits", "Closing Bal"],
            [1000.0, "", "", "", 5000.0, 6000.0, 2000.0],
            ["--- End Of Statement ---", "", "", "", "", "", ""],
        ]

        class FakeSheet:
            def __init__(self, data):
                self._data = data
                self.nrows = len(data)
                self.ncols = max(len(row) for row in data)

            def cell_value(self, row_index, column_index):
                row = self._data[row_index]
                return row[column_index] if column_index < len(row) else ""

            def cell_type(self, row_index, column_index):
                return 0

        class FakeWorkbook:
            def __init__(self, data):
                self.datemode = 0
                self._sheet = FakeSheet(data)

            def sheet_by_index(self, index):
                return self._sheet

            def release_resources(self):
                pass

        fake_xlrd = SimpleNamespace(
            XL_CELL_DATE=1,
            open_workbook=lambda file_contents, on_demand=True: FakeWorkbook(rows),
            xldate_as_datetime=lambda value, datemode: value,
        )

        with patch.dict("sys.modules", {"xlrd": fake_xlrd}):
            result = parse_legacy_bank_xls(b"synthetic")

        self.assertEqual(len(result.interest_credits), 1)
        self.assertEqual(len(result.unknown_rows), 0)
        self.assertTrue(all(row.status != RowStatus.UNKNOWN for row in result.rows))

    def test_transaction_date_wins_over_value_date_and_abbreviated_interest_matches(self):
        source = (
            "Transaction Date,Value Date,Description,Deposit Amt.,Withdrawal Amt.\n"
            "01-04-2025 10:11:12,02-04-2025,Int.Pd,4,\n"
        )

        result = parse_bank_csv(source)

        self.assertEqual(len(result.interest_credits), 1)
        self.assertEqual(len(result.unknown_rows), 0)
        self.assertEqual(
            result.interest_credits[0].transaction_date.isoformat(),
            "2025-04-01",
        )
class PrefillParserTests(unittest.TestCase):
    def test_only_allowlisted_aggregate_pointers_are_returned(self):
        source = {
            "form24q": {
                "TotalAllwncExemptUs10": "0",
                "incomeDeductions": {
                    "salary": "100",
                    "perquisitesValue": "20",
                    "profitsInSalary": "0",
                    "deductionUs16Ia": "10",
                    "entertainmentAlw16Ii": "0",
                    "professionalTaxUs16Iii": "0",
                },
                "intrstFrmSavingBank": "2",
                "salaries": {
                    "salary": [
                        {
                            "salarys": {
                                "salary": "100",
                                "valueOfPerquisites": "20",
                                "natureOfSalary": {
                                    "othersIncDtls": [
                                        {"natureDesc": "basic", "othAmount": "100"}
                                    ]
                                },
                                "natureOfPerquisites": {
                                    "othersIncDtls": [
                                        {"natureDesc": "stock", "othAmount": "20"}
                                    ]
                                },
                                "natureOfProfitInLieuOfSalary": {
                                    "othersIncDtls": [
                                        {"natureDesc": "none", "othAmount": "0"}
                                    ]
                                },
                            }
                        }
                    ]
                },
            },
            "form26as": {
                "tdsOnSalaries": {
                    "tdsOnSalary": [{"totalTDSSal": "10"}],
                },
                "tdsOnOthThanSals": {"tdSonOthThanSal": []},
                "scheduleOS": {
                    "incOthThanOwnRaceHorse": {"dividendGross": "3"},
                },
            },
            "insights": {"cumulativeSalary": {"salary": "100"}},
            "form67": None,
            "identity": {"pan": "SYNTHETIC-PAN", "name": "Synthetic Person"},
            "bankDetails": [{"accountNumber": "SYNTHETIC-ACCOUNT"}],
        }

        result = parse_prefill_json(json.dumps(source))
        output = json.dumps(asdict(result), default=str, sort_keys=True)

        for forbidden in ("pan", "name", "bank", "account", "SYNTHETIC"):
            self.assertNotIn(forbidden.lower(), output.lower())
        self.assertEqual(result.other_source_total, Decimal("5"))
        self.assertEqual(result.form67_status, "not available")
        self.assertEqual(result.salary_gross, Decimal("120"))
        self.assertEqual(result.section_17_1_components, (Decimal("100"),))
        self.assertEqual(result.section_17_2_components, (Decimal("20"),))
        self.assertEqual(result.total_allowances_exempt, Decimal("0"))

    def test_expected_aggregate_structure_changes_are_errors(self):
        source = {
            "form24q": {"incomeDeductions": {}, "intrstFrmSavingBank": "2"},
            "form26as": {
                "tdsOnSalaries": {"tdsOnSalary": []},
                "tdsOnOthThanSals": {"tdSonOthThanSal": []},
                "scheduleOS": {
                    "incOthThanOwnRaceHorse": {"dividendGross": "3"},
                },
            },
            "insights": {"cumulativeSalary": {"salary": "100"}},
            "form67": None,
        }

        with self.assertRaisesRegex(ValueError, "structure"):
            parse_prefill_json(source)


class CommonParserContractTests(unittest.TestCase):
    def test_encoded_or_encrypted_artifacts_are_rejected_before_parsing(self):
        with self.assertRaises(ArtifactRejected):
            parse_prefill_json("7b2261223a317d")
        with self.assertRaises(ArtifactRejected):
            parse_zerodha_xlsx(
                bytes.fromhex("D0CF11E0A1B11AE1")
                + b"\x00" * 32
                + b"EncryptionInfo"
                + b"EncryptedPackage"
            )

    def test_output_and_provenance_are_deterministic(self):
        source = (
            "\ufeffDate acquired,Quantity,Cost basis,Cost basis/share,Value,"
            "Gain/loss,Sale availability date\n"
            "2025-01-02,2,20,10,24,4,2025-01-03\n"
        )

        first = parse_fidelity_open_lots_csv(source)
        second = parse_fidelity_open_lots_csv(source)

        self.assertEqual(first, second)
        self.assertEqual(canonical_json_bytes(first), canonical_json_bytes(second))
        self.assertEqual(first.lots[0].provenance.parser_version, "1.0.0")


if __name__ == "__main__":
    unittest.main()
