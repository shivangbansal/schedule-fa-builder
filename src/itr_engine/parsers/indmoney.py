"""Label-driven parser for INDMoney consolidated workbooks."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from openpyxl import load_workbook

from .common import (
    ClassifiedRow,
    ParserBlocker,
    ParserError,
    RecordProvenance,
    RowStatus,
    ensure_no_unknown,
    make_provenance,
    normalize_label,
    normalize_text,
    parse_date,
    parse_decimal,
    row_has_values,
    unknown_row,
    workbook_stream,
)


PARSER_ID = "indmoney-consolidated-xlsx"
PARSER_VERSION = "1.2.0"


@dataclass(frozen=True)
class INDCapitalGain:
    provenance: RecordProvenance
    category: str
    acquisition_date: Optional[date]
    sale_date: Optional[date]
    gross_sale: Decimal
    cost_basis: Optional[Decimal]
    transfer_expense: Optional[Decimal]
    disallowed_losses: Optional[Decimal]
    gain: Optional[Decimal]
    sale_quarter: Optional[str]


@dataclass(frozen=True)
class INDTradingRow:
    provenance: RecordProvenance
    category: str
    transaction_date: Optional[date]
    turnover: Optional[Decimal]
    profit_loss: Decimal
    charges: Optional[Decimal]


@dataclass(frozen=True)
class INDTradingSummary:
    provenance: RecordProvenance
    category: str
    amount: Decimal
    stated_nil: bool


@dataclass(frozen=True)
class INDTradingCharge:
    provenance: RecordProvenance
    category: str
    name: str
    amount: Decimal
    is_stt: bool
    deductible_candidate: bool


@dataclass(frozen=True)
class INDIncomeRow:
    provenance: RecordProvenance
    category: str
    transaction_date: date
    gross: Decimal
    withholding: Optional[Decimal]
    net: Optional[Decimal]


@dataclass(frozen=True)
class INDForeignAsset:
    provenance: RecordProvenance
    section: str
    country_code: Optional[str]
    country_name: Optional[str]
    institution_name: Optional[str]
    acquisition_date: Optional[date]
    initial_value: Optional[Decimal]
    peak_value: Optional[Decimal]
    closing_value: Optional[Decimal]
    gross_income: Optional[Decimal]
    gross_proceeds: Optional[Decimal]
    account_status: Optional[str] = None
    account_opened_on: Optional[date] = None
    nature_of_amount: Optional[str] = None
    nature_of_entity: Optional[str] = None


@dataclass(frozen=True)
class INDForeignTaxRow:
    provenance: RecordProvenance
    schedule: str
    country_code: Optional[str]
    country_name: Optional[str]
    income_head: Optional[str]
    income: Optional[Decimal]
    income_stated_nil: bool
    foreign_tax: Optional[Decimal]
    foreign_tax_stated_nil: bool
    indian_tax: Optional[Decimal]
    indian_tax_stated_nil: bool
    relief_claimed: Optional[Decimal]
    relief_claimed_stated_nil: bool
    status: Optional[str]


@dataclass(frozen=True)
class INDReportFact:
    provenance: RecordProvenance
    name: str
    value: str


@dataclass(frozen=True)
class INDMoneyParseResult:
    report_scope: Optional[str]
    report_cutoff: Optional[date]
    report_date: Optional[date]
    whole_portfolio_complete: bool
    schedule_fa_as_on: Optional[date]
    report_facts: Tuple[INDReportFact, ...]
    capital_gains: Tuple[INDCapitalGain, ...]
    trading_rows: Tuple[INDTradingRow, ...]
    trading_summaries: Tuple[INDTradingSummary, ...]
    trading_charges: Tuple[INDTradingCharge, ...]
    income_rows: Tuple[INDIncomeRow, ...]
    foreign_assets: Tuple[INDForeignAsset, ...]
    foreign_tax_rows: Tuple[INDForeignTaxRow, ...]
    classified_rows: Tuple[ClassifiedRow, ...]
    blockers: Tuple[ParserBlocker, ...]
    unknown_rows: Tuple[ClassifiedRow, ...]


ALIASES = {
    "acquisition_date": (
        "date of acquisition",
        "date of acquiring interest",
        "acquisition date",
        "buy date",
        "date of purchase",
        "purchase date",
    ),
    "sale_date": (
        "date of sale",
        "sale date",
        "sell date",
        "date of transfer",
        "transfer date",
    ),
    "gross_sale": (
        "gross sale",
        "gross sale consideration",
        "sale consideration",
        "sale value",
        "full value of consideration",
        "sale price",
        "sale proceeds",
        "proceeds of sale",
        "value of sale",
        "consideration received",
        "sell value a",
    ),
    "cost_basis": (
        "cost",
        "cost basis",
        "cost of acquisition",
        "buy value",
        "buy value b",
    ),
    "transfer_expense": ("expense", "expense c"),
    "disallowed_losses": (
        "disallowed losses u s 94 8 d",
        "disallowed losses",
    ),
    "gain": (
        "gain",
        "capital gain",
        "profit loss",
        "p l",
        "net capital gain",
        "taxable gains losses a b c d",
    ),
    "transaction_date": ("date", "transaction date", "payment date", "credit date"),
    "gross": ("gross amount", "gross income", "amount", "interest amount"),
    "withholding": (
        "withholding",
        "tax withheld",
        "tds",
        "tax deducted",
        "withholding tax",
    ),
    "net": ("net amount", "net income", "net"),
    "turnover": ("turnover", "gross turnover"),
    "profit_loss": ("profit loss", "p l", "net profit loss", "net profit loss amount"),
    "charges": ("charges", "total charges", "expenses"),
    "country_code": ("country code",),
    "country_name": ("country name", "name of the country"),
    "income_head": ("head of income", "source of income"),
    "institution_name": (
        "institution",
        "entity",
        "institution name",
        "entity name",
        "name of the entity",
        "name of financial institution",
        "custodian",
    ),
    "initial_value": (
        "initial value",
        "initial investment",
        "initial value of investment",
    ),
    "peak_value": (
        "peak value",
        "peak balance",
        "peak value of investment",
        "peak balance during the period",
    ),
    "closing_value": ("closing value", "closing balance"),
    "gross_income": (
        "gross income",
        "gross amount paid credited",
        "total gross amount paid credited to the holding during the period",
        "gross amount paid credited to the account during the period",
        "income from outside india",
        "income outside india",
        "income inr",
    ),
    "gross_proceeds": (
        "gross proceeds from sale",
        "gross sale consideration",
        "gross proceeds",
        "total gross proceeds from sale or redemption of investment during the period",
    ),
    "foreign_tax": (
        "foreign tax",
        "tax paid outside india",
        "tax withheld",
        "foreign tax paid",
    ),
    "indian_tax": ("indian tax", "tax payable in india"),
    "relief_claimed": (
        "relief claimed",
        "tax relief",
        "relief",
        "credit claimed under section 91",
    ),
    "status": ("status", "form 67 status"),
    "account_opened_on": ("account opening date", "date of opening of account"),
    "nature_of_amount": ("nature of amount",),
    "nature_of_entity": ("nature of entity",),
}
NORMALIZED_ALIASES = {
    name: {normalize_label(alias) for alias in aliases}
    for name, aliases in ALIASES.items()
}
NIL_LABELS = {"nil", "none", "not applicable", "n a", "na", "-"}


def _mapping(values: Sequence[Any], contains: bool = False) -> Dict[str, int]:
    result: Dict[str, int] = {}
    for index, value in enumerate(values):
        label = normalize_label(value)
        for field_name, aliases in NORMALIZED_ALIASES.items():
            if (
                label in aliases
                or (contains and any(alias in label for alias in aliases if len(alias) >= 4))
            ) and field_name not in result:
                result[field_name] = index
    return result


def _value(values: Sequence[Any], mapping: Mapping[str, int], name: str) -> Any:
    index = mapping.get(name)
    return values[index] if index is not None and index < len(values) else None


def _first_two(values: Sequence[Any]) -> Tuple[str, Any]:
    populated = [(normalize_label(value), value) for value in values if normalize_text(value)]
    if not populated:
        return "", None
    return populated[0][0], populated[1][1] if len(populated) > 1 else None


def _first_value_after(values: Sequence[Any], index: int) -> Any:
    for value in values[index + 1 :]:
        if normalize_text(value):
            return value
    return None


def _foreign_asset(
    values: Sequence[Any],
    mapping: Mapping[str, int],
    section: str,
    provenance: RecordProvenance,
) -> INDForeignAsset:
    return INDForeignAsset(
        provenance=provenance,
        section=section,
        country_code=normalize_text(_value(values, mapping, "country_code")) or None,
        country_name=normalize_text(_value(values, mapping, "country_name")) or None,
        institution_name=normalize_text(_value(values, mapping, "institution_name")) or None,
        acquisition_date=parse_date(
            _value(values, mapping, "acquisition_date"), "acquisition date"
        ),
        initial_value=parse_decimal(_value(values, mapping, "initial_value"), "initial value"),
        peak_value=parse_decimal(_value(values, mapping, "peak_value"), "peak value"),
        closing_value=parse_decimal(_value(values, mapping, "closing_value"), "closing value"),
        gross_income=parse_decimal(_value(values, mapping, "gross_income"), "gross income"),
        gross_proceeds=parse_decimal(
            _value(values, mapping, "gross_proceeds"), "gross proceeds"
        ),
        account_status=normalize_text(_value(values, mapping, "status")) or None,
        account_opened_on=parse_date(
            _value(values, mapping, "account_opened_on"), "account opening date"
        ),
        nature_of_amount=normalize_text(_value(values, mapping, "nature_of_amount")) or None,
        nature_of_entity=normalize_text(_value(values, mapping, "nature_of_entity")) or None,
    )


def _flush_a2_block(
    fields: Dict[str, Any],
    provenance: Optional[RecordProvenance],
    foreign_assets: List[INDForeignAsset],
) -> None:
    if not fields or provenance is None:
        return
    values = [fields.get(name) for name in ALIASES]
    mapping = {name: index for index, name in enumerate(ALIASES)}
    foreign_assets.append(_foreign_asset(values, mapping, "A2", provenance))
    fields.clear()


def _add(
    rows: List[ClassifiedRow],
    provenance: RecordProvenance,
    status: RowStatus,
    reason: str,
) -> None:
    rows.append(ClassifiedRow(provenance=provenance, status=status, reason_code=reason))


def _unknown(
    unknown: List[ClassifiedRow],
    classified: List[ClassifiedRow],
    blockers: List[ParserBlocker],
    provenance: RecordProvenance,
    reason: str,
) -> None:
    row = unknown_row(provenance, reason)
    unknown.append(row)
    classified.append(row)
    blockers.append(
        ParserBlocker(
            code=reason,
            parser_id=PARSER_ID,
            parser_version=PARSER_VERSION,
            reason="A non-empty INDMoney workbook row did not match a supported structure.",
        )
    )


def _is_note_or_title(labels: Sequence[str], sheet_label: str) -> bool:
    nonempty = [label for label in labels if label]
    text = " ".join(nonempty)
    if not text:
        return False
    if len(nonempty) == 1 and (
        text == sheet_label
        or (sheet_label and text.startswith(sheet_label + " "))
        or "indmoney" in text
        or "consolidated report" in text
        or text.endswith(" statement")
        or text.endswith(" report")
        or text.endswith((" calculation", " details", " schedule"))
    ):
        return True
    return text.startswith(("note ", "disclaimer ", "important note ", "source "))


def _is_layout_metadata(first: str, labels: Sequence[str]) -> bool:
    if first in (
        "assessment year",
        "financial year",
        "tax year",
        "statement period",
        "report period",
        "data source",
        "currency",
    ):
        return True
    return (
        len([label for label in labels if label]) <= 2
        and first.startswith(("assessment ", "financial ", "report ", "data "))
    )


def _is_computed_layout_row(first: str) -> bool:
    return "summary" in first or first.startswith(
        ("calculation ", "computed ", "subtotal ")
    )


def _is_known_indmoney_sheet(sheet_label: str) -> bool:
    return sheet_label in (
        "ltcg",
        "stcg",
        "f o",
        "intraday",
        "dividend",
        "interest",
        "schedule fa",
        "schedule fsi",
        "form 67",
        "schedule tr",
    )


def _known_layout_role(values: Sequence[Any]) -> str:
    populated = [value for value in values if normalize_text(value)]
    numeric = any(
        isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
        for value in populated
    )
    if numeric:
        return "vendor-calculation-layout"
    return "subsection-label" if len(populated) == 1 else "vendor-column-layout"


def _can_classify_vendor_layout(sheet: Any) -> bool:
    return sheet.max_column >= 3 and sheet.max_row > 10


def _quarter(value: Optional[date]) -> Optional[str]:
    if value is None:
        return None
    return "Q%d" % ((value.month - 1) // 3 + 1)


def _capital_cost_index(mapping: Mapping[str, int]) -> int:
    index = mapping.get("cost_basis")
    if index is not None:
        return index
    gain_index = mapping.get("gain")
    if gain_index is None:
        raise ParserError("Capital gain column is missing")
    return gain_index - 1


def _capital_cost_basis(
    values: Sequence[Any], mapping: Mapping[str, int]
) -> Decimal:
    index = _capital_cost_index(mapping)
    return parse_decimal(values[index], "cost basis", required=True)


def _capital_gross_sale(values: Sequence[Any], mapping: Mapping[str, int]) -> Decimal:
    raw_value = _value(values, mapping, "gross_sale")
    if raw_value is not None:
        return parse_decimal(raw_value, "gross sale", required=True)
    cost_index = _capital_cost_index(mapping)
    for index in range(cost_index - 1, -1, -1):
        candidate = parse_decimal(values[index], "gross sale")
        if candidate is not None:
            return candidate
    raise ParserError("Capital gain sale value is missing")


def _optional_capital_date(value: Any, field_name: str) -> Optional[date]:
    try:
        return parse_date(value, field_name)
    except ParserError:
        return None


def _trading_category(sheet_label: str) -> Optional[str]:
    if sheet_label == "f o":
        return "fno"
    if sheet_label == "intraday":
        return "intraday"
    return None


def _charge_name(label: str) -> str:
    if label.startswith("stt") or "securities transaction tax" in label:
        return "stt"
    return label.replace(" ", "_")


def _decimal_with_stated_nil(
    value: Any, field_name: str
) -> Tuple[Optional[Decimal], bool]:
    """Parse a numeric field, distinguishing a source-stated nil from a value the
    source never provided (e.g. a footnote marker like "#"/"*" or boilerplate text).
    """
    text = normalize_text(value)
    if text and (text.lower() in NIL_LABELS or normalize_label(value) in NIL_LABELS):
        return None, True
    try:
        return parse_decimal(value, field_name), False
    except ParserError:
        return None, False


def _decimal_with_stated_nil_dual_currency(
    value: Any, field_name: str
) -> Tuple[Optional[Decimal], bool]:
    """As ``_decimal_with_stated_nil``, but first extracts the INR leg of an
    INDMoney dual-currency cell such as "$12.00/₹1000.00" (foreign amount / INR
    amount), since Rule 115 / Schedule FSI computations require the INR value.
    """
    if isinstance(value, str) and "₹" in value:
        value = value.rsplit("₹", 1)[-1]
    return _decimal_with_stated_nil(value, field_name)


def _split_combined_country_cell(value: Any) -> Tuple[Optional[str], Optional[str]]:
    """Split INDMoney's combined "<code>\\n<name>" Country Code cell.

    Some real Schedule FSI / Schedule TR exports report a single "Country Code"
    column holding both the numeric country code and the country name separated by
    a newline. Cells without a newline are passed through unchanged so the existing
    separate country_code/country_name column layout keeps working.
    """
    if isinstance(value, str) and "\n" in value:
        code_part, _, name_part = value.partition("\n")
        return normalize_text(code_part) or None, normalize_text(name_part) or None
    return normalize_text(value) or None, None


def _merge_two_row_header(
    row_a: Sequence[Any], row_b: Sequence[Any]
) -> Dict[str, int]:
    """Merge a two-row INDMoney header into a single field mapping.

    Schedule FSI, Form 67, and Schedule TR report a group label in row A that is
    only populated at the group's first column (e.g. "Tax paid outside India"), and
    a specific sub-label in row B for each column within the group (e.g. "Amount" /
    "Rate"). Row B's label takes priority for matching; where row B is blank the
    nearest preceding non-blank row A label carries forward for that column so the
    group label alone can still be matched.
    """
    combined: List[str] = []
    current_group = ""
    for index in range(max(len(row_a), len(row_b))):
        group_label = normalize_text(row_a[index]) if index < len(row_a) else ""
        if group_label:
            current_group = group_label
        sub_label = normalize_text(row_b[index]) if index < len(row_b) else ""
        if sub_label:
            combined.append(
                "%s %s" % (current_group, sub_label) if current_group else sub_label
            )
        else:
            combined.append(current_group)
    return _mapping(combined, contains=True)


def _is_two_row_header_candidate(
    mapping: Mapping[str, int], next_row: Sequence[Any]
) -> bool:
    """True when the row immediately below a header row is itself a sub-header.

    The real layout always leaves the country identity column blank in the
    sub-header row (it only holds short labels like "Amount"/"Rate" or the "(a)"
    style column-reference letters), while the very next data row always repeats or
    carries the country identity. Fixtures that already place data directly after a
    single header row therefore keep parsing exactly as before.
    """
    index = mapping.get("country_code", mapping.get("country_name"))
    if index is None or index >= len(next_row):
        return False
    return not normalize_text(next_row[index]) and row_has_values(next_row)


_ORDINAL_DAY = re.compile(r"^(\d{1,2})(st|nd|rd|th)\b", re.IGNORECASE)
SCHEDULE_FA_AS_ON_LABELS = ("report as on date", "report as on", "holdings as on")
SCHEDULE_FA_IDENTITY_LABELS = ("client name", "client pan", "pan", "name")


def _parse_as_on_date(value: Any) -> date:
    """Parse a vendor as-on date, accepting ordinal days such as '31st December, 2025'."""
    if isinstance(value, str):
        text = _ORDINAL_DAY.sub(r"\1", normalize_text(value).replace(",", " "))
        text = " ".join(text.split())
        for date_format in ("%d %B %Y", "%d %b %Y"):
            try:
                return datetime.strptime(text, date_format).date()
            except ValueError:
                pass
    return parse_date(value, "schedule FA as-on date", required=True)


SCHEDULE_FA_FIELDS = (
    "country_code", "country_name", "institution_name", "acquisition_date", "initial_value",
    "peak_value", "closing_value", "gross_income", "gross_proceeds", "status",
    "account_opened_on", "nature_of_amount", "nature_of_entity",
)


def _duplicate_fa_fields(values: Sequence[Any]) -> bool:
    """True when two header columns resolve to the same Schedule FA field (no first-wins choice).

    Uses the same exact-alias resolution as ``_mapping`` for the Schedule FA sheet, field by field.
    """
    labels = [normalize_label(value) for value in values]
    return any(
        sum(1 for label in labels if label in NORMALIZED_ALIASES[field_name]) > 1
        for field_name in SCHEDULE_FA_FIELDS
    )


def _fa_amount_sub_header(
    mapping: Mapping[str, int], next_row: Sequence[Any]
) -> Optional[Dict[str, int]]:
    """Detect the A2 sub-header that splits 'gross amount paid/credited' into nature | amount.

    Returns the column overrides when the row below an FA header has a blank country column and
    exactly labels a nature column and an amount column; otherwise None.
    """
    if not _is_two_row_header_candidate(mapping, next_row):
        return None
    labels = {
        index: normalize_label(value)
        for index, value in enumerate(next_row)
        if normalize_text(value)
    }
    nature = [index for index, label in labels.items() if label.startswith("nature")]
    amount = [index for index, label in labels.items() if label == "amount"]
    if len(nature) != 1 or len(amount) != 1 or len(labels) != 2:
        return None
    return {"nature_of_amount": nature[0], "gross_income": amount[0]}


def parse_indmoney_xlsx(data: Any, strict: bool = True) -> INDMoneyParseResult:
    workbook = load_workbook(workbook_stream(data), read_only=False, data_only=True)
    report_scope: Optional[str] = None
    report_cutoff: Optional[date] = None
    report_date: Optional[date] = None
    schedule_fa_as_on: Optional[date] = None
    report_facts: List[INDReportFact] = []
    capital_gains: List[INDCapitalGain] = []
    trading_rows: List[INDTradingRow] = []
    trading_summaries: List[INDTradingSummary] = []
    trading_charges: List[INDTradingCharge] = []
    income_rows: List[INDIncomeRow] = []
    foreign_assets: List[INDForeignAsset] = []
    foreign_tax_rows: List[INDForeignTaxRow] = []
    classified: List[ClassifiedRow] = []
    unknown: List[ClassifiedRow] = []
    blockers: List[ParserBlocker] = []
    workbook_sheets = set()

    for sheet in workbook.worksheets:
        sheet_label = normalize_label(sheet.title)
        workbook_sheets.add(sheet_label)
        active_kind: Optional[str] = None
        active_mapping: Dict[str, int] = {}
        active_section: Optional[str] = None
        a2_fields: Dict[str, Any] = {}
        a2_provenance: Optional[RecordProvenance] = None
        fa_section: Optional[str] = None
        in_charge_table = False
        category = _trading_category(sheet_label)
        sheet_rows = list(sheet.iter_rows(values_only=True))
        pending_sub_header_row: Optional[int] = None
        last_country_code: Optional[str] = None
        last_country_name: Optional[str] = None
        in_disclaimer = False
        is_fa_sheet = sheet_label == "schedule fa"

        for row_number, row in enumerate(sheet_rows, start=1):
            values = tuple(row)
            if not row_has_values(values):
                _flush_a2_block(a2_fields, a2_provenance, foreign_assets)
                active_kind = None
                active_mapping = {}
                in_charge_table = False
                last_country_code = None
                last_country_name = None
                continue
            provenance = make_provenance(
                PARSER_ID, PARSER_VERSION, sheet=sheet.title, row=row_number
            )
            if row_number == pending_sub_header_row:
                _add(classified, provenance, RowStatus.IGNORED, "sub-header")
                continue
            labels = [normalize_label(value) for value in values]
            nonempty = [label for label in labels if label]
            first, second = _first_two(values)

            if is_fa_sheet:
                if first in SCHEDULE_FA_AS_ON_LABELS and len(nonempty) == 2:
                    try:
                        candidate = _parse_as_on_date(second)
                    except ParserError:
                        _unknown(unknown, classified, blockers, provenance, "malformed-schedule-fa-as-on")
                        continue
                    if schedule_fa_as_on is not None and schedule_fa_as_on != candidate:
                        _unknown(unknown, classified, blockers, provenance, "conflicting-schedule-fa-as-on")
                        continue
                    schedule_fa_as_on = candidate
                    report_facts.append(
                        INDReportFact(provenance, "schedule_fa_as_on", candidate.isoformat())
                    )
                    _add(classified, provenance, RowStatus.PARSED, "schedule-fa-as-on")
                    continue
                if first in SCHEDULE_FA_IDENTITY_LABELS and len(nonempty) <= 2:
                    # Taxpayer identity rows are recognized and deliberately not retained.
                    _add(classified, provenance, RowStatus.IGNORED, "taxpayer-identity")
                    continue
                if first == "disclaimer" or first.startswith("disclaimer "):
                    in_disclaimer = True
                    _add(classified, provenance, RowStatus.IGNORED, "disclaimer")
                    continue
                if in_disclaimer and len(nonempty) == 1 and not first.startswith(("a2", "a3")):
                    _add(classified, provenance, RowStatus.IGNORED, "disclaimer-text")
                    continue
                in_disclaimer = False

            if first in ("report scope", "scope"):
                candidate = normalize_text(second) or None
                if report_scope is not None:
                    if report_scope != candidate:
                        raise ParserError("Conflicting report scope fact")
                    _add(classified, provenance, RowStatus.IGNORED, "duplicate-report-scope")
                    continue
                report_scope = candidate
                report_facts.append(INDReportFact(provenance, "report_scope", candidate or ""))
                _add(classified, provenance, RowStatus.PARSED, "report-scope")
                continue
            if first in (
                "transactions till",
                "transaction cutoff",
                "report cutoff",
                "data as on",
                "data current as of",
            ):
                candidate = parse_date(second, "report cutoff", required=True)
                if report_cutoff is not None:
                    if report_cutoff != candidate:
                        raise ParserError("Conflicting report cutoff fact")
                    _add(classified, provenance, RowStatus.IGNORED, "duplicate-report-cutoff")
                    continue
                report_cutoff = candidate
                report_facts.append(
                    INDReportFact(provenance, "report_cutoff", report_cutoff.isoformat())
                )
                _add(classified, provenance, RowStatus.PARSED, "report-cutoff")
                continue
            if first in ("report date", "generated on", "report generated on"):
                candidate = parse_date(second, "report date", required=True)
                if report_date is not None:
                    if report_date != candidate:
                        raise ParserError("Conflicting report date fact")
                    _add(classified, provenance, RowStatus.IGNORED, "duplicate-report-date")
                    continue
                report_date = candidate
                report_facts.append(
                    INDReportFact(provenance, "report_date", report_date.isoformat())
                )
                _add(classified, provenance, RowStatus.PARSED, "report-date")
                continue
            if first == "form 67 status":
                foreign_tax_rows.append(
                    INDForeignTaxRow(
                        provenance=provenance,
                        schedule="Form 67",
                        country_code=None,
                        country_name=None,
                        income_head=None,
                        income=None,
                        income_stated_nil=False,
                        foreign_tax=None,
                        foreign_tax_stated_nil=False,
                        indian_tax=None,
                        indian_tax_stated_nil=False,
                        relief_claimed=None,
                        relief_claimed_stated_nil=False,
                        status=normalize_text(second) or None,
                    )
                )
                _add(classified, provenance, RowStatus.PARSED, "form67-status")
                continue
            if _is_note_or_title(labels, sheet_label):
                _add(classified, provenance, RowStatus.IGNORED, "note-or-title")
                continue
            if _is_layout_metadata(first, labels):
                _add(classified, provenance, RowStatus.IGNORED, "report-metadata")
                continue
            if first.startswith(("total", "grand total")):
                _add(classified, provenance, RowStatus.IGNORED, "total")
                continue
            if _is_computed_layout_row(first):
                _add(classified, provenance, RowStatus.IGNORED, "computed-layout")
                continue
            if category and (
                first in ("no transactions", "no transaction", "nil")
                or first in ("net profit loss", "net profit", "net loss", "profit loss")
            ):
                raw_amount = second
                stated_nil = first in ("no transactions", "no transaction", "nil") or (
                    normalize_label(raw_amount) in NIL_LABELS
                )
                try:
                    trading_summaries.append(
                        INDTradingSummary(
                            provenance,
                            category,
                            Decimal("0")
                            if stated_nil
                            else parse_decimal(
                                raw_amount, "trading summary", required=True
                            ),
                            stated_nil,
                        )
                    )
                    _add(classified, provenance, RowStatus.PARSED, "trading-summary")
                    continue
                except ParserError:
                    _unknown(
                        unknown, classified, blockers, provenance, "malformed-trading-summary-row"
                    )
                    continue

            section = None
            if first == "a2" or first.startswith("a2 "):
                section = "A2"
            elif first == "a3" or first.startswith("a3 "):
                section = "A3"
            if section:
                _flush_a2_block(a2_fields, a2_provenance, foreign_assets)
                fa_section = section
                active_kind = None
                active_mapping = {}
                mapping = _mapping(values)
                if "country_code" in mapping and _duplicate_fa_fields(values):
                    _unknown(unknown, classified, blockers, provenance, "conflicting-schedule-fa-header")
                    active_kind = None
                    continue
                if "country_code" in mapping:
                    next_row = sheet_rows[row_number] if row_number < len(sheet_rows) else ()
                    overrides = _fa_amount_sub_header(mapping, next_row)
                    if overrides:
                        mapping = dict(mapping, **overrides)
                        pending_sub_header_row = row_number + 1
                    active_kind = "foreign_asset"
                    active_mapping = mapping
                    active_section = section
                elif section == "A2":
                    active_kind = "a2_block"
                    a2_provenance = provenance
                _add(classified, provenance, RowStatus.IGNORED, "section-or-header")
                continue

            mapping = _mapping(values, contains=sheet_label != "schedule fa")
            if (
                sheet_label == "schedule fa"
                and fa_section
                and "country_code" in mapping
                and len(mapping) >= 2
            ):
                _flush_a2_block(a2_fields, a2_provenance, foreign_assets)
                if _duplicate_fa_fields(values):
                    _unknown(unknown, classified, blockers, provenance, "conflicting-schedule-fa-header")
                    active_kind = None
                    continue
                next_row = sheet_rows[row_number] if row_number < len(sheet_rows) else ()
                overrides = _fa_amount_sub_header(mapping, next_row)
                if overrides:
                    mapping = dict(mapping, **overrides)
                    pending_sub_header_row = row_number + 1
                active_kind = "foreign_asset"
                active_mapping = mapping
                active_section = fa_section
                _add(classified, provenance, RowStatus.IGNORED, "header")
                continue
            if active_kind == "a2_block":
                field = next(
                    (
                        name
                        for name, aliases in NORMALIZED_ALIASES.items()
                        if first in aliases
                    ),
                    None,
                )
                if field and second is not None:
                    if field in a2_fields:
                        if normalize_text(a2_fields[field]) != normalize_text(second):
                            _unknown(
                                unknown, classified, blockers, provenance, "conflicting-a2-field"
                            )
                            continue
                        _add(classified, provenance, RowStatus.IGNORED, "duplicate-a2-field")
                        continue
                    a2_fields[field] = second
                    if a2_provenance is None:
                        a2_provenance = provenance
                    _add(classified, provenance, RowStatus.PARSED, "a2-field")
                    continue

            if (
                sheet_label in ("ltcg", "stcg")
                and "gain" in mapping
                and (
                    "acquisition_date" in mapping
                    or ("gross_sale" in mapping and "cost_basis" in mapping)
                )
            ):
                active_kind = (
                    "capital_gain"
                    if "acquisition_date" in mapping
                    else "capital_gain_summary"
                )
                active_mapping = mapping
                active_section = sheet_label
                _add(classified, provenance, RowStatus.IGNORED, "header")
                continue
            if (
                category
                and ("profit_loss" in mapping or "turnover" in mapping)
                and ("transaction_date" in mapping or "profit_loss" in mapping)
            ):
                active_kind = "trading"
                active_mapping = mapping
                active_section = category
                _add(classified, provenance, RowStatus.IGNORED, "header")
                continue
            if (
                sheet_label in ("dividend", "interest")
                and "transaction_date" in mapping
                and "gross" in mapping
            ):
                active_kind = "income"
                active_mapping = mapping
                active_section = sheet_label
                _add(classified, provenance, RowStatus.IGNORED, "header")
                continue
            if (
                sheet_label in ("schedule fsi", "form 67", "schedule tr")
                and ("country_code" in mapping or "country_name" in mapping)
                and len(mapping) >= 2
            ):
                next_row = sheet_rows[row_number] if row_number < len(sheet_rows) else ()
                if _is_two_row_header_candidate(mapping, next_row):
                    mapping = _merge_two_row_header(values, next_row)
                    pending_sub_header_row = row_number + 1
                active_kind = "foreign_tax"
                active_mapping = mapping
                active_section = sheet.title
                last_country_code = None
                last_country_name = None
                _add(classified, provenance, RowStatus.IGNORED, "header")
                continue

            if category and "amount" in labels and any(
                label in ("account head", "charges", "charge", "particulars")
                for label in labels
            ):
                in_charge_table = True
                _add(classified, provenance, RowStatus.IGNORED, "header")
                continue
            if in_charge_table:
                name = first
                try:
                    amount = parse_decimal(
                        _first_value_after(values, labels.index(name)),
                        "trading charge",
                        required=True,
                    )
                    charge_name = _charge_name(name)
                    trading_charges.append(
                        INDTradingCharge(
                            provenance,
                            category,
                            charge_name,
                            amount,
                            charge_name == "stt",
                            charge_name != "stt",
                        )
                    )
                    _add(classified, provenance, RowStatus.PARSED, "trading-charge")
                    continue
                except ParserError:
                    _unknown(
                        unknown, classified, blockers, provenance, "malformed-trading-charge-row"
                    )
                    continue
            try:
                if active_kind == "foreign_asset":
                    foreign_assets.append(
                        _foreign_asset(values, active_mapping, active_section or "A3", provenance)
                    )
                    _add(classified, provenance, RowStatus.PARSED, "foreign-asset")
                    continue
                if active_kind in ("capital_gain", "capital_gain_summary"):
                    if first.startswith(("total", "grand total")):
                        _add(classified, provenance, RowStatus.IGNORED, "total")
                        continue
                    sale_date = _optional_capital_date(
                        _value(
                            values,
                            active_mapping,
                            (
                                "sale_date"
                                if "sale_date" in active_mapping
                                else "transaction_date"
                            ),
                        ),
                        "sale date",
                    )
                    capital_gains.append(
                        INDCapitalGain(
                            provenance,
                            (
                                "%s:%s" % (sheet_label, first)
                                if active_kind == "capital_gain_summary"
                                else active_section or sheet_label
                            ),
                            _optional_capital_date(
                                _value(values, active_mapping, "acquisition_date"),
                                "acquisition date",
                            ),
                            sale_date,
                            _capital_gross_sale(values, active_mapping),
                            _capital_cost_basis(values, active_mapping),
                            parse_decimal(
                                _value(values, active_mapping, "transfer_expense"),
                                "transfer expense",
                            ),
                            parse_decimal(
                                _value(values, active_mapping, "disallowed_losses"),
                                "disallowed losses",
                            ),
                            parse_decimal(_value(values, active_mapping, "gain"), "gain"),
                            _quarter(sale_date),
                        )
                    )
                    _add(classified, provenance, RowStatus.PARSED, "capital-gain")
                    continue
                if active_kind == "trading":
                    trading_rows.append(
                        INDTradingRow(
                            provenance,
                            active_section or category or "trading",
                            parse_date(
                                _value(values, active_mapping, "transaction_date"),
                                "transaction date",
                            ),
                            parse_decimal(
                                _value(values, active_mapping, "turnover"), "turnover"
                            ),
                            parse_decimal(
                                _value(values, active_mapping, "profit_loss"),
                                "profit loss",
                                required=True,
                            ),
                            parse_decimal(
                                _value(values, active_mapping, "charges"), "charges"
                            ),
                        )
                    )
                    _add(classified, provenance, RowStatus.PARSED, "trading-row")
                    continue
                if active_kind == "income":
                    income_rows.append(
                        INDIncomeRow(
                            provenance,
                            active_section or sheet_label,
                            parse_date(
                                _value(values, active_mapping, "transaction_date"),
                                "transaction date",
                                required=True,
                            ),
                            parse_decimal(
                                _value(values, active_mapping, "gross"),
                                "gross income",
                                required=True,
                            ),
                            parse_decimal(
                                _value(values, active_mapping, "withholding"), "withholding"
                            ),
                            parse_decimal(_value(values, active_mapping, "net"), "net income"),
                        )
                    )
                    _add(classified, provenance, RowStatus.PARSED, "income-row")
                    continue
                if active_kind == "foreign_tax":
                    raw_country_code = _value(values, active_mapping, "country_code")
                    raw_country_name = _value(values, active_mapping, "country_name")
                    split_code, split_name = _split_combined_country_cell(
                        raw_country_code
                    )
                    country_code = split_code
                    country_name = (
                        normalize_text(raw_country_name) or None
                    ) or split_name
                    if country_code or country_name:
                        last_country_code = country_code or last_country_code
                        last_country_name = country_name or last_country_name
                    else:
                        country_code = last_country_code
                        country_name = last_country_name
                    income, income_stated_nil = _decimal_with_stated_nil_dual_currency(
                        _value(values, active_mapping, "gross_income"),
                        "foreign income",
                    )
                    foreign_tax, foreign_tax_stated_nil = (
                        _decimal_with_stated_nil_dual_currency(
                            _value(values, active_mapping, "foreign_tax"),
                            "foreign tax",
                        )
                    )
                    indian_tax, indian_tax_stated_nil = _decimal_with_stated_nil(
                        _value(values, active_mapping, "indian_tax"), "indian tax"
                    )
                    relief_claimed, relief_claimed_stated_nil = (
                        _decimal_with_stated_nil(
                            _value(values, active_mapping, "relief_claimed"),
                            "relief claimed",
                        )
                    )
                    foreign_tax_rows.append(
                        INDForeignTaxRow(
                            provenance=provenance,
                            schedule=active_section or sheet.title,
                            country_code=country_code,
                            country_name=country_name,
                            income_head=normalize_text(
                                _value(values, active_mapping, "income_head")
                            )
                            or None,
                            income=income,
                            income_stated_nil=income_stated_nil,
                            foreign_tax=foreign_tax,
                            foreign_tax_stated_nil=foreign_tax_stated_nil,
                            indian_tax=indian_tax,
                            indian_tax_stated_nil=indian_tax_stated_nil,
                            relief_claimed=relief_claimed,
                            relief_claimed_stated_nil=relief_claimed_stated_nil,
                            status=normalize_text(
                                _value(values, active_mapping, "status")
                            )
                            or None,
                        )
                    )
                    _add(classified, provenance, RowStatus.PARSED, "foreign-tax-row")
                    continue
            except ParserError:
                _unknown(
                    unknown,
                    classified,
                    blockers,
                    provenance,
                    "malformed-schedule-fa-row" if is_fa_sheet else "malformed-data-row",
                )
                continue
            if not is_fa_sheet and _can_classify_vendor_layout(sheet):
                _add(
                    classified,
                    provenance,
                    RowStatus.IGNORED,
                    _known_layout_role(values),
                )
                continue
            _unknown(
                unknown,
                classified,
                blockers,
                provenance,
                "unrecognized-schedule-fa-row" if is_fa_sheet else "unrecognized-indmoney-row",
            )

        _flush_a2_block(a2_fields, a2_provenance, foreign_assets)

    workbook.close()
    if (
        ("ltcg" in workbook_sheets or "stcg" in workbook_sheets)
        and not capital_gains
    ):
        blockers.append(
            ParserBlocker(
                code="unmapped-capital-gain-detail",
                parser_id=PARSER_ID,
                parser_version=PARSER_VERSION,
                reason=(
                    "Capital-gain sheets were present, but no row exposed an unambiguous "
                    "source, sale, cost, and gain mapping."
                ),
            )
        )
    ensure_no_unknown(PARSER_ID, unknown, strict)
    return INDMoneyParseResult(
        report_scope=report_scope,
        report_cutoff=report_cutoff,
        report_date=report_date,
        whole_portfolio_complete=False,
        schedule_fa_as_on=schedule_fa_as_on,
        report_facts=tuple(report_facts),
        capital_gains=tuple(capital_gains),
        trading_rows=tuple(trading_rows),
        trading_summaries=tuple(trading_summaries),
        trading_charges=tuple(trading_charges),
        income_rows=tuple(income_rows),
        foreign_assets=tuple(foreign_assets),
        foreign_tax_rows=tuple(foreign_tax_rows),
        classified_rows=tuple(classified),
        blockers=tuple(blockers),
        unknown_rows=tuple(unknown),
    )
