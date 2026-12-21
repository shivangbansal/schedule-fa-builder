"""Domestic capital-gain calculations and five-period timing."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Dict, Iterable, Mapping, Tuple

from ..decimal_context import fixed_decimal_context
from ..rules import AssessmentYearRules


ZERO = Decimal("0")


class GainSection(str, Enum):
    SECTION_111A = "111A"
    SECTION_112A = "112A"
    SECTION_112_FOREIGN = "112"


@dataclass(frozen=True)
class CapitalGainTransaction:
    event_id: str
    section: GainSection
    sale_date: date
    consideration: Decimal
    cost: Decimal
    transfer_expense: Decimal
    stt: Decimal

    def __post_init__(self) -> None:
        if not self.event_id:
            raise ValueError("event_id is required")
        if min(self.consideration, self.cost, self.transfer_expense, self.stt) < 0:
            raise ValueError("Capital-gain amounts cannot be negative")


@dataclass(frozen=True)
class CapitalGainLine:
    event_id: str
    section: GainSection
    sale_date: date
    consideration: Decimal
    cost: Decimal
    transfer_expense: Decimal
    stt_disallowed: Decimal
    taxable_gain: Decimal
    rate: Decimal
    timing_period: int


@dataclass(frozen=True)
class CapitalGainResult:
    lines: Tuple[CapitalGainLine, ...]
    totals: Mapping[GainSection, Decimal]
    table_f: Mapping[GainSection, Tuple[Decimal, ...]]


@dataclass(frozen=True)
class Schedule112ATransaction:
    event_id: str
    security_id: str
    acquisition_date: date
    sale_date: date
    quantity: Decimal
    sale_price_per_unit: Decimal
    actual_cost: Decimal
    fmv_2018_per_unit: Decimal
    transfer_expense: Decimal
    stt: Decimal

    def __post_init__(self) -> None:
        if not self.event_id or not self.security_id:
            raise ValueError("event_id and security_id are required")
        values = (
            self.quantity,
            self.sale_price_per_unit,
            self.actual_cost,
            self.transfer_expense,
            self.stt,
        )
        if any(value < 0 for value in values):
            raise ValueError("Schedule 112A amounts cannot be negative")
        if self.fmv_2018_per_unit is not None and self.fmv_2018_per_unit < 0:
            raise ValueError("FMV cannot be negative")


@dataclass(frozen=True)
class Schedule112ARow:
    event_id: str
    security_id: str
    acquisition_date: date
    sale_date: date
    quantity: Decimal
    sale_price_per_unit: Decimal
    consideration: Decimal
    actual_cost: Decimal
    fmv_2018_per_unit: Decimal
    total_fmv_2018: Decimal
    deemed_cost: Decimal
    transfer_expense: Decimal
    stt_disallowed: Decimal
    gain: Decimal
    rate: Decimal


@dataclass(frozen=True)
class Schedule112AResult:
    rows: Tuple[Schedule112ARow, ...]
    total_gain: Decimal


def timing_period(value: date) -> int:
    if value.month in (4, 5) or (value.month == 6 and value.day <= 15):
        return 0
    if value.month in (7, 8) or (value.month == 6 and value.day > 15) or (
        value.month == 9 and value.day <= 15
    ):
        return 1
    if value.month in (10, 11) or (value.month == 9 and value.day > 15) or (
        value.month == 12 and value.day <= 15
    ):
        return 2
    if value.month in (1, 2) or (value.month == 12 and value.day > 15) or (
        value.month == 3 and value.day <= 15
    ):
        return 3
    return 4


def _rate(
    section: GainSection,
    sale_date: date,
    rules: AssessmentYearRules,
) -> Decimal:
    if section == GainSection.SECTION_111A:
        transition = rules.capital_gains.section_111a
    elif section == GainSection.SECTION_112A:
        transition = rules.capital_gains.section_112a
    else:
        transition = rules.capital_gains.section_112_foreign
    if rules.capital_gains.transition_date and sale_date < rules.capital_gains.transition_date:
        return transition.pre_transition_rate
    return transition.post_transition_rate


@fixed_decimal_context
def compute_capital_gains(
    transactions: Iterable[CapitalGainTransaction],
    rules: AssessmentYearRules,
) -> CapitalGainResult:
    lines = []
    totals: Dict[GainSection, Decimal] = {section: ZERO for section in GainSection}
    periods: Dict[GainSection, list] = {
        section: [ZERO, ZERO, ZERO, ZERO, ZERO] for section in GainSection
    }
    seen = set()
    for transaction in transactions:
        if transaction.event_id in seen:
            raise ValueError("Duplicate capital-gain event_id")
        seen.add(transaction.event_id)
        gain = transaction.consideration - transaction.cost - transaction.transfer_expense
        period = timing_period(transaction.sale_date)
        line = CapitalGainLine(
            event_id=transaction.event_id,
            section=transaction.section,
            sale_date=transaction.sale_date,
            consideration=transaction.consideration,
            cost=transaction.cost,
            transfer_expense=transaction.transfer_expense,
            stt_disallowed=transaction.stt,
            taxable_gain=gain,
            rate=_rate(transaction.section, transaction.sale_date, rules),
            timing_period=period,
        )
        lines.append(line)
        totals[transaction.section] += gain
        if gain > 0:
            periods[transaction.section][period] += gain
    return CapitalGainResult(
        lines=tuple(sorted(lines, key=lambda item: (item.sale_date, item.event_id))),
        totals=totals,
        table_f={key: tuple(value) for key, value in periods.items()},
    )


@fixed_decimal_context
def compute_schedule_112a(
    transactions: Iterable[Schedule112ATransaction],
    rules: AssessmentYearRules,
) -> Schedule112AResult:
    rows = []
    seen = set()
    cutoff = date(2018, 1, 31)
    for transaction in transactions:
        if transaction.event_id in seen:
            raise ValueError("Duplicate Schedule 112A event_id")
        seen.add(transaction.event_id)
        consideration = transaction.quantity * transaction.sale_price_per_unit
        if transaction.acquisition_date <= cutoff:
            if transaction.fmv_2018_per_unit is None:
                raise ValueError("Pre-Feb-2018 Schedule 112A row requires FMV")
            total_fmv = transaction.quantity * transaction.fmv_2018_per_unit
            deemed_cost = max(
                transaction.actual_cost,
                min(total_fmv, consideration),
            )
            fmv_per_unit = transaction.fmv_2018_per_unit
        else:
            if transaction.fmv_2018_per_unit not in (None, ZERO):
                raise ValueError("Post-Jan-2018 Schedule 112A row cannot carry FMV")
            total_fmv = ZERO
            deemed_cost = transaction.actual_cost
            fmv_per_unit = ZERO
        gain = consideration - deemed_cost - transaction.transfer_expense
        rows.append(
            Schedule112ARow(
                event_id=transaction.event_id,
                security_id=transaction.security_id,
                acquisition_date=transaction.acquisition_date,
                sale_date=transaction.sale_date,
                quantity=transaction.quantity,
                sale_price_per_unit=transaction.sale_price_per_unit,
                consideration=consideration,
                actual_cost=transaction.actual_cost,
                fmv_2018_per_unit=fmv_per_unit,
                total_fmv_2018=total_fmv,
                deemed_cost=deemed_cost,
                transfer_expense=transaction.transfer_expense,
                stt_disallowed=transaction.stt,
                gain=gain,
                rate=_rate(GainSection.SECTION_112A, transaction.sale_date, rules),
            )
        )
    ordered = tuple(sorted(rows, key=lambda item: (item.sale_date, item.event_id)))
    return Schedule112AResult(
        rows=ordered,
        total_gain=sum((item.gain for item in ordered), ZERO),
    )
