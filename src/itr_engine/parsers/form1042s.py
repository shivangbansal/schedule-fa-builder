"""Deterministic parser for fixed-layout IRS Form 1042-S PDFs."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any, Dict, Iterable, Optional, Tuple

import pdfplumber

from .common import ParserError, RecordProvenance, make_provenance


PARSER_ID = "irs-form-1042s-pdf"
PARSER_VERSION = "1.0.0"


@dataclass(frozen=True)
class Form1042SRecord:
    income_code: str
    gross_income: Decimal
    federal_tax_withheld: Decimal
    provenances: Tuple[RecordProvenance, ...]


@dataclass(frozen=True)
class Form1042SResult:
    records: Tuple[Form1042SRecord, ...]


def _number(word: Dict[str, Any]) -> Optional[Decimal]:
    raw = str(word.get("text", "")).replace("$", "").replace(",", "").strip()
    try:
        return Decimal(raw)
    except (InvalidOperation, ValueError):
        return None


def _phrase(words: Tuple[Dict[str, Any], ...], phrase: str):
    parts = phrase.lower().split()
    for index in range(len(words) - len(parts) + 1):
        if [
            str(word.get("text", "")).lower()
            for word in words[index : index + len(parts)]
        ] == parts:
            return words[index]
    return None


def _extract_page(
    words: Iterable[Dict[str, Any]],
    page_number: int,
) -> Optional[Tuple[str, Decimal, Decimal, RecordProvenance]]:
    ordered = tuple(words)
    gross_label = _phrase(ordered, "Gross income")
    tax_label = _phrase(ordered, "Federal tax withheld")
    total_label = _phrase(ordered, "Total withholding credit")
    if gross_label is None or tax_label is None or total_label is None:
        return None

    gross_top = float(gross_label["top"])
    gross_x = float(gross_label["x0"])
    income_code_candidates = []
    gross_candidates = []
    for word in ordered:
        value = _number(word)
        if value is None:
            continue
        x = float(word["x0"])
        top = float(word["top"])
        if gross_top + 10 <= top <= gross_top + 40:
            if x < gross_x:
                income_code_candidates.append((x, top, str(word["text"])))
            elif gross_x <= x <= gross_x + 90:
                gross_candidates.append((x, top, value))

    tax_top = float(tax_label["top"])
    tax_candidates = []
    for word in ordered:
        value = _number(word)
        if value is None:
            continue
        x = float(word["x0"])
        top = float(word["top"])
        if abs(top - tax_top) <= 3 and x >= float(tax_label["x0"]) + 100:
            tax_candidates.append((x, value))

    if not income_code_candidates or not gross_candidates or not tax_candidates:
        raise ParserError(
            "Form 1042-S fixed fields are incomplete on page:%d" % page_number
        )
    income_code = min(income_code_candidates, key=lambda item: item[0])[2]
    gross_income = min(gross_candidates, key=lambda item: item[0])[2]
    federal_tax = max(tax_candidates, key=lambda item: item[0])[1]
    total_candidates = []
    total_top = float(total_label["top"])
    for word in ordered:
        value = _number(word)
        if value is None:
            continue
        x = float(word["x0"])
        top = float(word["top"])
        if (
            total_top + 3 < top <= total_top + 25
            and x >= float(total_label["x0"]) + 100
        ):
            total_candidates.append((x, value))
    if not total_candidates:
        raise ParserError(
            "Form 1042-S total withholding is missing on page:%d"
            % page_number
        )
    total_withholding = min(total_candidates, key=lambda item: item[0])[1]
    if federal_tax != total_withholding:
        raise ParserError(
            "Form 1042-S box 7a does not reconcile to total withholding on page:%d"
            % page_number
        )
    return (
        income_code.zfill(2),
        gross_income,
        federal_tax,
        make_provenance(
            PARSER_ID,
            PARSER_VERSION,
            page=page_number,
        ),
    )


def parse_form1042s_pdf(data: bytes) -> Form1042SResult:
    grouped = {}
    try:
        with pdfplumber.open(BytesIO(data)) as document:
            for page_number, page in enumerate(document.pages, start=1):
                extracted = _extract_page(page.extract_words(), page_number)
                if extracted is None:
                    continue
                income_code, gross_income, federal_tax, provenance = extracted
                key = (income_code, gross_income, federal_tax)
                grouped.setdefault(key, []).append(provenance)
    except ParserError:
        raise
    except Exception as error:
        raise ParserError("Unable to read Form 1042-S PDF") from error

    if not grouped:
        raise ParserError("No fixed-layout Form 1042-S records found")
    records = tuple(
        Form1042SRecord(
            income_code=key[0],
            gross_income=key[1],
            federal_tax_withheld=key[2],
            provenances=tuple(values),
        )
        for key, values in sorted(grouped.items())
    )
    return Form1042SResult(records=records)
