"""Bridge from typed Schedule FA facts to the pure Schedule FA calculator.

``calculate_schedule_fa`` (compute/foreign.py) is pure and already tested; this module's job is
only to decide, from real ledger facts plus reviewed typed account facts, whether a calendar-year
population is complete and internally consistent enough to call it, without inventing any
account, status, nature, or lot fact.

Two kinds of foreign accounts are supported:

* record accounts: the source already states A2/A3 values per row (INDMoney Schedule FA sheet);
* lot accounts: the module values individual lots from price/FX evidence
  (``compute.fa_valuation``) and passes ready ``ForeignAssetLot`` values plus an A2 row.

Account-level facts (opening date, status, nature of amount, nature of entity) come from the
source when it states them, otherwise from the reviewed typed account facts. When both state a
fact and they disagree, the snapshot is blocked: a source conflict never has an implicit winner.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .compute.foreign import (
    ForeignAssetLot,
    ForeignValidationError,
    PeakPriceObservation,
    PeakValuationPolicy,
    ScheduleFaA2Row,
    ScheduleFaA3Mapping,
    ScheduleFaAccount,
    ScheduleFaResult,
    calculate_schedule_fa,
)
from .ledger import ScheduleFaAssetRecord, missing_schedule_fa_blockers
from .models import Blocker, BlockerSeverity
from .parsers.common import normalize_label

FIDELITY_VALUATION_GAP_CODE = "fidelity-schedule-fa-valuation-inputs-missing"
ACCOUNT_OPENING_DATE_GAP_CODE = "schedule-fa-account-opening-date-missing"
ACCOUNT_FACT_CONFLICT_CODE = "schedule-fa-account-fact-conflict"
ACCOUNT_FACT_MISSING_CODE = "schedule-fa-account-fact-missing"
NATURE_OF_ENTITY_MISSING_CODE = "schedule-fa-nature-of-entity-missing"

ACCOUNT_STATUS_CODES = {
    "owner": "OWNER",
    "beneficial owner": "BENEFICIAL_OWNER",
    "beneficiary": "BENEFICIARY",
}
NATURE_OF_AMOUNT_CODES = {
    "interest": "I",
    "dividend": "D",
    "proceeds from sale or redemption of financial assets": "S",
    "sale proceeds": "S",
    "other income": "O",
    "no amount paid credited": "N",
    "nil": "N",
}


@dataclass(frozen=True)
class AccountFact:
    """Reviewed, typed account-level facts for one foreign custodial account."""

    account_id: str
    opened_on: Optional[date] = None
    closed_on: Optional[date] = None
    status: Optional[str] = None
    nature_of_amount: Optional[str] = None
    institution_name: Optional[str] = None
    nature_of_entity: Optional[str] = None
    nature_of_entity_map: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LotAccount:
    """A lot-valued account: valued lots plus the A2 row for the account."""

    account_id: str
    lots: Tuple[ForeignAssetLot, ...]
    a2_row: ScheduleFaA2Row


@dataclass(frozen=True)
class ScheduleFaSnapshot:
    calendar_year: int
    peak_valuation_policy: str
    complete: bool
    result: Optional[ScheduleFaResult]
    used_record_ids: Tuple[str, ...]
    blockers: Tuple[Blocker, ...]
    institution_names: Mapping[str, str] = field(default_factory=dict)


def status_code(label: Optional[str]) -> Optional[str]:
    if label is None:
        return None
    text = normalize_label(label.replace("_", " "))
    return ACCOUNT_STATUS_CODES.get(text)


def nature_of_amount_code(label: Optional[str]) -> Optional[str]:
    if label is None:
        return None
    text = label.strip()
    if text.upper() in {"I", "D", "S", "O", "N"}:
        return text.upper()
    return NATURE_OF_AMOUNT_CODES.get(normalize_label(text))


def _account_id_for(record: ScheduleFaAssetRecord) -> Optional[str]:
    return record.account_id or record.country_code or record.country_name


def _blocker(code: str, ay: str, requirement: str, reason: str, kind: str) -> Blocker:
    return Blocker(
        blocker_id="schedule-fa:%s" % code,
        ay=ay,
        section="Schedule FA",
        severity=BlockerSeverity.BLOCKING,
        requirement=requirement,
        reason=reason,
        resolution_kind=kind,
    )


def _fidelity_gap_blocker(ay: str, lot_count: int) -> Blocker:
    return _blocker(
        FIDELITY_VALUATION_GAP_CODE,
        ay,
        "Fidelity foreign-broker asset-lot events projected into typed Schedule FA A3 rows "
        "with peak/closing valuation and FX facts",
        "%d foreign-broker asset-lot events have no valuation: supply lot account facts "
        "(security mapping) and evidence-bound price, FX, and dividend inputs" % lot_count,
        "manual-data-entry",
    )


def _account_opening_gap_blocker(ay: str, account_ids: Sequence[str]) -> Blocker:
    return _blocker(
        ACCOUNT_OPENING_DATE_GAP_CODE,
        ay,
        "Reviewed account opening/closing date (schedule-fa-account-facts.json) for "
        "foreign account(s): %s" % ", ".join(sorted(account_ids)),
        "Neither the source nor the reviewed account facts state the account opening date; "
        "calculate_schedule_fa requires a real opening date to confirm calendar-year activity "
        "and this must not be approximated on an actual disclosure schedule",
        "manual-data-entry",
    )


def _resolve(
    ay: str,
    account_id: str,
    fact_name: str,
    from_source: Sequence[Optional[object]],
    from_facts: Optional[object],
    blockers: List[Blocker],
) -> Optional[object]:
    """One value per account fact: the source's, else the typed fact's; conflicts block."""
    stated = {value for value in from_source if value is not None}
    if len(stated) > 1:
        blockers.append(
            _blocker(
                "%s:%s:%s" % (ACCOUNT_FACT_CONFLICT_CODE, account_id, fact_name),
                ay,
                "One %s for account %s" % (fact_name, account_id),
                "The source states more than one %s for this account" % fact_name,
                "human-decision",
            )
        )
        return None
    source_value = next(iter(stated)) if stated else None
    if source_value is not None and from_facts is not None and source_value != from_facts:
        blockers.append(
            _blocker(
                "%s:%s:%s" % (ACCOUNT_FACT_CONFLICT_CODE, account_id, fact_name),
                ay,
                "Agreement between the source and reviewed account facts on %s for account %s"
                % (fact_name, account_id),
                "The source and the reviewed account facts state different %s values; "
                "neither is chosen implicitly" % fact_name,
                "human-decision",
            )
        )
        return None
    return source_value if source_value is not None else from_facts


def build_schedule_fa_snapshot(
    calendar_year: int,
    ay: str,
    asset_records: Sequence[ScheduleFaAssetRecord],
    peak_policy_value: str,
    mapping_policy_value: str,
    account_facts: Mapping[str, AccountFact] = (),
    fidelity_lot_event_count: int = 0,
    lot_accounts: Sequence[LotAccount] = (),
) -> ScheduleFaSnapshot:
    """Build a Schedule FA snapshot strictly from typed facts and reviewed account facts.

    ``fidelity_lot_event_count`` is the number of foreign-broker lot events that were NOT
    valued into ``lot_accounts``; any such lot blocks the snapshot.
    """
    account_facts = dict(account_facts)
    peak_policy = PeakValuationPolicy(peak_policy_value)
    blockers = list(missing_schedule_fa_blockers(asset_records, ay))
    complete_records = [
        record
        for record in asset_records
        if not any(
            blocker.blocker_id.startswith("schedule-fa:%s:" % record.record_id)
            for blocker in blockers
        )
    ]
    if fidelity_lot_event_count:
        blockers.append(_fidelity_gap_blocker(ay, fidelity_lot_event_count))

    records_by_account: Dict[str, List[ScheduleFaAssetRecord]] = {}
    for record in complete_records:
        account_id = _account_id_for(record)
        if account_id is not None:
            records_by_account.setdefault(account_id, []).append(record)
    lot_account_ids = {item.account_id for item in lot_accounts}
    overlap = sorted(lot_account_ids & set(records_by_account))
    if overlap:
        blockers.append(
            _blocker(
                "schedule-fa-account-source-overlap",
                ay,
                "Each foreign account valued from exactly one source",
                "Account(s) %s have both source-stated rows and valued lots" % ", ".join(overlap),
                "human-decision",
            )
        )
    account_ids = sorted(set(records_by_account) | lot_account_ids)

    accounts = []
    missing_opening = []
    nature_by_account: Dict[str, Optional[str]] = {}
    institution_names: Dict[str, str] = {}
    a2_nature_by_account: Dict[str, Optional[str]] = {}
    for account_id in account_ids:
        fact = account_facts.get(account_id, AccountFact(account_id=account_id))
        records = records_by_account.get(account_id, [])
        a2_records = [record for record in records if record.section == "A2"]
        opened_on = _resolve(
            ay,
            account_id,
            "opening date",
            [record.account_opened_on for record in a2_records],
            fact.opened_on,
            blockers,
        )
        raw_status = [record.account_status for record in a2_records]
        mapped_status = [status_code(value) for value in raw_status if value is not None]
        if len(mapped_status) != len([value for value in raw_status if value is not None]):
            blockers.append(
                _blocker(
                    "%s:%s:status" % (ACCOUNT_FACT_MISSING_CODE, account_id),
                    ay,
                    "A recognised A2 status for account %s" % account_id,
                    "The source states an account status the engine cannot map to an ITR code",
                    "human-review",
                )
            )
        status = _resolve(ay, account_id, "status", mapped_status, status_code(fact.status), blockers)
        raw_nature = [record.nature_of_amount for record in a2_records]
        mapped_nature = [nature_of_amount_code(value) for value in raw_nature if value is not None]
        if len(mapped_nature) != len([value for value in raw_nature if value is not None]):
            blockers.append(
                _blocker(
                    "%s:%s:nature-of-amount" % (ACCOUNT_FACT_MISSING_CODE, account_id),
                    ay,
                    "A recognised A2 nature of amount for account %s" % account_id,
                    "The source states a nature of amount the engine cannot map to an ITR code",
                    "human-review",
                )
            )
        a2_nature = _resolve(
            ay,
            account_id,
            "nature of amount",
            mapped_nature,
            nature_of_amount_code(fact.nature_of_amount),
            blockers,
        )
        institution = _resolve(
            ay,
            account_id,
            "institution name",
            [record.entity_identity for record in a2_records],
            fact.institution_name,
            blockers,
        )
        if opened_on is None and not any(
            item.blocker_id
            == "schedule-fa:%s:%s:opening date" % (ACCOUNT_FACT_CONFLICT_CODE, account_id)
            for item in blockers
        ):
            missing_opening.append(account_id)
        if len(a2_records) > 1:
            blockers.append(
                _blocker(
                    "schedule-fa-multiple-a2-rows:%s" % account_id,
                    ay,
                    "One custodial account per source account identity (%s)" % account_id,
                    "The source reports %d A2 accounts under one account identity; A3 rows "
                    "cannot be attributed to the right account" % len(a2_records),
                    "human-review",
                )
            )
        for name, value in (
            ("status", status),
            ("nature-of-amount", a2_nature),
            ("institution-name", institution),
        ):
            if value is None and not any(
                item.blocker_id.startswith(
                    "schedule-fa:%s:%s:" % (ACCOUNT_FACT_CONFLICT_CODE, account_id)
                )
                for item in blockers
            ):
                blockers.append(
                    _blocker(
                        "%s:%s:%s" % (ACCOUNT_FACT_MISSING_CODE, account_id, name),
                        ay,
                        "Reviewed A2 %s for account %s (source or account facts)"
                        % (name.replace("-", " "), account_id),
                        "No source or reviewed account fact states it; no default is applied",
                        "manual-data-entry",
                    )
                )
        if institution:
            institution_names[account_id] = str(institution)
        nature_by_account[account_id] = fact.nature_of_entity
        a2_nature_by_account[account_id] = a2_nature
        if opened_on is not None and status is not None:
            accounts.append(
                ScheduleFaAccount(
                    account_id=account_id,
                    opened_on=opened_on,
                    closed_on=fact.closed_on,
                    status=status,
                )
            )
    if missing_opening:
        blockers.append(_account_opening_gap_blocker(ay, missing_opening))

    year_start, year_end = date(calendar_year, 1, 1), date(calendar_year, 12, 31)
    lots: List[ForeignAssetLot] = []
    a3_mappings: List[ScheduleFaA3Mapping] = []
    a2_rows: List[ScheduleFaA2Row] = []
    for account_id, records in sorted(records_by_account.items()):
        fact = account_facts.get(account_id, AccountFact(account_id=account_id))
        for record in records:
            if record.section == "A2":
                a2_rows.append(
                    ScheduleFaA2Row(
                        account_id=account_id,
                        peak_balance=record.peak_value,
                        closing_balance=record.closing_value,
                        gross_amount_paid_credited=record.gross_income,
                        nature_of_amount=a2_nature_by_account.get(account_id) or "N",
                    )
                )
                continue
            nature = (
                fact.nature_of_entity_map.get(record.nature_of_entity, record.nature_of_entity)
                if record.nature_of_entity
                else nature_by_account.get(account_id)
            )
            if not nature:
                blockers.append(
                    _blocker(
                        "%s:%s" % (NATURE_OF_ENTITY_MISSING_CODE, record.record_id),
                        ay,
                        "Nature of entity for A3 row %s" % record.record_id,
                        "Neither the source nor the reviewed account facts state it; "
                        "no default is applied",
                        "manual-data-entry",
                    )
                )
                continue
            observed_on = (
                record.acquisition_date
                if record.acquisition_date and record.acquisition_date >= year_start
                else year_end
            )
            observed_on = min(max(observed_on, year_start), year_end)
            lots.append(
                ForeignAssetLot(
                    lot_id=record.record_id,
                    account_id=account_id,
                    entity_id=record.entity_identity,
                    nature_of_interest=nature,
                    acquired_on=record.acquisition_date,
                    disposed_on=None,
                    initial_value=record.initial_value,
                    closing_value=record.closing_value,
                    gross_income=record.gross_income,
                    sale_proceeds=record.gross_proceeds,
                    peak_observations=(
                        PeakPriceObservation(
                            observed_on=observed_on,
                            closing_value=record.peak_value,
                            intraday_high_value=record.peak_value,
                        ),
                    ),
                )
            )
            a3_mappings.append(
                ScheduleFaA3Mapping(
                    row_id=record.record_id,
                    account_id=account_id,
                    source_lot_ids=(record.record_id,),
                )
            )
    for lot_account in lot_accounts:
        a2_rows.append(lot_account.a2_row)
        for lot in lot_account.lots:
            lots.append(lot)
            a3_mappings.append(
                ScheduleFaA3Mapping(
                    row_id=lot.lot_id,
                    account_id=lot_account.account_id,
                    source_lot_ids=(lot.lot_id,),
                )
            )

    if blockers:
        return ScheduleFaSnapshot(
            calendar_year=calendar_year,
            peak_valuation_policy=peak_policy.value,
            complete=False,
            result=None,
            used_record_ids=(),
            blockers=tuple(sorted(blockers, key=lambda item: item.blocker_id)),
        )

    try:
        result = calculate_schedule_fa(
            calendar_year=calendar_year,
            accounts=tuple(accounts),
            lots=tuple(lots),
            a2_rows=tuple(a2_rows),
            a3_mappings=tuple(a3_mappings),
            peak_valuation_policy=peak_policy,
            approved_peak_policy=peak_policy_value,
            approved_mapping_policy=mapping_policy_value,
        )
    except ForeignValidationError as error:
        blockers.append(
            Blocker(
                blocker_id="schedule-fa:calculation:invalid",
                ay=ay,
                section="Schedule FA",
                severity=BlockerSeverity.BLOCKING,
                requirement="Internally consistent Schedule FA account/lot population",
                reason=str(error),
                resolution_kind="human-review",
            )
        )
        return ScheduleFaSnapshot(
            calendar_year=calendar_year,
            peak_valuation_policy=peak_policy.value,
            complete=False,
            result=None,
            used_record_ids=(),
            blockers=tuple(blockers),
        )

    return ScheduleFaSnapshot(
        calendar_year=calendar_year,
        peak_valuation_policy=peak_policy.value,
        complete=True,
        result=result,
        used_record_ids=tuple(sorted(record.record_id for record in complete_records)),
        blockers=(),
        institution_names=institution_names,
    )


def schedule_fa_snapshot_to_json(snapshot: ScheduleFaSnapshot) -> dict:
    result = snapshot.result
    return {
        "calendar_year": snapshot.calendar_year,
        "peak_valuation_policy": snapshot.peak_valuation_policy,
        "complete": snapshot.complete,
        "used_record_ids": list(snapshot.used_record_ids),
        "blockers": [
            {
                "blocker_id": blocker.blocker_id,
                "section": blocker.section,
                "severity": blocker.severity.value,
                "requirement": blocker.requirement,
                "reason": blocker.reason,
                "resolution_kind": blocker.resolution_kind,
            }
            for blocker in snapshot.blockers
        ],
        "a2_rows": (
            []
            if result is None
            else [
                {
                    "account_id": row.account_id,
                    "institution_name": snapshot.institution_names.get(row.account_id),
                    "status": row.status,
                    "opened_on": row.opened_on.isoformat(),
                    "peak_balance": row.peak_balance,
                    "closing_balance": row.closing_balance,
                    "gross_amount_paid_credited": row.gross_amount_paid_credited,
                    "nature_of_amount": row.nature_of_amount,
                }
                for row in result.a2_rows
            ]
        ),
        "a3_rows": (
            []
            if result is None
            else [
                {
                    "row_id": row.row_id,
                    "account_id": row.account_id,
                    "entity_id": row.entity_id,
                    "nature_of_interest": row.nature_of_interest,
                    "acquisition_date": row.acquisition_date.isoformat(),
                    "source_lot_ids": list(row.source_lot_ids),
                    "initial_value": row.initial_value,
                    "peak_value": row.peak_value,
                    "closing_value": row.closing_value,
                    "gross_income": row.gross_income,
                    "sale_proceeds": row.sale_proceeds,
                }
                for row in result.a3_rows
            ]
        ),
    }
