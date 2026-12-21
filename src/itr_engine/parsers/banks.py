"""Privacy-safe bank CSV and optional legacy XLS parsers."""

import csv
import importlib
import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .common import (
    ClassifiedRow,
    ParserBlocker,
    RecordProvenance,
    RowStatus,
    assert_safe_artifact,
    ensure_no_unknown,
    make_provenance,
    normalize_label,
    normalize_text,
    parse_decimal,
    row_has_values,
    text_input,
    unknown_row,
)


CSV_PARSER_ID = "bank-interest-csv"
XLS_PARSER_ID = "bank-interest-xls"
PARSER_VERSION = "1.0.0"
DEFAULT_PATTERNS = (
    r"\binterest\b",
    r"int(?:erest)?\s+cr(?:edit)?",
    r"int\.?pd",
    r"int\s*div",
    r"intdiv",
)
BANK_DATE_FORMATS = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d/%m/%y",
    "%d-%m-%Y",
    "%d-%m-%y",
    "%d-%m-%Y %H:%M:%S",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%y %H:%M:%S",
    "%d-%m-%y %H:%M:%S",
    "%d-%b-%Y",
    "%m/%d/%Y",
)


@dataclass(frozen=True)
class BankRow:
    provenance: RecordProvenance
    status: RowStatus
    transaction_date: Optional[date]
    reason_code: str


@dataclass(frozen=True)
class BankInterestCredit:
    provenance: RecordProvenance
    transaction_date: date
    amount: Decimal
    pattern_index: int


@dataclass(frozen=True)
class BankParseResult:
    rows: Tuple[BankRow, ...]
    interest_credits: Tuple[BankInterestCredit, ...]
    unknown_rows: Tuple[ClassifiedRow, ...]
    blockers: Tuple[ParserBlocker, ...]


HEADER_ALIASES = {
    "date": {"date", "transaction date", "txn date"},
    "description": {
        "description",
        "narration",
        "transaction description",
        "particulars",
    },
    "credit": {
        "credit",
        "credit amount",
        "deposit",
        "deposit amt",
        "deposit amount",
    },
    "debit": {"debit", "debit amount", "withdrawal"},
    "amount": {"amount", "transaction amount"},
}

SUMMARY_MARKERS = (
    "statement summary",
    "opening balance",
    "closing bal",
    "dr count",
    "cr count",
)
FOOTER_MARKERS = (
    "closing balance",
    "generated on",
    "customer contact centre",
    "computer generated statement",
    "registered office address",
    "end of statement",
    "hdfc bank limited",
    "kotak mahindra bank",
    "write to us",
    "gstin",
    "bank limited",
    "account statement",
)


def _find_header(rows: Sequence[Sequence[Any]]) -> Tuple[int, Dict[str, int]]:
    for row_index, row in enumerate(rows):
        mapping = {}
        for index, value in enumerate(row):
            label = normalize_label(value)
            for name, aliases in HEADER_ALIASES.items():
                if label in aliases:
                    if name in mapping:
                        raise ValueError("Duplicate bank header field: %s" % name)
                    mapping[name] = index
        if (
            "date" in mapping
            and "description" in mapping
            and ("credit" in mapping or "amount" in mapping)
        ):
            return row_index, mapping
    raise ValueError("Required bank table header was not found")


def _cell(row: Sequence[Any], mapping: Dict[str, int], name: str) -> Any:
    index = mapping.get(name)
    return row[index] if index is not None and index < len(row) else None


def _parse_bank_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = normalize_text(value)
    for date_format in BANK_DATE_FORMATS:
        try:
            return datetime.strptime(text, date_format).date()
        except ValueError:
            pass
    raise ValueError("Invalid bank transaction date")


def _row_text(row: Sequence[Any]) -> str:
    return normalize_label(
        " ".join(normalize_text(value) for value in row if normalize_text(value))
    )


def _is_separator_row(row: Sequence[Any]) -> bool:
    compact = "".join(normalize_text(value) for value in row if normalize_text(value))
    return bool(compact) and set(compact) <= {"*"}


def _row_is_summary(text: str) -> bool:
    return any(marker in text for marker in SUMMARY_MARKERS)


def _row_is_footer(text: str) -> bool:
    return any(marker in text for marker in FOOTER_MARKERS)


def _ignored_reason(text: str, tail_section: bool) -> str:
    if _row_is_summary(text):
        return "summary"
    if _row_is_footer(text):
        return "footer"
    if tail_section and any(character.isdigit() for character in text):
        return "total"
    if tail_section:
        return "footer"
    return "footer"


def _parse_rows(
    rows: Sequence[Sequence[Any]],
    parser_id: str,
    description_patterns: Sequence[str],
    strict: bool,
) -> BankParseResult:
    header_index, mapping = _find_header(rows)
    patterns = tuple(re.compile(pattern, re.IGNORECASE) for pattern in description_patterns)
    classified: List[BankRow] = []
    credits: List[BankInterestCredit] = []
    unknown: List[ClassifiedRow] = []
    tail_section = False

    for row_number, row in enumerate(rows[:header_index], start=1):
        if row_has_values(row):
            provenance = make_provenance(parser_id, PARSER_VERSION, row=row_number)
            reason_code = "separator" if _is_separator_row(row) else "preamble"
            classified.append(
                BankRow(
                    provenance=provenance,
                    status=RowStatus.IGNORED,
                    transaction_date=None,
                    reason_code=reason_code,
                )
            )

    for row_number, row in enumerate(rows[header_index + 1 :], start=header_index + 2):
        if not row_has_values(row):
            continue
        provenance = make_provenance(parser_id, PARSER_VERSION, row=row_number)
        row_text = _row_text(row)
        if _is_separator_row(row):
            classified.append(
                BankRow(
                    provenance=provenance,
                    status=RowStatus.IGNORED,
                    transaction_date=None,
                    reason_code="separator",
                )
            )
            continue
        if _row_is_summary(row_text) or _row_is_footer(row_text):
            tail_section = True
            classified.append(
                BankRow(
                    provenance=provenance,
                    status=RowStatus.IGNORED,
                    transaction_date=None,
                    reason_code=_ignored_reason(row_text, tail_section=False),
                )
            )
            continue
        if tail_section:
            classified.append(
                BankRow(
                    provenance=provenance,
                    status=RowStatus.IGNORED,
                    transaction_date=None,
                    reason_code=_ignored_reason(row_text, tail_section=True),
                )
            )
            continue
        try:
            transaction_date = _parse_bank_date(_cell(row, mapping, "date"))
        except ValueError:
            classified.append(
                BankRow(
                    provenance=provenance,
                    status=RowStatus.UNKNOWN,
                    transaction_date=None,
                    reason_code="invalid-date",
                )
            )
            unknown.append(unknown_row(provenance, "invalid-date"))
            continue

        description = normalize_text(_cell(row, mapping, "description"))
        match_index = next(
            (index for index, pattern in enumerate(patterns) if pattern.search(description)),
            None,
        )
        if match_index is None:
            classified.append(
                BankRow(
                    provenance=provenance,
                    status=RowStatus.IGNORED,
                    transaction_date=transaction_date,
                    reason_code="description-not-interest",
                )
            )
            continue
        credit_value = _cell(row, mapping, "credit")
        if credit_value is None or not normalize_text(credit_value):
            credit_value = _cell(row, mapping, "amount")
        try:
            amount = parse_decimal(credit_value, "interest credit", required=True)
        except ValueError:
            classified.append(
                BankRow(
                    provenance=provenance,
                    status=RowStatus.UNKNOWN,
                    transaction_date=transaction_date,
                    reason_code="interest-credit-missing",
                )
            )
            unknown.append(unknown_row(provenance, "interest-credit-missing"))
            continue
        if amount <= 0:
            classified.append(
                BankRow(
                    provenance=provenance,
                    status=RowStatus.UNKNOWN,
                    transaction_date=transaction_date,
                    reason_code="interest-credit-not-positive",
                )
            )
            unknown.append(unknown_row(provenance, "interest-credit-not-positive"))
            continue
        classified.append(
            BankRow(
                provenance=provenance,
                status=RowStatus.PARSED,
                transaction_date=transaction_date,
                reason_code="interest-credit",
            )
        )
        credits.append(
            BankInterestCredit(
                provenance=provenance,
                transaction_date=transaction_date,
                amount=amount,
                pattern_index=match_index,
            )
        )

    ensure_no_unknown(parser_id, unknown, strict)
    return BankParseResult(
        rows=tuple(classified),
        interest_credits=tuple(credits),
        unknown_rows=tuple(unknown),
        blockers=(),
    )


def parse_bank_csv(
    data: Any,
    description_patterns: Sequence[str] = DEFAULT_PATTERNS,
    strict: bool = True,
) -> BankParseResult:
    text = text_input(data, "csv")
    rows = list(csv.reader(io.StringIO(text)))
    return _parse_rows(rows, CSV_PARSER_ID, description_patterns, strict)


def parse_legacy_bank_xls(
    data: Any,
    description_patterns: Sequence[str] = DEFAULT_PATTERNS,
    strict: bool = True,
) -> BankParseResult:
    raw = assert_safe_artifact(data, "xls")
    try:
        xlrd = importlib.import_module("xlrd")
    except (ImportError, ModuleNotFoundError):
        return BankParseResult(
            rows=(),
            interest_credits=(),
            unknown_rows=(),
            blockers=(
                ParserBlocker(
                    code="missing-xlrd",
                    parser_id=XLS_PARSER_ID,
                    parser_version=PARSER_VERSION,
                    reason="Legacy XLS parsing requires the optional xlrd package",
                ),
            ),
        )
    try:
        workbook = xlrd.open_workbook(file_contents=raw, on_demand=True)
        sheet = workbook.sheet_by_index(0)
        rows = [
            [
                (
                    xlrd.xldate_as_datetime(
                        sheet.cell_value(row_index, column_index), workbook.datemode
                    )
                    if sheet.cell_type(row_index, column_index)
                    == xlrd.XL_CELL_DATE
                    else sheet.cell_value(row_index, column_index)
                )
                for column_index in range(sheet.ncols)
            ]
            for row_index in range(sheet.nrows)
        ]
    except Exception:
        return BankParseResult(
            rows=(),
            interest_credits=(),
            unknown_rows=(),
            blockers=(
                ParserBlocker(
                    code="unreadable-xls",
                    parser_id=XLS_PARSER_ID,
                    parser_version=PARSER_VERSION,
                    reason="Legacy XLS input could not be parsed",
                ),
            ),
        )
    try:
        return _parse_rows(rows, XLS_PARSER_ID, description_patterns, strict)
    finally:
        workbook.release_resources()
