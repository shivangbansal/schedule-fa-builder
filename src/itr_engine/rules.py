"""Typed, validated assessment-year rule releases."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

import yaml


class RuleValidationError(ValueError):
    pass


def _decimal(value: Any, field_name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except Exception as error:
        raise RuleValidationError("%s must be decimal-compatible" % field_name) from error
    if not result.is_finite():
        raise RuleValidationError("%s must be finite" % field_name)
    return result


@dataclass(frozen=True)
class Authority:
    version: str
    source: str


@dataclass(frozen=True)
class Authorities:
    computation_law: Authority
    form: Authority
    schema: Authority
    validation: Authority


@dataclass(frozen=True)
class Slab:
    lower: Decimal
    upper: Optional[Decimal]
    rate: Decimal


@dataclass(frozen=True)
class RegimeRules:
    standard_deduction: Decimal
    rebate_threshold: Decimal
    rebate_limit: Decimal
    rebate_marginal_relief: bool
    slabs: Tuple[Slab, ...]


@dataclass(frozen=True)
class RateTransition:
    pre_transition_rate: Decimal
    post_transition_rate: Decimal


@dataclass(frozen=True)
class Section112A(RateTransition):
    annual_exemption: Decimal


@dataclass(frozen=True)
class Section112Foreign(RateTransition):
    holding_months: int


@dataclass(frozen=True)
class CapitalGainsRules:
    transition_date: Optional[date]
    section_111a: RateTransition
    section_112a: Section112A
    section_112_foreign: Section112Foreign


@dataclass(frozen=True)
class SurchargeBand:
    threshold: Decimal
    rate: Decimal


@dataclass(frozen=True)
class SurchargeRules:
    old_regime_bands: Tuple[SurchargeBand, ...]
    new_regime_bands: Tuple[SurchargeBand, ...]
    special_income_cap: Decimal


@dataclass(frozen=True)
class AdvanceTaxInstallment:
    due: str
    target: Decimal
    months: int
    tolerance: Optional[Decimal] = None


@dataclass(frozen=True)
class AdvanceTaxRules:
    threshold: Decimal
    installments: Tuple[AdvanceTaxInstallment, ...]
    income_periods: Tuple[str, ...]
    proviso_categories: Tuple[str, ...]


@dataclass(frozen=True)
class AssessmentYearRules:
    assessment_year: str
    financial_year: str
    schedule_fa_calendar_year: int
    authorities: Authorities
    new_regime: RegimeRules
    old_regime: RegimeRules
    capital_gains: CapitalGainsRules
    surcharge: SurchargeRules
    cess_rate: Decimal
    schedule_al_threshold: Decimal
    advance_tax: AdvanceTaxRules
    special_basic_exemption_order: Tuple[str, ...]


def _authority(value: Mapping[str, Any], field_name: str) -> Authority:
    version = str(value.get("version", "")).strip()
    source = str(value.get("source", "")).strip()
    if not version or not source:
        raise RuleValidationError("%s requires version and source" % field_name)
    return Authority(version=version, source=source)


def _slabs(values: Sequence[Mapping[str, Any]], field_name: str) -> Tuple[Slab, ...]:
    if not values:
        raise RuleValidationError("%s requires at least one slab" % field_name)
    result = []
    previous_upper = None
    for index, value in enumerate(values):
        lower = _decimal(value.get("lower"), "%s.lower" % field_name)
        raw_upper = value.get("upper")
        upper = None if raw_upper is None else _decimal(raw_upper, "%s.upper" % field_name)
        rate = _decimal(value.get("rate"), "%s.rate" % field_name)
        if rate < 0 or rate > 1:
            raise RuleValidationError("%s rate must be between zero and one" % field_name)
        if index == 0 and lower != 0:
            raise RuleValidationError("%s must start at zero" % field_name)
        if index > 0 and lower != previous_upper:
            raise RuleValidationError("%s slabs must be contiguous" % field_name)
        if upper is not None and upper <= lower:
            raise RuleValidationError("%s upper must exceed lower" % field_name)
        if previous_upper is None and index > 0:
            raise RuleValidationError("%s cannot contain slabs after an open-ended slab" % field_name)
        result.append(Slab(lower=lower, upper=upper, rate=rate))
        previous_upper = upper
    if result[-1].upper is not None:
        raise RuleValidationError("%s must end with an open-ended slab" % field_name)
    return tuple(result)


def _regime(value: Mapping[str, Any], field_name: str) -> RegimeRules:
    return RegimeRules(
        standard_deduction=_decimal(value.get("standard_deduction"), field_name),
        rebate_threshold=_decimal(value.get("rebate_threshold"), field_name),
        rebate_limit=_decimal(value.get("rebate_limit"), field_name),
        rebate_marginal_relief=bool(value.get("rebate_marginal_relief", False)),
        slabs=_slabs(value.get("slabs", []), "%s.slabs" % field_name),
    )


def _rate_transition(value: Mapping[str, Any], field_name: str) -> RateTransition:
    return RateTransition(
        pre_transition_rate=_decimal(value.get("pre_transition_rate"), field_name),
        post_transition_rate=_decimal(value.get("post_transition_rate"), field_name),
    )


def _bands(values: Sequence[Mapping[str, Any]], field_name: str) -> Tuple[SurchargeBand, ...]:
    result = tuple(
        SurchargeBand(
            threshold=_decimal(value.get("threshold"), field_name),
            rate=_decimal(value.get("rate"), field_name),
        )
        for value in values
    )
    if tuple(sorted(result, key=lambda item: item.threshold)) != result:
        raise RuleValidationError("%s must be sorted by threshold" % field_name)
    return result


def _load_mapping(source: Union[Path, Mapping[str, Any]]) -> Mapping[str, Any]:
    if isinstance(source, Path):
        with source.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    else:
        data = source
    if not isinstance(data, Mapping):
        raise RuleValidationError("Rule release must be a mapping")
    return data


def load_ay_rules(source: Union[Path, Mapping[str, Any]]) -> AssessmentYearRules:
    data = _load_mapping(source)
    authorities_data = data.get("authorities", {})
    if not isinstance(authorities_data, Mapping):
        raise RuleValidationError("authorities must be a mapping")
    authorities = Authorities(
        computation_law=_authority(
            authorities_data.get("computation_law", {}),
            "authorities.computation_law",
        ),
        form=_authority(authorities_data.get("form", {}), "authorities.form"),
        schema=_authority(authorities_data.get("schema", {}), "authorities.schema"),
        validation=_authority(
            authorities_data.get("validation", {}),
            "authorities.validation",
        ),
    )

    capital = data.get("capital_gains", {})
    transition_raw = capital.get("transition_date")
    transition_date = (
        None if transition_raw in (None, "") else date.fromisoformat(str(transition_raw))
    )
    section_112a_data = capital.get("section_112a", {})
    section_112_foreign_data = capital.get("section_112_foreign", {})

    surcharge_data = data.get("surcharge", {})
    fallback_bands = surcharge_data.get("bands", [])
    advance_data = data.get("advance_tax", {})
    installments = tuple(
        AdvanceTaxInstallment(
            due=str(item["due"]),
            target=_decimal(item["target"], "advance_tax.target"),
            months=int(item["months"]),
            tolerance=(
                None
                if item.get("tolerance") is None
                else _decimal(item.get("tolerance"), "advance_tax.tolerance")
            ),
        )
        for item in advance_data.get("installments", [])
    )
    if not installments:
        raise RuleValidationError("advance_tax.installments is required")

    return AssessmentYearRules(
        assessment_year=str(data.get("assessment_year", "")),
        financial_year=str(data.get("financial_year", "")),
        schedule_fa_calendar_year=int(data.get("schedule_fa_calendar_year")),
        authorities=authorities,
        new_regime=_regime(data.get("new_regime", {}), "new_regime"),
        old_regime=_regime(data.get("old_regime", {}), "old_regime"),
        capital_gains=CapitalGainsRules(
            transition_date=transition_date,
            section_111a=_rate_transition(
                capital.get("section_111a", {}),
                "capital_gains.section_111a",
            ),
            section_112a=Section112A(
                pre_transition_rate=_decimal(
                    section_112a_data.get("pre_transition_rate"),
                    "capital_gains.section_112a",
                ),
                post_transition_rate=_decimal(
                    section_112a_data.get("post_transition_rate"),
                    "capital_gains.section_112a",
                ),
                annual_exemption=_decimal(
                    section_112a_data.get("annual_exemption"),
                    "capital_gains.section_112a",
                ),
            ),
            section_112_foreign=Section112Foreign(
                pre_transition_rate=_decimal(
                    section_112_foreign_data.get("pre_transition_rate"),
                    "capital_gains.section_112_foreign",
                ),
                post_transition_rate=_decimal(
                    section_112_foreign_data.get("post_transition_rate"),
                    "capital_gains.section_112_foreign",
                ),
                holding_months=int(section_112_foreign_data.get("holding_months")),
            ),
        ),
        surcharge=SurchargeRules(
            old_regime_bands=_bands(
                surcharge_data.get("old_regime_bands", fallback_bands),
                "surcharge.old_regime_bands",
            ),
            new_regime_bands=_bands(
                surcharge_data.get("new_regime_bands", fallback_bands),
                "surcharge.new_regime_bands",
            ),
            special_income_cap=_decimal(
                surcharge_data.get("special_income_cap"),
                "surcharge.special_income_cap",
            ),
        ),
        cess_rate=_decimal(data.get("cess_rate"), "cess_rate"),
        schedule_al_threshold=_decimal(
            data.get("schedule_al_threshold"),
            "schedule_al_threshold",
        ),
        advance_tax=AdvanceTaxRules(
            threshold=_decimal(advance_data.get("threshold"), "advance_tax.threshold"),
            installments=installments,
            income_periods=tuple(
                str(item) for item in advance_data.get("income_periods", [])
            ),
            proviso_categories=tuple(
                sorted(
                    str(item)
                    for item in advance_data.get("proviso_categories", [])
                )
            ),
        ),
        special_basic_exemption_order=tuple(
            str(item)
            for item in data.get("special_basic_exemption_order", [])
        ),
    )
