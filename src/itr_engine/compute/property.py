"""House Property classification and calculation."""

from dataclasses import dataclass
from decimal import Decimal

from ..decimal_context import fixed_decimal_context

ZERO = Decimal("0")


@dataclass(frozen=True)
class PropertyFacts:
    is_building_or_appurtenant_land: bool
    ownership_share: Decimal
    annual_rent: Decimal
    municipal_tax: Decimal
    interest_on_borrowed_capital: Decimal

    def __post_init__(self) -> None:
        if self.ownership_share < 0 or self.ownership_share > 1:
            raise ValueError("ownership_share must be between zero and one")
        if min(self.annual_rent, self.municipal_tax, self.interest_on_borrowed_capital) < 0:
            raise ValueError("Property amounts cannot be negative")


@dataclass(frozen=True)
class HousePropertyResult:
    schedule_applicable: bool
    net_annual_value: Decimal
    standard_deduction: Decimal
    interest_deduction: Decimal
    income: Decimal


@dataclass(frozen=True)
class HousePropertySetoff:
    current_year_setoff: Decimal
    carried_forward_loss: Decimal


@fixed_decimal_context
def compute_house_property(facts: PropertyFacts) -> HousePropertyResult:
    if not facts.is_building_or_appurtenant_land:
        return HousePropertyResult(False, ZERO, ZERO, ZERO, ZERO)
    gross_share = facts.annual_rent * facts.ownership_share
    municipal_share = min(
        facts.municipal_tax * facts.ownership_share,
        gross_share,
    )
    net_annual_value = max(gross_share - municipal_share, ZERO)
    standard = net_annual_value * Decimal("0.30")
    interest = facts.interest_on_borrowed_capital * facts.ownership_share
    return HousePropertyResult(
        schedule_applicable=True,
        net_annual_value=net_annual_value,
        standard_deduction=standard,
        interest_deduction=interest,
        income=net_annual_value - standard - interest,
    )


@fixed_decimal_context
def apply_house_property_setoff(
    income: Decimal,
    regime_name: str,
) -> HousePropertySetoff:
    if regime_name not in {"old", "new"}:
        raise ValueError("regime_name must be old or new")
    if income >= 0:
        return HousePropertySetoff(income, ZERO)
    loss = -income
    if regime_name == "new":
        return HousePropertySetoff(ZERO, loss)
    allowed_loss = min(loss, Decimal("200000"))
    return HousePropertySetoff(-allowed_loss, loss - allowed_loss)
