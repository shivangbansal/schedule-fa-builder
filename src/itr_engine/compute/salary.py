"""Salary, perquisite, and HRA calculations."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Mapping

from ..decimal_context import fixed_decimal_context
from ..rules import RegimeRules


ZERO = Decimal("0")


def _sum(values: Mapping[str, Decimal]) -> Decimal:
    total = sum(values.values(), ZERO)
    if any(value < 0 for value in values.values()):
        raise ValueError("Salary components cannot be negative")
    return total


@dataclass(frozen=True)
class SalaryInput:
    section_17_1: Mapping[str, Decimal]
    section_17_2: Mapping[str, Decimal]
    section_17_3: Mapping[str, Decimal]
    exemptions: Mapping[str, Decimal]
    section_16_deductions: Mapping[str, Decimal]


@dataclass(frozen=True)
class SalaryResult:
    section_17_1: Decimal
    section_17_2: Decimal
    section_17_3: Decimal
    gross_salary: Decimal
    exemptions: Decimal
    net_salary: Decimal
    standard_deduction: Decimal
    other_section_16_deductions: Decimal
    taxable_salary: Decimal


@dataclass(frozen=True)
class HraPeriod:
    actual_hra: Decimal
    rent: Decimal
    salary: Decimal
    is_metro: bool

    def __post_init__(self) -> None:
        if min(self.actual_hra, self.rent, self.salary) < 0:
            raise ValueError("HRA period inputs cannot be negative")


@dataclass(frozen=True)
class HraResult:
    period_exemptions: tuple
    total_exemption: Decimal


@fixed_decimal_context
def compute_salary(value: SalaryInput, regime: RegimeRules) -> SalaryResult:
    section_17_1 = _sum(value.section_17_1)
    section_17_2 = _sum(value.section_17_2)
    section_17_3 = _sum(value.section_17_3)
    gross = section_17_1 + section_17_2 + section_17_3
    exemptions = _sum(value.exemptions)
    if exemptions > gross:
        raise ValueError("Salary exemptions cannot exceed gross salary")
    net_salary = gross - exemptions
    standard = min(regime.standard_deduction, net_salary)
    other_deductions = _sum(value.section_16_deductions)
    taxable = max(net_salary - standard - other_deductions, ZERO)
    return SalaryResult(
        section_17_1=section_17_1,
        section_17_2=section_17_2,
        section_17_3=section_17_3,
        gross_salary=gross,
        exemptions=exemptions,
        net_salary=net_salary,
        standard_deduction=standard,
        other_section_16_deductions=other_deductions,
        taxable_salary=taxable,
    )


@fixed_decimal_context
def compute_hra(
    actual_hra: Decimal,
    rent: Decimal,
    salary: Decimal,
    is_metro: bool,
    new_regime: bool,
) -> Decimal:
    return compute_hra_periods(
        (HraPeriod(actual_hra, rent, salary, is_metro),),
        new_regime,
    ).total_exemption


@fixed_decimal_context
def compute_hra_periods(
    periods,
    new_regime: bool,
) -> HraResult:
    values = []
    for period in periods:
        if not isinstance(period, HraPeriod):
            raise ValueError("periods must contain HraPeriod values")
        if new_regime:
            values.append(ZERO)
            continue
        rent_excess = max(
            period.rent - period.salary * Decimal("0.10"),
            ZERO,
        )
        salary_percentage = period.salary * (
            Decimal("0.50") if period.is_metro else Decimal("0.40")
        )
        values.append(
            min(period.actual_hra, rent_excess, salary_percentage)
        )
    return HraResult(
        period_exemptions=tuple(values),
        total_exemption=sum(values, ZERO),
    )
