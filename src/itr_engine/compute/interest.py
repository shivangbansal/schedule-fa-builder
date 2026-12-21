"""Sections 234B/234C event-aware primitives."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN
from typing import Iterable, Tuple

from ..decimal_context import fixed_decimal_context
from ..rules import AdvanceTaxRules


ZERO = Decimal("0")
@dataclass(frozen=True)
class AdvanceTaxPayment:
    date: date
    amount: Decimal

    def __post_init__(self) -> None:
        if self.amount < 0:
            raise ValueError("Payment cannot be negative")


@dataclass(frozen=True)
class QualifyingIncomeTax:
    category: str
    accrual_date: date
    attributable_tax: Decimal

    def __post_init__(self) -> None:
        if not self.category:
            raise ValueError("Income category is required")
        if self.attributable_tax < 0:
            raise ValueError("Attributable tax cannot be negative")


@dataclass(frozen=True)
class InstallmentInterest:
    due_date: date
    target: Decimal
    base_tax: Decimal
    required_tax: Decimal
    paid_tax: Decimal
    shortfall: Decimal
    interest_base: Decimal
    months: int
    interest: Decimal


@dataclass(frozen=True)
class Interest234CResult:
    installments: Tuple[InstallmentInterest, ...]
    total_interest: Decimal


@dataclass(frozen=True)
class SelfAssessmentPayment:
    date: date
    amount: Decimal

    def __post_init__(self) -> None:
        if self.amount < 0:
            raise ValueError("Payment cannot be negative")


@dataclass(frozen=True)
class Interest234BSegment:
    start_date: date
    end_date: date
    base_tax: Decimal
    months: int
    interest: Decimal


@dataclass(frozen=True)
class Interest234BResult:
    segments: Tuple[Interest234BSegment, ...]
    interest: Decimal
    remaining_tax: Decimal


def _whole_rupee(value: Decimal) -> Decimal:
    return value.quantize(Decimal("1"), rounding=ROUND_DOWN)


def _round_down_hundred(value: Decimal) -> Decimal:
    return (value // Decimal("100")) * Decimal("100")


def _months_inclusive(start: date, end: date) -> int:
    if end < start:
        return 0
    return (end.year - start.year) * 12 + end.month - start.month + 1


@fixed_decimal_context
def compute_234b(
    assessed_tax: Decimal,
    advance_tax: Decimal,
    self_assessment_payments: Iterable[SelfAssessmentPayment],
    assessment_year_start: int,
    filing_date: date,
) -> Interest234BResult:
    if min(assessed_tax, advance_tax) < 0:
        raise ValueError("234B inputs cannot be negative")
    start = date(assessment_year_start, 4, 1)
    if filing_date < start:
        raise ValueError("filing_date cannot precede the assessment year")
    if assessed_tax < Decimal("10000") or advance_tax >= assessed_tax * Decimal("0.90"):
        return Interest234BResult(tuple(), ZERO, max(assessed_tax - advance_tax, ZERO))

    remaining = max(assessed_tax - advance_tax, ZERO)
    current_start = start
    segments = []
    payments = tuple(sorted(self_assessment_payments, key=lambda item: item.date))
    for payment in payments:
        if payment.date < start or payment.date > filing_date:
            raise ValueError("Self-assessment payment date is outside the 234B period")
        if remaining > 0 and payment.date >= current_start:
            months = _months_inclusive(current_start, payment.date)
            interest_base = _round_down_hundred(remaining)
            interest = _whole_rupee(
                interest_base * Decimal("0.01") * Decimal(months)
            )
            segments.append(
                Interest234BSegment(
                    start_date=current_start,
                    end_date=payment.date,
                    base_tax=interest_base,
                    months=months,
                    interest=interest,
                )
            )
        remaining = max(remaining - payment.amount, ZERO)
        current_start = payment.date + timedelta(days=1)

    if remaining > 0 and current_start <= filing_date:
        months = _months_inclusive(current_start, filing_date)
        interest_base = _round_down_hundred(remaining)
        interest = _whole_rupee(
            interest_base * Decimal("0.01") * Decimal(months)
        )
        segments.append(
            Interest234BSegment(
                start_date=current_start,
                end_date=filing_date,
                base_tax=interest_base,
                months=months,
                interest=interest,
            )
        )
    return Interest234BResult(
        segments=tuple(segments),
        interest=sum((segment.interest for segment in segments), ZERO),
        remaining_tax=remaining,
    )


@fixed_decimal_context
def compute_234c(
    assessed_tax: Decimal,
    payments: Iterable[AdvanceTaxPayment],
    qualifying_income_taxes: Iterable[QualifyingIncomeTax],
    financial_year_start: int,
    rules: AdvanceTaxRules,
) -> Interest234CResult:
    if assessed_tax < 0:
        raise ValueError("assessed_tax cannot be negative")
    payments_tuple = tuple(payments)
    qualifying = tuple(qualifying_income_taxes)
    unsupported = sorted(
        {
            item.category
            for item in qualifying
            if item.category not in rules.proviso_categories
        }
    )
    if unsupported:
        raise ValueError(
            "Income category is not eligible for 234C proviso: %s"
            % ",".join(unsupported)
        )
    if assessed_tax < rules.threshold:
        return Interest234CResult(installments=tuple(), total_interest=ZERO)

    results = []
    for installment in rules.installments:
        month, day = (int(part) for part in installment.due.split("-"))
        year = financial_year_start if month >= 4 else financial_year_start + 1
        due_date = date(year, month, day)
        unaccrued_eligible_tax = sum(
            (
                item.attributable_tax
                for item in qualifying
                if item.accrual_date > due_date
            ),
            ZERO,
        )
        base_tax = max(assessed_tax - unaccrued_eligible_tax, ZERO)
        required = _whole_rupee(base_tax * installment.target)
        paid = sum(
            (payment.amount for payment in payments_tuple if payment.date <= due_date),
            ZERO,
        )
        if installment.tolerance is not None:
            tolerance_amount = _whole_rupee(base_tax * installment.tolerance)
            shortfall = ZERO if paid >= tolerance_amount else max(required - paid, ZERO)
        else:
            shortfall = max(required - paid, ZERO)
        interest_base = _round_down_hundred(shortfall)
        interest = _whole_rupee(
            interest_base * Decimal("0.01") * Decimal(installment.months)
        )
        results.append(
            InstallmentInterest(
                due_date=due_date,
                target=installment.target,
                base_tax=base_tax,
                required_tax=required,
                paid_tax=paid,
                shortfall=shortfall,
                interest_base=interest_base,
                months=installment.months,
                interest=interest,
            )
        )

    march_31 = date(financial_year_start + 1, 3, 31)
    late_tax = sum(
        (
            item.attributable_tax
            for item in qualifying
            if item.accrual_date > results[-1].due_date
        ),
        ZERO,
    )
    paid_by_march_31 = sum(
        (
            payment.amount
            for payment in payments_tuple
            if payment.date <= march_31
        ),
        ZERO,
    )
    base_before_late_tax = max(assessed_tax - late_tax, ZERO)
    late_tax_paid = max(paid_by_march_31 - base_before_late_tax, ZERO)
    uncovered_late_tax = max(late_tax - late_tax_paid, ZERO)
    if uncovered_late_tax > 0 or late_tax > 0:
        last = results[-1]
        combined_shortfall = last.shortfall + uncovered_late_tax
        combined_interest_base = _round_down_hundred(combined_shortfall)
        combined_interest = _whole_rupee(
            combined_interest_base
            * Decimal("0.01")
            * Decimal(last.months)
        )
        results[-1] = InstallmentInterest(
            due_date=last.due_date,
            target=last.target,
            base_tax=last.base_tax + late_tax,
            required_tax=last.required_tax + late_tax,
            paid_tax=paid_by_march_31,
            shortfall=combined_shortfall,
            interest_base=combined_interest_base,
            months=last.months,
            interest=combined_interest,
        )

    return Interest234CResult(
        installments=tuple(results),
        total_interest=sum((item.interest for item in results), ZERO),
    )
