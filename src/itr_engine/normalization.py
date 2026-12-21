"""Source parser orchestration into canonical events, blockers, and reconciliations."""

import json
import io
import subprocess
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import List, Optional, Tuple

from .compute.salary import SalaryInput, compute_salary
from .ids import economic_event_id, source_assertion_id
from .intake import Accessibility, EvidenceManifest
from .ledger import (
    CapitalGainRecord,
    EventStatus,
    ForeignTaxRecord,
    NormalizedEvent,
    ScheduleFaAssetRecord,
    missing_capital_gain_blockers,
    missing_event_blockers,
    missing_foreign_tax_blockers,
    missing_schedule_fa_blockers,
)
from .models import Blocker, BlockerSeverity, EvidenceRef, Provenance
from .parsers import parse_bank_csv, parse_prefill_json
from .parsers import (
    parse_fidelity_closed_lots_csv,
    parse_fidelity_open_lots_csv,
    parse_fidelity_statement_text,
    parse_form1042s_pdf,
    parse_indmoney_xlsx,
    parse_legacy_bank_xls,
    parse_zerodha_xlsx,
)
from .parsers.common import ParserError, RecordProvenance, normalize_label
from .reconcile import Assertion, ReconciliationResult, reconcile_assertions
from .rules import AssessmentYearRules


ZERO = Decimal("0")
INDMONEY_FA_ACCOUNT_ID = "indmoney"
INDMONEY_FA_ROW_CODES = frozenset(
    {
        "conflicting-a2-field",
        "conflicting-schedule-fa-as-on",
        "conflicting-schedule-fa-header",
        "malformed-schedule-fa-as-on",
        "malformed-schedule-fa-row",
        "unrecognized-schedule-fa-row",
    }
)


@dataclass(frozen=True)
class NormalizationResult:
    events: Tuple[NormalizedEvent, ...]
    blockers: Tuple[Blocker, ...]
    reconciliations: Tuple[ReconciliationResult, ...]
    capital_gain_records: Tuple[CapitalGainRecord, ...] = ()
    schedule_fa_asset_records: Tuple[ScheduleFaAssetRecord, ...] = ()
    foreign_tax_records: Tuple[ForeignTaxRecord, ...] = ()


def _fy_end(financial_year: str) -> date:
    start = int(financial_year.split("-", 1)[0])
    return date(start + 1, 3, 31)


def _provenance(
    evidence_identifier: str,
    content_sha256: str,
    parser_provenance: RecordProvenance,
    normalization_rule: str,
) -> Provenance:
    return Provenance(
        source=EvidenceRef(
            evidence_id=evidence_identifier,
            content_sha256=content_sha256,
            locator=parser_provenance.locator.display(),
        ),
        parser_id=parser_provenance.parser_id,
        parser_version=parser_provenance.parser_version,
        normalization_rule=normalization_rule,
        normalization_version="1.0.0",
    )


def _blocker(
    evidence_identifier: str,
    ay: str,
    section: str,
    code: str,
    reason: str,
    severity: BlockerSeverity = BlockerSeverity.BLOCKING,
    resolution_kind: Optional[str] = None,
) -> Blocker:
    if resolution_kind is None:
        if "parser" in code or code.startswith("unsupported-"):
            resolution_kind = "new-parser"
        elif any(
            marker in code
            for marker in ("missing", "identity", "date", "field")
        ):
            resolution_kind = "manual-data-entry"
        else:
            resolution_kind = "human-review"
    return Blocker(
        blocker_id="parser:%s:%s" % (code, evidence_identifier),
        ay=ay,
        section=section,
        severity=severity,
        requirement="Supported, complete parser output for %s" % evidence_identifier,
        reason=reason,
        resolution_kind=resolution_kind,
    )


def normalize_evidence(
    root: Path,
    manifest: EvidenceManifest,
    rules: AssessmentYearRules,
) -> NormalizationResult:
    root = Path(root).resolve()
    events: List[NormalizedEvent] = []
    blockers: List[Blocker] = []
    reconciliations: List[ReconciliationResult] = []
    capital_gain_records: List[CapitalGainRecord] = []
    schedule_fa_asset_records: List[ScheduleFaAssetRecord] = []
    foreign_tax_records: List[ForeignTaxRecord] = []
    bank_assertions = []
    prefill_interest_assertion = None
    dividend_assertions = []
    prefill_dividend_assertion = None
    fy_end = _fy_end(rules.financial_year)
    seen_evidence = set()

    for item in manifest.files:
        if item.evidence_id in seen_evidence:
            continue
        seen_evidence.add(item.evidence_id)
        if item.accessibility != Accessibility.READABLE:
            continue
        path = root / item.relative_path
        suffix = path.suffix.lower()
        try:
            if suffix == ".json":
                document = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(document, dict) or not {
                    "form24q",
                    "form26as",
                }.issubset(document):
                    blockers.append(
                        _blocker(
                            item.evidence_id,
                            rules.assessment_year,
                            "Intake",
                            "unsupported-json",
                            "Readable JSON is not a supported prefill structure",
                            BlockerSeverity.WARNING,
                        )
                    )
                    continue
                parsed = parse_prefill_json(document)
                salary = compute_salary(
                    SalaryInput(
                        section_17_1={
                            "component-%d" % index: value
                            for index, value in enumerate(
                                parsed.section_17_1_components,
                                start=1,
                            )
                        },
                        section_17_2={
                            "component-%d" % index: value
                            for index, value in enumerate(
                                parsed.section_17_2_components,
                                start=1,
                            )
                        },
                        section_17_3={
                            "component-%d" % index: value
                            for index, value in enumerate(
                                parsed.section_17_3_components,
                                start=1,
                            )
                        },
                        exemptions={"aggregate": parsed.total_allowances_exempt},
                        section_16_deductions={
                            "entertainment": parsed.entertainment_allowance,
                            "professional-tax": parsed.professional_tax,
                        },
                    ),
                    rules.new_regime,
                )
                salary_provenance = _provenance(
                    item.evidence_id,
                    item.content_sha256,
                    parsed.provenance,
                    "salary.prefill-components",
                )
                events.append(
                    NormalizedEvent(
                        event_id=economic_event_id(
                            "salary",
                            {
                                "financial_year": rules.financial_year,
                                "institution": "employer-aggregate",
                            },
                        ),
                        event_type="income",
                        event_date=fy_end,
                        reporting_period="FY%s" % rules.financial_year,
                        institution="employer-aggregate",
                        income_asset_type="salary",
                        currency="INR",
                        gross_amount=salary.taxable_salary,
                        cost_basis=None,
                        transfer_expense=None,
                        tax_withheld=None,
                        quantity=None,
                        security_id=None,
                        lot_id=None,
                        exchange_rate=None,
                        exchange_rate_date=None,
                        holding_period_days=None,
                        indian_tax_classification="salary",
                        status=EventStatus.RECONCILED,
                        provenance=(salary_provenance,),
                    )
                )
                if salary.standard_deduction != parsed.standard_deduction:
                    blockers.append(
                        _blocker(
                            item.evidence_id,
                            rules.assessment_year,
                            "Salary",
                            "standard-deduction-conflict",
                            "Prefill standard deduction conflicts with AY rules",
                        )
                    )
                prefill_interest_assertion = Assertion(
                    assertion_id=source_assertion_id(
                        item.evidence_id,
                        parsed.provenance.locator.display(),
                        "savings-interest",
                    ),
                    value=parsed.savings_interest,
                    source_class="government-prefill",
                )
                prefill_dividend_assertion = Assertion(
                    assertion_id=source_assertion_id(
                        item.evidence_id,
                        parsed.provenance.locator.display(),
                        "domestic-dividend",
                    ),
                    value=parsed.dividend_gross,
                    source_class="government-prefill",
                )
                for income_type, amount in (
                    ("bank-interest", parsed.savings_interest),
                    ("domestic-dividend", parsed.dividend_gross),
                ):
                    events.append(
                        NormalizedEvent(
                            event_id=economic_event_id(
                                "annual-income-aggregate",
                                {
                                    "financial_year": rules.financial_year,
                                    "income_type": income_type,
                                    "source": "government-prefill",
                                },
                            ),
                            event_type="income",
                            event_date=fy_end,
                            reporting_period="FY%s" % rules.financial_year,
                            institution="government-prefill",
                            income_asset_type=income_type,
                            currency="INR",
                            gross_amount=amount,
                            cost_basis=None,
                            transfer_expense=None,
                            tax_withheld=ZERO,
                            quantity=None,
                            security_id=None,
                            lot_id=None,
                            exchange_rate=None,
                            exchange_rate_date=None,
                            holding_period_days=None,
                            indian_tax_classification="other-sources",
                            status=EventStatus.NEEDS_REVIEW,
                            provenance=(salary_provenance,),
                        )
                    )
                    blockers.append(
                        _blocker(
                            item.evidence_id,
                            rules.assessment_year,
                            "Other Sources",
                            "%s-dates-missing" % income_type,
                            "Annual prefill aggregate lacks event dates required for 234C",
                        )
                    )
            elif suffix == ".csv":
                header = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()[:2]
                normalized_header = normalize_label(" ".join(header))
                if "date acquired" in normalized_header:
                    closed_export = "date sold" in normalized_header
                    lots_result = (
                        parse_fidelity_closed_lots_csv(path.read_bytes(), strict=True)
                        if closed_export
                        else parse_fidelity_open_lots_csv(path.read_bytes(), strict=True)
                    )
                    for index, lot in enumerate(lots_result.lots, start=1):
                        event_provenance = _provenance(
                            item.evidence_id,
                            item.content_sha256,
                            lot.provenance,
                            "fidelity.lot",
                        )
                        lot_identifier = "%s:row:%d" % (item.evidence_id, index)
                        events.append(
                            NormalizedEvent(
                                # The source row is part of the identity: identical lots
                                # (same date, quantity, cost) are distinct holdings and must
                                # never collapse into one ledger event.
                                event_id=economic_event_id(
                                    "foreign-asset-lot",
                                    {
                                        "acquired": lot.acquired_date,
                                        "cost": lot.cost_basis,
                                        "lot": lot_identifier,
                                        "quantity": lot.quantity,
                                        "security": "unresolved-foreign-security",
                                    },
                                ),
                                event_type="asset-lot",
                                event_date=lot.acquired_date,
                                reporting_period="CY%d"
                                % rules.schedule_fa_calendar_year,
                                institution="foreign-broker",
                                # Closed-lot exports describe disposals, never year-end holdings.
                                income_asset_type=(
                                    "foreign-equity-closed" if closed_export else "foreign-equity"
                                ),
                                currency="USD",
                                gross_amount=lot.proceeds,
                                cost_basis=lot.cost_basis,
                                transfer_expense=lot.transfer_fee,
                                tax_withheld=None,
                                quantity=lot.quantity,
                                security_id=None,
                                lot_id=lot_identifier,
                                exchange_rate=None,
                                exchange_rate_date=None,
                                holding_period_days=None,
                                indian_tax_classification="schedule-fa-a3",
                                status=EventStatus.NEEDS_REVIEW,
                                provenance=(event_provenance,),
                            )
                        )
                    continue
                parsed = parse_bank_csv(path.read_bytes(), strict=True)
                for credit in parsed.interest_credits:
                    event_provenance = _provenance(
                        item.evidence_id,
                        item.content_sha256,
                        credit.provenance,
                        "bank.interest-credit",
                    )
                    event = NormalizedEvent(
                        event_id=economic_event_id(
                            "bank-interest",
                            {
                                "date": credit.transaction_date,
                                "gross": credit.amount,
                                "institution": "unresolved-bank",
                            },
                        ),
                        event_type="income",
                        event_date=credit.transaction_date,
                        reporting_period="FY%s" % rules.financial_year,
                        institution="bank",
                        income_asset_type="bank-interest",
                        currency="INR",
                        gross_amount=credit.amount,
                        cost_basis=None,
                        transfer_expense=None,
                        tax_withheld=ZERO,
                        quantity=None,
                        security_id=None,
                        lot_id=None,
                        exchange_rate=None,
                        exchange_rate_date=None,
                        holding_period_days=None,
                        indian_tax_classification="other-sources",
                        status=EventStatus.VERIFIED,
                        provenance=(event_provenance,),
                    )
                    events.append(event)
                    bank_assertions.append(
                        Assertion(
                            assertion_id=source_assertion_id(
                                item.evidence_id,
                                credit.provenance.locator.display(),
                                "savings-interest",
                            ),
                            value=credit.amount,
                            source_class="primary-bank",
                        )
                    )
                    blockers.append(
                        _blocker(
                            item.evidence_id,
                            rules.assessment_year,
                            "Other Sources",
                            "bank-institution-identity-missing",
                            "Bank event requires a stable institution/account identifier",
                        )
                    )
            elif suffix in (".xlsx", ".xlsm"):
                raw = path.read_bytes()
                try:
                    indmoney = parse_indmoney_xlsx(raw, strict=False)
                except (ParserError, ValueError):
                    indmoney = None
                prefer_indmoney = indmoney is not None and bool(
                    indmoney.foreign_assets or indmoney.foreign_tax_rows
                )
                try:
                    zerodha = (
                        None
                        if prefer_indmoney
                        else parse_zerodha_xlsx(raw, strict=True)
                    )
                except (ParserError, ValueError):
                    zerodha = None
                if zerodha is not None and (
                    zerodha.trades or zerodha.summaries or zerodha.dividends
                ):
                    for trade in zerodha.trades:
                        if trade.exit_date is None:
                            blockers.append(
                                _blocker(
                                    item.evidence_id,
                                    rules.assessment_year,
                                    "Capital Gains",
                                    "trade-exit-date-missing",
                                    "Trade row lacks exit date",
                                )
                            )
                            continue
                        event_provenance = _provenance(
                            item.evidence_id,
                            item.content_sha256,
                            trade.provenance,
                            "zerodha.trade",
                        )
                        events.append(
                            NormalizedEvent(
                                event_id=economic_event_id(
                                    "domestic-disposal",
                                    {
                                        "date": trade.exit_date,
                                        "gross": trade.sell_value,
                                        "cost": trade.buy_value,
                                        "quantity": trade.quantity,
                                        "security": trade.security_id,
                                    },
                                ),
                                event_type="capital-disposal",
                                event_date=trade.exit_date,
                                reporting_period="FY%s" % rules.financial_year,
                                institution="domestic-broker",
                                income_asset_type=trade.category,
                                currency="INR",
                                gross_amount=trade.sell_value,
                                cost_basis=trade.buy_value,
                                transfer_expense=None,
                                tax_withheld=None,
                                quantity=trade.quantity,
                                security_id=trade.security_id,
                                lot_id=None,
                                exchange_rate=None,
                                exchange_rate_date=None,
                                holding_period_days=(
                                    int(trade.holding_period)
                                    if trade.holding_period is not None
                                    else None
                                ),
                                indian_tax_classification=trade.category,
                                status=EventStatus.NEEDS_REVIEW,
                                provenance=(event_provenance,),
                            )
                        )
                    for dividend in zerodha.dividends:
                        if dividend.transaction_date is None:
                            blockers.append(
                                _blocker(
                                    item.evidence_id,
                                    rules.assessment_year,
                                    "Other Sources",
                                    "dividend-date-missing",
                                    "Zerodha dividend row lacks transaction date",
                                )
                            )
                            continue
                        event_provenance = _provenance(
                            item.evidence_id,
                            item.content_sha256,
                            dividend.provenance,
                            "zerodha.dividend",
                        )
                        events.append(
                            NormalizedEvent(
                                event_id=economic_event_id(
                                    "domestic-dividend",
                                    {
                                        "date": dividend.transaction_date,
                                        "gross": dividend.amount,
                                        "security": dividend.security_id,
                                    },
                                ),
                                event_type="income",
                                event_date=dividend.transaction_date,
                                reporting_period="FY%s" % rules.financial_year,
                                institution="domestic-broker",
                                income_asset_type="domestic-dividend",
                                currency="INR",
                                gross_amount=dividend.amount,
                                cost_basis=None,
                                transfer_expense=None,
                                tax_withheld=ZERO,
                                quantity=None,
                                security_id=dividend.security_id,
                                lot_id=None,
                                exchange_rate=None,
                                exchange_rate_date=None,
                                holding_period_days=None,
                                indian_tax_classification="other-sources",
                                status=EventStatus.VERIFIED,
                                provenance=(event_provenance,),
                            )
                        )
                        dividend_assertions.append(
                            Assertion(
                                assertion_id=source_assertion_id(
                                    item.evidence_id,
                                    dividend.provenance.locator.display(),
                                    "domestic-dividend",
                                ),
                                value=dividend.amount,
                                source_class="primary-broker",
                            )
                        )
                    continue
                if indmoney is None:
                    indmoney = parse_indmoney_xlsx(raw, strict=False)
                for parser_blocker in indmoney.blockers:
                    fa_row = parser_blocker.code in INDMONEY_FA_ROW_CODES
                    blockers.append(
                        _blocker(
                            item.evidence_id,
                            rules.assessment_year,
                            "Schedule FA" if fa_row else "Capital Gains",
                            parser_blocker.code,
                            parser_blocker.reason,
                            resolution_kind=(
                                "human-decision"
                                if parser_blocker.code == "conflicting-a2-field"
                                else None
                            ),
                        )
                    )
                for income in indmoney.income_rows:
                    event_provenance = _provenance(
                        item.evidence_id,
                        item.content_sha256,
                        income.provenance,
                        "indmoney.foreign-income",
                    )
                    events.append(
                        NormalizedEvent(
                            event_id=economic_event_id(
                                "foreign-income",
                                {
                                    "date": income.transaction_date,
                                    "gross": income.gross,
                                    "category": income.category,
                                    "institution": "indmoney",
                                },
                            ),
                            event_type="income",
                            event_date=income.transaction_date,
                            reporting_period="FY%s" % rules.financial_year,
                            institution="foreign-broker",
                            income_asset_type="foreign-%s" % income.category,
                            currency="INR",
                            gross_amount=income.gross,
                            cost_basis=None,
                            transfer_expense=None,
                            tax_withheld=income.withholding or ZERO,
                            quantity=None,
                            security_id=None,
                            lot_id=None,
                            exchange_rate=None,
                            exchange_rate_date=None,
                            holding_period_days=None,
                            indian_tax_classification="fsi-other-sources",
                            status=EventStatus.NEEDS_REVIEW,
                            provenance=(event_provenance,),
                        )
                    )
                for gain in indmoney.capital_gains:
                    gain_provenance = _provenance(
                        item.evidence_id,
                        item.content_sha256,
                        gain.provenance,
                        "indmoney.capital-gain",
                    )
                    capital_gain_records.append(
                        CapitalGainRecord(
                            record_id=economic_event_id(
                                "indmoney-capital-gain",
                                {
                                    "evidence": item.evidence_id,
                                    "locator": gain.provenance.locator.display(),
                                    "category": gain.category,
                                    "gross_sale": gain.gross_sale,
                                    "cost_basis": gain.cost_basis,
                                },
                            ),
                            category=gain.category,
                            acquisition_date=gain.acquisition_date,
                            sale_date=gain.sale_date,
                            sale_quarter=gain.sale_quarter,
                            gross_sale=gain.gross_sale,
                            cost_basis=gain.cost_basis,
                            transfer_expense=gain.transfer_expense,
                            disallowed_losses=gain.disallowed_losses,
                            reported_gain=gain.gain,
                            provenance=(gain_provenance,),
                        )
                    )
                for asset in indmoney.foreign_assets:
                    asset_provenance = _provenance(
                        item.evidence_id,
                        item.content_sha256,
                        asset.provenance,
                        "indmoney.schedule-fa",
                    )
                    schedule_fa_asset_records.append(
                        ScheduleFaAssetRecord(
                            record_id=economic_event_id(
                                "indmoney-schedule-fa",
                                {
                                    "evidence": item.evidence_id,
                                    "locator": asset.provenance.locator.display(),
                                    "section": asset.section,
                                    "country_code": asset.country_code,
                                    "country_name": asset.country_name,
                                },
                            ),
                            section=asset.section,
                            country_code=asset.country_code,
                            country_name=asset.country_name,
                            entity_identity=asset.institution_name,
                            acquisition_date=asset.acquisition_date,
                            initial_value=asset.initial_value,
                            peak_value=asset.peak_value,
                            closing_value=asset.closing_value,
                            gross_income=asset.gross_income,
                            gross_proceeds=asset.gross_proceeds,
                            provenance=(asset_provenance,),
                            account_id=INDMONEY_FA_ACCOUNT_ID,
                            account_status=asset.account_status,
                            account_opened_on=asset.account_opened_on,
                            nature_of_amount=asset.nature_of_amount,
                            nature_of_entity=asset.nature_of_entity,
                        )
                    )
                if indmoney.foreign_assets:
                    year_end = date(rules.schedule_fa_calendar_year, 12, 31)
                    if indmoney.schedule_fa_as_on is None:
                        blockers.append(
                            _blocker(
                                item.evidence_id,
                                rules.assessment_year,
                                "Schedule FA",
                                "indmoney-schedule-fa-as-on-missing",
                                "INDMoney Schedule FA rows do not state the date they are as on; "
                                "coverage of calendar year %d cannot be established"
                                % rules.schedule_fa_calendar_year,
                                resolution_kind="new-source-evidence",
                            )
                        )
                    elif indmoney.schedule_fa_as_on != year_end:
                        blockers.append(
                            _blocker(
                                item.evidence_id,
                                rules.assessment_year,
                                "Schedule FA",
                                "indmoney-schedule-fa-period-mismatch",
                                "INDMoney Schedule FA report is not as on %s, so its closing "
                                "values and peaks do not cover calendar year %d"
                                % (year_end.isoformat(), rules.schedule_fa_calendar_year),
                                resolution_kind="new-source-evidence",
                            )
                        )
                for tax_row in indmoney.foreign_tax_rows:
                    tax_provenance = _provenance(
                        item.evidence_id,
                        item.content_sha256,
                        tax_row.provenance,
                        "indmoney.foreign-tax",
                    )
                    foreign_tax_records.append(
                        ForeignTaxRecord(
                            record_id=economic_event_id(
                                "indmoney-foreign-tax",
                                {
                                    "evidence": item.evidence_id,
                                    "locator": tax_row.provenance.locator.display(),
                                    "schedule": tax_row.schedule,
                                },
                            ),
                            schedule=tax_row.schedule,
                            country_code=tax_row.country_code,
                            country_name=tax_row.country_name,
                            income_head=tax_row.income_head,
                            income=tax_row.income,
                            income_stated_nil=tax_row.income_stated_nil,
                            foreign_tax=tax_row.foreign_tax,
                            foreign_tax_stated_nil=tax_row.foreign_tax_stated_nil,
                            indian_tax=tax_row.indian_tax,
                            indian_tax_stated_nil=tax_row.indian_tax_stated_nil,
                            relief_claimed=tax_row.relief_claimed,
                            relief_claimed_stated_nil=tax_row.relief_claimed_stated_nil,
                            status=tax_row.status,
                            provenance=(tax_provenance,),
                            currency="INR",
                        )
                    )
                collection_blockers = (
                    (
                        bool(
                            indmoney.trading_rows
                            or indmoney.trading_summaries
                            or indmoney.trading_charges
                        ),
                        "Business Income",
                        "indmoney-trading-not-normalized",
                        "INDMoney trading rows are not normalized into the ledger",
                    ),
                )
                for present, section, code, reason in collection_blockers:
                    if present:
                        blockers.append(
                            _blocker(
                                item.evidence_id,
                                rules.assessment_year,
                                section,
                                code,
                                reason,
                            )
                        )
            elif suffix == ".xls":
                parsed = parse_legacy_bank_xls(path.read_bytes(), strict=True)
                if parsed.blockers:
                    raise ParserError("Legacy XLS parser blocker")
                for credit in parsed.interest_credits:
                    event_provenance = _provenance(
                        item.evidence_id,
                        item.content_sha256,
                        credit.provenance,
                        "bank.interest-credit",
                    )
                    events.append(
                        NormalizedEvent(
                            event_id=economic_event_id(
                                "bank-interest",
                                {
                                    "date": credit.transaction_date,
                                    "gross": credit.amount,
                                    "institution": "unresolved-bank",
                                },
                            ),
                            event_type="income",
                            event_date=credit.transaction_date,
                            reporting_period="FY%s" % rules.financial_year,
                            institution="bank",
                            income_asset_type="bank-interest",
                            currency="INR",
                            gross_amount=credit.amount,
                            cost_basis=None,
                            transfer_expense=None,
                            tax_withheld=ZERO,
                            quantity=None,
                            security_id=None,
                            lot_id=None,
                            exchange_rate=None,
                            exchange_rate_date=None,
                            holding_period_days=None,
                            indian_tax_classification="other-sources",
                            status=EventStatus.VERIFIED,
                            provenance=(event_provenance,),
                        )
                    )
                    bank_assertions.append(
                        Assertion(
                            assertion_id=source_assertion_id(
                                item.evidence_id,
                                credit.provenance.locator.display(),
                                "savings-interest",
                            ),
                            value=credit.amount,
                            source_class="primary-bank",
                        )
                    )
                    blockers.append(
                        _blocker(
                            item.evidence_id,
                            rules.assessment_year,
                            "Other Sources",
                            "bank-institution-identity-missing",
                            "Bank event requires a stable institution/account identifier",
                        )
                    )
            elif suffix == ".pdf":
                raw_pdf = path.read_bytes()
                result = subprocess.run(
                    ["pdftotext", "-layout", str(path), "-"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=60,
                )
                if result.returncode != 0:
                    raise ParserError("PDF text extraction failed")
                normalized_pdf_text = normalize_label(
                    result.stdout.decode("utf-8", errors="replace")
                )
                if "form 1042 s" in normalized_pdf_text:
                    form = parse_form1042s_pdf(raw_pdf)
                    for record in form.records:
                        provenances = tuple(
                            _provenance(
                                item.evidence_id,
                                item.content_sha256,
                                provenance,
                                "form1042s.foreign-tax",
                            )
                            for provenance in record.provenances
                        )
                        foreign_tax_records.append(
                            ForeignTaxRecord(
                                record_id=economic_event_id(
                                    "form-1042s",
                                    {
                                        "evidence": item.evidence_id,
                                        "income_code": record.income_code,
                                        "gross_income": record.gross_income,
                                        "federal_tax_withheld": (
                                            record.federal_tax_withheld
                                        ),
                                    },
                                ),
                                schedule="Form 1042-S",
                                country_code="US",
                                country_name="United States",
                                income_head="other-sources",
                                income=record.gross_income,
                                income_stated_nil=False,
                                foreign_tax=record.federal_tax_withheld,
                                foreign_tax_stated_nil=False,
                                indian_tax=None,
                                indian_tax_stated_nil=False,
                                relief_claimed=None,
                                relief_claimed_stated_nil=False,
                                status="income-code:%s" % record.income_code,
                                provenance=provenances,
                                currency="USD",
                            )
                        )
                        blockers.append(
                            _blocker(
                                item.evidence_id,
                                rules.assessment_year,
                                "Schedule FSI",
                                "form1042s-inr-conversion-required",
                                (
                                    "Form 1042-S provides annual USD totals; "
                                    "enter or derive transaction-linked INR "
                                    "gross income and withholding"
                                ),
                                resolution_kind="manual-data-entry",
                            )
                        )
                    continue
                try:
                    statement = parse_fidelity_statement_text(
                        result.stdout,
                        strict=True,
                    )
                except (ParserError, ValueError):
                    required = "form 1042 s" in normalized_pdf_text
                    blockers.append(
                        _blocker(
                            item.evidence_id,
                            rules.assessment_year,
                            "Intake",
                            (
                                "missing-1042s-parser"
                                if required
                                else "unsupported-readable-pdf"
                            ),
                            (
                                "Required foreign withholding PDF has no parser"
                                if required
                                else "Readable supplemental PDF is not normalized"
                            ),
                            (
                                BlockerSeverity.BLOCKING
                                if required
                                else BlockerSeverity.WARNING
                            ),
                        )
                    )
                    continue
                for distribution in statement.transactions:
                    if distribution.gross is None:
                        blockers.append(
                            _blocker(
                                item.evidence_id,
                                rules.assessment_year,
                                "Other Sources",
                                "fidelity-distribution-gross-missing",
                                "Fidelity distribution row lacks gross amount",
                            )
                        )
                        continue
                    event_provenance = _provenance(
                        item.evidence_id,
                        item.content_sha256,
                        distribution.provenance,
                        "fidelity.distribution",
                    )
                    events.append(
                        NormalizedEvent(
                            event_id=economic_event_id(
                                "foreign-distribution",
                                {
                                    "date": distribution.transaction_date,
                                    "gross": distribution.gross,
                                    "type": distribution.distribution_type,
                                    "institution": "fidelity",
                                },
                            ),
                            event_type="income",
                            event_date=distribution.transaction_date,
                            reporting_period="FY%s" % rules.financial_year,
                            institution="foreign-broker",
                            income_asset_type=distribution.distribution_type,
                            currency="USD",
                            gross_amount=distribution.gross,
                            cost_basis=None,
                            transfer_expense=None,
                            tax_withheld=distribution.withholding or ZERO,
                            quantity=None,
                            security_id=None,
                            lot_id=None,
                            exchange_rate=None,
                            exchange_rate_date=None,
                            holding_period_days=None,
                            indian_tax_classification="fsi-other-sources",
                            status=EventStatus.NEEDS_REVIEW,
                            provenance=(event_provenance,),
                        )
                    )
            else:
                blockers.append(
                    _blocker(
                        item.evidence_id,
                        rules.assessment_year,
                        "Intake",
                        "unsupported-readable-artifact",
                        "Readable artifact has no registered normalization parser",
                        BlockerSeverity.WARNING,
                    )
                )
        except (ParserError, ValueError, json.JSONDecodeError):
            blockers.append(
                _blocker(
                    item.evidence_id,
                    rules.assessment_year,
                    "Intake",
                    "parser-failure",
                    "Registered parser could not classify the artifact completely",
                )
            )

    if bank_assertions and prefill_interest_assertion is not None:
        bank_total = Assertion(
            assertion_id="assertion:bank-interest-total",
            value=sum((item.value for item in bank_assertions), ZERO),
            source_class="primary-bank-total",
        )
        reconciliation = reconcile_assertions(
            "savings-interest",
            (bank_total, prefill_interest_assertion),
        )
        reconciliations.append(reconciliation)
        if reconciliation.status == "open":
            blockers.append(
                Blocker(
                    blocker_id="reconciliation:savings-interest",
                    ay=rules.assessment_year,
                    section="Other Sources",
                    severity=BlockerSeverity.BLOCKING,
                    requirement="Resolved savings-interest source conflict",
                    reason="Primary bank total differs from government prefill",
                    resolution_kind="human-decision",
                )
            )

    if dividend_assertions and prefill_dividend_assertion is not None:
        dividend_total = Assertion(
            assertion_id="assertion:domestic-dividend-total",
            value=sum((item.value for item in dividend_assertions), ZERO),
            source_class="primary-broker-total",
        )
        reconciliation = reconcile_assertions(
            "domestic-dividend",
            (dividend_total, prefill_dividend_assertion),
        )
        reconciliations.append(reconciliation)
        if reconciliation.status == "open":
            blockers.append(
                Blocker(
                    blocker_id="reconciliation:domestic-dividend",
                    ay=rules.assessment_year,
                    section="Other Sources",
                    severity=BlockerSeverity.BLOCKING,
                    requirement="Resolved domestic-dividend source conflict",
                    reason="Primary broker total differs from government prefill",
                    resolution_kind="human-decision",
                )
            )

    blockers.extend(missing_event_blockers(tuple(events), rules.assessment_year))
    blockers.extend(
        missing_capital_gain_blockers(
            tuple(capital_gain_records), rules.assessment_year
        )
    )
    blockers.extend(
        missing_schedule_fa_blockers(
            tuple(schedule_fa_asset_records), rules.assessment_year
        )
    )
    blockers.extend(
        missing_foreign_tax_blockers(tuple(foreign_tax_records), rules.assessment_year)
    )
    return NormalizationResult(
        events=tuple(sorted(events, key=lambda item: item.event_id)),
        blockers=tuple(sorted(set(blockers), key=lambda item: item.blocker_id)),
        reconciliations=tuple(
            sorted(reconciliations, key=lambda item: (item.fact_type, item.assertion_ids))
        ),
        capital_gain_records=tuple(
            sorted(capital_gain_records, key=lambda item: item.record_id)
        ),
        schedule_fa_asset_records=tuple(
            sorted(schedule_fa_asset_records, key=lambda item: item.record_id)
        ),
        foreign_tax_records=tuple(
            sorted(foreign_tax_records, key=lambda item: item.record_id)
        ),
    )
