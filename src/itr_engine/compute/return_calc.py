"""Part B-TI, Part B-TTI, regime comparison, and payment waterfall."""

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Mapping, Optional, Sequence, Tuple

from ..decimal_context import fixed_decimal_context
from ..rules import AssessmentYearRules
from .interest import (
    AdvanceTaxPayment,
    QualifyingIncomeTax,
    SelfAssessmentPayment,
    compute_234b,
    compute_234c,
)
from .foreign import (
    ForeignSourceTaxLine,
    FsiTrResult,
    Form67State,
    Form67Workflow,
    TreatyArticles,
    calculate_fsi_tr,
)
from .eligibility import ActivityFacts, applicable_itr_form
from .capital_gains import timing_period
from .losses import (
    CapitalBucketLossResult,
    GainBucket,
    apply_capital_loss_buckets,
)
from .property import apply_house_property_setoff
from .tax import (
    RatedSpecialIncome,
    SpecialIncomeInput,
    TaxResult,
    compute_tax,
    rate_special_incomes,
)


ZERO = Decimal("0")
TEN = Decimal("10")


def _round_ten(value: Decimal) -> Decimal:
    return (value / TEN).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * TEN


def round_section_288a(value: Decimal) -> Decimal:
    if value < 0:
        raise ValueError("Total income cannot be negative")
    return _round_ten(value)


def round_section_288b(value: Decimal) -> Decimal:
    return _round_ten(value)


@dataclass(frozen=True)
class DatedNormalQualifyingIncome:
    category: str
    accrual_date: date
    amount: Decimal
    source_id: Optional[str] = None

    def __post_init__(self) -> None:
        if self.category not in {"dividend", "winnings-2-24-ix", "first-pgbp"}:
            raise ValueError("Unsupported 234C qualifying normal-income category")
        if self.amount < 0:
            raise ValueError("Qualifying income amount cannot be negative")
        if self.source_id is not None and not self.source_id.strip():
            raise ValueError("Qualifying income source_id cannot be blank")


@dataclass(frozen=True)
class IncludedForeignIncome:
    source_id: str
    income_head: str
    gross_income: Decimal

    def __post_init__(self) -> None:
        if not self.source_id.strip():
            raise ValueError("Included foreign income source_id is required")
        if not self.income_head.strip():
            raise ValueError("Included foreign income head is required")
        if self.gross_income < ZERO:
            raise ValueError("Included foreign income cannot be negative")


@dataclass(frozen=True)
class ForeignTaxSourceFact:
    source_id: str
    country_code: str
    income_head: str
    income_component: str
    gross_income: Decimal
    actual_foreign_tax: Decimal
    treaty_capped_tax: Decimal
    articles: TreatyArticles

    def __post_init__(self) -> None:
        for field_name in (
            "source_id",
            "country_code",
            "income_head",
            "income_component",
        ):
            if not getattr(self, field_name).strip():
                raise ValueError("%s is required" % field_name)
        if self.income_component not in {
            "dividend",
            "dividend-annual",
            "interest",
            "other",
        }:
            raise ValueError("Unsupported foreign income component")
        for field_name in (
            "gross_income",
            "actual_foreign_tax",
            "treaty_capped_tax",
        ):
            if getattr(self, field_name) < ZERO:
                raise ValueError("%s cannot be negative" % field_name)


@dataclass(frozen=True)
class FinalizedCapitalGains:
    loss_result: CapitalBucketLossResult
    sale_dates: Tuple[Tuple[str, date], ...]
    timing_dates: Tuple[Tuple[str, int, date], ...]
    stcl_allocation_policy: str
    timing_allocation_policy: str
    bucket_allocation_order: Tuple[str, ...]

    def __post_init__(self) -> None:
        bucket_ids = {item.bucket_id for item in self.loss_result.buckets}
        timing_date_map = {
            (bucket_id, period): value
            for bucket_id, period, value in self.timing_dates
        }
        bucket_by_id = {
            item.bucket_id: item for item in self.loss_result.buckets
        }
        for bucket_id, sale_date in self.sale_dates:
            if bucket_id not in bucket_by_id:
                raise ValueError("Sale date references an unknown gain bucket")
            nonzero = [
                index
                for index, amount in enumerate(
                    bucket_by_id[bucket_id].timing_after_setoff
                )
                if amount > 0
            ]
            if len(nonzero) != 1:
                raise ValueError(
                    "A single sale date is only valid for a one-period gain bucket"
                )
            timing_date_map[(bucket_id, nonzero[0])] = sale_date
        for bucket in self.loss_result.buckets:
            for period, amount in enumerate(bucket.timing_after_setoff):
                if amount <= 0:
                    continue
                value = timing_date_map.get((bucket.bucket_id, period))
                if value is None:
                    raise ValueError(
                        "Every non-zero post-setoff timing bucket requires a sale date"
                    )
                if timing_period(value) != period:
                    raise ValueError(
                        "Capital-gain timing date does not match its period"
                    )
        object.__setattr__(self, "sale_dates", tuple(sorted(self.sale_dates)))
        object.__setattr__(
            self,
            "timing_dates",
            tuple(
                sorted(
                    (
                        bucket_id,
                        period,
                        value,
                    )
                    for (bucket_id, period), value in timing_date_map.items()
                )
            ),
        )

    @property
    def special_inputs(self) -> Tuple[SpecialIncomeInput, ...]:
        dates = {
            (bucket_id, period): value
            for bucket_id, period, value in self.timing_dates
        }
        values = []
        for item in self.loss_result.buckets:
            for period, amount in enumerate(item.timing_after_setoff):
                if amount > 0:
                    values.append(
                        SpecialIncomeInput(
                            category=item.rate_category,
                            amount=amount,
                            sale_date=dates[(item.bucket_id, period)],
                        )
                    )
        return tuple(values)


@fixed_decimal_context
def finalize_capital_gains(
    buckets: Tuple[GainBucket, ...],
    sale_dates: Tuple[Tuple[str, date], ...],
    current_stcl: Decimal,
    current_ltcl: Decimal,
    brought_stcl: Decimal,
    brought_ltcl: Decimal,
    stcl_allocation_policy: str,
    timing_allocation_policy: str,
    bucket_allocation_order: Tuple[str, ...],
    timing_dates: Tuple[Tuple[str, int, date], ...] = (),
) -> FinalizedCapitalGains:
    if any(
        value > 0
        for value in (
            current_stcl,
            current_ltcl,
            brought_stcl,
            brought_ltcl,
        )
    ):
        raise ValueError(
            "Filing calculation requires dated capital-loss buckets; "
            "aggregate loss magnitudes are analysis-only"
        )
    return FinalizedCapitalGains(
        loss_result=apply_capital_loss_buckets(
            buckets=buckets,
            current_stcl=current_stcl,
            current_ltcl=current_ltcl,
            brought_stcl=brought_stcl,
            brought_ltcl=brought_ltcl,
            stcl_allocation_policy=stcl_allocation_policy,
            timing_allocation_policy=timing_allocation_policy,
            bucket_allocation_order=bucket_allocation_order,
        ),
        sale_dates=sale_dates,
        timing_dates=timing_dates,
        stcl_allocation_policy=stcl_allocation_policy,
        timing_allocation_policy=timing_allocation_policy,
        bucket_allocation_order=bucket_allocation_order,
    )


@dataclass(frozen=True)
class ReturnComputationInput:
    salary_income: Decimal
    house_property_income: Decimal
    other_sources_income: Decimal
    normal_capital_gain_income: Decimal
    finalized_capital_gains: FinalizedCapitalGains
    dated_normal_qualifying_income: Tuple[DatedNormalQualifyingIncome, ...]
    chapter_via_deductions: Decimal
    foreign_tax_result: FsiTrResult
    residential_status: str
    schedule_fa_complete: bool
    form67_workflow: Form67Workflow
    activity_facts: ActivityFacts
    selected_itr_form: str
    tds_tcs: Decimal
    advance_tax_payments: Tuple[AdvanceTaxPayment, ...]
    self_assessment_payments: Tuple[SelfAssessmentPayment, ...]
    filing_date: date
    interest_234a: Decimal
    fee_234f: Decimal
    included_foreign_incomes: Tuple[IncludedForeignIncome, ...] = ()
    other_sources_interest_income: Decimal = ZERO
    other_sources_other_income: Decimal = ZERO

    def __post_init__(self) -> None:
        non_negative = (
            self.salary_income,
            self.other_sources_income,
            self.normal_capital_gain_income,
            self.chapter_via_deductions,
            self.tds_tcs,
            self.interest_234a,
            self.fee_234f,
            self.other_sources_interest_income,
            self.other_sources_other_income,
        )
        if any(value < 0 for value in non_negative):
            raise ValueError("Return input contains a negative non-negative field")
        if sum(
            (item.amount for item in self.dated_normal_qualifying_income),
            ZERO,
        ) > self.other_sources_income:
            raise ValueError(
                "Dated qualifying normal income exceeds Other Sources income"
            )
        dividend_income = sum(
            (
                item.amount
                for item in self.dated_normal_qualifying_income
                if item.category == "dividend"
            ),
            ZERO,
        )
        dated_other_income = sum(
            (
                item.amount
                for item in self.dated_normal_qualifying_income
                if item.category != "dividend"
            ),
            ZERO,
        )
        if dated_other_income > self.other_sources_other_income:
            raise ValueError(
                "Dated non-dividend income exceeds Other Sources other income"
            )
        if (
            dividend_income
            + self.other_sources_interest_income
            + self.other_sources_other_income
            != self.other_sources_income
        ):
            raise ValueError(
                "Other Sources breakdown does not match total income"
            )
        if self.foreign_tax_result.lines:
            if self.residential_status != "ROR":
                raise ValueError("Foreign tax credit requires ROR status")
            if not self.schedule_fa_complete:
                raise ValueError("Foreign tax credit requires complete Schedule FA")
            if self.form67_workflow.state not in {
                Form67State.FILED,
                Form67State.ACKNOWLEDGED,
            }:
                raise ValueError(
                    "Filing-grade foreign tax credit requires filed Form 67 workflow state"
                )
        foreign_tax_sources = {
            line.source_id: (line.income_head, line.gross_income)
            for line in self.foreign_tax_result.lines
        }
        if len(foreign_tax_sources) != len(self.foreign_tax_result.lines):
            raise ValueError("Duplicate foreign tax source_id")
        included_sources = {
            item.source_id: (item.income_head, item.gross_income)
            for item in self.included_foreign_incomes
        }
        if len(included_sources) != len(self.included_foreign_incomes):
            raise ValueError("Duplicate included foreign income source_id")
        missing_sources = sorted(set(foreign_tax_sources) - set(included_sources))
        if missing_sources:
            raise ValueError(
                "Foreign tax source is not bridged to included income: %s"
                % ",".join(missing_sources)
            )
        for source_id, tax_values in foreign_tax_sources.items():
            if included_sources[source_id] != tax_values:
                raise ValueError(
                    "Foreign tax source bridge does not match: %s" % source_id
                )
        required_form = applicable_itr_form(self.activity_facts)
        if self.selected_itr_form != required_form:
            raise ValueError(
                "Selected ITR form %s is incompatible with activity facts; required %s"
                % (self.selected_itr_form, required_form)
            )


@dataclass(frozen=True)
class ReturnComputationResult:
    regime_name: str
    gross_total_income: Decimal
    deductions: Decimal
    total_income: Decimal
    normal_income: Decimal
    special_income: Decimal
    house_property_income: Decimal
    house_property_carryforward: Decimal
    capital_gain_buckets: CapitalBucketLossResult
    tax: TaxResult
    gross_tax: Decimal
    foreign_tax_credit: Decimal
    net_tax_liability: Decimal
    assessed_tax_for_interest: Decimal
    interest_234a: Decimal
    interest_234b: Decimal
    interest_234c: Decimal
    fee_234f: Decimal
    interest_and_fee: Decimal
    total_tax_paid: Decimal
    balance_before_rounding: Decimal
    balance_payable: Decimal
    refund: Decimal


def _validate_included_foreign_income_heads(
    value: ReturnComputationInput,
) -> None:
    included_by_head = {}
    for item in value.included_foreign_incomes:
        included_by_head[item.income_head] = (
            included_by_head.get(item.income_head, ZERO) + item.gross_income
        )
    included_capital_gains = value.normal_capital_gain_income + sum(
        (
            item.amount
            for item in value.finalized_capital_gains.special_inputs
        ),
        ZERO,
    )
    return_income_by_head = {
        "salary": value.salary_income,
        "house-property": max(value.house_property_income, ZERO),
        "capital-gains": included_capital_gains,
        "other-sources": value.other_sources_income,
    }
    unsupported_heads = sorted(
        set(included_by_head) - set(return_income_by_head)
    )
    if unsupported_heads:
        raise ValueError(
            "Unsupported foreign income head: %s"
            % ",".join(unsupported_heads)
        )
    for income_head, included_amount in included_by_head.items():
        if included_amount > return_income_by_head[income_head]:
            raise ValueError(
                "Included foreign income exceeds return income head: %s"
                % income_head
            )


@dataclass(frozen=True)
class RegimeComparison:
    old: ReturnComputationResult
    new: ReturnComputationResult
    preferred_regime: str


@dataclass(frozen=True)
class _BaseResult:
    gross_total_income: Decimal
    deductions: Decimal
    total_income: Decimal
    normal_income: Decimal
    special_income: Decimal
    house_property_income: Decimal
    house_property_carryforward: Decimal
    rated_special_incomes: Tuple[RatedSpecialIncome, ...]
    tax: TaxResult
    gross_tax: Decimal
    foreign_tax_credit: Decimal
    net_tax_liability: Decimal


def _base_result(
    value: ReturnComputationInput,
    rules: AssessmentYearRules,
    regime_name: str,
    policies: Optional[Mapping[str, str]] = None,
    special_inputs_override: Optional[Tuple[SpecialIncomeInput, ...]] = None,
) -> _BaseResult:
    policies = policies or {}
    rated_special_incomes = rate_special_incomes(
        (
            value.finalized_capital_gains.special_inputs
            if special_inputs_override is None
            else special_inputs_override
        ),
        rules,
        exemption_allocation_policy=policies.get(
            "112a-exemption-allocation"
        ),
    )
    special_income = sum((item.amount for item in rated_special_incomes), ZERO)
    house_property = apply_house_property_setoff(
        value.house_property_income,
        regime_name,
    )
    normal_before_deductions = (
        value.salary_income
        + house_property.current_year_setoff
        + value.other_sources_income
        + value.normal_capital_gain_income
    )
    gross_total = normal_before_deductions + special_income
    deductions = min(
        value.chapter_via_deductions,
        max(normal_before_deductions, ZERO),
    )
    total_income = round_section_288a(
        max(normal_before_deductions - deductions, ZERO) + special_income
    )
    normal_income = max(total_income - special_income, ZERO)
    regime = rules.new_regime if regime_name == "new" else rules.old_regime
    tax = compute_tax(
        normal_income=normal_income,
        special_incomes=rated_special_incomes,
        total_income=total_income,
        regime=regime,
        surcharge_rules=rules.surcharge,
        cess_rate=rules.cess_rate,
        regime_name=regime_name,
        basic_exemption_order=rules.special_basic_exemption_order,
    )
    gross_tax = tax.gross_tax
    ftc = min(value.foreign_tax_result.total_eligible_credit, gross_tax)
    return _BaseResult(
        gross_total_income=gross_total,
        deductions=deductions,
        total_income=total_income,
        normal_income=normal_income,
        special_income=special_income,
        house_property_income=house_property.current_year_setoff,
        house_property_carryforward=house_property.carried_forward_loss,
        rated_special_incomes=rated_special_incomes,
        tax=tax,
        gross_tax=gross_tax,
        foreign_tax_credit=ftc,
        net_tax_liability=gross_tax - ftc,
    )


def _remove_foreign_source(
    value: ReturnComputationInput,
    source: ForeignTaxSourceFact,
) -> ReturnComputationInput:
    if source.income_head != "other-sources":
        raise ValueError(
            "Derived Indian tax currently supports only Other Sources"
        )
    if source.income_component == "dividend":
        source_events = tuple(
            item
            for item in value.dated_normal_qualifying_income
            if item.source_id == source.source_id
        )
        if sum((item.amount for item in source_events), ZERO) != source.gross_income:
            raise ValueError(
                "Foreign dividend events do not match source gross income: %s"
                % source.source_id
            )
        remaining_events = tuple(
            item
            for item in value.dated_normal_qualifying_income
            if item.source_id != source.source_id
        )
        return replace(
            value,
            other_sources_income=value.other_sources_income
            - source.gross_income,
            dated_normal_qualifying_income=remaining_events,
        )
    if source.income_component == "dividend-annual":
        remaining = source.gross_income
        adjusted_events = []
        for event in sorted(
            value.dated_normal_qualifying_income,
            key=lambda item: (
                item.accrual_date,
                item.source_id or "",
                item.amount,
            ),
        ):
            if event.category != "dividend" or remaining == ZERO:
                adjusted_events.append(event)
                continue
            removed = min(event.amount, remaining)
            remaining -= removed
            if event.amount > removed:
                adjusted_events.append(
                    replace(event, amount=event.amount - removed)
                )
        if remaining != ZERO:
            raise ValueError(
                "Annual foreign dividend exceeds included dividend income: %s"
                % source.source_id
            )
        return replace(
            value,
            other_sources_income=value.other_sources_income
            - source.gross_income,
            dated_normal_qualifying_income=tuple(adjusted_events),
        )
    if source.income_component == "interest":
        return replace(
            value,
            other_sources_income=value.other_sources_income
            - source.gross_income,
            other_sources_interest_income=value.other_sources_interest_income
            - source.gross_income,
        )
    return replace(
        value,
        other_sources_income=value.other_sources_income - source.gross_income,
        other_sources_other_income=value.other_sources_other_income
        - source.gross_income,
    )


@fixed_decimal_context
def derive_fsi_tr_from_compute_graph(
    value: ReturnComputationInput,
    source_facts: Sequence[ForeignTaxSourceFact],
    rules: AssessmentYearRules,
    regime_name: str,
    policies: Optional[Mapping[str, str]] = None,
) -> FsiTrResult:
    included = {
        item.source_id: (item.income_head, item.gross_income)
        for item in value.included_foreign_incomes
    }
    if len(included) != len(value.included_foreign_incomes):
        raise ValueError("Duplicate included foreign income source_id")
    full_tax = _base_result(value, rules, regime_name, policies).gross_tax
    lines = []
    seen = set()
    for source in sorted(source_facts, key=lambda item: item.source_id):
        if source.source_id in seen:
            raise ValueError("Duplicate foreign tax source_id")
        seen.add(source.source_id)
        if included.get(source.source_id) != (
            source.income_head,
            source.gross_income,
        ):
            raise ValueError(
                "Foreign tax source is not bridged to included income: %s"
                % source.source_id
            )
        without_source = _remove_foreign_source(value, source)
        tax_without_source = _base_result(
            without_source,
            rules,
            regime_name,
            policies,
        ).gross_tax
        lines.append(
            ForeignSourceTaxLine(
                source_id=source.source_id,
                country_code=source.country_code,
                income_head=source.income_head,
                gross_income=source.gross_income,
                actual_foreign_tax=source.actual_foreign_tax,
                treaty_capped_tax=source.treaty_capped_tax,
                indian_tax_attributable=max(
                    full_tax - tax_without_source,
                    ZERO,
                ),
                articles=source.articles,
            )
        )
    return calculate_fsi_tr(tuple(lines))


def _qualifying_taxes(
    value: ReturnComputationInput,
    rules: AssessmentYearRules,
    regime_name: str,
    policies: Optional[Mapping[str, str]] = None,
) -> Tuple[QualifyingIncomeTax, ...]:
    normal_events = tuple(
        sorted(
            value.dated_normal_qualifying_income,
            key=lambda item: (item.accrual_date, item.category, item.amount),
        )
    )
    special_events = tuple(
        sorted(
            value.finalized_capital_gains.special_inputs,
            key=lambda item: (item.sale_date, item.category, item.amount),
        )
    )
    stripped = replace(
        value,
        other_sources_income=value.other_sources_income
        - sum((item.amount for item in normal_events), ZERO),
        dated_normal_qualifying_income=tuple(),
        other_sources_other_income=value.other_sources_other_income
        - sum(
            (
                item.amount
                for item in normal_events
                if item.category != "dividend"
            ),
            ZERO,
        ),
    )
    previous_tax = _base_result(
        stripped,
        rules,
        regime_name,
        policies,
        tuple(),
    ).net_tax_liability
    working_other_sources = stripped.other_sources_income
    working_other_income = stripped.other_sources_other_income
    working_normal_events: Tuple[DatedNormalQualifyingIncome, ...] = tuple()
    working_specials: Tuple[SpecialIncomeInput, ...] = tuple()
    events = [
        ("normal", item.accrual_date, item.category, item)
        for item in normal_events
    ] + [
        ("special", item.sale_date, "capital-gain", item)
        for item in special_events
    ]
    results = []
    for event_type, accrual_date, category, event in sorted(
        events,
        key=lambda item: (item[1], item[0], item[2]),
    ):
        if event_type == "normal":
            working_other_sources += event.amount
            working_normal_events = working_normal_events + (event,)
            if event.category != "dividend":
                working_other_income += event.amount
        else:
            working_specials = working_specials + (event,)
        working = replace(
            stripped,
            other_sources_income=working_other_sources,
            dated_normal_qualifying_income=working_normal_events,
            other_sources_other_income=working_other_income,
        )
        current_tax = _base_result(
            working,
            rules,
            regime_name,
            policies,
            working_specials,
        ).net_tax_liability
        results.append(
            QualifyingIncomeTax(
                category=category,
                accrual_date=accrual_date,
                attributable_tax=max(current_tax - previous_tax, ZERO),
            )
        )
        previous_tax = current_tax
    return tuple(results)


@fixed_decimal_context
def compute_return(
    value: ReturnComputationInput,
    rules: AssessmentYearRules,
    regime_name: str,
    policies: Optional[Mapping[str, str]] = None,
) -> ReturnComputationResult:
    if regime_name not in {"old", "new"}:
        raise ValueError("regime_name must be old or new")
    _validate_included_foreign_income_heads(value)
    base = _base_result(value, rules, regime_name, policies)
    assessed_tax = max(base.net_tax_liability - value.tds_tcs, ZERO)
    advance_tax = sum(
        (payment.amount for payment in value.advance_tax_payments),
        ZERO,
    )
    self_assessment_tax = sum(
        (payment.amount for payment in value.self_assessment_payments),
        ZERO,
    )
    interest_234b = compute_234b(
        assessed_tax=assessed_tax,
        advance_tax=advance_tax,
        self_assessment_payments=value.self_assessment_payments,
        assessment_year_start=int(rules.assessment_year.split("-", 1)[0]),
        filing_date=value.filing_date,
    ).interest
    interest_234c = compute_234c(
        assessed_tax=assessed_tax,
        payments=value.advance_tax_payments,
        qualifying_income_taxes=_qualifying_taxes(
            value,
            rules,
            regime_name,
            policies,
        ),
        financial_year_start=int(rules.financial_year.split("-", 1)[0]),
        rules=rules.advance_tax,
    ).total_interest
    interest_and_fee = (
        value.interest_234a + interest_234b + interest_234c + value.fee_234f
    )
    paid = value.tds_tcs + advance_tax + self_assessment_tax
    balance = base.net_tax_liability + interest_and_fee - paid
    rounded_balance = round_section_288b(balance)
    return ReturnComputationResult(
        regime_name=regime_name,
        gross_total_income=base.gross_total_income,
        deductions=base.deductions,
        total_income=base.total_income,
        normal_income=base.normal_income,
        special_income=base.special_income,
        house_property_income=base.house_property_income,
        house_property_carryforward=base.house_property_carryforward,
        capital_gain_buckets=value.finalized_capital_gains.loss_result,
        tax=base.tax,
        gross_tax=base.gross_tax,
        foreign_tax_credit=base.foreign_tax_credit,
        net_tax_liability=base.net_tax_liability,
        assessed_tax_for_interest=assessed_tax,
        interest_234a=value.interest_234a,
        interest_234b=interest_234b,
        interest_234c=interest_234c,
        fee_234f=value.fee_234f,
        interest_and_fee=interest_and_fee,
        total_tax_paid=paid,
        balance_before_rounding=balance,
        balance_payable=max(rounded_balance, ZERO),
        refund=max(-rounded_balance, ZERO),
    )


@fixed_decimal_context
def compare_regimes(
    old_value: ReturnComputationInput,
    new_value: ReturnComputationInput,
    rules: AssessmentYearRules,
    policies: Optional[Mapping[str, str]] = None,
) -> RegimeComparison:
    old = compute_return(old_value, rules, "old", policies)
    new = compute_return(new_value, rules, "new", policies)
    old_outflow = old.balance_payable - old.refund
    new_outflow = new.balance_payable - new.refund
    preferred = "new" if new_outflow <= old_outflow else "old"
    return RegimeComparison(old=old, new=new, preferred_regime=preferred)
