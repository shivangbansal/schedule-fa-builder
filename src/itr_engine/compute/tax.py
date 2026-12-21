"""Part B tax calculation primitives."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, Optional, Tuple

from ..decimal_context import fixed_decimal_context
from ..rules import AssessmentYearRules, RegimeRules, Slab, SurchargeRules


ZERO = Decimal("0")


@dataclass(frozen=True)
class SpecialIncomeInput:
    category: str
    amount: Decimal
    sale_date: date

    def __post_init__(self) -> None:
        if self.category not in {"111A", "112A", "112-foreign"}:
            raise ValueError("Unsupported special-income category")
        if self.amount < 0:
            raise ValueError("Invalid special-rate income")
        if not isinstance(self.sale_date, date):
            raise ValueError("sale_date is required")


@dataclass(frozen=True)
class RatedSpecialIncome:
    category: str
    amount: Decimal
    taxable_amount: Decimal
    rate: Decimal
    sale_date: date
    surcharge_cap_eligible: bool

    def __post_init__(self) -> None:
        if (
            self.amount < 0
            or self.taxable_amount < 0
            or self.taxable_amount > self.amount
            or self.rate < 0
            or self.rate > 1
        ):
            raise ValueError("Invalid special-rate income")


def _transition_rate(value, sale_date: date, transition_date):
    if transition_date is not None and sale_date < transition_date:
        return value.pre_transition_rate
    return value.post_transition_rate


@fixed_decimal_context
def rate_special_incomes(
    values: Iterable[SpecialIncomeInput],
    rules: AssessmentYearRules,
    exemption_allocation_policy: Optional[str] = None,
) -> Tuple[RatedSpecialIncome, ...]:
    items = tuple(
        sorted(
            values,
            key=lambda item: (item.sale_date, item.category, item.amount),
        )
    )
    exemption_remaining = min(
        sum(
            (item.amount for item in items if item.category == "112A"),
            ZERO,
        ),
        rules.capital_gains.section_112a.annual_exemption,
    )
    sides = {
        (
            "pre"
            if rules.capital_gains.transition_date
            and item.sale_date < rules.capital_gains.transition_date
            else "post"
        )
        for item in items
        if item.category == "112A" and item.amount > 0
    }
    if len(sides) > 1 and exemption_remaining > 0:
        if exemption_allocation_policy not in {"pre-first", "post-first"}:
            raise ValueError(
                "112A exemption allocation policy is required across transition rates"
            )
        preferred = exemption_allocation_policy.split("-", 1)[0]
        items = tuple(
            sorted(
                items,
                key=lambda item: (
                    0
                    if item.category == "112A"
                    and (
                        (
                            rules.capital_gains.transition_date
                            and item.sale_date < rules.capital_gains.transition_date
                            and preferred == "pre"
                        )
                        or (
                            (
                                not rules.capital_gains.transition_date
                                or item.sale_date >= rules.capital_gains.transition_date
                            )
                            and preferred == "post"
                        )
                    )
                    else 1,
                    item.sale_date,
                    item.category,
                    item.amount,
                ),
            )
        )

    rated = []
    for item in items:
        taxable_amount = item.amount
        if item.category == "112A" and exemption_remaining:
            used = min(taxable_amount, exemption_remaining)
            taxable_amount -= used
            exemption_remaining -= used
        if item.category == "111A":
            rate = _transition_rate(
                rules.capital_gains.section_111a,
                item.sale_date,
                rules.capital_gains.transition_date,
            )
        elif item.category == "112A":
            rate = _transition_rate(
                rules.capital_gains.section_112a,
                item.sale_date,
                rules.capital_gains.transition_date,
            )
        else:
            rate = _transition_rate(
                rules.capital_gains.section_112_foreign,
                item.sale_date,
                rules.capital_gains.transition_date,
            )
        rated.append(
            RatedSpecialIncome(
                category=item.category,
                amount=item.amount,
                taxable_amount=taxable_amount,
                rate=rate,
                sale_date=item.sale_date,
                surcharge_cap_eligible=True,
            )
        )
    return tuple(rated)


@dataclass(frozen=True)
class TaxResult:
    normal_tax_before_rebate: Decimal
    rebate: Decimal
    normal_tax: Decimal
    special_tax: Decimal
    surcharge_normal: Decimal
    surcharge_special: Decimal
    surcharge_115bbe: Decimal
    cess: Decimal
    gross_tax: Decimal


def _slab_tax(income: Decimal, slabs: Tuple[Slab, ...]) -> Decimal:
    tax = ZERO
    for slab in slabs:
        if income <= slab.lower:
            break
        upper = income if slab.upper is None else min(income, slab.upper)
        taxable = max(upper - slab.lower, ZERO)
        tax += taxable * slab.rate
    return tax


def _surcharge_rate(
    total_income: Decimal,
    rules: SurchargeRules,
    regime_name: str,
) -> Decimal:
    bands = (
        rules.new_regime_bands
        if regime_name == "new"
        else rules.old_regime_bands
    )
    rate = ZERO
    for band in bands:
        if total_income > band.threshold:
            rate = band.rate
    return rate


def _active_surcharge_band(
    total_income: Decimal,
    rules: SurchargeRules,
    regime_name: str,
):
    bands = (
        rules.new_regime_bands
        if regime_name == "new"
        else rules.old_regime_bands
    )
    active = None
    for band in bands:
        if total_income > band.threshold:
            active = band
    return active


def _tax_at_threshold(
    threshold: Decimal,
    total_income: Decimal,
    normal_income: Decimal,
    specials: Tuple[RatedSpecialIncome, ...],
    regime: RegimeRules,
    surcharge_rules: SurchargeRules,
    regime_name: str,
) -> Decimal:
    reduction = max(total_income - threshold, ZERO)
    normal_at_threshold = max(normal_income - reduction, ZERO)
    reduction = max(reduction - normal_income, ZERO)
    threshold_specials = []
    for item in sorted(
        specials,
        key=lambda value: (value.category, value.sale_date, value.amount),
    ):
        reduction_for_item = min(reduction, item.amount)
        gross_amount = item.amount - reduction_for_item
        taxable = max(item.taxable_amount - reduction_for_item, ZERO)
        reduction -= reduction_for_item
        threshold_specials.append(
            RatedSpecialIncome(
                category=item.category,
                amount=gross_amount,
                taxable_amount=taxable,
                rate=item.rate,
                sale_date=item.sale_date,
                surcharge_cap_eligible=item.surcharge_cap_eligible,
            )
        )
    normal_tax = _slab_tax(normal_at_threshold, regime.slabs)
    special_tax = sum(
        (item.taxable_amount * item.rate for item in threshold_specials),
        ZERO,
    )
    lower_rate = _surcharge_rate(
        threshold,
        surcharge_rules,
        regime_name,
    )
    capped_tax = sum(
        (
            item.taxable_amount * item.rate
            for item in threshold_specials
            if item.surcharge_cap_eligible
        ),
        ZERO,
    )
    uncapped_tax = special_tax - capped_tax
    surcharge = (
        normal_tax * lower_rate
        + capped_tax * min(lower_rate, surcharge_rules.special_income_cap)
        + uncapped_tax * lower_rate
    )
    return normal_tax + special_tax + surcharge


@fixed_decimal_context
def compute_tax(
    normal_income: Decimal,
    special_incomes: Iterable[RatedSpecialIncome],
    total_income: Decimal,
    regime: RegimeRules,
    surcharge_rules: SurchargeRules,
    cess_rate: Decimal,
    regime_name: str,
    basic_exemption_order: Tuple[str, ...] = (),
) -> TaxResult:
    if min(normal_income, total_income, cess_rate) < 0:
        raise ValueError("Tax inputs cannot be negative")
    specials = tuple(special_incomes)
    zero_rate_uppers = [
        slab.upper
        for slab in regime.slabs
        if slab.rate == 0 and slab.upper is not None
    ]
    basic_exemption = max(zero_rate_uppers) if zero_rate_uppers else ZERO
    unused_basic_exemption = max(basic_exemption - normal_income, ZERO)
    if unused_basic_exemption and specials:
        if not basic_exemption_order:
            raise ValueError(
                "Special-income basic-exemption allocation order is required"
            )
        adjusted = []
        for category in basic_exemption_order:
            for item in specials:
                if item.category != category:
                    continue
                used = min(item.taxable_amount, unused_basic_exemption)
                unused_basic_exemption -= used
                adjusted.append(
                    RatedSpecialIncome(
                        category=item.category,
                        amount=item.amount,
                        taxable_amount=item.taxable_amount - used,
                        rate=item.rate,
                        sale_date=item.sale_date,
                        surcharge_cap_eligible=item.surcharge_cap_eligible,
                    )
                )
        adjusted_categories = {item.category for item in adjusted}
        adjusted.extend(
            item for item in specials if item.category not in adjusted_categories
        )
        specials = tuple(adjusted)
    normal_before_rebate = _slab_tax(normal_income, regime.slabs)
    if total_income <= regime.rebate_threshold:
        rebate = min(normal_before_rebate, regime.rebate_limit)
    elif regime.rebate_marginal_relief and not specials:
        excess = total_income - regime.rebate_threshold
        rebate = min(
            max(normal_before_rebate - excess, ZERO),
            regime.rebate_limit,
        )
    else:
        rebate = ZERO
    normal_tax = normal_before_rebate - rebate
    special_tax = sum(
        (item.taxable_amount * item.rate for item in specials),
        ZERO,
    )
    rate = _surcharge_rate(total_income, surcharge_rules, regime_name)
    surcharge_normal = normal_tax * rate
    capped_special_tax = sum(
        (
            item.taxable_amount * item.rate
            for item in specials
            if item.surcharge_cap_eligible
        ),
        ZERO,
    )
    uncapped_special_tax = special_tax - capped_special_tax
    surcharge_special = (
        capped_special_tax * min(rate, surcharge_rules.special_income_cap)
        + uncapped_special_tax * rate
    )
    active_band = _active_surcharge_band(
        total_income,
        surcharge_rules,
        regime_name,
    )
    provisional_surcharge = surcharge_normal + surcharge_special
    if active_band is not None and provisional_surcharge > 0:
        tax_at_threshold = _tax_at_threshold(
            active_band.threshold,
            total_income,
            normal_income,
            specials,
            regime,
            surcharge_rules,
            regime_name,
        )
        allowed_tax_and_surcharge = (
            tax_at_threshold + (total_income - active_band.threshold)
        )
        allowed_surcharge = max(
            allowed_tax_and_surcharge - (normal_tax + special_tax),
            ZERO,
        )
        if allowed_surcharge < provisional_surcharge:
            normal_share = (
                surcharge_normal / provisional_surcharge
                if provisional_surcharge
                else ZERO
            )
            surcharge_normal = allowed_surcharge * normal_share
            surcharge_special = allowed_surcharge - surcharge_normal
    cess = (normal_tax + special_tax + surcharge_normal + surcharge_special) * cess_rate
    gross = normal_tax + special_tax + surcharge_normal + surcharge_special + cess
    return TaxResult(
        normal_tax_before_rebate=normal_before_rebate,
        rebate=rebate,
        normal_tax=normal_tax,
        special_tax=special_tax,
        surcharge_normal=surcharge_normal,
        surcharge_special=surcharge_special,
        surcharge_115bbe=ZERO,
        cess=cess,
        gross_tax=gross,
    )
