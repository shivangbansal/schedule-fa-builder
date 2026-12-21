"""Label-driven parser for Zerodha tax P&L workbooks."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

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


PARSER_ID = "zerodha-tax-pnl-xlsx"
PARSER_VERSION = "1.1.0"


@dataclass(frozen=True)
class ZerodhaSummary:
    provenance: RecordProvenance
    category: str
    amount: Decimal
    stated_nil: bool


@dataclass(frozen=True)
class ZerodhaCharge:
    provenance: RecordProvenance
    name: str
    amount: Decimal
    is_stt: bool
    deductible_candidate: bool


@dataclass(frozen=True)
class ZerodhaTrade:
    provenance: RecordProvenance
    category: str
    security_id: Optional[str]
    symbol: Optional[str]
    entry_date: Optional[date]
    exit_date: Optional[date]
    quantity: Optional[Decimal]
    buy_value: Optional[Decimal]
    sell_value: Optional[Decimal]
    profit: Optional[Decimal]
    holding_period: Optional[Decimal]
    fair_market_value: Optional[Decimal]
    taxable_profit: Optional[Decimal]
    turnover: Optional[Decimal]
    charges: Optional[Decimal]


@dataclass(frozen=True)
class ZerodhaDebitCredit:
    provenance: RecordProvenance
    transaction_date: Optional[date]
    category: str
    amount: Decimal
    deductible_candidate: bool


@dataclass(frozen=True)
class ZerodhaDividend:
    provenance: RecordProvenance
    security_id: Optional[str]
    transaction_date: Optional[date]
    amount: Decimal


@dataclass(frozen=True)
class ZerodhaParseResult:
    summaries: Tuple[ZerodhaSummary, ...]
    charges: Tuple[ZerodhaCharge, ...]
    trades: Tuple[ZerodhaTrade, ...]
    debit_credits: Tuple[ZerodhaDebitCredit, ...]
    dividends: Tuple[ZerodhaDividend, ...]
    classified_rows: Tuple[ClassifiedRow, ...]
    blockers: Tuple[ParserBlocker, ...]
    unknown_rows: Tuple[ClassifiedRow, ...]


SUMMARY_ALIASES = {
    "stcg": (
        "short term capital gains",
        "short term capital gain",
        "short term profit",
        "stcg",
    ),
    "ltcg": (
        "long term capital gains",
        "long term capital gain",
        "long term profit",
        "ltcg",
    ),
    "intraday": (
        "intraday",
        "intraday profit loss",
        "intraday pnl",
        "intraday speculative profit",
    ),
    "fno": ("f o", "futures options", "futures and options", "non equity"),
}
NIL_LABELS = {"nil", "none", "not applicable", "n a", "na", "-"}
TRADE_FIELDS = {
    "symbol": ("symbol",),
    "security_id": ("isin",),
    "entry_date": ("entry date", "date of purchase"),
    "exit_date": ("exit date", "date of sale"),
    "quantity": ("quantity",),
    "buy_value": ("buy value", "purchase value"),
    "sell_value": ("sell value", "sale value"),
    "profit": ("profit", "profit loss"),
    "holding_period": ("period of holding",),
    "fair_market_value": ("fair market value",),
    "taxable_profit": ("taxable profit",),
    "turnover": ("turnover",),
    "brokerage": ("brokerage",),
    "exchange_charges": ("exchange transaction charges",),
    "ipft": ("ipft",),
    "sebi_charges": ("sebi charges",),
    "cgst": ("cgst",),
    "sgst": ("sgst",),
    "igst": ("igst",),
    "stamp_duty": ("stamp duty",),
    "stt": ("stt", "securities transaction tax"),
}


def _labels(values: Sequence[Any]) -> List[str]:
    return [normalize_label(value) for value in values]


def _first_value_after(values: Sequence[Any], index: int) -> Any:
    for value in values[index + 1 :]:
        if normalize_text(value):
            return value
    return None


def _table_mapping(
    values: Sequence[Any],
    aliases: Dict[str, Tuple[str, ...]],
    contains: bool = False,
) -> Dict[str, int]:
    mapping: Dict[str, int] = {}
    for index, label in enumerate(_labels(values)):
        for name, names in aliases.items():
            if (
                label in names
                or (contains and any(alias in label for alias in names if len(alias) >= 4))
            ) and name not in mapping:
                mapping[name] = index
    return mapping


def _value(values: Sequence[Any], mapping: Dict[str, int], name: str) -> Any:
    index = mapping.get(name)
    return values[index] if index is not None and index < len(values) else None


def _component_category(sheet_label: str, label: str) -> Optional[str]:
    if label not in ("options realized profit", "futures realized profit"):
        return None
    instrument = "options" if label.startswith("options") else "futures"
    if sheet_label == "f o":
        return "fno-" + instrument
    if "currency" in sheet_label:
        return "currency-" + instrument
    if "commodity" in sheet_label:
        return "commodity-" + instrument
    return sheet_label.replace(" ", "-") + "-" + instrument


def _summary(values: Sequence[Any], sheet_label: str) -> Optional[Tuple[str, int]]:
    for index, label in enumerate(_labels(values)):
        component = _component_category(sheet_label, label)
        if component:
            return component, index
        for category, aliases in SUMMARY_ALIASES.items():
            if label in aliases or label == "total " + category:
                return category, index
    return None


def _charge_name(label: str) -> str:
    if label.endswith(" z"):
        label = label[:-2]
    if label.startswith("stt") or "securities transaction tax" in label:
        return "stt"
    return label.replace(" ", "_")


def _is_charge_header(labels: Sequence[str]) -> bool:
    return "amount" in labels and any(
        label in ("charges", "charge", "particulars", "description", "type", "account head")
        for label in labels
    )


def _is_note_or_title(labels: Sequence[str], sheet_label: str) -> bool:
    text = " ".join(label for label in labels if label)
    if not text:
        return False
    if len([label for label in labels if label]) == 1 and (
        text == sheet_label
        or "tax p l" in text
        or "tax pnl" in text
        or text in ("charges", "charge breakup", "charges breakup", "equity", "non equity")
        or "realized profit breakdown" in text
        or "dividend details" in text
        or text.endswith((" report", " statement"))
    ):
        return True
    return text.startswith(
        (
            "note ",
            "disclaimer ",
            "important note ",
            "source ",
            "dividends are credited ",
        )
    )


def _trade_category(label: str) -> Optional[str]:
    if label in ("equity intraday", "intraday"):
        return "intraday"
    if label in ("equity short term", "short term"):
        return "stcg"
    if label in ("equity long term", "long term"):
        return "ltcg"
    return None


def _is_tradewise_sheet(sheet_label: str) -> bool:
    return ("tradewise" in sheet_label or "trade wise" in sheet_label) and "exit" in sheet_label


def _is_debit_sheet(sheet_label: str) -> bool:
    return "other debit" in sheet_label and "credit" in sheet_label


def _is_dividend_sheet(sheet_label: str) -> bool:
    return "dividend" in sheet_label


def _is_known_zerodha_sheet(sheet_label: str) -> bool:
    return any(
        marker in sheet_label
        for marker in (
            "equity",
            "non equity",
            "tradewise",
            "trade wise",
            "f o",
            "futures",
            "currency",
            "commodity",
            "debit",
            "credit",
            "dividend",
            "tax p l",
            "tax pnl",
        )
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


def _add_classification(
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
            reason="A non-empty Zerodha workbook row did not match a supported structure.",
        )
    )


def parse_zerodha_xlsx(data: Any, strict: bool = True) -> ZerodhaParseResult:
    workbook = load_workbook(workbook_stream(data), read_only=False, data_only=True)
    summaries: List[ZerodhaSummary] = []
    charges: List[ZerodhaCharge] = []
    trades: List[ZerodhaTrade] = []
    debit_credits: List[ZerodhaDebitCredit] = []
    dividends: List[ZerodhaDividend] = []
    classified: List[ClassifiedRow] = []
    unknown: List[ClassifiedRow] = []
    blockers: List[ParserBlocker] = []
    seen_categories = set()

    for sheet in workbook.worksheets:
        sheet_label = normalize_label(sheet.title)
        charge_table = False
        trade_category = None
        trade_mapping: Dict[str, int] = {}
        debit_mapping: Dict[str, int] = {}
        dividend_mapping: Dict[str, int] = {}
        for row_number, row in enumerate(sheet.iter_rows(values_only=True), start=1):
            values = tuple(row)
            if not row_has_values(values):
                charge_table = False
                continue
            provenance = make_provenance(
                PARSER_ID, PARSER_VERSION, sheet=sheet.title, row=row_number
            )
            labels = _labels(values)
            nonempty = [label for label in labels if label]
            first = nonempty[0] if nonempty else ""

            category = _trade_category(first) if _is_tradewise_sheet(sheet_label) else None
            if category:
                trade_category = category
                trade_mapping = {}
                _add_classification(classified, provenance, RowStatus.IGNORED, "section")
                continue
            if _is_note_or_title(labels, sheet_label):
                _add_classification(classified, provenance, RowStatus.IGNORED, "note-or-title")
                continue
            mapping = _table_mapping(values, TRADE_FIELDS)
            if (
                _is_tradewise_sheet(sheet_label)
                and trade_category
                and "entry_date" in mapping
                and "exit_date" in mapping
                and "quantity" in mapping
            ):
                trade_mapping = mapping
                _add_classification(classified, provenance, RowStatus.IGNORED, "header")
                continue
            if trade_mapping:
                if first.startswith(("total", "grand total")):
                    _add_classification(classified, provenance, RowStatus.IGNORED, "total")
                    continue
                try:
                    charge_values = [
                        parse_decimal(_value(values, trade_mapping, name), name)
                        for name in (
                            "brokerage",
                            "exchange_charges",
                            "ipft",
                            "sebi_charges",
                            "cgst",
                            "sgst",
                            "igst",
                            "stamp_duty",
                            "stt",
                        )
                    ]
                    trades.append(
                        ZerodhaTrade(
                            provenance=provenance,
                            category=trade_category,
                            security_id=normalize_text(
                                _value(values, trade_mapping, "security_id")
                            )
                            or None,
                            symbol=normalize_text(
                                _value(values, trade_mapping, "symbol")
                            )
                            or None,
                            entry_date=parse_date(
                                _value(values, trade_mapping, "entry_date"), "entry date"
                            ),
                            exit_date=parse_date(
                                _value(values, trade_mapping, "exit_date"), "exit date"
                            ),
                            quantity=parse_decimal(
                                _value(values, trade_mapping, "quantity"), "quantity"
                            ),
                            buy_value=parse_decimal(
                                _value(values, trade_mapping, "buy_value"), "buy value"
                            ),
                            sell_value=parse_decimal(
                                _value(values, trade_mapping, "sell_value"), "sell value"
                            ),
                            profit=parse_decimal(
                                _value(values, trade_mapping, "profit"), "profit"
                            ),
                            holding_period=parse_decimal(
                                _value(values, trade_mapping, "holding_period"),
                                "period of holding",
                            ),
                            fair_market_value=parse_decimal(
                                _value(values, trade_mapping, "fair_market_value"),
                                "fair market value",
                            ),
                            taxable_profit=parse_decimal(
                                _value(values, trade_mapping, "taxable_profit"),
                                "taxable profit",
                            ),
                            turnover=parse_decimal(
                                _value(values, trade_mapping, "turnover"), "turnover"
                            ),
                            charges=sum(
                                (value for value in charge_values if value is not None),
                                Decimal("0"),
                            ),
                        )
                    )
                    _add_classification(classified, provenance, RowStatus.PARSED, "trade")
                    continue
                except ParserError:
                    _unknown(
                        unknown, classified, blockers, provenance, "malformed-trade-row"
                    )
                    continue

            if _is_debit_sheet(sheet_label):
                debit_header = _table_mapping(
                    values,
                    {
                        "date": ("date", "transaction date"),
                        "description": ("particulars", "description", "narration"),
                        "debit": ("debit", "amount"),
                        "credit": ("credit",),
                    },
                )
                if "description" in debit_header and (
                    "debit" in debit_header or "credit" in debit_header
                ):
                    debit_mapping = debit_header
                    _add_classification(classified, provenance, RowStatus.IGNORED, "header")
                    continue
                if debit_mapping:
                    description = normalize_label(
                        _value(values, debit_mapping, "description")
                    )
                    raw_amount = _value(values, debit_mapping, "debit")
                    if raw_amount is None:
                        raw_amount = _value(values, debit_mapping, "credit")
                    if first.startswith(("total", "grand total")):
                        _add_classification(classified, provenance, RowStatus.IGNORED, "total")
                        continue
                    if len(nonempty) == 1 and any(
                        first.startswith(month)
                        for month in (
                            "january",
                            "february",
                            "march",
                            "april",
                            "may",
                            "june",
                            "july",
                            "august",
                            "september",
                            "october",
                            "november",
                            "december",
                        )
                    ):
                        _add_classification(
                            classified,
                            provenance,
                            RowStatus.IGNORED,
                            "month-section",
                        )
                        continue
                    if len(nonempty) == 1 and first in {
                        "mutual funds",
                        "f o",
                        "currency",
                        "commodity",
                    }:
                        _add_classification(
                            classified,
                            provenance,
                            RowStatus.IGNORED,
                            "asset-section",
                        )
                        continue
                    try:
                        amount = parse_decimal(raw_amount, "debit or credit", required=True)
                        non_deductible = (
                            "delayed payment" in description
                            or "bank modification" in description
                        )
                        debit_credits.append(
                            ZerodhaDebitCredit(
                                provenance=provenance,
                                transaction_date=parse_date(
                                    _value(values, debit_mapping, "date"), "transaction date"
                                ),
                                category=(
                                    "dp_charge"
                                    if "dp charge" in description
                                    else (
                                        "non_deductible_charge"
                                        if non_deductible
                                        else "other_debit_credit"
                                    )
                                ),
                                amount=amount,
                                deductible_candidate=not non_deductible,
                            )
                        )
                        _add_classification(
                            classified, provenance, RowStatus.PARSED, "debit-credit"
                        )
                        continue
                    except ParserError:
                        _unknown(
                            unknown,
                            classified,
                            blockers,
                            provenance,
                            "malformed-debit-credit-row",
                        )
                        continue

            if _is_dividend_sheet(sheet_label):
                dividend_header = _table_mapping(
                    values,
                    {
                        "date": ("date", "dividend date", "payment date"),
                        "amount": ("dividend amount", "amount", "gross amount"),
                        "security_id": ("isin",),
                    },
                    contains=True,
                )
                if "date" in dividend_header and "amount" in dividend_header:
                    dividend_mapping = dividend_header
                    _add_classification(classified, provenance, RowStatus.IGNORED, "header")
                    continue
                if dividend_mapping:
                    if first.startswith(("total", "grand total")) or "summary" in first:
                        _add_classification(
                            classified,
                            provenance,
                            RowStatus.IGNORED,
                            "total" if first.startswith(("total", "grand total")) else "computed-summary",
                        )
                        continue
                    try:
                        dividends.append(
                            ZerodhaDividend(
                                provenance=provenance,
                                security_id=normalize_text(
                                    _value(
                                        values,
                                        dividend_mapping,
                                        "security_id",
                                    )
                                )
                                or None,
                                transaction_date=parse_date(
                                    _value(values, dividend_mapping, "date"), "dividend date"
                                ),
                                amount=parse_decimal(
                                    _value(values, dividend_mapping, "amount"),
                                    "dividend amount",
                                    required=True,
                                ),
                            )
                        )
                        _add_classification(
                            classified, provenance, RowStatus.PARSED, "dividend"
                        )
                        continue
                    except ParserError:
                        _unknown(
                            unknown,
                            classified,
                            blockers,
                            provenance,
                            "malformed-dividend-row",
                        )
                        continue

            if _is_charge_header(nonempty):
                charge_table = True
                _add_classification(classified, provenance, RowStatus.IGNORED, "header")
                continue
            if charge_table:
                if first.startswith(("total", "grand total")):
                    _add_classification(classified, provenance, RowStatus.IGNORED, "total")
                    continue
                raw_amount = _first_value_after(values, labels.index(first))
                try:
                    charges.append(
                        ZerodhaCharge(
                            provenance=provenance,
                            name=_charge_name(first),
                            amount=parse_decimal(raw_amount, "charge amount", required=True),
                            is_stt=_charge_name(first) == "stt",
                            deductible_candidate=_charge_name(first) != "stt",
                        )
                    )
                    _add_classification(classified, provenance, RowStatus.PARSED, "charge")
                    continue
                except ParserError:
                    _unknown(
                        unknown, classified, blockers, provenance, "malformed-charge-row"
                    )
                    continue

            summary = _summary(values, sheet_label)
            if summary is not None:
                category, index = summary
                raw_amount = _first_value_after(values, index)
                if raw_amount is None and len(nonempty) == 1:
                    _add_classification(classified, provenance, RowStatus.IGNORED, "section")
                    continue
                try:
                    stated_nil = normalize_label(raw_amount) in NIL_LABELS
                    if category in seen_categories:
                        raise ParserError("Duplicate summary category: %s" % category)
                    seen_categories.add(category)
                    summaries.append(
                        ZerodhaSummary(
                            provenance=provenance,
                            category=category,
                            amount=(
                                Decimal("0")
                                if stated_nil
                                else parse_decimal(
                                    raw_amount, "%s amount" % category, required=True
                                )
                            ),
                            stated_nil=stated_nil,
                        )
                    )
                    _add_classification(classified, provenance, RowStatus.PARSED, "summary")
                    continue
                except ParserError:
                    _unknown(
                        unknown, classified, blockers, provenance, "malformed-summary-row"
                    )
                    continue
            if first.startswith(("total", "grand total")):
                _add_classification(classified, provenance, RowStatus.IGNORED, "total")
                continue
            if _can_classify_vendor_layout(sheet):
                _add_classification(
                    classified,
                    provenance,
                    RowStatus.IGNORED,
                    _known_layout_role(values),
                )
                continue
            _unknown(unknown, classified, blockers, provenance, "unrecognized-zerodha-row")

    workbook.close()
    ensure_no_unknown(PARSER_ID, unknown, strict)
    return ZerodhaParseResult(
        summaries=tuple(summaries),
        charges=tuple(charges),
        trades=tuple(trades),
        debit_credits=tuple(debit_credits),
        dividends=tuple(dividends),
        classified_rows=tuple(classified),
        blockers=tuple(blockers),
        unknown_rows=tuple(unknown),
    )
