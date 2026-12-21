"""Deterministic INR valuation of foreign share lots for Schedule FA.

Converts evidence-bound inputs - lot facts, a daily price series, an FX series, and a dividend
schedule - into per-lot INR values and daily peak observations for
``compute.foreign.calculate_schedule_fa``. Every value is rounded half-up to the rupee per lot
and per observation day. Because rounding is monotonic, the calculator's maximum over rounded
daily values equals the rounded maximum.

Nothing here guesses: a missing or stale price or FX rate becomes a ``ValuationGap`` instead of
a value. Price coverage is checked against exchange sessions (weekdays minus the reviewed
exchange-holiday list), so a single missing quote is detected rather than bridged.
"""

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from ..decimal_context import fixed_decimal_context
from .foreign import PeakPriceObservation

ZERO = Decimal("0")
RUPEE = Decimal("1")

ENTITLED_ON_OR_BEFORE_EX_DATE = "on-or-before-ex-date"
ENTITLED_BEFORE_EX_DATE = "before-ex-date"
DIVIDEND_ENTITLEMENT_RULES = (ENTITLED_ON_OR_BEFORE_EX_DATE, ENTITLED_BEFORE_EX_DATE)


def rupees(value: Decimal) -> Decimal:
    return value.quantize(RUPEE, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class PricePoint:
    observed_on: date
    close: Decimal
    high: Decimal


@dataclass(frozen=True)
class FxRate:
    observed_on: date
    rate: Decimal


@dataclass(frozen=True)
class DividendEvent:
    ex_date: date
    pay_date: date
    per_share: Decimal


@dataclass(frozen=True)
class LotFact:
    lot_id: str
    security_id: str
    acquired_on: date
    quantity: Decimal
    cost_basis: Decimal


@dataclass(frozen=True)
class ValuationGap:
    code: str
    lot_id: str
    detail: str


@dataclass(frozen=True)
class ValuedLot:
    lot_id: str
    acquired_on: date
    initial_value: Decimal
    closing_value: Decimal
    gross_income: Decimal
    sale_proceeds: Decimal
    peak_observations: Tuple[PeakPriceObservation, ...]


@dataclass(frozen=True)
class LotAccountA2:
    peak_balance: Decimal
    closing_balance: Decimal
    gross_amount_paid_credited: Decimal


class FxTable:
    """FX lookup: the latest published rate on or before a date, within a bounded lookback."""

    def __init__(self, rates: Sequence[FxRate], max_lookback_days: int) -> None:
        if max_lookback_days < 0:
            raise ValueError("max_lookback_days must be non-negative")
        by_date: Dict[date, Decimal] = {}
        for item in rates:
            if item.rate <= 0:
                raise ValueError("FX rates must be positive")
            if item.observed_on in by_date and by_date[item.observed_on] != item.rate:
                raise ValueError("Conflicting FX rates on %s" % item.observed_on.isoformat())
            by_date[item.observed_on] = item.rate
        self._dates = sorted(by_date)
        self._rates = by_date
        self._lookback = timedelta(days=max_lookback_days)

    def rate_on(self, on: date) -> Optional[Decimal]:
        index = bisect_right(self._dates, on) - 1
        if index < 0:
            return None
        found = self._dates[index]
        if on - found > self._lookback:
            return None
        return self._rates[found]


def _missing_sessions(
    lot_id: str,
    points: Sequence[PricePoint],
    start: date,
    end: date,
    holidays: frozenset,
) -> List[ValuationGap]:
    """Every exchange session (weekday that is not a listed holiday) in [start, end] needs a price."""
    quoted = {point.observed_on for point in points}
    missing = []
    day = start
    while day <= end:
        if day.weekday() < 5 and day not in holidays and day not in quoted:
            missing.append(day)
        day += timedelta(days=1)
    if not missing:
        return []
    return [
        ValuationGap(
            "price-session-missing",
            lot_id,
            "%d session(s) without a price, first %s" % (len(missing), missing[0].isoformat()),
        )
    ]


def validate_dividends(events: Sequence[DividendEvent]) -> None:
    seen = set()
    for event in events:
        if event.pay_date < event.ex_date:
            raise ValueError("Dividend pay date precedes its ex-date (%s)" % event.ex_date.isoformat())
        if event.per_share <= 0:
            raise ValueError("Dividend per-share amount must be positive (%s)" % event.ex_date.isoformat())
        if event.ex_date in seen:
            raise ValueError("Duplicate dividend ex-date %s" % event.ex_date.isoformat())
        seen.add(event.ex_date)


@fixed_decimal_context
def value_lots(
    calendar_year: int,
    lots: Sequence[LotFact],
    prices: Mapping[str, Sequence[PricePoint]],
    dividends: Mapping[str, Sequence[DividendEvent]],
    fx: FxTable,
    dividend_entitlement: str,
    exchange_holidays: Sequence[date] = (),
) -> Tuple[Tuple[ValuedLot, ...], Tuple[ValuationGap, ...]]:
    """Value open lots held during ``calendar_year``.

    initial value  = cost basis x FX on the acquisition date
    daily value    = quantity x close (and x high) x FX on that day, for every exchange session the
                     lot was held during the calendar year; when 31 December is not a session, the
                     year-end value is also a peak candidate so the peak is never below closing
    closing value  = quantity x last close on or before 31 December x FX on 31 December
    gross income   = sum over dividends PAID in the year that the lot was entitled to (by the
                     approved ex-date rule) of quantity x per-share dividend x FX on the pay date
    Lots acquired after 31 December are outside the schedule and are skipped.
    """
    if dividend_entitlement not in DIVIDEND_ENTITLEMENT_RULES:
        raise ValueError("Unsupported dividend entitlement rule: %s" % dividend_entitlement)
    year_start, year_end = date(calendar_year, 1, 1), date(calendar_year, 12, 31)
    holidays = frozenset(exchange_holidays)
    valued: List[ValuedLot] = []
    gaps: List[ValuationGap] = []
    for lot in sorted(lots, key=lambda item: item.lot_id):
        if lot.acquired_on > year_end:
            continue
        if lot.quantity <= 0 or lot.cost_basis < 0:
            gaps.append(ValuationGap("lot-quantity-or-cost-invalid", lot.lot_id, ""))
            continue
        lot_gaps: List[ValuationGap] = []
        initial_rate = fx.rate_on(lot.acquired_on)
        if initial_rate is None:
            lot_gaps.append(
                ValuationGap("fx-rate-missing", lot.lot_id, lot.acquired_on.isoformat())
            )
        start = max(lot.acquired_on, year_start)
        series = sorted(
            (point for point in prices.get(lot.security_id, ()) if start <= point.observed_on <= year_end),
            key=lambda point: point.observed_on,
        )
        lot_gaps.extend(_missing_sessions(lot.lot_id, series, start, year_end, holidays))
        on_holiday = [point.observed_on for point in series if point.observed_on in holidays or point.observed_on.weekday() >= 5]
        if on_holiday:
            lot_gaps.append(ValuationGap(
                "price-on-closed-day", lot.lot_id,
                "%d quote(s) on a declared holiday or weekend, first %s" % (len(on_holiday), on_holiday[0].isoformat())))
        invalid = [point.observed_on for point in series if not (Decimal(0) < point.close <= point.high)]
        if invalid:
            lot_gaps.append(ValuationGap(
                "price-invalid", lot.lot_id,
                "%d quote(s) without 0 < close <= high, first %s" % (len(invalid), invalid[0].isoformat())))
        if not series:
            gaps.extend(lot_gaps or [ValuationGap("price-series-missing", lot.lot_id, "")])
            continue
        observations = []
        for point in series:
            rate = fx.rate_on(point.observed_on)
            if rate is None:
                lot_gaps.append(
                    ValuationGap("fx-rate-missing", lot.lot_id, point.observed_on.isoformat())
                )
                continue
            observations.append(
                PeakPriceObservation(
                    observed_on=point.observed_on,
                    closing_value=rupees(lot.quantity * point.close * rate),
                    intraday_high_value=rupees(lot.quantity * point.high * rate),
                )
            )
        closing_rate = fx.rate_on(year_end)
        if closing_rate is None:
            lot_gaps.append(ValuationGap("fx-rate-missing", lot.lot_id, year_end.isoformat()))
        gross = ZERO
        for event in dividends.get(lot.security_id, ()):
            if not year_start <= event.pay_date <= year_end:
                continue
            entitled = (
                lot.acquired_on <= event.ex_date
                if dividend_entitlement == ENTITLED_ON_OR_BEFORE_EX_DATE
                else lot.acquired_on < event.ex_date
            )
            if not entitled:
                continue
            pay_rate = fx.rate_on(event.pay_date)
            if pay_rate is None:
                lot_gaps.append(
                    ValuationGap("fx-rate-missing", lot.lot_id, event.pay_date.isoformat())
                )
                continue
            gross += lot.quantity * event.per_share * pay_rate
        if lot_gaps:
            gaps.extend(lot_gaps)
            continue
        closing_value = rupees(lot.quantity * series[-1].close * closing_rate)
        if series[-1].observed_on != year_end:
            # Year-end value (last close at 31 December FX) is also a candidate for the peak.
            observations.append(
                PeakPriceObservation(
                    observed_on=year_end,
                    closing_value=closing_value,
                    intraday_high_value=closing_value,
                )
            )
        valued.append(
            ValuedLot(
                lot_id=lot.lot_id,
                acquired_on=lot.acquired_on,
                initial_value=rupees(lot.cost_basis * initial_rate),
                closing_value=closing_value,
                gross_income=rupees(gross),
                sale_proceeds=ZERO,
                peak_observations=tuple(observations),
            )
        )
    return tuple(valued), tuple(gaps)


@fixed_decimal_context
def quantity_matches(quantities: Sequence[Decimal], stated: str) -> bool:
    """Sum quantities and compare at the stated value's precision (half-up), in the engine context."""
    target = Decimal(stated)
    total = sum(quantities, Decimal(0))
    return total.quantize(target, rounding=ROUND_HALF_UP) == target


@fixed_decimal_context
def lot_account_a2(lots: Sequence[ValuedLot], use_intraday_high: bool) -> LotAccountA2:
    """A2 values for a custodial account that holds only the valued lots (no cash).

    peak balance    = the highest day total of the lots' daily values
    closing balance = sum of lot closing values
    gross credited  = sum of lot gross income
    """
    if not lots:
        raise ValueError("A lot account needs at least one valued lot")
    totals: Dict[date, Decimal] = {}
    for lot in lots:
        for observation in lot.peak_observations:
            value = (
                observation.intraday_high_value if use_intraday_high else observation.closing_value
            )
            totals[observation.observed_on] = totals.get(observation.observed_on, ZERO) + value
    return LotAccountA2(
        peak_balance=max(totals.values()),
        closing_balance=sum((lot.closing_value for lot in lots), ZERO),
        gross_amount_paid_credited=sum((lot.gross_income for lot in lots), ZERO),
    )
