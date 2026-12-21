"""TDS/TCS/challan payment-state calculations."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Iterable, Mapping, Tuple


ZERO = Decimal("0")


@dataclass(frozen=True)
class Challan:
    bsr_code: str
    deposit_date: date
    serial_number: str
    amount: Decimal
    assessment_year: str
    status: str

    def __post_init__(self) -> None:
        if not self.bsr_code or not self.serial_number or not self.assessment_year:
            raise ValueError("Challan identity fields are required")
        if self.amount < 0:
            raise ValueError("Challan amount cannot be negative")

    @property
    def identity(self) -> Tuple[str, date, str]:
        return self.bsr_code, self.deposit_date, self.serial_number


@dataclass(frozen=True)
class ChallanClassification:
    advance_tax: Tuple[Challan, ...]
    self_assessment_tax: Tuple[Challan, ...]
    unconfirmed: Tuple[Challan, ...]
    advance_tax_total: Decimal
    self_assessment_tax_total: Decimal


def classify_challans(
    challans: Iterable[Challan],
    financial_year_start: int,
) -> ChallanClassification:
    values = tuple(challans)
    identities = [item.identity for item in values]
    if len(identities) != len(set(identities)):
        raise ValueError("Duplicate challan identity")
    fy_start = date(financial_year_start, 4, 1)
    fy_end = date(financial_year_start + 1, 3, 31)
    advance = []
    self_assessment = []
    unconfirmed = []
    for challan in values:
        if challan.status != "cin-confirmed":
            unconfirmed.append(challan)
        elif fy_start <= challan.deposit_date <= fy_end:
            advance.append(challan)
        else:
            self_assessment.append(challan)
    return ChallanClassification(
        advance_tax=tuple(sorted(advance, key=lambda item: item.identity)),
        self_assessment_tax=tuple(
            sorted(self_assessment, key=lambda item: item.identity)
        ),
        unconfirmed=tuple(sorted(unconfirmed, key=lambda item: item.identity)),
        advance_tax_total=sum((item.amount for item in advance), ZERO),
        self_assessment_tax_total=sum(
            (item.amount for item in self_assessment),
            ZERO,
        ),
    )

