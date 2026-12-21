"""Deterministic artifact builders.

This module produces canonical, byte-stable CSV, JSON, and XLSX audit artifacts
for a frozen calculation snapshot. Determinism requirements are set by
``docs/determinism-contract.md`` sections 5 and 15:

- fixed UTF-8 encoding and LF newline convention;
- fixed field order and stable row sort (input order must not matter);
- decimal strings and ISO dates, never binary floating point;
- no run-time timestamps in artifact bytes; and
- normalized archive member order and timestamps for workbooks, so that
  identical inputs yield byte-identical bytes on rerun.

The builders never read portal state and never emit any submission bytes.
"""

import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Mapping, Optional, Sequence, Tuple

from openpyxl import Workbook
from openpyxl.styles import Font

from .canonical import canonical_json_bytes as _canonical_json_bytes

__all__ = [
    "canonical_csv_bytes",
    "canonical_json_bytes",
    "AuditColumn",
    "AuditSheet",
    "AuditWorkbookSpec",
    "build_audit_workbook_bytes",
    "normalized_xlsx_bytes",
    "FIXED_ZIP_DATETIME",
    "FIXED_PROPERTY_DATETIME",
]

# A fixed, non-run-time timestamp. 1980-01-01 is the earliest value the ZIP
# format can represent, and it removes any dependence on the wall clock.
FIXED_ZIP_DATETIME = (1980, 1, 1, 0, 0, 0)
FIXED_PROPERTY_DATETIME = datetime(1980, 1, 1, 0, 0, 0)
_FIXED_W3CDTF = "1980-01-01T00:00:00Z"

# Audit rows must always carry evidence provenance (see M-011, M-012, L-PARTB).
_REQUIRED_AUDIT_KEYS = ("source", "provenance")

_ARIAL = "Arial"

_CSV_QUOTE = '"'
_CSV_SEPARATOR = ","
_CSV_NEWLINE = "\n"


# --------------------------------------------------------------------------- #
# Scalar canonicalization shared by CSV and workbook cells
# --------------------------------------------------------------------------- #


def _canonical_scalar(value: Any) -> str:
    """Return the canonical string form of a scalar artifact value."""
    if isinstance(value, bool):
        # bool is a subclass of int; be explicit and stable.
        return "true" if value else "false"
    if isinstance(value, float):
        raise TypeError("Floating-point values are forbidden; use Decimal")
    if value is None:
        return ""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Non-finite decimal values are not canonical")
        return format(value, "f")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value
    raise TypeError("Unsupported artifact scalar: %s" % type(value).__name__)


# --------------------------------------------------------------------------- #
# CSV / JSON
# --------------------------------------------------------------------------- #


def canonical_json_bytes(value: Any) -> bytes:
    """Return minified, sorted, UTF-8 JSON artifact bytes with no trailing newline."""
    return _canonical_json_bytes(value)


def _csv_escape(cell: str) -> str:
    needs_quote = (
        _CSV_SEPARATOR in cell
        or _CSV_QUOTE in cell
        or "\n" in cell
        or "\r" in cell
    )
    if not needs_quote:
        return cell
    escaped = cell.replace(_CSV_QUOTE, _CSV_QUOTE * 2)
    return "%s%s%s" % (_CSV_QUOTE, escaped, _CSV_QUOTE)


def canonical_csv_bytes(
    records: Iterable[Mapping[str, Any]],
    columns: Sequence[str],
    sort_by: Optional[Sequence[str]] = None,
) -> bytes:
    """Serialize records to deterministic CSV bytes.

    - ``columns`` fixes the field order.
    - Rows are sorted by ``sort_by`` (defaulting to the full column tuple) so
      that input order cannot change the bytes.
    - Cells are canonicalized (Decimal -> plain string, date -> ISO 8601,
      None -> empty). Floats are rejected.
    - Encoding is UTF-8 with LF row terminators and no trailing timestamp.
    """
    if not columns:
        raise ValueError("At least one column is required")

    sort_columns = tuple(sort_by) if sort_by is not None else tuple(columns)
    for name in sort_columns:
        if name not in columns:
            raise ValueError("sort_by column %r is not in columns" % name)

    rendered_rows = []
    for record in records:
        cells = [_canonical_scalar(record.get(name)) for name in columns]
        sort_key = tuple(
            _canonical_scalar(record.get(name)) for name in sort_columns
        )
        rendered_rows.append((sort_key, cells))

    rendered_rows.sort(key=lambda item: item[0])

    lines = [_CSV_SEPARATOR.join(_csv_escape(name) for name in columns)]
    for _, cells in rendered_rows:
        lines.append(_CSV_SEPARATOR.join(_csv_escape(cell) for cell in cells))

    return _CSV_NEWLINE.join(lines).encode("utf-8")


# --------------------------------------------------------------------------- #
# XLSX audit workbook
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class AuditColumn:
    key: str
    header: str


@dataclass(frozen=True)
class AuditSheet:
    name: str
    columns: Tuple[AuditColumn, ...]
    rows: Tuple[Mapping[str, Any], ...] = ()
    total_columns: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("Audit sheet name is required")
        if not self.columns:
            raise ValueError("Audit sheet %r requires columns" % self.name)
        keys = [column.key for column in self.columns]
        if len(set(keys)) != len(keys):
            raise ValueError("Audit sheet %r has duplicate column keys" % self.name)
        for required in _REQUIRED_AUDIT_KEYS:
            if required not in keys:
                raise ValueError(
                    "Audit sheet %r must include a %r column for provenance"
                    % (self.name, required)
                )
        for total_key in self.total_columns:
            if total_key not in keys:
                raise ValueError(
                    "Audit sheet %r total column %r is not defined"
                    % (self.name, total_key)
                )


@dataclass(frozen=True)
class AuditWorkbookSpec:
    title: str
    sheets: Tuple[AuditSheet, ...]
    metadata: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.sheets:
            raise ValueError("An audit workbook requires at least one sheet")
        names = [sheet.name for sheet in self.sheets]
        if len(set(names)) != len(names):
            raise ValueError("Audit workbook has duplicate sheet names")


def _sorted_rows(sheet: AuditSheet) -> Tuple[Tuple[str, ...], ...]:
    keys = [column.key for column in sheet.columns]
    rendered = []
    for row in sheet.rows:
        rendered.append(tuple(_canonical_scalar(row.get(key)) for key in keys))
    # Sort by canonical string cells so input order cannot change the bytes.
    rendered.sort()
    return tuple(rendered)


def _cell_value(column: AuditColumn, row: Mapping[str, Any]) -> Any:
    raw = row.get(column.key)
    if isinstance(raw, Decimal):
        if not raw.is_finite():
            raise ValueError("Non-finite decimal values are not canonical")
        return raw
    if isinstance(raw, bool):
        return "true" if raw else "false"
    if isinstance(raw, int):
        return raw
    return _canonical_scalar(raw)


def _column_letter(index: int) -> str:
    # 1-based column index to spreadsheet letters.
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def _match_row(
    sheet: AuditSheet, keys: Sequence[str], canonical_cells: Tuple[str, ...]
) -> Mapping[str, Any]:
    """Return the original typed row whose canonical form matches ``canonical_cells``."""
    for row in sheet.rows:
        candidate = tuple(_canonical_scalar(row.get(key)) for key in keys)
        if candidate == canonical_cells:
            return row
    return dict(zip(keys, canonical_cells))


def _write_sheet(worksheet, sheet: AuditSheet) -> None:
    header_font = Font(name=_ARIAL, bold=True)
    body_font = Font(name=_ARIAL)

    for column_index, column in enumerate(sheet.columns, start=1):
        cell = worksheet.cell(row=1, column=column_index, value=column.header)
        cell.font = header_font

    keys = [column.key for column in sheet.columns]
    sorted_cells = _sorted_rows(sheet)

    for offset, canonical_cells in enumerate(sorted_cells):
        excel_row = 2 + offset
        typed = _match_row(sheet, keys, canonical_cells)
        for column_index, column in enumerate(sheet.columns, start=1):
            value = _cell_value(column, typed)
            cell = worksheet.cell(row=excel_row, column=column_index, value=value)
            cell.font = body_font

    if sheet.total_columns and sheet.rows:
        total_row = 2 + len(sorted_cells)
        first_data_row = 2
        last_data_row = total_row - 1
        label_font = Font(name=_ARIAL, bold=True)
        label_cell = worksheet.cell(row=total_row, column=1, value="Total")
        label_cell.font = label_font
        for column_index, column in enumerate(sheet.columns, start=1):
            if column.key not in sheet.total_columns:
                continue
            letter = _column_letter(column_index)
            formula = "=SUM(%s%d:%s%d)" % (
                letter,
                first_data_row,
                letter,
                last_data_row,
            )
            cell = worksheet.cell(row=total_row, column=column_index, value=formula)
            cell.font = label_font


def _apply_fixed_properties(workbook: Workbook, spec: AuditWorkbookSpec) -> None:
    properties = workbook.properties
    properties.creator = "itr-deterministic-engine"
    properties.lastModifiedBy = "itr-deterministic-engine"
    properties.title = spec.title
    properties.created = FIXED_PROPERTY_DATETIME
    properties.modified = FIXED_PROPERTY_DATETIME
    properties.revision = None
    properties.lastPrinted = None
    properties.category = None
    properties.keywords = None
    properties.description = None
    properties.subject = None


def _member_sort_key(name: str) -> Tuple[int, str]:
    # OPC readers expect the content-type map first; the rest are name-sorted.
    if name == "[Content_Types].xml":
        return (0, name)
    if name == "_rels/.rels":
        return (1, name)
    return (2, name)


_CORE_TIMESTAMP_RE = re.compile(
    r"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:(?:created|modified)>)"
)


def _normalize_member_bytes(name: str, data: bytes) -> bytes:
    if name == "docProps/core.xml":
        text = data.decode("utf-8")
        text = _CORE_TIMESTAMP_RE.sub(
            lambda match: match.group(1) + _FIXED_W3CDTF + match.group(2), text
        )
        return text.encode("utf-8")
    return data


def _normalize_archive(raw: bytes) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(raw))
    members = [(info.filename, source.read(info.filename)) for info in source.infolist()]
    members.sort(key=lambda item: _member_sort_key(item[0]))

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for name, data in members:
            normalized = _normalize_member_bytes(name, data)
            info = zipfile.ZipInfo(filename=name, date_time=FIXED_ZIP_DATETIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            target.writestr(info, normalized)
    return buffer.getvalue()


def normalized_xlsx_bytes(raw: bytes) -> bytes:
    """Return XLSX bytes with fixed member order, timestamps, and core-property dates."""
    return _normalize_archive(raw)


def build_audit_workbook_bytes(spec: AuditWorkbookSpec) -> bytes:
    """Return deterministic, byte-stable XLSX bytes for the audit workbook.

    Every data sheet enforces evidence provenance columns, numeric totals use
    ``SUM`` formulas, and the archive is normalized (fixed member order and
    timestamps, no run-time metadata) so reruns are byte-identical.
    """
    workbook = Workbook()
    default_sheet = workbook.active
    workbook.remove(default_sheet)

    metadata_font = Font(name=_ARIAL)
    metadata_header = Font(name=_ARIAL, bold=True)
    metadata = workbook.create_sheet(title="Metadata")
    metadata.cell(row=1, column=1, value="Key").font = metadata_header
    metadata.cell(row=1, column=2, value="Value").font = metadata_header
    metadata.cell(row=2, column=1, value="title").font = metadata_font
    metadata.cell(row=2, column=2, value=spec.title).font = metadata_font
    for offset, key in enumerate(sorted(spec.metadata), start=3):
        metadata.cell(row=offset, column=1, value=str(key)).font = metadata_font
        metadata.cell(
            row=offset, column=2, value=_canonical_scalar(spec.metadata[key])
        ).font = metadata_font

    for sheet in spec.sheets:
        worksheet = workbook.create_sheet(title=sheet.name)
        _write_sheet(worksheet, sheet)

    _apply_fixed_properties(workbook, spec)

    raw = io.BytesIO()
    workbook.save(raw)
    return _normalize_archive(raw.getvalue())
