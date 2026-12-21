"""Chapter VI-A deduction calculations."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Iterable, Mapping, Set, Tuple

from ..decimal_context import fixed_decimal_context

ZERO = Decimal("0")


@dataclass(frozen=True)
class DeductionClaim:
    section: str
    amount: Decimal

    def __post_init__(self) -> None:
        if self.amount < 0:
            raise ValueError("Deduction amount cannot be negative")
        if not self.section:
            raise ValueError("Deduction section is required")


@dataclass(frozen=True)
class DeductionResult:
    allowed: Mapping[str, Decimal]
    disallowed: Mapping[str, Decimal]
    allowed_total: Decimal


@fixed_decimal_context
def compute_via(
    claims: Iterable[DeductionClaim],
    limits: Mapping[str, Decimal],
    allowed_sections: Set[str],
) -> DeductionResult:
    claimed: Dict[str, Decimal] = {}
    for claim in claims:
        claimed[claim.section] = claimed.get(claim.section, ZERO) + claim.amount

    allowed: Dict[str, Decimal] = {}
    disallowed: Dict[str, Decimal] = {}
    for section in sorted(claimed):
        amount = claimed[section]
        if section not in allowed_sections:
            allowed[section] = ZERO
            disallowed[section] = amount
            continue
        limit = limits.get(section)
        permitted = amount if limit is None else min(amount, limit)
        allowed[section] = permitted
        disallowed[section] = amount - permitted
    return DeductionResult(
        allowed=allowed,
        disallowed=disallowed,
        allowed_total=sum(allowed.values(), ZERO),
    )
