"""Typed, provenance-bound manual inputs for facts without reliable parsers."""

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import AbstractSet, Tuple


@dataclass(frozen=True)
class ManualForeignTaxInput:
    source_id: str
    evidence_id: str
    source_locator: str
    country_code: str
    income_component: str
    gross_income_inr: Decimal
    actual_foreign_tax_inr: Decimal
    treaty_rate: Decimal
    income_article: str
    relief_article: str
    reviewed_by: str
    reviewed_at: str

    def __post_init__(self) -> None:
        for field_name in (
            "source_id",
            "evidence_id",
            "source_locator",
            "country_code",
            "income_component",
            "income_article",
            "relief_article",
            "reviewed_by",
            "reviewed_at",
        ):
            if not getattr(self, field_name).strip():
                raise ValueError("%s is required" % field_name)
        if self.income_component not in {"dividend", "interest", "other"}:
            raise ValueError("Unsupported manual foreign-income component")
        for field_name in ("gross_income_inr", "actual_foreign_tax_inr"):
            value = getattr(self, field_name)
            if not value.is_finite() or value < 0:
                raise ValueError("%s must be a non-negative finite Decimal" % field_name)
        if (
            not self.treaty_rate.is_finite()
            or self.treaty_rate < 0
            or self.treaty_rate > 1
        ):
            raise ValueError("treaty_rate must be between zero and one")


def _decimal(value, field_name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ValueError("Invalid decimal field: %s" % field_name) from error
    return result


def load_manual_foreign_tax_inputs(
    path: Path,
    assessment_year: str,
) -> Tuple[ManualForeignTaxInput, ...]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("version") != "foreign-tax-manual-input-v1":
        raise ValueError("Unsupported manual foreign-tax input version")
    if data.get("assessment_year") != assessment_year:
        raise ValueError("Manual foreign-tax input assessment year mismatch")
    entries = tuple(
        ManualForeignTaxInput(
            source_id=str(item["source_id"]),
            evidence_id=str(item["evidence_id"]),
            source_locator=str(item["source_locator"]),
            country_code=str(item["country_code"]),
            income_component=str(item["income_component"]),
            gross_income_inr=_decimal(
                item["gross_income_inr"],
                "gross_income_inr",
            ),
            actual_foreign_tax_inr=_decimal(
                item["actual_foreign_tax_inr"],
                "actual_foreign_tax_inr",
            ),
            treaty_rate=_decimal(item["treaty_rate"], "treaty_rate"),
            income_article=str(item["income_article"]),
            relief_article=str(item["relief_article"]),
            reviewed_by=str(item["reviewed_by"]),
            reviewed_at=str(item["reviewed_at"]),
        )
        for item in data.get("entries", [])
    )
    if not entries:
        raise ValueError("Manual foreign-tax input has no entries")
    source_ids = {item.source_id for item in entries}
    if len(source_ids) != len(entries):
        raise ValueError("Duplicate manual foreign-tax source_id")
    return tuple(sorted(entries, key=lambda item: item.source_id))


def unverifiable_evidence_source_ids(
    entries: Tuple[ManualForeignTaxInput, ...],
    known_evidence_ids: AbstractSet[str],
) -> Tuple[str, ...]:
    """Return source_ids whose evidence_id is absent from the active evidence table.

    A manual input is only as trustworthy as the evidence it cites; this refuses to
    let a typo'd or stale evidence_id silently pass provenance checks.
    """
    return tuple(
        sorted(
            entry.source_id
            for entry in entries
            if entry.evidence_id not in known_evidence_ids
        )
    )
