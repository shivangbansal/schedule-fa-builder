"""Comparison adapters for engine snapshots and official filed ITR-2 JSON."""

from collections import Counter
from decimal import Decimal
from typing import Any, Mapping


ZERO = Decimal("0")


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value or "0"))


def _a3_signature(row: Mapping[str, Any], filed: bool) -> tuple:
    if filed:
        return (
            str(row["InterestAcquiringDate"]),
            str(row["InitialValOfInvstmnt"]),
            str(row["PeakBalanceDuringPeriod"]),
            str(row["ClosingBalance"]),
            str(row["TotGrossAmtPaidCredited"]),
            str(row["TotGrossProceeds"]),
        )
    return (
        str(row["acquisition_date"]),
        str(row["initial_value"]),
        str(row["peak_value"]),
        str(row["closing_value"]),
        str(row["gross_income"]),
        str(row["sale_proceeds"]),
    )


def _signature_counts(rows, filed: bool):
    return [
        {"signature": list(signature), "count": count}
        for signature, count in sorted(
            Counter(_a3_signature(row, filed) for row in rows).items()
        )
    ]


def candidate_comparison_snapshot(snapshot: Mapping[str, Any]) -> dict:
    part_b = snapshot["part_b_ti"]
    other = snapshot["other_sources"]
    tax = snapshot["tax_waterfall"]
    schedule_fa = snapshot.get("schedule_fa", {})
    a3_rows = schedule_fa.get("a3_rows", [])
    return {
        "regime": snapshot["regime"],
        "heads": dict(snapshot["heads"]),
        "part_b_ti": {
            "gross_total_income": part_b["gross_total_income"],
            "deductions": part_b["deductions"],
            "total_income": part_b["total_income"],
        },
        "other_sources": {
            "dividend": other["dividend"]["total"],
            "interest": other["interest"]["total"],
            "other": other["other"]["total"],
            "total": other["total"],
            "dividend_timing": list(other["dividend"]["timing_buckets"]),
        },
        "tax": {
            "gross_tax": tax["tax_before_relief"],
            "relief": tax["relief"],
            "net_tax": tax["tax_after_relief"],
            "interest_and_fee": tax["interest"] + tax["fee"],
            "taxes_paid": tax["taxes_paid"],
            "balance": tax["net_payable"],
        },
        "schedule_fa": {
            "complete": bool(schedule_fa.get("complete")),
            "a2_count": len(schedule_fa.get("a2_rows", [])),
            "a3_count": len(a3_rows),
            "a3_initial_total": sum(
                (_decimal(row["initial_value"]) for row in a3_rows),
                ZERO,
            ),
            "a3_peak_total": sum(
                (_decimal(row["peak_value"]) for row in a3_rows),
                ZERO,
            ),
            "a3_closing_total": sum(
                (_decimal(row["closing_value"]) for row in a3_rows),
                ZERO,
            ),
            "a3_gross_income_total": sum(
                (_decimal(row["gross_income"]) for row in a3_rows),
                ZERO,
            ),
            "a3_sale_proceeds_total": sum(
                (_decimal(row["sale_proceeds"]) for row in a3_rows),
                ZERO,
            ),
            "a3_signatures": _signature_counts(a3_rows, filed=False),
        },
    }


def filed_itr2_comparison_snapshot(document: Mapping[str, Any]) -> dict:
    itr2 = document["ITR"]["ITR2"]
    part_b = itr2["PartB-TI"]
    other = itr2["ScheduleOS"]["IncOthThanOwnRaceHorse"]
    computation = itr2["PartB_TTI"]["ComputationOfTaxLiability"]
    taxes_paid = itr2["PartB_TTI"]["TaxPaid"]["TaxesPaid"]
    a3_rows = itr2["ScheduleFA"]["DtlsForeignEquityDebtInterest"]
    dividend_timing = itr2["ScheduleOS"]["DividendIncUs115BBDA"]["DateRange"]
    period_keys = (
        "Upto15Of6",
        "Upto15Of9",
        "Up16Of9To15Of12",
        "Up16Of12To15Of3",
        "Up16Of3To31Of3",
    )
    return {
        "regime": (
            "new"
            if itr2["PartA_GEN1"]["FilingStatus"]["OptOutNewTaxRegime"] == "N"
            else "old"
        ),
        "heads": {
            "salary": part_b["Salaries"],
            "house_property": part_b["IncomeFromHP"],
            "capital_gains": part_b["CapGain"]["TotalCapGains"],
            "other_sources": part_b["IncFromOS"]["TotIncFromOS"],
        },
        "part_b_ti": {
            "gross_total_income": part_b["GrossTotalIncome"],
            "deductions": part_b["DeductionsUnderScheduleVIA"],
            "total_income": part_b["TotalIncome"],
        },
        "other_sources": {
            "dividend": other["DividendGross"],
            "interest": other["InterestGross"],
            "other": other["OthersGross"],
            "total": part_b["IncFromOS"]["TotIncFromOS"],
            "dividend_timing": [
                dividend_timing[key] for key in period_keys
            ],
        },
        "tax": {
            "gross_tax": computation["GrossTaxPayable"],
            "relief": computation["TaxRelief"]["Section90"]
            + computation["TaxRelief"]["Section91"],
            "net_tax": computation["NetTaxLiability"],
            "interest_and_fee": computation["IntrstPay"]["TotalIntrstPay"],
            "taxes_paid": taxes_paid["TotalTaxesPaid"],
            "balance": itr2["PartB_TTI"]["TaxPaid"]["BalTaxPayable"],
        },
        "schedule_fa": {
            "complete": True,
            "a2_count": len(itr2["ScheduleFA"]["DtlsForeignCustodialAcc"]),
            "a3_count": len(a3_rows),
            "a3_initial_total": sum(
                (_decimal(row["InitialValOfInvstmnt"]) for row in a3_rows),
                ZERO,
            ),
            "a3_peak_total": sum(
                (_decimal(row["PeakBalanceDuringPeriod"]) for row in a3_rows),
                ZERO,
            ),
            "a3_closing_total": sum(
                (_decimal(row["ClosingBalance"]) for row in a3_rows),
                ZERO,
            ),
            "a3_gross_income_total": sum(
                (_decimal(row["TotGrossAmtPaidCredited"]) for row in a3_rows),
                ZERO,
            ),
            "a3_sale_proceeds_total": sum(
                (_decimal(row["TotGrossProceeds"]) for row in a3_rows),
                ZERO,
            ),
            "a3_signatures": _signature_counts(a3_rows, filed=True),
        },
    }
