"""Source reconciliation and cross-schedule invariant primitives."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Optional, Tuple

from .intake import Accessibility, EvidenceManifest
from .models import Blocker, BlockerSeverity


@dataclass(frozen=True)
class Assertion:
    assertion_id: str
    value: Decimal
    source_class: str

    def __post_init__(self) -> None:
        if not self.assertion_id or not self.source_class:
            raise ValueError("assertion_id and source_class are required")
        if not self.value.is_finite():
            raise ValueError("Assertion value must be finite")


@dataclass(frozen=True)
class ReconciliationResult:
    fact_type: str
    assertion_ids: Tuple[str, ...]
    status: str
    delta: Decimal
    selected_assertion_id: Optional[str] = None
    policy_decision_id: Optional[str] = None


class InvariantError(ValueError):
    pass


def reconcile_assertions(
    fact_type: str,
    assertions: Iterable[Assertion],
) -> ReconciliationResult:
    values = tuple(assertions)
    if len(values) < 2:
        raise ValueError("At least two assertions are required")
    assertion_ids = tuple(sorted(item.assertion_id for item in values))
    distinct = {item.value for item in values}
    delta = max(distinct) - min(distinct)
    delta = Decimal("0") if delta == 0 else delta.normalize()
    return ReconciliationResult(
        fact_type=fact_type,
        assertion_ids=assertion_ids,
        status="matched" if len(distinct) == 1 else "open",
        delta=delta,
    )


def build_accessibility_blockers(
    manifest: EvidenceManifest,
    ay: str,
) -> Tuple[Blocker, ...]:
    blockers = []
    seen = set()
    for item in manifest.files:
        if item.accessibility == Accessibility.READABLE:
            continue
        if item.evidence_id in seen:
            continue
        seen.add(item.evidence_id)
        code = item.blocker_code or item.accessibility.value
        blockers.append(
            Blocker(
                blocker_id="access:%s:%s" % (code, item.evidence_id),
                ay=ay,
                section="Intake",
                severity=BlockerSeverity.BLOCKING,
                requirement="Readable evidence: %s" % item.evidence_id,
                reason="Evidence accessibility is %s" % item.accessibility.value,
            )
        )
    return tuple(sorted(blockers, key=lambda item: item.blocker_id))


def validate_equal(
    invariant_id: str,
    left: Decimal,
    right: Decimal,
    tolerance: Decimal = Decimal("0"),
) -> None:
    if not invariant_id:
        raise ValueError("invariant_id is required")
    if tolerance < 0:
        raise ValueError("tolerance cannot be negative")
    difference = abs(left - right)
    if difference > tolerance:
        raise InvariantError(
            "%s failed: left=%s right=%s difference=%s tolerance=%s"
            % (invariant_id, left, right, difference, tolerance)
        )
