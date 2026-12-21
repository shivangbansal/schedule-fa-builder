"""ITR form eligibility."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ActivityFacts:
    intraday_count: int
    fno_count: int
    other_business_income_present: bool = False

    def __post_init__(self) -> None:
        if self.intraday_count < 0 or self.fno_count < 0:
            raise ValueError("Activity counts cannot be negative")


def applicable_itr_form(facts: ActivityFacts) -> str:
    if facts.intraday_count or facts.fno_count or facts.other_business_income_present:
        return "ITR-3"
    return "ITR-2"

