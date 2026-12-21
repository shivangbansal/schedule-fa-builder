"""Other Sources income and five-period dividend timing."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Iterable, Mapping, Tuple

from ..decimal_context import fixed_decimal_context
from .capital_gains import timing_period


ZERO = Decimal("0")


@dataclass(frozen=True)
class OtherSourceEvent:
    event_id: str
    kind: str
    date: date
    gross_amount: Decimal
    withholding: Decimal = ZERO

    def __post_init__(self) -> None:
        if not self.event_id or not self.kind:
            raise ValueError("event_id and kind are required")
        if min(self.gross_amount, self.withholding) < 0:
            raise ValueError("Other Sources amounts cannot be negative")
        if self.withholding > self.gross_amount:
            raise ValueError("Withholding cannot exceed gross amount")


@dataclass(frozen=True)
class OtherSourcesResult:
    gross_by_kind: Mapping[str, Decimal]
    gross_total: Decimal
    withholding_total: Decimal
    dividend_periods: Tuple[Decimal, ...]


@fixed_decimal_context
def compute_other_sources(events: Iterable[OtherSourceEvent]) -> OtherSourcesResult:
    by_kind = {}
    periods = [ZERO, ZERO, ZERO, ZERO, ZERO]
    withholding = ZERO
    seen = set()
    for event in events:
        if event.event_id in seen:
            raise ValueError("Duplicate Other Sources event_id")
        seen.add(event.event_id)
        by_kind[event.kind] = by_kind.get(event.kind, ZERO) + event.gross_amount
        withholding += event.withholding
        if event.kind == "dividend":
            periods[timing_period(event.date)] += event.gross_amount
    return OtherSourcesResult(
        gross_by_kind=dict(sorted(by_kind.items())),
        gross_total=sum(by_kind.values(), ZERO),
        withholding_total=withholding,
        dividend_periods=tuple(periods),
    )
