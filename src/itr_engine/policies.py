"""Explicit, versioned human/legal policy decisions."""

from dataclasses import dataclass
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Tuple, Union

import yaml

from .models import Blocker, BlockerSeverity


class DecisionStatus(str, Enum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"


@dataclass(frozen=True)
class PolicyDecision:
    decision_id: str
    status: DecisionStatus
    value: str
    rationale: str
    approver: str = ""
    approved_at: Optional[date] = None
    ay_scope: Tuple[str, ...] = ()
    evidence_refs: Tuple[str, ...] = ()
    alternatives: Tuple[str, ...] = ()
    review_trigger: str = ""

    def __post_init__(self) -> None:
        for field_name in ("decision_id", "value", "rationale"):
            value = getattr(self, field_name)
            if not value or not value.strip():
                raise ValueError("%s is required" % field_name)
        if not isinstance(self.status, DecisionStatus):
            raise ValueError("status must be a DecisionStatus")
        if self.status == DecisionStatus.APPROVED:
            if (
                not self.approver
                or self.approved_at is None
                or not self.ay_scope
                or not self.evidence_refs
                or not self.alternatives
                or not self.review_trigger
            ):
                raise ValueError(
                    "Approved policy requires approver/date/scope/evidence/"
                    "alternatives/review trigger"
                )
        object.__setattr__(self, "ay_scope", tuple(sorted(self.ay_scope)))
        object.__setattr__(self, "evidence_refs", tuple(sorted(self.evidence_refs)))
        object.__setattr__(self, "alternatives", tuple(sorted(self.alternatives)))


@dataclass(frozen=True)
class PolicySet:
    version: str
    decisions: Tuple[PolicyDecision, ...]

    def __post_init__(self) -> None:
        if not self.version or not self.version.strip():
            raise ValueError("Policy version is required")
        ids = [item.decision_id for item in self.decisions]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate policy decision_id")
        object.__setattr__(
            self,
            "decisions",
            tuple(sorted(self.decisions, key=lambda item: item.decision_id)),
        )

    def require_approved(self, decision_id: str, assessment_year: str) -> str:
        for decision in self.decisions:
            if decision.decision_id == decision_id:
                if decision.status != DecisionStatus.APPROVED:
                    raise ValueError("Policy decision is not approved: %s" % decision_id)
                if assessment_year not in decision.ay_scope:
                    raise ValueError(
                        "Policy decision is not approved for AY %s: %s"
                        % (assessment_year, decision_id)
                    )
                return decision.value
        raise ValueError("Unknown policy decision: %s" % decision_id)

    def approval_blockers(self, ay: str) -> Tuple[Blocker, ...]:
        return tuple(
            Blocker(
                blocker_id="policy:%s" % decision.decision_id,
                ay=ay,
                section="Policy",
                severity=BlockerSeverity.BLOCKING,
                requirement="Approved policy decision: %s" % decision.decision_id,
                reason="Decision status is %s" % decision.status.value,
            )
            for decision in self.decisions
            if decision.status != DecisionStatus.APPROVED
            or ay not in decision.ay_scope
        )


def load_policy_set(source: Union[Path, Mapping[str, Any]]) -> PolicySet:
    if isinstance(source, Path):
        with source.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    else:
        data = source
    if not isinstance(data, Mapping):
        raise ValueError("Policy set must be a mapping")
    decisions_data = data.get("decisions", [])
    if not isinstance(decisions_data, Sequence):
        raise ValueError("decisions must be a sequence")
    decisions = []
    for item in decisions_data:
        if not isinstance(item, Mapping):
            raise ValueError("Each decision must be a mapping")
        decisions.append(
            PolicyDecision(
                decision_id=str(item.get("decision_id", "")),
                status=DecisionStatus(str(item.get("status", ""))),
                value=str(item.get("value", "")),
                rationale=str(item.get("rationale", "")),
                approver=str(item.get("approver", "")),
                approved_at=(
                    None
                    if not item.get("approved_at")
                    else date.fromisoformat(str(item.get("approved_at")))
                ),
                ay_scope=tuple(str(value) for value in item.get("ay_scope", [])),
                evidence_refs=tuple(
                    str(value) for value in item.get("evidence_refs", [])
                ),
                alternatives=tuple(
                    str(value) for value in item.get("alternatives", [])
                ),
                review_trigger=str(item.get("review_trigger", "")),
            )
        )
    return PolicySet(version=str(data.get("version", "")), decisions=tuple(decisions))
