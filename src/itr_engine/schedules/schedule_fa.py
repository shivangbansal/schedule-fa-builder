"""Schedule FA module: the only public entry point for Schedule FA builds.

Owns the Schedule FA boundary: reading typed FA facts from the normalized ledger, the reviewed
account-facts input, upstream-blocker scope, and FA artifact serialization. Calculation stays in
``schedule_fa_bridge.build_schedule_fa_snapshot`` and ``compute.foreign.calculate_schedule_fa``,
which this module calls unchanged.
"""

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..artifacts import (
    AuditColumn,
    AuditSheet,
    AuditWorkbookSpec,
    build_audit_workbook_bytes,
    canonical_csv_bytes,
)
from ..canonical import canonical_json_bytes, canonical_sha256
from ..decimal_context import fixed_decimal_context
from ..ledger import ScheduleFaAssetRecord
from ..models import Blocker, BlockerSeverity, EvidenceRef, Provenance
from ..compute import fa_valuation as fv
from ..compute.foreign import ForeignAssetLot, ScheduleFaA2Row
from ..schedule_fa_bridge import (
    AccountFact,
    LotAccount,
    build_schedule_fa_snapshot,
    schedule_fa_snapshot_to_json,
)
from .base import (
    ScheduleBuild,
    ScheduleContext,
    ScheduleModule,
    TypedInput,
    blocker_code,
    validate_against_schema,
)

PEAK_POLICY = "fa-peak-policy"
MAPPING_POLICY = "fa-a3-mapping"
DIVIDEND_POLICY = "fa-dividend-entitlement"
ACCOUNT_FACTS_INPUT = "account-facts"
VALUATION_INPUTS_INPUT = "valuation-inputs"
ACCOUNT_FACTS_FILENAME = "schedule-fa-account-facts.json"
NO_EVIDENCE_CODE = "schedule-fa-no-foreign-asset-evidence"

# Upstream blockers that can hide or corrupt Schedule FA facts. Unreadable evidence and
# unparsed workbook content may contain foreign-asset rows, so they block conservatively.
FA_UPSTREAM_SECTIONS = frozenset({"Schedule FA", "schedule-fa-a3"})
FA_UNPARSED_CONTENT_CODES = frozenset(
    {
        "conflicting-a2-field",
        "conflicting-schedule-fa-as-on",
        "conflicting-schedule-fa-header",
        "malformed-schedule-fa-as-on",
        "malformed-schedule-fa-row",
        "parser-failure",
        "unrecognized-schedule-fa-row",
        "unsupported-json",
        "unsupported-readable-artifact",
        "unsupported-readable-pdf",
    }
)

_LEDGER_READBACK_PROVENANCE: Optional[Provenance] = None


def ledger_readback_provenance() -> Provenance:
    global _LEDGER_READBACK_PROVENANCE
    if _LEDGER_READBACK_PROVENANCE is None:
        _LEDGER_READBACK_PROVENANCE = Provenance(
            source=EvidenceRef(
                evidence_id="evidence:ledger-readback:" + "0" * 64,
                content_sha256="0" * 64,
                locator="ledger.sqlite3:schedule_fa_asset_records",
            ),
            parser_id="ledger-readback",
            parser_version="1.0.0",
            normalization_rule="ledger.readback",
            normalization_version="1.0.0",
        )
    return _LEDGER_READBACK_PROVENANCE


_FA_RECORD_COLUMNS = (
    "record_id",
    "section",
    "country_code",
    "country_name",
    "entity_identity",
    "acquisition_date",
    "initial_value",
    "peak_value",
    "closing_value",
    "gross_income",
    "gross_proceeds",
    "account_id",
    "account_status",
    "account_opened_on",
    "nature_of_amount",
    "nature_of_entity",
)


def fetch_schedule_fa_asset_records(
    connection: sqlite3.Connection,
) -> List[ScheduleFaAssetRecord]:
    """Read typed FA records; ledgers created before a column existed read it as NULL."""
    present = {
        row[1]
        for row in connection.execute("PRAGMA table_info(schedule_fa_asset_records)").fetchall()
    }
    selected = ", ".join(
        column if column in present else "NULL AS %s" % column for column in _FA_RECORD_COLUMNS
    )
    provenance = (ledger_readback_provenance(),)
    records = []
    for row in connection.execute(
        "SELECT %s FROM schedule_fa_asset_records" % selected
    ).fetchall():
        item = dict(zip(_FA_RECORD_COLUMNS, row))

        def amount(name):
            return None if item[name] is None else Decimal(item[name])

        def day(name):
            return date.fromisoformat(item[name]) if item[name] else None

        records.append(
            ScheduleFaAssetRecord(
                record_id=item["record_id"],
                section=item["section"],
                country_code=item["country_code"],
                country_name=item["country_name"],
                entity_identity=item["entity_identity"],
                acquisition_date=day("acquisition_date"),
                initial_value=amount("initial_value"),
                peak_value=amount("peak_value"),
                closing_value=amount("closing_value"),
                gross_income=amount("gross_income"),
                gross_proceeds=amount("gross_proceeds"),
                provenance=provenance,
                account_id=item["account_id"],
                account_status=item["account_status"],
                account_opened_on=day("account_opened_on"),
                nature_of_amount=item["nature_of_amount"],
                nature_of_entity=item["nature_of_entity"],
            )
        )
    return records


FIDELITY_LOT_EVENT_WHERE = "event_type='asset-lot' AND institution='foreign-broker'"


def fidelity_lot_event_count(connection: sqlite3.Connection) -> int:
    return connection.execute(
        "SELECT COUNT(*) FROM economic_events WHERE " + FIDELITY_LOT_EVENT_WHERE
    ).fetchone()[0]


def _optional_day(value: Any) -> Optional[date]:
    return None if value is None else date.fromisoformat(str(value))


def account_facts_from_mapping(data: Optional[Mapping[str, Any]]) -> Dict[str, AccountFact]:
    if not data:
        return {}
    facts = {}
    for index, item in enumerate(data.get("accounts", [])):
        account_id = str(item["account_id"])
        if account_id in facts:
            raise ValueError(
                "Duplicate Schedule FA account fact at accounts/%d; each account_id must "
                "appear once" % index
            )
        lots = item.get("lots") or {}
        facts[account_id] = AccountFact(
            account_id=account_id,
            opened_on=_optional_day(item.get("opened_on")),
            closed_on=_optional_day(item.get("closed_on")),
            status=item.get("status"),
            nature_of_amount=item.get("nature_of_amount"),
            institution_name=item.get("institution_name"),
            nature_of_entity=lots.get("nature_of_entity") or item.get("nature_of_entity"),
            nature_of_entity_map=dict(item.get("nature_of_entity_map") or {}),
        )
    return facts


def schedule_fa_a3_audit_sheet(
    a3_rows: Sequence[Mapping[str, Any]],
    source: str,
    provenance_for: Callable[[Mapping[str, Any]], str],
) -> AuditSheet:
    rows = tuple(
        {
            "row_id": item["row_id"],
            "account_id": item["account_id"],
            "entity_id": item["entity_id"],
            "initial_value": Decimal(str(item["initial_value"])),
            "peak_value": Decimal(str(item["peak_value"])),
            "closing_value": Decimal(str(item["closing_value"])),
            "gross_income": Decimal(str(item["gross_income"])),
            "source": source,
            "provenance": provenance_for(item),
        }
        for item in a3_rows
    )
    return AuditSheet(
        name="Schedule FA A3",
        columns=(
            AuditColumn("row_id", "Row"),
            AuditColumn("account_id", "Account"),
            AuditColumn("entity_id", "Entity"),
            AuditColumn("initial_value", "Initial Value"),
            AuditColumn("peak_value", "Peak Value"),
            AuditColumn("closing_value", "Closing Value"),
            AuditColumn("gross_income", "Gross Income"),
            AuditColumn("source", "Source"),
            AuditColumn("provenance", "Provenance"),
        ),
        rows=rows,
        total_columns=(),
    )


def _schedule_fa_a2_audit_sheet(
    a2_rows: Sequence[Mapping[str, Any]],
    provenance_for: Callable[[Mapping[str, Any]], str],
) -> AuditSheet:
    rows = tuple(
        {
            "account_id": item["account_id"],
            "status": item["status"],
            "opened_on": item["opened_on"],
            "peak_balance": Decimal(str(item["peak_balance"])),
            "closing_balance": Decimal(str(item["closing_balance"])),
            "gross_amount_paid_credited": Decimal(str(item["gross_amount_paid_credited"])),
            "nature_of_amount": item["nature_of_amount"],
            "source": "schedule-fa-bridge",
            "provenance": provenance_for(item),
        }
        for item in a2_rows
    )
    return AuditSheet(
        name="Schedule FA A2",
        columns=(
            AuditColumn("account_id", "Account"),
            AuditColumn("status", "Status"),
            AuditColumn("opened_on", "Opened On"),
            AuditColumn("peak_balance", "Peak Balance"),
            AuditColumn("closing_balance", "Closing Balance"),
            AuditColumn("gross_amount_paid_credited", "Gross Amount Paid/Credited"),
            AuditColumn("nature_of_amount", "Nature of Amount"),
            AuditColumn("source", "Source"),
            AuditColumn("provenance", "Provenance"),
        ),
        rows=rows,
        total_columns=(),
    )


def _record_provenance(connection: sqlite3.Connection) -> Dict[str, List[Dict[str, str]]]:
    result: Dict[str, List[Dict[str, str]]] = {}
    for evidence_id, locator, value_json, parser_id, parser_version in connection.execute(
        "SELECT evidence_id, locator, value_json, parser_id, parser_version "
        "FROM source_records WHERE fact_type='schedule-fa'"
    ).fetchall():
        record_id = json.loads(value_json).get("record_id")
        if not isinstance(record_id, str):
            continue
        result.setdefault(record_id, []).append(
            {
                "evidence_id": evidence_id,
                "locator": locator,
                "parser_id": parser_id,
                "parser_version": parser_version,
            }
        )
    for items in result.values():
        items.sort(key=lambda item: (item["evidence_id"], item["locator"]))
    return result


def _lot_evidence_counts(connection: sqlite3.Connection) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for evidence_id, _event_id in connection.execute(
        "SELECT DISTINCT s.evidence_id, e.event_id FROM economic_events e "
        "JOIN event_assertions a ON a.event_id = e.event_id "
        "JOIN source_records s ON s.assertion_id = a.assertion_id "
        "WHERE e.event_type='asset-lot' AND e.institution='foreign-broker'"
    ).fetchall():
        counts[evidence_id] = counts.get(evidence_id, 0) + 1
    return counts


def _provenance_text(items: Sequence[Mapping[str, str]]) -> str:
    if not items:
        return "unavailable"
    return ";".join("%s@%s" % (item["evidence_id"], item["locator"]) for item in items)


def _record_json(record: ScheduleFaAssetRecord) -> Dict[str, Any]:
    return {
        "acquisition_date": record.acquisition_date,
        "closing_value": record.closing_value,
        "country_code": record.country_code,
        "country_name": record.country_name,
        "entity_identity": record.entity_identity,
        "gross_income": record.gross_income,
        "gross_proceeds": record.gross_proceeds,
        "initial_value": record.initial_value,
        "peak_value": record.peak_value,
        "record_id": record.record_id,
        "section": record.section,
        "account_id": record.account_id,
        "account_status": record.account_status,
        "account_opened_on": record.account_opened_on,
        "nature_of_amount": record.nature_of_amount,
        "nature_of_entity": record.nature_of_entity,
    }


@dataclass(frozen=True)
class LotEvent:
    lot_id: str
    evidence_id: str
    locator: str
    parser_version: str
    acquired_on: date
    quantity: Optional[Decimal]
    cost_basis: Optional[Decimal]
    currency: Optional[str]
    closed: bool

    @property
    def evidence_sha256(self) -> str:
        return self.evidence_id.rsplit(":", 1)[-1]


def fetch_lot_events(connection: sqlite3.Connection) -> List[LotEvent]:
    rows = connection.execute(
        "SELECT e.event_id, e.event_date, e.quantity, e.cost_basis, e.lot_id, "
        "e.income_asset_type, e.currency, s.evidence_id, s.locator, s.parser_version "
        "FROM economic_events e "
        "LEFT JOIN event_assertions a ON a.event_id = e.event_id "
        "LEFT JOIN source_records s ON s.assertion_id = a.assertion_id "
        "WHERE e." + FIDELITY_LOT_EVENT_WHERE.replace(" AND ", " AND e.")
        + " ORDER BY e.lot_id, e.event_id"
    ).fetchall()
    events = []
    seen = set()
    for (event_id, event_date, quantity, cost_basis, lot_id, asset_type, currency,
         evidence_id, locator, parser_version) in rows:
        if event_id in seen:
            continue
        seen.add(event_id)
        identifier = lot_id or event_id
        events.append(
            LotEvent(
                lot_id=identifier,
                evidence_id=evidence_id or identifier.split(":row:", 1)[0],
                locator=locator or "unavailable",
                parser_version=parser_version or "unavailable",
                acquired_on=date.fromisoformat(event_date),
                quantity=None if quantity is None else Decimal(quantity),
                cost_basis=None if cost_basis is None else Decimal(cost_basis),
                currency=currency,
                closed=asset_type == "foreign-equity-closed",
            )
        )
    return events


def _valuation_inputs(data: Mapping[str, Any]):
    """Parse validated valuation inputs; inconsistent market data is a typed-input error."""
    label = "Typed input --valuation-inputs"
    fx_data = data["fx"]
    rates = [fv.FxRate(date.fromisoformat(item["date"]), Decimal(item["rate"])) for item in fx_data["rates"]]
    rates += [
        fv.FxRate(date.fromisoformat(item["date"]), Decimal(item["rate"]))
        for item in fx_data.get("manual_rates", [])
    ]
    try:
        table = fv.FxTable(rates, int(data["max_lookback_days"]))
    except ValueError as error:
        raise ValueError("%s: %s" % (label, error))
    securities = {}
    for item in data["securities"]:
        security_id = item["security_id"]
        if security_id in securities:
            raise ValueError("%s: duplicate security_id entries" % label)
        dividends = [
            fv.DividendEvent(
                date.fromisoformat(event["ex_date"]),
                date.fromisoformat(event["pay_date"]),
                Decimal(event["per_share"]),
            )
            for event in item.get("dividends", [])
        ]
        try:
            fv.validate_dividends(dividends)
        except ValueError as error:
            raise ValueError("%s: %s" % (label, error))
        securities[security_id] = {
            "currency": item["currency"],
            "dividends": dividends,
            "holidays": [date.fromisoformat(day) for day in item["exchange_holidays"]],
            "no_dividends_declared": bool(item.get("no_dividends_declared")),
            "prices": [
                fv.PricePoint(
                    date.fromisoformat(point["date"]), Decimal(point["close"]), Decimal(point["high"])
                )
                for point in item["prices"]
            ],
        }
    return fx_data["currency"], table, securities


def _module_blocker(code: str, ay: str, requirement: str, reason: str, kind: str) -> Blocker:
    return Blocker(
        blocker_id="schedule-fa:%s" % code,
        ay=ay,
        section="Schedule FA",
        severity=BlockerSeverity.BLOCKING,
        requirement=requirement,
        reason=reason,
        resolution_kind=kind,
    )


COMPARISON_SCOPE = (
    "A3 rows: acquisition date, initial, peak, closing, income, proceeds, nature of entity "
    "(entity names reported separately); A2 rows: opening date, nature of amount, status, "
    "peak, closing, gross amount"
)


def _filed_amount(value: Any, where: str) -> Decimal:
    try:
        amount = Decimal(str(value))
    except Exception:
        raise ValueError("--compare-filed has an invalid amount at %s" % where)
    if not amount.is_finite():
        raise ValueError("--compare-filed has an invalid amount at %s" % where)
    return amount


def _filed_rows(schedule: Mapping[str, Any], key: str, fields: Sequence[str]) -> List[Mapping[str, Any]]:
    rows = schedule.get(key, [])
    if not isinstance(rows, list):
        raise ValueError("--compare-filed ScheduleFA.%s is not a list" % key)
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping) or any(field not in row for field in fields):
            raise ValueError("--compare-filed ScheduleFA.%s/%d lacks required fields" % (key, index))
    return rows


_A3_FILED = ("InterestAcquiringDate", "InitialValOfInvstmnt", "PeakBalanceDuringPeriod",
             "ClosingBalance", "TotGrossAmtPaidCredited", "TotGrossProceeds", "NatureOfEntity")
_A2_FILED = ("AccOpenDate", "NatureOfAmount", "Status", "PeakBalanceDuringPeriod",
             "ClosingBalance", "GrossAmtPaidCredited")


@fixed_decimal_context
def compare_with_filed(snapshot_json: Mapping[str, Any], filed: Mapping[str, Any]) -> Dict[str, Any]:
    """Compare engine Schedule FA rows with an official filed ITR-2 JSON, row by row.

    A3 rows are compared as a multiset of row signatures that include the nature of entity, so a
    field cannot match on a different row. A2 rows are paired by opening date and nature of amount;
    more than one candidate is reported as ambiguous, never guessed. The returned document is local
    and may contain amounts; ``summary`` holds counts and booleans only.
    """
    try:
        schedule = filed["ITR"]["ITR2"]["ScheduleFA"]
    except (KeyError, TypeError):
        raise ValueError("--compare-filed is not an official ITR-2 JSON with ScheduleFA")
    if not isinstance(schedule, Mapping):
        raise ValueError("--compare-filed ScheduleFA is not an object")
    filed_a3 = _filed_rows(schedule, "DtlsForeignEquityDebtInterest", _A3_FILED)
    filed_a2 = _filed_rows(schedule, "DtlsForeignCustodialAcc", _A2_FILED)
    for index, row in enumerate(filed_a2):
        for name in _A2_FILED[3:]:
            _filed_amount(row[name], "DtlsForeignCustodialAcc/%d" % index)

    def engine_key(row):
        return (row["acquisition_date"],) + tuple(
            _filed_amount(row[name], "engine") for name in
            ("initial_value", "peak_value", "closing_value", "gross_income", "sale_proceeds")
        ) + (str(row["nature_of_interest"]),)

    def filed_key(index, row):
        where = "DtlsForeignEquityDebtInterest/%d" % index
        return (str(row["InterestAcquiringDate"]),) + tuple(
            _filed_amount(row[name], where) for name in _A3_FILED[1:6]
        ) + (str(row["NatureOfEntity"]),)

    engine_a3 = Counter(engine_key(row) for row in snapshot_json["a3_rows"])
    filed_counter = Counter(filed_key(index, row) for index, row in enumerate(filed_a3))
    matched = sum((engine_a3 & filed_counter).values())
    named_engine = Counter(engine_key(row) + (str(row["entity_id"]),) for row in snapshot_json["a3_rows"])
    named_filed = Counter(
        filed_key(index, row) + (str(row.get("NameOfEntity")),) for index, row in enumerate(filed_a3)
    )
    fields = ("initial_value", "peak_value", "closing_value", "gross_income", "sale_proceeds")
    totals = {}
    for offset, name in enumerate(fields, start=1):
        engine_total = sum((key[offset] * count for key, count in engine_a3.items()), Decimal(0))
        filed_total = sum((key[offset] * count for key, count in filed_counter.items()), Decimal(0))
        totals[name] = {"engine": engine_total, "filed": filed_total, "equal": engine_total == filed_total}

    a2_pairs = []
    unmatched = list(range(len(filed_a2)))
    engine_keys = Counter((row["opened_on"], row["nature_of_amount"]) for row in snapshot_json["a2_rows"])
    for row in snapshot_json["a2_rows"]:
        candidates = [
            index for index in unmatched
            if str(filed_a2[index]["AccOpenDate"]) == row["opened_on"]
            and str(filed_a2[index]["NatureOfAmount"]) == row["nature_of_amount"]
        ]
        # A pairing key shared by several rows on either side is ambiguous, never guessed.
        ambiguous = len(candidates) > 1 or (
            bool(candidates) and engine_keys[(row["opened_on"], row["nature_of_amount"])] > 1
        )
        if ambiguous or not candidates:
            a2_pairs.append({
                "account_id": row["account_id"],
                "ambiguous": ambiguous,
                "filed_match": False,
            })
            continue
        index = candidates[0]
        unmatched.remove(index)
        pair = filed_a2[index]
        checks = {}
        for name, filed_name in (
            ("peak_balance", "PeakBalanceDuringPeriod"),
            ("closing_balance", "ClosingBalance"),
            ("gross_amount_paid_credited", "GrossAmtPaidCredited"),
        ):
            engine_value = _filed_amount(row[name], "engine")
            filed_value = _filed_amount(pair[filed_name], "DtlsForeignCustodialAcc/%d" % index)
            checks[name] = {"engine": engine_value, "filed": filed_value, "equal": engine_value == filed_value}
        checks["status"] = {"equal": str(pair["Status"]) == row["status"]}
        a2_pairs.append({"account_id": row["account_id"], "ambiguous": False, "filed_match": True, "fields": checks})

    equal_accounts = sum(
        1 for pair in a2_pairs
        if pair["filed_match"] and all(item["equal"] for item in pair["fields"].values())
    )
    a2_equal = equal_accounts == len(a2_pairs) == len(filed_a2)
    a3_equal = engine_a3 == filed_counter
    return {
        "a2": {"accounts": a2_pairs, "unmatched_filed_rows": len(unmatched)},
        "a3": {
            "engine_rows": sum(engine_a3.values()),
            "filed_rows": sum(filed_counter.values()),
            "matched_rows": matched,
            "matched_rows_with_entity_names": sum((named_engine & named_filed).values()),
            "totals": totals,
        },
        "scope": COMPARISON_SCOPE,
        "summary": {
            "a2_accounts_equal": equal_accounts,
            "a2_ambiguous_pairs": sum(1 for pair in a2_pairs if pair["ambiguous"]),
            "a2_engine_accounts": len(a2_pairs),
            "a2_filed_accounts": len(filed_a2),
            "a3_engine_rows": sum(engine_a3.values()),
            "a3_entity_names_matched": sum((named_engine & named_filed).values()),
            "a3_filed_rows": sum(filed_counter.values()),
            "a3_matched_rows": matched,
            "scoped_fields_equal": a2_equal and a3_equal,
        },
    }


def _declares_lot_account(facts_data: Optional[Mapping[str, Any]]) -> bool:
    return any(item.get("lots") for item in (facts_data or {}).get("accounts", []))


class ScheduleFaModule(ScheduleModule):
    schedule_id = "fa"
    title = "Schedule FA"
    required_policies = (PEAK_POLICY, MAPPING_POLICY)
    optional_policies = (DIVIDEND_POLICY,)
    typed_inputs = (
        TypedInput(
            name=ACCOUNT_FACTS_INPUT,
            schema_filename="schedule-fa-account-facts.schema.json",
            description=(
                "Reviewed account facts per foreign custodial account (indmoney, fidelity): "
                "opening date, status, nature of amount, lot security mapping, A2 method"
            ),
        ),
        TypedInput(
            name=VALUATION_INPUTS_INPUT,
            schema_filename="schedule-fa-valuation-inputs.schema.json",
            description=(
                "Evidence-bound daily prices, FX rates, and dividend schedule for valuing "
                "lot-based accounts"
            ),
        ),
    )
    review_checks = (
        "INDMoney peak, closing, income, and proceeds are vendor-reported INR values; the "
        "engine validates and maps them but does not re-derive them from prices.",
        "Repeated A3 rows are emitted as separate holdings, even when they conflict: confirm "
        "repeated entity/date rows are genuinely separate lots.",
        "Lot-account A3 gross income applies the approved per-share dividend schedule to each "
        "lot; confirm it against the dividends actually credited in the broker statements.",
        "Lot-account A2 'derived-from-lots' covers the valued holdings only (no cash); typed A2 "
        "values are checked only against that holdings floor.",
    )
    artifact_filenames = (
        "schedule-fa.json",
        "schedule-fa-a2.csv",
        "schedule-fa-a3.csv",
        "schedule-fa-audit.xlsx",
        "schedule-fa-provenance.json",
    )

    def blocks_schedule(self, blocker: Mapping[str, Any]) -> bool:
        blocker_id = str(blocker.get("blocker_id", ""))
        if blocker.get("section") == "schedule-fa-a3" and blocker_id.endswith(":security_id"):
            # Broker lot exports never state the security; the reviewed lot-account mapping
            # supplies it, and build() blocks lots that have no such mapping.
            return False
        if blocker.get("section") in FA_UPSTREAM_SECTIONS:
            return True
        if blocker_id.startswith("access:"):
            return True
        return (
            blocker_id.startswith("parser:")
            and blocker_code(blocker_id) in FA_UNPARSED_CONTENT_CODES
        )

    def compare_filed(self, comparable: Mapping[str, Any], filed: Mapping[str, Any]):
        return compare_with_filed(comparable, filed)

    def _lot_accounts(self, context, lot_events, facts_data, blockers):
        """Value lot events into at most one lot account. Returns (lot_accounts, valuation_meta)."""
        ay = context.assessment_year
        calendar_year = context.rules.schedule_fa_calendar_year
        configs = [
            item for item in (facts_data or {}).get("accounts", []) if item.get("lots")
        ]
        if not configs:
            return [], None
        if len(configs) > 1:
            blockers.append(_module_blocker(
                "schedule-fa-lot-account-ambiguous", ay,
                "Exactly one lot-valued foreign account",
                "Foreign-broker lot events carry no account identity, so they cannot be "
                "attributed when more than one account declares lots", "human-review"))
            return [], None
        config = configs[0]
        account_id = config["account_id"]
        lots_config = config["lots"]
        if any(event.closed for event in lot_events):
            blockers.append(_module_blocker(
                "schedule-fa-closed-lots-unsupported", ay,
                "Valuation of lots disposed of during calendar year %d" % calendar_year,
                "A closed-lot export is staged; disposals are not valued yet, so sold lots "
                "cannot be reported", "new-parser"))
            return [], None
        if lots_config.get("disposals_in_year") != "none":
            blockers.append(_module_blocker(
                "schedule-fa-lot-disposals-unattested", ay,
                "Attestation that account %s had no disposals in calendar year %d"
                % (account_id, calendar_year),
                "Only open lots are valued; account facts must state disposals_in_year: none",
                "manual-data-entry"))
            return [], None
        export = lots_config["export_sha256"]
        bound = [event for event in lot_events if event.evidence_sha256 == export]
        unbound = [event for event in lot_events if event.evidence_sha256 != export]
        if unbound or not bound:
            blockers.append(_module_blocker(
                "schedule-fa-lot-export-unbound", ay,
                "Every staged lot export bound to the reviewed lot account (lots.export_sha256)",
                "%d lot(s) come from an export not bound to account %s; %s"
                % (len(unbound), account_id,
                   "the bound export is not staged" if not bound else "remove or bind it"),
                "human-decision"))
            return [], None
        valuation_data = context.typed_inputs.get(VALUATION_INPUTS_INPUT)
        if valuation_data is None:
            blockers.append(_module_blocker(
                "schedule-fa-valuation-inputs-missing", ay,
                "Evidence-bound prices, FX rates, and dividends (--valuation-inputs)",
                "Lot-based account %s cannot be valued without them" % account_id,
                "new-source-evidence"))
            return [], None
        entitlement = context.approved_policies.get(DIVIDEND_POLICY)
        if entitlement is None:
            blockers.append(_module_blocker(
                "policy:%s" % DIVIDEND_POLICY, ay,
                "Approved policy decision for AY %s: %s" % (ay, DIVIDEND_POLICY),
                "Lot-account dividend income needs an approved entitlement rule",
                "policy-approval"))
            return [], None
        currency, fx_table, securities = _valuation_inputs(valuation_data)
        security_id = lots_config["security_id"]
        security = securities.get(security_id)
        lot_currencies = {event.currency for event in bound}
        if security is None or {security["currency"], currency} | lot_currencies != {currency}:
            blockers.append(_module_blocker(
                "schedule-fa-security-market-data-mismatch", ay,
                "Prices, dividends, FX series, and lots for security %s in one currency" % security_id,
                "The valuation inputs do not provide the mapped security, or its currency differs "
                "from the FX series or the lot export", "new-source-evidence"))
            return [], None
        paid_in_year = [
            event for event in security["dividends"]
            if date(calendar_year, 1, 1) <= event.pay_date <= date(calendar_year, 12, 31)
        ]
        if bool(paid_in_year) == security["no_dividends_declared"]:
            blockers.append(_module_blocker(
                "schedule-fa-dividends-undeclared", ay,
                "Dividends paid in calendar year %d for security %s, or an explicit "
                "no_dividends_declared (not both)" % (calendar_year, security_id),
                "The schedule has no payment in the year and no nil declaration, or declares nil "
                "while listing a payment in the year; absence is never read as zero",
                "manual-data-entry"))
            return [], None
        incomplete = [event.lot_id for event in bound if event.quantity is None or event.cost_basis is None]
        if incomplete:
            blockers.append(_module_blocker(
                "schedule-fa-lot-facts-incomplete", ay,
                "Quantity and cost basis for every foreign-broker lot",
                "%d lot(s) lack quantity or cost basis" % len(incomplete), "manual-data-entry"))
            return [], None
        year_end = date(calendar_year, 12, 31)
        held = [event for event in bound if event.acquired_on <= year_end]
        try:
            reconciled = fv.quantity_matches([event.quantity for event in held], lots_config["year_end_quantity"])
        except ArithmeticError:
            raise ValueError("Typed input --account-facts: year_end_quantity precision is not supported")
        if not reconciled:
            blockers.append(_module_blocker(
                "schedule-fa-lot-year-end-quantity-mismatch", ay,
                "Lots acquired by %s reconcile to the reviewed 31 December quantity for account %s"
                % (year_end.isoformat(), account_id),
                "The export's lots held at year end do not add up to lots.year_end_quantity; a lot "
                "sold after year end, a duplicate export, or a typo would cause this",
                "human-decision"))
            return [], None
        if not held:
            blockers.append(_module_blocker(
                "schedule-fa-lot-account-empty-in-year", ay,
                "Holdings of account %s during calendar year %d" % (account_id, calendar_year),
                "The bound export has no lot held during the year; an account open without "
                "holdings is not supported yet", "human-review"))
            return [], None
        facts = [
            fv.LotFact(event.lot_id, security_id, event.acquired_on, event.quantity, event.cost_basis)
            for event in bound
        ]
        valued, gaps = fv.value_lots(
            calendar_year, facts, {security_id: security["prices"]},
            {security_id: security["dividends"]}, fx_table, entitlement, security["holidays"],
        )
        if gaps:
            by_code = Counter(gap.code for gap in gaps)
            for code, count in sorted(by_code.items()):
                example = next(gap for gap in gaps if gap.code == code)
                blockers.append(_module_blocker(
                    "schedule-fa-valuation:%s" % code, ay,
                    "Complete price and FX coverage for every valued lot",
                    "%d gap(s) of type %s; first: lot %s %s"
                    % (count, code, example.lot_id, example.detail),
                    "new-source-evidence"))
            return [], None
        use_high = context.approved_policies[PEAK_POLICY] == "intraday-high"
        holdings = fv.lot_account_a2(valued, use_intraday_high=use_high) if valued else None
        a2_config = config.get("a2") or {}
        method = a2_config.get("method")
        if holdings is None:
            a2_values = None
        elif method == "derived-from-lots":
            a2_values = holdings
        elif method == "typed":
            a2_values = fv.LotAccountA2(
                Decimal(a2_config["peak_balance"]),
                Decimal(a2_config["closing_balance"]),
                Decimal(a2_config["gross_amount_paid_credited"]),
            )
            accepted = bool(a2_config.get("below_holdings_accepted"))
            for name, typed_value, floor in (
                ("peak", a2_values.peak_balance, holdings.peak_balance),
                ("closing", a2_values.closing_balance, holdings.closing_balance),
            ):
                if typed_value < floor and not accepted:
                    blockers.append(_module_blocker(
                        "schedule-fa-a2-below-holdings:%s:%s" % (account_id, name), ay,
                        "Typed A2 %s balance for account %s at least the valued holdings" % (name, account_id),
                        "The typed A2 %s balance is lower than the evidence-valued holdings in the "
                        "account; confirm the basis and set below_holdings_accepted, or use "
                        "derived-from-lots" % name,
                        "human-decision"))
        else:
            blockers.append(_module_blocker(
                "schedule-fa-a2-method-missing:%s" % account_id, ay,
                "A2 method (derived-from-lots or typed) for lot account %s" % account_id,
                "No A2 method is stated; A2 is never inferred", "manual-data-entry"))
            a2_values = None
        if a2_values is None:
            return [], None
        nature_code = config.get("nature_of_amount")
        lots = tuple(
            ForeignAssetLot(
                lot_id=item.lot_id,
                account_id=account_id,
                entity_id=lots_config["entity_name"],
                nature_of_interest=lots_config["nature_of_entity"],
                acquired_on=item.acquired_on,
                disposed_on=None,
                initial_value=item.initial_value,
                closing_value=item.closing_value,
                gross_income=item.gross_income,
                sale_proceeds=item.sale_proceeds,
                peak_observations=item.peak_observations,
            )
            for item in valued
        )
        lot_account = LotAccount(
            account_id=account_id,
            lots=lots,
            a2_row=ScheduleFaA2Row(
                account_id=account_id,
                peak_balance=a2_values.peak_balance,
                closing_balance=a2_values.closing_balance,
                gross_amount_paid_credited=a2_values.gross_amount_paid_credited,
                nature_of_amount=nature_code or "N",
            ),
        )
        meta = {
            "account_id": account_id,
            "a2_method": method,
            "dividend_entitlement": entitlement,
            "security_id": security_id,
            "valued_lot_count": len(valued),
            "valuation_inputs_sha256": canonical_sha256(valuation_data),
        }
        return [lot_account], meta

    def build(self, context: ScheduleContext) -> ScheduleBuild:
        ay = context.assessment_year
        calendar_year = context.rules.schedule_fa_calendar_year
        with sqlite3.connect(str(context.ledger_path)) as connection:
            records = fetch_schedule_fa_asset_records(connection)
            lot_events = fetch_lot_events(connection)
            record_provenance = _record_provenance(connection)
            lot_evidence = _lot_evidence_counts(connection)
        facts_data = context.typed_inputs.get(ACCOUNT_FACTS_INPUT)
        account_facts = account_facts_from_mapping(facts_data)

        module_blockers: List[Blocker] = []
        lot_accounts, valuation_meta = (
            self._lot_accounts(context, lot_events, facts_data, module_blockers)
            if lot_events or _declares_lot_account(facts_data)
            else ([], None)
        )
        snapshot = build_schedule_fa_snapshot(
            calendar_year=calendar_year,
            ay=ay,
            asset_records=records,
            peak_policy_value=context.approved_policies[PEAK_POLICY],
            mapping_policy_value=context.approved_policies[MAPPING_POLICY],
            account_facts=account_facts,
            # A declared lot account means the module owns (and has reported) lot blockers.
            fidelity_lot_event_count=0 if lot_accounts or _declares_lot_account(facts_data) else len(lot_events),
            lot_accounts=lot_accounts,
        )
        blockers = list(snapshot.blockers) + module_blockers
        if not records and not lot_events:
            blockers.append(_module_blocker(
                NO_EVIDENCE_CODE, ay,
                "At least one supported Fidelity or INDMoney source contributing Schedule FA "
                "facts for calendar year %d" % calendar_year,
                "No evidence in this run produced Schedule FA records or foreign asset lots; an "
                "empty schedule is never inferred from absent evidence",
                "new-source-evidence"))

        contributions: Dict[str, Dict[str, int]] = {}
        for record in records:
            for item in record_provenance.get(record.record_id, []):
                bucket = contributions.setdefault(item["evidence_id"], {})
                bucket["schedule_fa_records"] = bucket.get("schedule_fa_records", 0) + 1
        for evidence_id, count in lot_evidence.items():
            contributions.setdefault(evidence_id, {})["foreign_asset_lots"] = count

        complete = snapshot.complete and not blockers
        snapshot_json = schedule_fa_snapshot_to_json(snapshot)
        artifacts: Tuple[Tuple[str, bytes], ...] = ()
        if complete:
            artifacts = self._artifacts(
                snapshot_json, records, set(snapshot.used_record_ids), record_provenance,
                facts_data, lot_events, valuation_meta,
            )
        consumed = {
            "account_facts": facts_data,
            "calendar_year": calendar_year,
            "lot_events": [
                {
                    "acquired_on": event.acquired_on,
                    "closed": event.closed,
                    "cost_basis": event.cost_basis,
                    "currency": event.currency,
                    "evidence_id": event.evidence_id,
                    "locator": event.locator,
                    "lot_id": event.lot_id,
                    "quantity": event.quantity,
                }
                for event in lot_events
            ],
            "record_provenance": {key: record_provenance[key] for key in sorted(record_provenance)},
            "records": [_record_json(item) for item in sorted(records, key=lambda r: r.record_id)],
            "valuation_inputs": context.typed_inputs.get(VALUATION_INPUTS_INPUT),
        }
        summary = {
            "a2_row_count": len(snapshot_json["a2_rows"]),
            "a3_row_count": len(snapshot_json["a3_rows"]),
            "account_fact_count": len(account_facts),
            "calendar_year": calendar_year,
            "foreign_asset_lot_count": len(lot_events),
            "lot_account_a2_method": valuation_meta["a2_method"] if valuation_meta else None,
            "peak_valuation_policy": snapshot.peak_valuation_policy,
            "schedule_fa_record_count": len(records),
            "valued_lot_count": valuation_meta["valued_lot_count"] if valuation_meta else 0,
        }
        return ScheduleBuild(
            complete=complete,
            blockers=tuple(sorted(blockers, key=lambda item: item.blocker_id)),
            artifacts=artifacts,
            consumed_inputs=consumed,
            summary=summary,
            evidence_contributions=contributions,
            comparable=snapshot_json if complete else None,
        )

    def _artifacts(
        self,
        snapshot_json: Mapping[str, Any],
        records: Sequence[ScheduleFaAssetRecord],
        used: set,
        record_provenance: Mapping[str, List[Dict[str, str]]],
        facts_data: Optional[Mapping[str, Any]],
        lot_events: Sequence[LotEvent],
        valuation_meta: Optional[Mapping[str, Any]],
    ) -> Tuple[Tuple[str, bytes], ...]:
        a2_records: Dict[str, List[str]] = {}
        for record in records:
            if record.section == "A2" and record.record_id in used:
                account_id = record.account_id or record.country_code or record.country_name
                a2_records.setdefault(account_id, []).append(record.record_id)
        facts_sha = canonical_sha256(facts_data) if facts_data else None
        fact_pointers = {
            str(item["account_id"]): "/accounts/%d" % index
            for index, item in enumerate((facts_data or {}).get("accounts", []))
        }
        lot_rows = {event.lot_id: event for event in lot_events}

        def typed_lineage(account_id: str) -> Optional[Dict[str, str]]:
            if account_id not in fact_pointers:
                return None
            return {"pointer": fact_pointers[account_id], "sha256": facts_sha, "typed_input": ACCOUNT_FACTS_INPUT}

        def a2_provenance(account_id: str) -> List[Dict[str, str]]:
            return sorted(
                (item for record_id in a2_records.get(account_id, []) for item in record_provenance.get(record_id, [])),
                key=lambda item: (item["evidence_id"], item["locator"]),
            )

        def a3_provenance(row: Mapping[str, Any]) -> List[Dict[str, str]]:
            items = []
            for source_id in row["source_lot_ids"]:
                if source_id in lot_rows:
                    event = lot_rows[source_id]
                    items.append({
                        "evidence_id": event.evidence_id,
                        "locator": event.locator,
                        "parser_id": "fidelity-lots-csv",
                        "parser_version": event.parser_version,
                        "valuation_inputs_sha256": valuation_meta["valuation_inputs_sha256"],
                    })
                else:
                    items.extend(record_provenance.get(source_id, []))
            return sorted(items, key=lambda item: (item["evidence_id"], item["locator"]))

        def a2_text(account_id: str) -> str:
            parts = [_provenance_text(a2_provenance(account_id))] if a2_records.get(account_id) else []
            lineage = typed_lineage(account_id)
            if lineage:
                parts.append("account_facts=%s#%s" % (lineage["typed_input"], lineage["pointer"]))
            if valuation_meta and valuation_meta["account_id"] == account_id:
                parts.append("a2_method=%s" % valuation_meta["a2_method"])
            return ";".join(parts) or "unavailable"

        a2_rows = snapshot_json["a2_rows"]
        a3_rows = snapshot_json["a3_rows"]
        provenance_doc = {
            "a2_rows": {
                row["account_id"]: {
                    "account_facts": typed_lineage(row["account_id"]),
                    "a2_method": (
                        valuation_meta["a2_method"]
                        if valuation_meta and valuation_meta["account_id"] == row["account_id"]
                        else "source-stated"
                    ),
                    "source_fields": a2_provenance(row["account_id"]),
                }
                for row in a2_rows
            },
            "a3_rows": {row["row_id"]: a3_provenance(row) for row in a3_rows},
            "calendar_year": snapshot_json["calendar_year"],
            "valuation": valuation_meta,
        }
        a2_csv = canonical_csv_bytes(
            (dict(row, source="schedule-fa-bridge", provenance=a2_text(row["account_id"])) for row in a2_rows),
            (
                "account_id", "institution_name", "status", "opened_on", "peak_balance",
                "closing_balance", "gross_amount_paid_credited", "nature_of_amount", "source",
                "provenance",
            ),
            sort_by=("account_id",),
        )
        a3_csv = canonical_csv_bytes(
            (
                dict(
                    {key: value for key, value in row.items() if key != "source_lot_ids"},
                    source_lot_ids=";".join(row["source_lot_ids"]),
                    source="schedule-fa-bridge",
                    provenance=_provenance_text(a3_provenance(row)),
                )
                for row in a3_rows
            ),
            (
                "row_id", "account_id", "entity_id", "nature_of_interest", "acquisition_date",
                "initial_value", "peak_value", "closing_value", "gross_income", "sale_proceeds",
                "source_lot_ids", "source", "provenance",
            ),
            sort_by=("row_id",),
        )
        workbook = build_audit_workbook_bytes(
            AuditWorkbookSpec(
                title="Schedule FA deterministic audit",
                sheets=(
                    _schedule_fa_a2_audit_sheet(a2_rows, lambda row: a2_text(row["account_id"])),
                    schedule_fa_a3_audit_sheet(
                        a3_rows, "schedule-fa-bridge", lambda row: _provenance_text(a3_provenance(row))
                    ),
                ),
                metadata={"calendar_year": str(snapshot_json["calendar_year"])},
            )
        )
        snapshot_bytes = canonical_json_bytes(snapshot_json)
        validate_against_schema(json.loads(snapshot_bytes), "schedule-fa.schema.json", "schedule-fa.json")
        return (
            ("schedule-fa-a2.csv", a2_csv),
            ("schedule-fa-a3.csv", a3_csv),
            ("schedule-fa-audit.xlsx", workbook),
            ("schedule-fa-provenance.json", canonical_json_bytes(provenance_doc)),
            ("schedule-fa.json", snapshot_bytes),
        )


MODULE = ScheduleFaModule()
