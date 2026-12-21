"""Shared, privacy-safe parser contracts and normalization helpers."""

import base64
import binascii
import html
import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Iterable, Mapping, Optional, Sequence, Tuple


class ParserError(ValueError):
    """Base class for parser failures that never includes source values."""


class ArtifactRejected(ParserError):
    """Raised when encrypted, encoded, or wrong-layer input is detected."""


class UnknownRowsError(ParserError):
    def __init__(self, parser_id: str, unknown_rows: Sequence["ClassifiedRow"]):
        locators = ", ".join(row.provenance.locator.display() for row in unknown_rows)
        super().__init__(
            "%s found %d unknown non-empty row(s) at %s"
            % (parser_id, len(unknown_rows), locators)
        )
        self.parser_id = parser_id
        self.unknown_rows = tuple(unknown_rows)


class RowStatus(str, Enum):
    PARSED = "parsed"
    IGNORED = "ignored"
    UNKNOWN = "unknown"
    UNPARSED = "unparsed"


@dataclass(frozen=True)
class SourceLocator:
    sheet: Optional[str] = None
    row: Optional[int] = None
    page: Optional[int] = None
    cell: Optional[str] = None
    line: Optional[int] = None

    def display(self) -> str:
        parts = []
        for name in ("sheet", "row", "page", "cell", "line"):
            value = getattr(self, name)
            if value is not None:
                parts.append("%s:%s" % (name, value))
        return ",".join(parts) or "source"


@dataclass(frozen=True)
class RecordProvenance:
    locator: SourceLocator
    parser_id: str
    parser_version: str

    def __post_init__(self) -> None:
        if not self.parser_id or not self.parser_version:
            raise ValueError("Parser ID and version are required")


@dataclass(frozen=True)
class ClassifiedRow:
    provenance: RecordProvenance
    status: RowStatus
    reason_code: str


@dataclass(frozen=True)
class ParserBlocker:
    code: str
    parser_id: str
    parser_version: str
    reason: str


HTML_TAG = re.compile(r"<[^>]+>")
SPACE = re.compile(r"\s+")
NON_LABEL = re.compile(r"[^a-z0-9]+")


def normalize_label(value: Any) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value)).lstrip("﻿")
    text = HTML_TAG.sub(" ", text)
    text = SPACE.sub(" ", text).strip().lower()
    return NON_LABEL.sub(" ", text).strip()


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    return SPACE.sub(" ", html.unescape(str(value)).lstrip("\ufeff")).strip()


def row_has_values(values: Iterable[Any]) -> bool:
    return any(normalize_text(value) for value in values)


def parse_decimal(value: Any, field_name: str, required: bool = False) -> Optional[Decimal]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ParserError("Required numeric field is missing: %s" % field_name)
        return None
    if isinstance(value, bool):
        raise ParserError("Invalid numeric field: %s" % field_name)
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        result = Decimal(str(value))
    else:
        text = normalize_text(value)
        negative = text.startswith("(") and text.endswith(")")
        if negative:
            text = text[1:-1]
        text = text.replace(",", "").replace("$", "").replace("₹", "")
        if text in ("-", "nil", "n a", "na"):
            return None
        try:
            result = Decimal(text)
        except InvalidOperation:
            raise ParserError("Invalid numeric field: %s" % field_name)
        if negative:
            result = -result
    if not result.is_finite():
        raise ParserError("Non-finite numeric field: %s" % field_name)
    return result


DATE_FORMATS = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%d/%m/%y",
    "%d-%m-%Y",
    "%d-%m-%y",
    "%d-%b-%Y",
    "%b-%d-%Y",
    "%b/%d/%Y",
    "%d/%b/%Y",
    "%b %d, %Y",
    "%B %d, %Y",
)


def parse_date(value: Any, field_name: str, required: bool = False) -> Optional[date]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ParserError("Required date field is missing: %s" % field_name)
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = normalize_text(value)
    if normalize_label(text) in ("", "nil", "n a", "na") or text == "-":
        if required:
            raise ParserError("Required date field is missing: %s" % field_name)
        return None
    for date_format in DATE_FORMATS:
        try:
            return datetime.strptime(text, date_format).date()
        except ValueError:
            pass
    raise ParserError("Invalid date field: %s" % field_name)


def make_provenance(
    parser_id: str,
    parser_version: str,
    *,
    sheet: Optional[str] = None,
    row: Optional[int] = None,
    page: Optional[int] = None,
    cell: Optional[str] = None,
    line: Optional[int] = None
) -> RecordProvenance:
    return RecordProvenance(
        locator=SourceLocator(sheet=sheet, row=row, page=page, cell=cell, line=line),
        parser_id=parser_id,
        parser_version=parser_version,
    )


def unknown_row(provenance: RecordProvenance, reason_code: str) -> ClassifiedRow:
    return ClassifiedRow(
        provenance=provenance,
        status=RowStatus.UNKNOWN,
        reason_code=reason_code,
    )


def ensure_no_unknown(
    parser_id: str, rows: Sequence[ClassifiedRow], strict: bool
) -> None:
    unknown = tuple(row for row in rows if row.status == RowStatus.UNKNOWN)
    if strict and unknown:
        raise UnknownRowsError(parser_id, unknown)


def _looks_encoded_text(raw: bytes) -> bool:
    stripped = raw.strip()
    if len(stripped) < 12:
        return False
    if len(stripped) % 2 == 0 and re.fullmatch(br"[0-9a-fA-F]+", stripped):
        try:
            decoded = binascii.unhexlify(stripped)
        except (binascii.Error, ValueError):
            decoded = b""
        if decoded.lstrip().startswith((b"{", b"[", b"PK\x03\x04", b"%PDF", b"\xd0\xcf")):
            return True
    if len(stripped) % 4 == 0 and re.fullmatch(br"[A-Za-z0-9+/=\r\n]+", stripped):
        try:
            decoded = base64.b64decode(stripped, validate=True)
        except (binascii.Error, ValueError):
            decoded = b""
        if decoded.lstrip().startswith((b"{", b"[", b"PK\x03\x04", b"%PDF", b"\xd0\xcf")):
            return True
    return False


def artifact_bytes(data: Any) -> bytes:
    if isinstance(data, bytes):
        return data
    if isinstance(data, bytearray):
        return bytes(data)
    if isinstance(data, str):
        return data.encode("utf-8")
    if hasattr(data, "read"):
        position = None
        if hasattr(data, "tell"):
            position = data.tell()
        raw = data.read()
        if position is not None and hasattr(data, "seek"):
            data.seek(position)
        return raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    raise TypeError("Parser input must be text, bytes, or a readable stream")


def assert_safe_artifact(data: Any, expected_kind: str) -> bytes:
    raw = artifact_bytes(data)
    stripped = raw.lstrip()
    if raw.startswith(bytes.fromhex("D0CF11E0A1B11AE1")) and (
        b"EncryptionInfo" in raw or b"EncryptedPackage" in raw
    ):
        raise ArtifactRejected("Encrypted artifact rejected before parser use")
    if _looks_encoded_text(raw):
        raise ArtifactRejected("Encoded artifact rejected before parser use")
    if expected_kind != "pdf" and stripped.startswith(b"%PDF"):
        raise ArtifactRejected("Raw PDF input rejected; extracted text is required")
    if expected_kind == "xlsx" and not raw.startswith(b"PK\x03\x04"):
        raise ArtifactRejected("Input is not an unencrypted OOXML workbook")
    return raw


def text_input(data: Any, expected_kind: str = "text") -> str:
    raw = assert_safe_artifact(data, expected_kind)
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ArtifactRejected("Input is not valid UTF-8 text")


def workbook_stream(data: Any) -> io.BytesIO:
    return io.BytesIO(assert_safe_artifact(data, "xlsx"))


def find_header(
    rows: Sequence[Sequence[Any]],
    required_aliases: Mapping[str, Sequence[str]],
) -> Tuple[int, Mapping[str, int]]:
    normalized_aliases = {
        name: {normalize_label(alias) for alias in aliases}
        for name, aliases in required_aliases.items()
    }
    for row_index, row in enumerate(rows):
        labels = [normalize_label(value) for value in row]
        mapping = {}
        for name, aliases in normalized_aliases.items():
            matches = [index for index, label in enumerate(labels) if label in aliases]
            if len(matches) > 1:
                raise ParserError("Duplicate header field: %s" % name)
            if matches:
                mapping[name] = matches[0]
        if len(mapping) == len(required_aliases):
            return row_index, mapping
    raise ParserError("Required table header was not found")


def json_pointer(document: Any, pointer: str) -> Any:
    if pointer == "":
        return document
    if not pointer.startswith("/"):
        raise ValueError("JSON pointer must start with '/'")
    current = document
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, Mapping):
            if token not in current:
                raise KeyError(pointer)
            current = current[token]
        elif isinstance(current, list):
            try:
                current = current[int(token)]
            except (ValueError, IndexError):
                raise KeyError(pointer)
        else:
            raise KeyError(pointer)
    return current
