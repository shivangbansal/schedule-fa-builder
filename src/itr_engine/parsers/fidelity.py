"""Fidelity CSV and extracted-statement parsers."""

import csv
import io
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .common import (
    ClassifiedRow,
    ParserError,
    RecordProvenance,
    ensure_no_unknown,
    find_header,
    make_provenance,
    normalize_label,
    normalize_text,
    parse_date,
    parse_decimal,
    row_has_values,
    text_input,
    unknown_row,
)


LOTS_PARSER_ID = "fidelity-lots-csv"
LOTS_PARSER_VERSION = "1.0.0"
STATEMENT_PARSER_ID = "fidelity-statement-text"
STATEMENT_PARSER_VERSION = "1.0.0"


@dataclass(frozen=True)
class FidelityLot:
    provenance: RecordProvenance
    status: str
    acquired_date: date
    quantity: Decimal
    cost_basis: Optional[Decimal]
    cost_basis_per_share: Optional[Decimal]
    value: Optional[Decimal]
    gain_loss: Optional[Decimal]
    sale_availability_date: Optional[date]
    sale_date: Optional[date]
    proceeds: Optional[Decimal]
    transfer_fee: Optional[Decimal]


@dataclass(frozen=True)
class FidelityLotsResult:
    lots: Tuple[FidelityLot, ...]
    unknown_rows: Tuple[ClassifiedRow, ...]


@dataclass(frozen=True)
class FidelityDistribution:
    provenance: RecordProvenance
    transaction_date: date
    distribution_type: str
    gross: Optional[Decimal]
    withholding: Optional[Decimal]
    net: Optional[Decimal]


@dataclass(frozen=True)
class FidelityStatementResult:
    period_provenance: RecordProvenance
    period_start: date
    period_end: date
    participant_marker_present: bool
    transactions: Tuple[FidelityDistribution, ...]
    unknown_rows: Tuple[ClassifiedRow, ...]


OPEN_HEADERS = {
    "acquired_date": ("Date acquired", "Acquired date"),
    "quantity": ("Quantity",),
    "cost_basis": ("Cost basis",),
    "cost_basis_per_share": ("Cost basis/share", "Cost basis per share"),
    "value": ("Value", "Current value"),
    "gain_loss": ("Gain/loss", "Gain loss"),
    "sale_availability_date": ("Sale availability date",),
}

CLOSED_HEADERS = {
    "acquired_date": ("Date acquired", "Acquired date"),
    "sale_date": ("Date sold", "Sale date", "Date sold or transferred"),
    "quantity": ("Quantity",),
    "cost_basis": ("Cost basis",),
    "proceeds": ("Proceeds", "Sale proceeds"),
}

OPTIONAL_CLOSED_HEADERS = {
    "cost_basis_per_share": ("Cost basis/share", "Cost basis per share"),
    "value": ("Value",),
    "gain_loss": ("Gain/loss", "Gain loss"),
    "sale_availability_date": ("Sale availability date",),
    "transfer_fee": ("Transfer fee", "Fees"),
}


def _optional_columns(header: Sequence[Any], aliases: Dict[str, Sequence[str]]) -> Dict[str, int]:
    labels = [normalize_label(value) for value in header]
    result = {}
    for field_name, field_aliases in aliases.items():
        normalized = {normalize_label(alias) for alias in field_aliases}
        matches = [index for index, label in enumerate(labels) if label in normalized]
        if len(matches) > 1:
            raise ParserError("Duplicate header field: %s" % field_name)
        if matches:
            result[field_name] = matches[0]
    return result


def _cell(row: Sequence[Any], mapping: Dict[str, int], name: str) -> Any:
    index = mapping.get(name)
    return row[index] if index is not None and index < len(row) else None


LOTS_FOOTER_MARKERS = (
    "the values are displayed in usd",
    "values are displayed in usd",
)


def _is_lots_footer_row(row: Sequence[Any]) -> bool:
    text = normalize_label(" ".join(normalize_text(value) for value in row if normalize_text(value)))
    return any(marker in text for marker in LOTS_FOOTER_MARKERS)


def _parse_lots_csv(data: Any, status: str, strict: bool) -> FidelityLotsResult:
    text = text_input(data, "csv")
    rows = list(csv.reader(io.StringIO(text)))
    if status == "closed":
        for index, row in enumerate(rows):
            labels = [normalize_label(value) for value in row]
            sold_index = next(
                (
                    position
                    for position, label in enumerate(labels)
                    if "date sold or transferred" in label
                ),
                None,
            )
            if sold_index is not None and sold_index > 2:
                rows[index] = row[:2] + ["Date sold or transferred"] + row[sold_index + 1 :]
                break
    required = OPEN_HEADERS if status == "open" else CLOSED_HEADERS
    header_index, found = find_header(rows, required)
    mapping = dict(found)
    if status == "closed":
        mapping.update(_optional_columns(rows[header_index], OPTIONAL_CLOSED_HEADERS))

    unknown = [
        unknown_row(
            make_provenance(
                LOTS_PARSER_ID, LOTS_PARSER_VERSION, row=row_number
            ),
            "non-empty-preamble",
        )
        for row_number, row in enumerate(rows[:header_index], start=1)
        if row_has_values(row)
    ]
    lots: List[FidelityLot] = []
    for row_number, row in enumerate(rows[header_index + 1 :], start=header_index + 2):
        if not row_has_values(row):
            continue
        provenance = make_provenance(
            LOTS_PARSER_ID, LOTS_PARSER_VERSION, row=row_number
        )
        raw_acquired = _cell(row, mapping, "acquired_date")
        if _is_lots_footer_row(row):
            continue
        try:
            acquired = parse_date(raw_acquired, "lot key acquired date")
        except ParserError:
            raise
        quantity = parse_decimal(_cell(row, mapping, "quantity"), "lot key quantity")
        if acquired is None or quantity is None:
            raise ParserError("Fidelity lot key is missing at %s" % provenance.locator.display())

        cost_basis = parse_decimal(_cell(row, mapping, "cost_basis"), "cost basis")
        cost_per_share = parse_decimal(
            _cell(row, mapping, "cost_basis_per_share"), "cost basis per share"
        )
        value = parse_decimal(_cell(row, mapping, "value"), "value")
        gain_loss = parse_decimal(_cell(row, mapping, "gain_loss"), "gain loss")
        availability = parse_date(
            _cell(row, mapping, "sale_availability_date"),
            "sale availability date",
        )
        sale_date = parse_date(_cell(row, mapping, "sale_date"), "sale date")
        proceeds = parse_decimal(_cell(row, mapping, "proceeds"), "proceeds")
        transfer_fee = parse_decimal(
            _cell(row, mapping, "transfer_fee"), "transfer fee"
        )
        lots.append(
            FidelityLot(
                provenance=provenance,
                status=status,
                acquired_date=acquired,
                quantity=quantity,
                cost_basis=cost_basis,
                cost_basis_per_share=cost_per_share,
                value=value,
                gain_loss=gain_loss,
                sale_availability_date=availability,
                sale_date=sale_date,
                proceeds=proceeds,
                transfer_fee=transfer_fee,
            )
        )
    ensure_no_unknown(LOTS_PARSER_ID, unknown, strict)
    return FidelityLotsResult(lots=tuple(lots), unknown_rows=tuple(unknown))


def parse_fidelity_open_lots_csv(data: Any, strict: bool = True) -> FidelityLotsResult:
    return _parse_lots_csv(data, "open", strict)


def parse_fidelity_closed_lots_csv(data: Any, strict: bool = True) -> FidelityLotsResult:
    return _parse_lots_csv(data, "closed", strict)


PERIOD_RE = re.compile(
    r"(?:statement\s+)?period\s*:?\s*"
    r"(?P<start>[A-Za-z0-9, /-]+?)\s+(?:-|to|through)\s+"
    r"(?P<end>[A-Za-z0-9, /-]+)\s*$",
    re.IGNORECASE,
)
MARKER_RE = re.compile(
    r"\b(?:participant(?:\s+id)?|account(?:\s+(?:number|no|id))?)\b",
    re.IGNORECASE,
)
TRANSACTION_RE = re.compile(
    r"^(?P<date>\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2})"
    r"\s+(?P<rest>.+)$"
)
AMOUNT_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])\(?[-+$₹]?[0-9][0-9,]*(?:\.[0-9]+)?\)?"
    r"(?![A-Za-z0-9])"
)
IGNORED_STATEMENT_LINES = {
    "transactions",
    "transaction activity",
    "date description gross withholding net",
    "date activity gross withholding net",
}


def _statement_transaction(
    line: str, line_number: int
) -> Optional[FidelityDistribution]:
    match = TRANSACTION_RE.match(line)
    if not match:
        return None
    rest = match.group("rest").strip(" |,\t")
    description = normalize_label(rest)
    if "dividend" not in description and "cash distribution" not in description:
        return None
    amount_parts = AMOUNT_TOKEN.findall(rest)
    if not amount_parts:
        raise ParserError("Distribution amounts are missing at line:%d" % line_number)
    amounts = [parse_decimal(part, "distribution amount") for part in amount_parts]
    gross = amounts[0]
    withholding = amounts[1] if len(amounts) >= 3 else None
    net = amounts[-1] if len(amounts) >= 2 else None
    return FidelityDistribution(
        provenance=make_provenance(
            STATEMENT_PARSER_ID, STATEMENT_PARSER_VERSION, line=line_number
        ),
        transaction_date=parse_date(
            match.group("date"), "transaction date", required=True
        ),
        distribution_type=(
            "cash_distribution" if "cash distribution" in description else "dividend"
        ),
        gross=gross,
        withholding=withholding,
        net=net,
    )


def parse_fidelity_statement_text(
    data: Any, strict: bool = True
) -> FidelityStatementResult:
    text = text_input(data, "text")
    period_start = None
    period_end = None
    period_provenance = None
    marker_present = False
    transactions: List[FidelityDistribution] = []
    unknown: List[ClassifiedRow] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = normalize_text(raw_line)
        if not line:
            continue
        period = PERIOD_RE.search(line)
        if period:
            period_start = parse_date(period.group("start"), "statement period start")
            period_end = parse_date(period.group("end"), "statement period end")
            period_provenance = make_provenance(
                STATEMENT_PARSER_ID,
                STATEMENT_PARSER_VERSION,
                line=line_number,
            )
            continue
        if MARKER_RE.search(line):
            marker_present = True
            continue
        if normalize_label(line) in IGNORED_STATEMENT_LINES:
            continue
        transaction = _statement_transaction(line, line_number)
        if transaction is not None:
            transactions.append(transaction)
            continue
        unknown.append(
            unknown_row(
                make_provenance(
                    STATEMENT_PARSER_ID,
                    STATEMENT_PARSER_VERSION,
                    line=line_number,
                ),
                "unrecognized-statement-line",
            )
        )
    if period_start is None or period_end is None or period_provenance is None:
        raise ParserError("Statement period is missing")
    if not marker_present:
        raise ParserError("Participant/account marker is missing")
    ensure_no_unknown(STATEMENT_PARSER_ID, unknown, strict)
    return FidelityStatementResult(
        period_provenance=period_provenance,
        period_start=period_start,
        period_end=period_end,
        participant_marker_present=marker_present,
        transactions=tuple(transactions),
        unknown_rows=tuple(unknown),
    )
