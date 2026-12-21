"""Allowlisted parser for non-sensitive portal prefill aggregates."""

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Optional, Sequence, Tuple

from .common import ParserError, RecordProvenance, make_provenance, parse_decimal, text_input


PARSER_ID = "portal-prefill-json"
PARSER_VERSION = "2.0.0"


@dataclass(frozen=True)
class PrefillAggregates:
    provenance: RecordProvenance
    section_17_1_total: Decimal
    section_17_2_total: Decimal
    section_17_3_total: Decimal
    section_17_1_components: Tuple[Decimal, ...]
    section_17_2_components: Tuple[Decimal, ...]
    section_17_3_components: Tuple[Decimal, ...]
    total_allowances_exempt: Decimal
    standard_deduction: Decimal
    entertainment_allowance: Decimal
    professional_tax: Decimal
    tds_salary: Decimal
    tds_other: Decimal
    dividend_gross: Decimal
    savings_interest: Decimal
    form67_status: str

    @property
    def salary_gross(self) -> Decimal:
        return self.section_17_1_total + self.section_17_2_total + self.section_17_3_total

    @property
    def other_source_total(self) -> Decimal:
        return self.dividend_gross + self.savings_interest


def _object_without_duplicates(pairs: Tuple[Tuple[str, Any], ...]):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ParserError("Duplicate JSON object key")
        result[key] = value
    return result


def _document(data: Any) -> Mapping[str, Any]:
    if isinstance(data, Mapping):
        return data
    text = text_input(data, "json")
    try:
        document = json.loads(text, object_pairs_hook=_object_without_duplicates)
    except (json.JSONDecodeError, ParserError):
        raise ParserError("Prefill JSON could not be parsed")
    if not isinstance(document, Mapping):
        raise ParserError("Prefill JSON root must be an object")
    return document


def _get(document: Mapping[str, Any], path: Sequence[str], required: bool = True):
    current: Any = document
    for token in path:
        if not isinstance(current, Mapping) or token not in current:
            if required:
                raise ParserError(
                    "Prefill aggregate structure changed at /%s" % "/".join(path)
                )
            return None
        current = current[token]
    return current


def _sum_records(records: Any, field_names: Sequence[str], field_name: str) -> Decimal:
    if records is None:
        return Decimal("0")
    if not isinstance(records, list):
        raise ParserError("Prefill aggregate structure changed at %s" % field_name)
    total = Decimal("0")
    for item in records:
        if not isinstance(item, Mapping):
            raise ParserError("Prefill aggregate structure changed at %s" % field_name)
        selected = next((item[name] for name in field_names if name in item), None)
        if selected is None:
            raise ParserError("Prefill aggregate structure changed at %s" % field_name)
        total += parse_decimal(selected, field_name, required=True)
    return total


def _form67_status(value: Any) -> str:
    if value is None:
        return "not available"
    if isinstance(value, str):
        status = value.strip().lower()
        if status:
            return status
    if isinstance(value, Mapping):
        for key in ("status", "filingStatus", "formStatus"):
            if key in value and str(value[key]).strip():
                return str(value[key]).strip().lower()
        return "available"
    raise ParserError("Prefill aggregate structure changed at /form67")


def _component_amounts(container: Any, field_name: str) -> Tuple[Decimal, ...]:
    if not isinstance(container, Mapping):
        raise ParserError("Prefill aggregate structure changed at %s" % field_name)
    rows = container.get("othersIncDtls")
    if not isinstance(rows, list):
        raise ParserError("Prefill aggregate structure changed at %s" % field_name)
    amounts = []
    for row in rows:
        if not isinstance(row, Mapping) or "othAmount" not in row:
            raise ParserError("Prefill aggregate structure changed at %s" % field_name)
        amounts.append(parse_decimal(row["othAmount"], field_name, required=True))
    return tuple(amounts)


def _salary_components(document: Mapping[str, Any]):
    employers = _get(document, ("form24q", "salaries", "salary"))
    if not isinstance(employers, list):
        raise ParserError("Prefill aggregate structure changed at /form24q/salaries/salary")
    section_17_1 = []
    section_17_2 = []
    section_17_3 = []
    for employer in employers:
        if not isinstance(employer, Mapping) or not isinstance(
            employer.get("salarys"),
            Mapping,
        ):
            raise ParserError("Prefill salary component structure changed")
        salarys = employer["salarys"]
        section_17_1.extend(
            _component_amounts(salarys.get("natureOfSalary"), "section 17(1)")
        )
        section_17_2.extend(
            _component_amounts(
                salarys.get("natureOfPerquisites"),
                "section 17(2)",
            )
        )
        section_17_3.extend(
            _component_amounts(
                salarys.get("natureOfProfitInLieuOfSalary"),
                "section 17(3)",
            )
        )
    return tuple(section_17_1), tuple(section_17_2), tuple(section_17_3)


def parse_prefill_json(
    data: Any,
    pointers: Optional[Mapping[str, str]] = None,
) -> PrefillAggregates:
    if pointers is not None:
        raise ValueError("Custom prefill pointers are not supported; use a versioned parser")
    document = _document(data)
    section_17_1_total = parse_decimal(
        _get(document, ("form24q", "incomeDeductions", "salary")),
        "section 17(1) total",
        required=True,
    )
    section_17_2_total = parse_decimal(
        _get(document, ("form24q", "incomeDeductions", "perquisitesValue")),
        "section 17(2) total",
        required=True,
    )
    section_17_3_total = parse_decimal(
        _get(document, ("form24q", "incomeDeductions", "profitsInSalary")),
        "section 17(3) total",
        required=True,
    )
    standard_deduction = parse_decimal(
        _get(document, ("form24q", "incomeDeductions", "deductionUs16Ia")),
        "standard deduction",
        required=True,
    )
    total_allowances_exempt = parse_decimal(
        _get(document, ("form24q", "TotalAllwncExemptUs10")),
        "total allowances exempt",
        required=True,
    )
    entertainment_allowance = parse_decimal(
        _get(document, ("form24q", "incomeDeductions", "entertainmentAlw16Ii")),
        "entertainment allowance",
        required=True,
    )
    professional_tax = parse_decimal(
        _get(document, ("form24q", "incomeDeductions", "professionalTaxUs16Iii")),
        "professional tax",
        required=True,
    )
    components_17_1, components_17_2, components_17_3 = _salary_components(document)
    if sum(components_17_1, Decimal("0")) != section_17_1_total:
        raise ParserError("Section 17(1) components do not match total")
    if sum(components_17_2, Decimal("0")) != section_17_2_total:
        raise ParserError("Section 17(2) components do not match total")
    if sum(components_17_3, Decimal("0")) != section_17_3_total:
        raise ParserError("Section 17(3) components do not match total")
    mirror = _get(
        document,
        ("insights", "cumulativeSalary", "salary"),
        required=False,
    )
    if mirror is not None and parse_decimal(
        mirror,
        "salary insight",
        required=True,
    ) != section_17_1_total:
        raise ParserError("Prefill salary aggregate conflicts with salary insight")

    salary_tds = _sum_records(
        _get(document, ("form26as", "tdsOnSalaries", "tdsOnSalary")),
        ("totalTDSSal",),
        "salary TDS aggregate",
    )
    other_tds = _sum_records(
        _get(document, ("form26as", "tdsOnOthThanSals", "tdSonOthThanSal")),
        (
            "totalTDS",
            "totalTDSOnOthThanSal",
            "amtTDSClaimedThisYear",
            "tdsDeducted",
        ),
        "other TDS aggregate",
    )
    dividend = parse_decimal(
        _get(
            document,
            (
                "form26as",
                "scheduleOS",
                "incOthThanOwnRaceHorse",
                "dividendGross",
            ),
        ),
        "dividend aggregate",
        required=True,
    )
    savings_interest = parse_decimal(
        _get(document, ("form24q", "intrstFrmSavingBank")),
        "savings interest aggregate",
        required=True,
    )
    return PrefillAggregates(
        provenance=make_provenance(
            PARSER_ID,
            PARSER_VERSION,
            cell="/form24q|/form26as|/form67",
        ),
        section_17_1_total=section_17_1_total,
        section_17_2_total=section_17_2_total,
        section_17_3_total=section_17_3_total,
        section_17_1_components=components_17_1,
        section_17_2_components=components_17_2,
        section_17_3_components=components_17_3,
        total_allowances_exempt=total_allowances_exempt,
        standard_deduction=standard_deduction,
        entertainment_allowance=entertainment_allowance,
        professional_tax=professional_tax,
        tds_salary=salary_tds,
        tds_other=other_tds,
        dividend_gross=dividend,
        savings_interest=savings_interest,
        form67_status=_form67_status(document.get("form67")),
    )
