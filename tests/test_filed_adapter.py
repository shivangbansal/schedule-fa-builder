import unittest
from decimal import Decimal

from itr_engine.filed_adapter import (
    candidate_comparison_snapshot,
    filed_itr2_comparison_snapshot,
)


class FiledAdapterTests(unittest.TestCase):
    def test_candidate_schedule_fa_is_reduced_to_totals_and_multiset(self):
        snapshot = {
            "regime": "new",
            "heads": {
                "salary": Decimal("10"),
                "house_property": Decimal("0"),
                "capital_gains": Decimal("0"),
                "other_sources": Decimal("2"),
            },
            "part_b_ti": {
                "gross_total_income": Decimal("12"),
                "deductions": Decimal("0"),
                "total_income": Decimal("10"),
            },
            "other_sources": {
                "dividend": {
                    "total": Decimal("2"),
                    "timing_buckets": [
                        Decimal("2"),
                        Decimal("0"),
                        Decimal("0"),
                        Decimal("0"),
                        Decimal("0"),
                    ],
                },
                "interest": {"total": Decimal("0")},
                "other": {"total": Decimal("0")},
                "total": Decimal("2"),
            },
            "tax_waterfall": {
                "tax_before_relief": Decimal("1"),
                "relief": Decimal("0"),
                "tax_after_relief": Decimal("1"),
                "interest": Decimal("0"),
                "fee": Decimal("0"),
                "taxes_paid": Decimal("1"),
                "net_payable": Decimal("0"),
            },
            "schedule_fa": {
                "complete": True,
                "a2_rows": [],
                "a3_rows": [
                    {
                        "acquisition_date": "2025-01-01",
                        "initial_value": "1",
                        "peak_value": "2",
                        "closing_value": "2",
                        "gross_income": "1",
                        "sale_proceeds": "0",
                    },
                    {
                        "acquisition_date": "2025-01-01",
                        "initial_value": "1",
                        "peak_value": "2",
                        "closing_value": "2",
                        "gross_income": "1",
                        "sale_proceeds": "0",
                    },
                ],
            },
        }

        result = candidate_comparison_snapshot(snapshot)

        self.assertEqual(result["schedule_fa"]["a3_count"], 2)
        self.assertEqual(
            result["schedule_fa"]["a3_signatures"][0]["count"],
            2,
        )

    def test_filed_adapter_maps_official_itr2_shape(self):
        document = {
            "ITR": {
                "ITR2": {
                    "PartA_GEN1": {
                        "FilingStatus": {"OptOutNewTaxRegime": "N"}
                    },
                    "PartB-TI": {
                        "Salaries": 10,
                        "IncomeFromHP": 0,
                        "CapGain": {"TotalCapGains": 0},
                        "IncFromOS": {"TotIncFromOS": 2},
                        "GrossTotalIncome": 12,
                        "DeductionsUnderScheduleVIA": 0,
                        "TotalIncome": 10,
                    },
                    "ScheduleOS": {
                        "IncOthThanOwnRaceHorse": {
                            "DividendGross": 2,
                            "InterestGross": 0,
                            "OthersGross": 0,
                        },
                        "DividendIncUs115BBDA": {
                            "DateRange": {
                                "Upto15Of6": 2,
                                "Upto15Of9": 0,
                                "Up16Of9To15Of12": 0,
                                "Up16Of12To15Of3": 0,
                                "Up16Of3To31Of3": 0,
                            }
                        },
                    },
                    "PartB_TTI": {
                        "ComputationOfTaxLiability": {
                            "GrossTaxPayable": 1,
                            "TaxRelief": {"Section90": 0, "Section91": 0},
                            "NetTaxLiability": 1,
                            "IntrstPay": {"TotalIntrstPay": 0},
                        },
                        "TaxPaid": {
                            "TaxesPaid": {"TotalTaxesPaid": 1},
                            "BalTaxPayable": 0,
                        },
                    },
                    "ScheduleFA": {
                        "DtlsForeignCustodialAcc": [],
                        "DtlsForeignEquityDebtInterest": [],
                    },
                }
            }
        }

        result = filed_itr2_comparison_snapshot(document)

        self.assertEqual(result["regime"], "new")
        self.assertEqual(result["heads"]["salary"], 10)
