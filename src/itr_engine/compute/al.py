"""Schedule AL applicability and proportionate cost/liability."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Tuple

from ..decimal_context import fixed_decimal_context

ZERO = Decimal("0")


@dataclass(frozen=True)
class AssetLiability:
    asset_id: str
    category: str
    total_cost: Decimal
    ownership_share: Decimal
    related_liability: Decimal

    def __post_init__(self) -> None:
        if not self.asset_id or not self.category:
            raise ValueError("asset_id and category are required")
        if min(self.total_cost, self.related_liability) < 0:
            raise ValueError("Asset cost/liability cannot be negative")
        if self.ownership_share < 0 or self.ownership_share > 1:
            raise ValueError("ownership_share must be between zero and one")


@dataclass(frozen=True)
class ScheduleALRow:
    asset_id: str
    category: str
    cost: Decimal
    related_liability: Decimal


@dataclass(frozen=True)
class ScheduleALResult:
    applicable: bool
    rows: Tuple[ScheduleALRow, ...]
    asset_cost: Decimal
    related_liability: Decimal


@fixed_decimal_context
def compute_schedule_al(
    total_income: Decimal,
    threshold: Decimal,
    assets: Iterable[AssetLiability],
) -> ScheduleALResult:
    if min(total_income, threshold) < 0:
        raise ValueError("Schedule AL inputs cannot be negative")
    applicable = total_income > threshold
    if not applicable:
        return ScheduleALResult(False, tuple(), ZERO, ZERO)
    rows = []
    seen = set()
    for asset in assets:
        if asset.asset_id in seen:
            raise ValueError("Duplicate Schedule AL asset_id")
        seen.add(asset.asset_id)
        rows.append(
            ScheduleALRow(
                asset_id=asset.asset_id,
                category=asset.category,
                cost=asset.total_cost * asset.ownership_share,
                related_liability=asset.related_liability * asset.ownership_share,
            )
        )
    ordered = tuple(sorted(rows, key=lambda item: item.asset_id))
    return ScheduleALResult(
        applicable=True,
        rows=ordered,
        asset_cost=sum((item.cost for item in ordered), ZERO),
        related_liability=sum(
            (item.related_liability for item in ordered),
            ZERO,
        ),
    )
