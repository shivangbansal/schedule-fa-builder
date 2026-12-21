"""Core immutable domain models."""

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Optional, Tuple


def _required(value: str, field_name: str) -> None:
    if not value or not value.strip():
        raise ValueError("%s is required" % field_name)


class BlockerSeverity(str, Enum):
    WARNING = "warning"
    BLOCKING = "blocking"


class ReconciliationStatus(str, Enum):
    OPEN = "open"
    MATCHED = "matched"
    RESOLVED_BY_EVIDENCE = "resolved-by-evidence"
    RESOLVED_BY_POLICY = "resolved-by-policy"


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        if not self.amount.is_finite():
            raise ValueError("Money amount must be finite")
        _required(self.currency, "currency")
        object.__setattr__(self, "currency", self.currency.upper())


@dataclass(frozen=True)
class EvidenceRef:
    evidence_id: str
    content_sha256: str
    locator: str

    def __post_init__(self) -> None:
        _required(self.evidence_id, "evidence_id")
        _required(self.locator, "locator")
        if len(self.content_sha256) != 64:
            raise ValueError("content_sha256 must be a SHA-256 hex digest")
        int(self.content_sha256, 16)


@dataclass(frozen=True)
class Provenance:
    source: EvidenceRef
    parser_id: str
    parser_version: str
    normalization_rule: str
    normalization_version: str
    tax_rule_id: Optional[str] = None
    tax_rule_version: Optional[str] = None
    rounding_rule: Optional[str] = None
    policy_decision_id: Optional[str] = None

    def __post_init__(self) -> None:
        for field_name in (
            "parser_id",
            "parser_version",
            "normalization_rule",
            "normalization_version",
        ):
            _required(getattr(self, field_name), field_name)


@dataclass(frozen=True)
class Blocker:
    blocker_id: str
    ay: str
    section: str
    severity: BlockerSeverity
    requirement: str
    reason: str
    resolution_kind: str = "human-review"

    def __post_init__(self) -> None:
        for field_name in ("blocker_id", "ay", "section", "requirement", "reason"):
            _required(getattr(self, field_name), field_name)
        if self.resolution_kind not in {
            "human-decision",
            "human-review",
            "manual-data-entry",
            "new-parser",
            "new-source-evidence",
            "policy-approval",
        }:
            raise ValueError("Unsupported blocker resolution_kind")

    @property
    def is_blocking(self) -> bool:
        return self.severity == BlockerSeverity.BLOCKING


@dataclass(frozen=True)
class ReconciliationItem:
    reconciliation_id: str
    fact_type: str
    assertion_ids: Tuple[str, ...]
    status: ReconciliationStatus
    resolution: Optional[str] = None

    def __post_init__(self) -> None:
        _required(self.reconciliation_id, "reconciliation_id")
        _required(self.fact_type, "fact_type")
        if len(self.assertion_ids) < 2:
            raise ValueError("A reconciliation item requires at least two assertions")
        for assertion_id in self.assertion_ids:
            _required(assertion_id, "assertion_id")
        object.__setattr__(self, "assertion_ids", tuple(sorted(self.assertion_ids)))
        if self.status in (
            ReconciliationStatus.RESOLVED_BY_EVIDENCE,
            ReconciliationStatus.RESOLVED_BY_POLICY,
        ):
            _required(self.resolution or "", "resolution")
