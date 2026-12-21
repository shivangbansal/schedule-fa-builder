"""Canonical normalized evidence/event ledger."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Optional, Sequence, Tuple, Union

from .canonical import canonical_json_bytes
from .models import Blocker, BlockerSeverity, Provenance


class EventStatus(str, Enum):
    VERIFIED = "verified"
    RECONCILED = "reconciled"
    NEEDS_REVIEW = "needs-review"
    BLOCKED = "blocked"


def _sorted_unique_provenance(provenance: Sequence[Provenance]) -> Tuple[Provenance, ...]:
    if not provenance:
        raise ValueError("At least one provenance link is required")
    if len(set(provenance)) != len(provenance):
        raise ValueError("Duplicate provenance links are not allowed")
    return tuple(
        sorted(
            provenance,
            key=lambda item: (
                item.source.evidence_id,
                item.source.locator,
                item.parser_id,
                item.parser_version,
                item.normalization_rule,
                item.normalization_version,
            ),
        )
    )


def _require_finite_decimal(value: Optional[Decimal], field_name: str) -> None:
    if value is not None and not value.is_finite():
        raise ValueError("%s must be finite" % field_name)


def _require_text_field(value: Optional[str], field_name: str) -> None:
    if not value or not str(value).strip():
        raise ValueError("%s is required" % field_name)


@dataclass(frozen=True)
class NormalizedEvent:
    event_id: str
    event_type: str
    event_date: date
    reporting_period: str
    institution: str
    income_asset_type: str
    currency: str
    gross_amount: Optional[Decimal]
    cost_basis: Optional[Decimal]
    transfer_expense: Optional[Decimal]
    tax_withheld: Optional[Decimal]
    quantity: Optional[Decimal]
    security_id: Optional[str]
    lot_id: Optional[str]
    exchange_rate: Optional[Decimal]
    exchange_rate_date: Optional[date]
    holding_period_days: Optional[int]
    indian_tax_classification: str
    status: EventStatus
    provenance: Tuple[Provenance, ...]

    def __post_init__(self) -> None:
        for field_name in (
            "event_id",
            "event_type",
            "reporting_period",
            "institution",
            "income_asset_type",
            "currency",
            "indian_tax_classification",
        ):
            _require_text_field(getattr(self, field_name), field_name)
        object.__setattr__(
            self, "provenance", _sorted_unique_provenance(self.provenance)
        )
        for field_name in (
            "gross_amount",
            "cost_basis",
            "transfer_expense",
            "tax_withheld",
            "quantity",
            "exchange_rate",
        ):
            _require_finite_decimal(getattr(self, field_name), field_name)
        if self.holding_period_days is not None and self.holding_period_days < 0:
            raise ValueError("holding_period_days cannot be negative")

    @classmethod
    def synthetic(
        cls,
        event_id: str,
        event_date: date,
        gross_amount: Decimal,
        provenance: Union[Provenance, Sequence[Provenance]],
    ) -> "NormalizedEvent":
        if isinstance(provenance, Provenance):
            provenance_tuple = (provenance,)
        else:
            provenance_tuple = tuple(provenance)
        return cls(
            event_id=event_id,
            event_type="income",
            event_date=event_date,
            reporting_period="FY2025-26",
            institution="synthetic",
            income_asset_type="interest",
            currency="INR",
            gross_amount=gross_amount,
            cost_basis=None,
            transfer_expense=None,
            tax_withheld=Decimal("0"),
            quantity=None,
            security_id=None,
            lot_id=None,
            exchange_rate=None,
            exchange_rate_date=None,
            holding_period_days=None,
            indian_tax_classification="other-sources",
            status=EventStatus.VERIFIED,
            provenance=provenance_tuple,
        )


REQUIRED_FIELDS = {
    "income": ("gross_amount",),
    "capital-disposal": (
        "gross_amount",
        "cost_basis",
        "transfer_expense",
        "security_id",
    ),
    "asset-lot": ("quantity", "cost_basis", "lot_id", "security_id"),
    "tax-withholding": ("tax_withheld",),
}


def missing_event_blockers(
    events: Sequence[NormalizedEvent],
    ay: str,
) -> Tuple[Blocker, ...]:
    blockers = []
    for event in events:
        for field_name in REQUIRED_FIELDS.get(event.event_type, tuple()):
            if getattr(event, field_name) is None:
                blockers.append(
                    Blocker(
                        blocker_id="event:%s:%s" % (event.event_id, field_name),
                        ay=ay,
                        section=event.indian_tax_classification,
                        severity=BlockerSeverity.BLOCKING,
                        requirement="%s for %s" % (field_name, event.event_id),
                        reason="Missing normalized event fact; silent zero is prohibited",
                        resolution_kind="manual-data-entry",
                    )
                )
    return tuple(sorted(blockers, key=lambda item: item.blocker_id))


def canonical_ledger_bytes(
    events: Sequence[NormalizedEvent],
    capital_gain_records: Sequence["CapitalGainRecord"] = (),
    schedule_fa_asset_records: Sequence["ScheduleFaAssetRecord"] = (),
    foreign_tax_records: Sequence["ForeignTaxRecord"] = (),
) -> bytes:
    ordered_events = tuple(sorted(events, key=lambda item: item.event_id))
    content = {"events": ordered_events}
    if capital_gain_records:
        content["capital_gain_records"] = tuple(
            sorted(capital_gain_records, key=lambda item: item.record_id)
        )
    if schedule_fa_asset_records:
        content["schedule_fa_asset_records"] = tuple(
            sorted(schedule_fa_asset_records, key=lambda item: item.record_id)
        )
    if foreign_tax_records:
        content["foreign_tax_records"] = tuple(
            sorted(foreign_tax_records, key=lambda item: item.record_id)
        )
    return canonical_json_bytes(content)


@dataclass(frozen=True)
class CapitalGainRecord:
    """A single INDMoney capital-gain row, preserved without loss of precision.

    Unlike ``NormalizedEvent`` (which forces a ``security_id``), INDMoney capital-gain
    rows may be per-category summaries with no per-security identity, so this type is
    kept separate rather than overloading the generic event schema.
    """

    record_id: str
    category: str
    acquisition_date: Optional[date]
    sale_date: Optional[date]
    sale_quarter: Optional[str]
    gross_sale: Decimal
    cost_basis: Decimal
    transfer_expense: Optional[Decimal]
    disallowed_losses: Optional[Decimal]
    reported_gain: Optional[Decimal]
    provenance: Tuple[Provenance, ...]

    def __post_init__(self) -> None:
        _require_text_field(self.category, "category")
        for field_name in ("gross_sale", "cost_basis"):
            value = getattr(self, field_name)
            if not isinstance(value, Decimal):
                raise ValueError("%s must be a Decimal" % field_name)
        for field_name in (
            "gross_sale",
            "cost_basis",
            "transfer_expense",
            "disallowed_losses",
            "reported_gain",
        ):
            _require_finite_decimal(getattr(self, field_name), field_name)
        object.__setattr__(
            self, "provenance", _sorted_unique_provenance(self.provenance)
        )


REQUIRED_CAPITAL_GAIN_FIELDS = ("transfer_expense", "reported_gain", "sale_date")


def missing_capital_gain_blockers(
    records: Sequence[CapitalGainRecord],
    ay: str,
) -> Tuple[Blocker, ...]:
    blockers = []
    for record in records:
        for field_name in REQUIRED_CAPITAL_GAIN_FIELDS:
            if getattr(record, field_name) is None:
                blockers.append(
                    Blocker(
                        blocker_id="capital-gain:%s:%s" % (record.record_id, field_name),
                        ay=ay,
                        section="Capital Gains",
                        severity=BlockerSeverity.BLOCKING,
                        requirement="%s for %s" % (field_name, record.record_id),
                        reason=(
                            "Missing normalized INDMoney capital-gain fact; "
                            "silent zero is prohibited"
                        ),
                        resolution_kind="manual-data-entry",
                    )
                )
    return tuple(sorted(blockers, key=lambda item: item.blocker_id))


SCHEDULE_FA_SECTIONS = ("A2", "A3")


@dataclass(frozen=True)
class ScheduleFaAssetRecord:
    """A single Schedule FA A2 (foreign account) or A3 (foreign entity/interest) row."""

    record_id: str
    section: str
    country_code: Optional[str]
    country_name: Optional[str]
    entity_identity: Optional[str]
    acquisition_date: Optional[date]
    initial_value: Optional[Decimal]
    peak_value: Optional[Decimal]
    closing_value: Optional[Decimal]
    gross_income: Optional[Decimal]
    gross_proceeds: Optional[Decimal]
    provenance: Tuple[Provenance, ...]
    # Account-level facts carried by the source itself (None when the source does not state
    # them). account_id names the custodial account the row belongs to.
    account_id: Optional[str] = None
    account_status: Optional[str] = None
    account_opened_on: Optional[date] = None
    nature_of_amount: Optional[str] = None
    nature_of_entity: Optional[str] = None

    def __post_init__(self) -> None:
        _require_text_field(self.record_id, "record_id")
        if self.section not in SCHEDULE_FA_SECTIONS:
            raise ValueError("section must be one of %s" % (SCHEDULE_FA_SECTIONS,))
        for field_name in (
            "initial_value",
            "peak_value",
            "closing_value",
            "gross_income",
            "gross_proceeds",
        ):
            _require_finite_decimal(getattr(self, field_name), field_name)
        object.__setattr__(
            self, "provenance", _sorted_unique_provenance(self.provenance)
        )


REQUIRED_SCHEDULE_FA_FIELDS = {
    "A2": ("peak_value", "closing_value", "gross_income"),
    "A3": (
        "entity_identity",
        "acquisition_date",
        "initial_value",
        "peak_value",
        "closing_value",
        "gross_income",
        "gross_proceeds",
    ),
}


def missing_schedule_fa_blockers(
    records: Sequence[ScheduleFaAssetRecord],
    ay: str,
) -> Tuple[Blocker, ...]:
    blockers = []
    for record in records:
        if record.country_code is None and record.country_name is None:
            blockers.append(
                Blocker(
                    blocker_id="schedule-fa:%s:country_identity" % record.record_id,
                    ay=ay,
                    section="Schedule FA",
                    severity=BlockerSeverity.BLOCKING,
                    requirement="country_code or country_name for %s" % record.record_id,
                    reason=(
                        "Missing normalized Schedule FA country identity; "
                        "silent zero is prohibited"
                    ),
                    resolution_kind="manual-data-entry",
                )
            )
        for field_name in REQUIRED_SCHEDULE_FA_FIELDS.get(record.section, tuple()):
            if getattr(record, field_name) is None:
                blockers.append(
                    Blocker(
                        blocker_id="schedule-fa:%s:%s" % (record.record_id, field_name),
                        ay=ay,
                        section="Schedule FA",
                        severity=BlockerSeverity.BLOCKING,
                        requirement="%s for %s" % (field_name, record.record_id),
                        reason=(
                            "Missing normalized Schedule FA %s fact; "
                            "silent zero is prohibited" % record.section
                        ),
                        resolution_kind="manual-data-entry",
                    )
                )
    return tuple(sorted(blockers, key=lambda item: item.blocker_id))


FOREIGN_TAX_SCHEDULES = (
    "Schedule FSI",
    "Form 67",
    "Schedule TR",
    "Form 1042-S",
)


@dataclass(frozen=True)
class ForeignTaxRecord:
    """A single source-wise Schedule FSI / Form 67 / Schedule TR foreign-tax row.

    ``*_stated_nil`` flags distinguish a source that explicitly reported a nil/"-"
    value (a genuine fact) from a fact the source never provided (``value is None``
    and the flag is ``False``), so downstream code never has to guess which is which.
    """

    record_id: str
    schedule: str
    country_code: Optional[str]
    country_name: Optional[str]
    income_head: Optional[str]
    income: Optional[Decimal]
    income_stated_nil: bool
    foreign_tax: Optional[Decimal]
    foreign_tax_stated_nil: bool
    indian_tax: Optional[Decimal]
    indian_tax_stated_nil: bool
    relief_claimed: Optional[Decimal]
    relief_claimed_stated_nil: bool
    status: Optional[str]
    provenance: Tuple[Provenance, ...]
    currency: Optional[str] = None

    def __post_init__(self) -> None:
        _require_text_field(self.record_id, "record_id")
        if self.schedule not in FOREIGN_TAX_SCHEDULES:
            raise ValueError("schedule must be one of %s" % (FOREIGN_TAX_SCHEDULES,))
        for value, stated_nil, field_name in (
            (self.income, self.income_stated_nil, "income"),
            (self.foreign_tax, self.foreign_tax_stated_nil, "foreign_tax"),
            (self.indian_tax, self.indian_tax_stated_nil, "indian_tax"),
            (self.relief_claimed, self.relief_claimed_stated_nil, "relief_claimed"),
        ):
            _require_finite_decimal(value, field_name)
            if stated_nil and value is not None:
                raise ValueError(
                    "%s cannot be both a stated value and stated nil" % field_name
                )
        object.__setattr__(
            self, "provenance", _sorted_unique_provenance(self.provenance)
        )
        if self.currency is not None:
            _require_text_field(self.currency, "currency")


REQUIRED_FOREIGN_TAX_FIELDS = {
    "Schedule FSI": ("income_head", "income", "foreign_tax"),
    "Form 67": ("income_head", "income", "foreign_tax"),
    "Schedule TR": (),
    "Form 1042-S": ("income_head", "income", "foreign_tax"),
}


def missing_foreign_tax_blockers(
    records: Sequence[ForeignTaxRecord],
    ay: str,
) -> Tuple[Blocker, ...]:
    blockers = []
    for record in records:
        if record.country_code is None and record.country_name is None:
            blockers.append(
                Blocker(
                    blocker_id="foreign-tax:%s:country_identity" % record.record_id,
                    ay=ay,
                    section=record.schedule,
                    severity=BlockerSeverity.BLOCKING,
                    requirement="country_code or country_name for %s" % record.record_id,
                    reason=(
                        "Missing normalized %s country identity; "
                        "silent zero is prohibited" % record.schedule
                    ),
                    resolution_kind="manual-data-entry",
                )
            )
        stated_nil_by_field = {
            "income": record.income_stated_nil,
            "foreign_tax": record.foreign_tax_stated_nil,
            "indian_tax": record.indian_tax_stated_nil,
            "relief_claimed": record.relief_claimed_stated_nil,
        }
        for field_name in REQUIRED_FOREIGN_TAX_FIELDS.get(record.schedule, tuple()):
            if field_name in stated_nil_by_field:
                is_missing = (
                    getattr(record, field_name) is None
                    and not stated_nil_by_field[field_name]
                )
            else:
                is_missing = getattr(record, field_name) is None
            if is_missing:
                blockers.append(
                    Blocker(
                        blocker_id="foreign-tax:%s:%s" % (record.record_id, field_name),
                        ay=ay,
                        section=record.schedule,
                        severity=BlockerSeverity.BLOCKING,
                        requirement="%s for %s" % (field_name, record.record_id),
                        reason=(
                            "Missing normalized %s fact; silent zero is prohibited"
                            % record.schedule
                        ),
                        resolution_kind="manual-data-entry",
                    )
                )
    return tuple(sorted(blockers, key=lambda item: item.blocker_id))
