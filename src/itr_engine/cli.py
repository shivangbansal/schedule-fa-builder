"""Command-line orchestration for deterministic private runs."""

import argparse
import hashlib
import importlib.metadata
import json
import sqlite3
import subprocess
import sys
from dataclasses import asdict, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Optional, Sequence

import yaml

from .artifacts import (
    AuditColumn,
    AuditSheet,
    AuditWorkbookSpec,
    build_audit_workbook_bytes,
    canonical_csv_bytes,
)
from .compute.return_calc import (
    DatedNormalQualifyingIncome,
    ForeignTaxSourceFact,
    IncludedForeignIncome,
    ReturnComputationInput,
    compare_regimes,
    compute_return,
    derive_fsi_tr_from_compute_graph,
    finalize_capital_gains,
)
from .compute.interest import AdvanceTaxPayment, SelfAssessmentPayment
from .compute.capital_gains import timing_period
from .compute.losses import GainBucket
from .compute.foreign import (
    ForeignSourceTaxLine,
    Form67State,
    Form67Workflow,
    TreatyArticles,
    calculate_fsi_tr,
)
from .compute.eligibility import ActivityFacts
from . import __version__
from .canonical import canonical_json_bytes, canonical_sha256
from .ids import evidence_id as make_evidence_id
from .ids import source_assertion_id
from .intake import EvidenceManifest, scan_evidence
from .filed_adapter import (
    candidate_comparison_snapshot,
    filed_itr2_comparison_snapshot,
)
from .ledger import canonical_ledger_bytes
from .manual_inputs import load_manual_foreign_tax_inputs
from .normalization import normalize_evidence
from .policies import load_policy_set
from .portal import structural_diff, validate_business, validate_schema
from .reconcile import build_accessibility_blockers
from .return_input_builder import CapitalGainRecordFact, EventFact, ReturnInputBuilder
from .rules import RuleValidationError, load_ay_rules
from .run import (
    CalculationManifest,
    RunManifest,
    active_calculation,
    active_run,
    create_calculation,
    create_run,
)
from .schedule_fa_bridge import (
    build_schedule_fa_snapshot,
    schedule_fa_snapshot_to_json,
)
from .schedules import REGISTRY as SCHEDULE_REGISTRY
from .schedules.base import STATUS_COMPLETE, run_schedule
from .schedules.schedule_fa import (
    ACCOUNT_FACTS_FILENAME,
    account_facts_from_mapping,
    fetch_schedule_fa_asset_records,
    fidelity_lot_event_count,
    schedule_fa_a3_audit_sheet,
)
from .store import EngineStore


def _rule_directories():
    return (
        Path(__file__).resolve().parents[2] / "rules",
        Path(sys.prefix) / "share" / "itr-deterministic-engine" / "rules",
    )


def _discover_supported_ays():
    """Assessment years are defined by versioned rule files (rules/ay_YYYY_YY.yaml) only."""
    found = {}
    for directory in _rule_directories():
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("ay_[0-9][0-9][0-9][0-9]_[0-9][0-9].yaml")):
            start, end = path.stem[3:].split("_")
            found.setdefault("%s-%s" % (start, end), path.name)
    return dict(sorted(found.items()))


SUPPORTED_AYS = _discover_supported_ays()


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _engine_release() -> str:
    package_root = Path(__file__).resolve().parent
    sources = {
        path.relative_to(package_root).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in sorted(package_root.rglob("*.py"))
    }
    runtime = {
        "python": sys.version,
        "packages": {
            name: importlib.metadata.version(name)
            for name in ("jsonschema", "openpyxl", "PyYAML", "xlrd")
        },
        "pdftotext": _pdftotext_version(),
    }
    return "%s+%s+%s" % (
        __version__,
        canonical_sha256(sources)[:16],
        canonical_sha256(runtime)[:16],
    )


def _pdftotext_version() -> str:
    try:
        result = subprocess.run(
            ["pdftotext", "-v"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return "unavailable"
    output = (result.stderr or result.stdout).decode("utf-8", errors="replace")
    return output.splitlines()[0].strip() if output.splitlines() else "unknown"


def _workspace(value: Optional[str]) -> Path:
    return Path(value).expanduser() if value else _project_root() / ".local"


def _rules(assessment_year: str):
    filename = SUPPORTED_AYS.get(assessment_year)
    if not filename:
        raise ValueError("Unsupported assessment year: %s" % assessment_year)
    return load_ay_rules(_rule_path(filename))


def _rule_path(filename: str) -> Path:
    source_path = _project_root() / "rules" / filename
    if source_path.exists():
        return source_path
    installed = (
        Path(sys.prefix)
        / "share"
        / "itr-deterministic-engine"
        / "rules"
        / filename
    )
    if installed.exists():
        return installed
    raise ValueError("Rule release is unavailable: %s" % filename)


def _policy_template_path() -> Path:
    source_path = _project_root() / "policies" / "template.yaml"
    if source_path.exists():
        return source_path
    installed = (
        Path(sys.prefix)
        / "share"
        / "itr-deterministic-engine"
        / "policies"
        / "template.yaml"
    )
    if installed.exists():
        return installed
    raise ValueError("Policy template is unavailable")


def _source_root(workspace: Path, assessment_year: str, run_root: Path) -> Path:
    pointer = _load_json(
        workspace / ("ay-" + assessment_year) / "active-source.json"
    )
    if pointer.get("run_id") != run_root.name:
        raise ValueError("Active source does not belong to the active evidence run")
    location_id = pointer.get("source_location_id")
    if not isinstance(location_id, str):
        raise ValueError("Invalid active source pointer")
    location = _load_json(
        run_root / "source-locations" / ("%s.json" % location_id)
    )
    source_root = Path(str(location.get("source_root", "")))
    if not source_root.is_dir():
        raise ValueError("Active source directory is unavailable")
    return source_root


def _manifest_payload(manifest: EvidenceManifest):
    unique = {}
    for item in manifest.files:
        unique[item.evidence_id] = {
            "accessibility": item.accessibility,
            "blocker_code": item.blocker_code,
            "content_sha256": item.content_sha256,
            "evidence_id": item.evidence_id,
            "size_bytes": item.size_bytes,
            "source_type": item.source_type,
        }
    return {
        "content_sha256": manifest.content_sha256,
        "evidence": [unique[key] for key in sorted(unique)],
    }


def _write_exact(path: Path, value) -> None:
    content = canonical_json_bytes(value)
    if path.exists() and path.read_bytes() != content:
        raise ValueError("Refusing to overwrite different run artifact: %s" % path.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _emit(summary) -> None:
    sys.stdout.write(canonical_json_bytes(summary).decode("utf-8") + "\n")


def _write_bytes_exact(path: Path, content: bytes) -> None:
    if path.exists() and path.read_bytes() != content:
        raise ValueError("Refusing to overwrite different run artifact: %s" % path.name)
    path.write_bytes(content)


def _load_json(path: Path):
    if not path.exists():
        raise ValueError("Required run artifact is missing: %s" % path.name)
    return json.loads(path.read_text(encoding="utf-8"))


def _blocking_count(run_root: Path) -> int:
    data = _load_json(run_root / "blockers.json")
    return sum(
        1
        for blocker in data.get("blockers", [])
        if blocker.get("severity") == "blocking"
    )


def _ledger_blocking_count(run_root: Path) -> int:
    count = _blocking_count(run_root)
    event_blockers_path = run_root / "event-blockers.json"
    if event_blockers_path.exists():
        event_data = _load_json(event_blockers_path)
        count += sum(
            1
            for blocker in event_data.get("blockers", [])
            if blocker.get("severity") == "blocking"
        )
    reconciliation_path = run_root / "reconciliation-report.json"
    if not reconciliation_path.exists():
        raise ValueError("Run reconcile before calculation")
    reconciliation = _load_json(reconciliation_path)
    count += int(reconciliation.get("open_reconciliations", 0))
    return count


def _require_ready(run_root: Path, ay: str):
    count = _ledger_blocking_count(run_root)
    if count:
        raise ValueError("Run has %d blocking evidence/reconciliation issue(s)" % count)
    provenance = _load_json(run_root / "return-input-provenance.json")
    input_data = _load_json(run_root / "return-input.json")
    field_derivations = provenance.get("field_derivations")
    derivation_data = _load_json(run_root / "derivations.json")
    derivations = derivation_data.get("derivations")
    if (
        provenance.get("complete") is not True
        or not isinstance(field_derivations, dict)
        or set(field_derivations) != set(input_data)
        or not isinstance(derivations, dict)
    ):
        raise ValueError("Return input provenance is incomplete")
    with sqlite3.connect(str(run_root / "ledger.sqlite3")) as connection:
        known_assertions = {
            row[0]: {
                "fact_type": row[1],
                "value": json.loads(row[2]),
            }
            for row in connection.execute(
                "SELECT assertion_id, fact_type, value_json FROM source_records"
            ).fetchall()
        }
    for field_name, derivation_id in field_derivations.items():
        derivation = derivations.get(derivation_id)
        if not isinstance(derivation, dict):
            raise ValueError("Missing derivation for return input field: %s" % field_name)
        assertions = derivation.get("source_assertion_ids")
        if (
            derivation.get("operation") != "source"
            or not isinstance(assertions, list)
            or not assertions
            or len(assertions) != 1
            or assertions[0] not in known_assertions
            or known_assertions[assertions[0]]["fact_type"]
            != derivation.get("expected_fact_type")
            or canonical_sha256(known_assertions[assertions[0]]["value"])
            != derivation.get("output_sha256")
            or derivation.get("output_sha256")
            != canonical_sha256(input_data[field_name])
        ):
            raise ValueError(
                "Invalid derivation/provenance for return input field: %s"
                % field_name
            )
    policy_path = run_root / "policies.yaml"
    policies = load_policy_set(
        policy_path if policy_path.exists() else _policy_template_path()
    )
    policy_blockers = policies.approval_blockers(ay)
    if policy_blockers:
        raise ValueError("Run has %d unapproved policy decision(s)" % len(policy_blockers))
    selected = tuple(
        (
            decision_id,
            policies.require_approved(decision_id, ay),
        )
        for decision_id in (
            "rule115-conversion",
            "fa-peak-policy",
            "fa-a3-mapping",
            "fsi-article-field",
            "112a-exemption-allocation",
            "regime-election",
        )
    )
    return policies, selected


def _decimal(value, field_name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except Exception as error:
        raise ValueError("Invalid decimal field: %s" % field_name) from error
    if not result.is_finite():
        raise ValueError("Invalid decimal field: %s" % field_name)
    return result


def _return_input(run_root: Path, regime_name: str) -> ReturnComputationInput:
    data = _load_json(run_root / "return-input.json")
    if regime_name not in {"old", "new"}:
        raise ValueError("regime_name must be old or new")
    capital_buckets = tuple(
        GainBucket(
            bucket_id=str(item["bucket_id"]),
            term=str(item["term"]),
            rate_category=str(item["category"]),
            timing=tuple(
                _decimal(value, "capital gain timing")
                for value in item["timing"]
            ),
        )
        for item in data.get("capital_gain_buckets", [])
    )
    sale_dates = tuple(
        (
            str(item["bucket_id"]),
            date.fromisoformat(str(item["sale_date"])),
        )
        for item in data.get("capital_gain_buckets", [])
        if "sale_date" in item
    )
    timing_dates = tuple(
        (
            str(item["bucket_id"]),
            int(timing["period"]),
            date.fromisoformat(str(timing["date"])),
        )
        for item in data.get("capital_gain_buckets", [])
        for timing in item.get("timing_dates", [])
    )
    loss_data = data.get("capital_losses", {})
    loss_policies = data.get("loss_policies", {})
    finalized_capital_gains = finalize_capital_gains(
        buckets=capital_buckets,
        sale_dates=sale_dates,
        current_stcl=_decimal(loss_data.get("current_stcl", "0"), "current STCL"),
        current_ltcl=_decimal(loss_data.get("current_ltcl", "0"), "current LTCL"),
        brought_stcl=_decimal(loss_data.get("brought_stcl", "0"), "brought STCL"),
        brought_ltcl=_decimal(loss_data.get("brought_ltcl", "0"), "brought LTCL"),
        stcl_allocation_policy=str(loss_policies.get("stcl_allocation", "")),
        timing_allocation_policy=str(loss_policies.get("timing_allocation", "")),
        bucket_allocation_order=tuple(
            str(item) for item in loss_policies.get("bucket_order", [])
        ),
        timing_dates=timing_dates,
    )
    fields = {}
    for name in (
        "house_property_income",
        "other_sources_income",
        "other_sources_interest_income",
        "other_sources_other_income",
        "normal_capital_gain_income",
        "tds_tcs",
        "interest_234a",
        "fee_234f",
    ):
        if name not in data:
            raise ValueError("Missing return input field: %s" % name)
        fields[name] = _decimal(data[name], name)
    for name in ("salary_income", "chapter_via_deductions"):
        source_name = "%s_by_regime" % name
        mapping = data.get(source_name)
        if not isinstance(mapping, dict) or regime_name not in mapping:
            raise ValueError("Missing return input field: %s.%s" % (source_name, regime_name))
        fields[name] = _decimal(mapping[regime_name], "%s.%s" % (source_name, regime_name))
    advance_payments = tuple(
        AdvanceTaxPayment(
            date=date.fromisoformat(str(item["date"])),
            amount=_decimal(item["amount"], "advance tax payment"),
        )
        for item in data.get("advance_tax_payments", [])
    )
    self_assessment_payments = tuple(
        SelfAssessmentPayment(
            date=date.fromisoformat(str(item["date"])),
            amount=_decimal(item["amount"], "self-assessment payment"),
        )
        for item in data.get("self_assessment_payments", [])
    )
    dated_income = tuple(
        DatedNormalQualifyingIncome(
            category=str(item["category"]),
            accrual_date=date.fromisoformat(str(item["accrual_date"])),
            amount=_decimal(item["amount"], "dated qualifying income"),
            source_id=(
                None
                if item.get("source_id") is None
                else str(item["source_id"])
            ),
        )
        for item in data.get("dated_normal_qualifying_income", [])
    )
    foreign_items = tuple(data.get("foreign_tax_lines", []))
    has_derived_indian_tax = tuple(
        "indian_tax_attributable" not in item for item in foreign_items
    )
    if any(has_derived_indian_tax) and not all(has_derived_indian_tax):
        raise ValueError(
            "Foreign tax lines cannot mix supplied and derived Indian tax"
        )
    foreign_lines = tuple(
        ForeignSourceTaxLine(
            source_id=str(item["source_id"]),
            country_code=str(item["country_code"]),
            income_head=str(item["income_head"]),
            gross_income=_decimal(item["gross_income"], "foreign gross income"),
            actual_foreign_tax=_decimal(
                item["actual_foreign_tax"],
                "actual foreign tax",
            ),
            treaty_capped_tax=_decimal(
                item["treaty_capped_tax"],
                "treaty capped tax",
            ),
            indian_tax_attributable=_decimal(
                item["indian_tax_attributable"],
                "Indian attributable tax",
            ),
            articles=TreatyArticles(
                country_code=str(item["country_code"]),
                income_article=str(item["income_article"]),
                relief_article=str(item["relief_article"]),
            ),
        )
        for item in foreign_items
    ) if not any(has_derived_indian_tax) else ()
    foreign_source_facts = tuple(
        ForeignTaxSourceFact(
            source_id=str(item["source_id"]),
            country_code=str(item["country_code"]),
            income_head=str(item["income_head"]),
            income_component=str(item["income_component"]),
            gross_income=_decimal(item["gross_income"], "foreign gross income"),
            actual_foreign_tax=_decimal(
                item["actual_foreign_tax"],
                "actual foreign tax",
            ),
            treaty_capped_tax=_decimal(
                item["treaty_capped_tax"],
                "treaty capped tax",
            ),
            articles=TreatyArticles(
                country_code=str(item["country_code"]),
                income_article=str(item["income_article"]),
                relief_article=str(item["relief_article"]),
            ),
        )
        for item in foreign_items
    ) if foreign_items and all(has_derived_indian_tax) else ()
    included_foreign_incomes = tuple(
        IncludedForeignIncome(
            source_id=str(item["source_id"]),
            income_head=str(item["income_head"]),
            gross_income=_decimal(
                item["gross_income"],
                "included foreign gross income",
            ),
        )
        for item in data.get("included_foreign_incomes", [])
    )
    form67_data = data.get("form67", {})
    activity_data = data.get("activity_facts", {})
    value = ReturnComputationInput(
        finalized_capital_gains=finalized_capital_gains,
        dated_normal_qualifying_income=dated_income,
        advance_tax_payments=advance_payments,
        self_assessment_payments=self_assessment_payments,
        filing_date=date.fromisoformat(str(data["filing_date"])),
        foreign_tax_result=calculate_fsi_tr(foreign_lines),
        included_foreign_incomes=included_foreign_incomes,
        residential_status=str(data["residential_status"]),
        schedule_fa_complete=bool(data["schedule_fa_complete"]),
        form67_workflow=Form67Workflow(
            state=Form67State(str(form67_data["state"])),
            acknowledgement_id=form67_data.get("acknowledgement_id"),
        ),
        activity_facts=ActivityFacts(
            intraday_count=int(activity_data.get("intraday_count", 0)),
            fno_count=int(activity_data.get("fno_count", 0)),
            other_business_income_present=bool(
                activity_data.get("other_business_income_present", False)
            ),
        ),
        selected_itr_form=str(data["selected_itr_form"]),
        **fields,
    )
    if foreign_source_facts:
        value = replace(
            value,
            foreign_tax_result=derive_fsi_tr_from_compute_graph(
                value,
                foreign_source_facts,
                _rules(
                    str(
                        _load_json(run_root / "run-manifest.json")[
                            "assessment_year"
                        ]
                    )
                ),
                regime_name,
            ),
        )
    return value


def _calculation_root(run_root: Path, ay: str) -> Path:
    policies, selected = _require_ready(run_root, ay)
    ledger_path = run_root / "ledger-canonical.json"
    if not ledger_path.exists():
        raise ValueError("Run normalize before calculation")
    input_data = _load_json(run_root / "return-input.json")
    provenance = _load_json(run_root / "return-input-provenance.json")
    derivations = _load_json(run_root / "derivations.json")
    reconciliation = _load_json(run_root / "reconciliation-report.json")
    blockers = _load_json(run_root / "blockers.json")
    event_blockers = (
        _load_json(run_root / "event-blockers.json")
        if (run_root / "event-blockers.json").exists()
        else {"blockers": []}
    )
    rules_path = _rule_path(SUPPORTED_AYS[ay])
    rules = _rules(ay)
    portal_schema_path = run_root / "portal-schema.json"
    schedule_fa_path = run_root / "schedule-fa.json"
    manifest = CalculationManifest(
        evidence_run_id=run_root.name,
        normalized_ledger_sha256=hashlib.sha256(ledger_path.read_bytes()).hexdigest(),
        rule_release_sha256=hashlib.sha256(rules_path.read_bytes()).hexdigest(),
        policy_set_sha256=canonical_sha256(policies),
        calculation_input_sha256=canonical_sha256(input_data),
        provenance_sha256=canonical_sha256(provenance),
        derivations_sha256=canonical_sha256(derivations),
        readiness_sha256=canonical_sha256(
            {
                "evidence_blockers": blockers,
                "event_blockers": event_blockers,
                "reconciliation": reconciliation,
                "selected_policies": selected,
            }
        ),
        engine_version=_engine_release(),
        adapter_release="%s+%s"
        % (
            rules.authorities.schema.version,
            rules.authorities.validation.version,
        ),
        portal_schema_sha256=(
            hashlib.sha256(portal_schema_path.read_bytes()).hexdigest()
            if portal_schema_path.exists()
            else "pending"
        ),
        schedule_fa_sha256=(
            hashlib.sha256(schedule_fa_path.read_bytes()).hexdigest()
            if schedule_fa_path.exists()
            else "pending"
        ),
        selected_policies=selected,
    )
    return create_calculation(run_root, manifest)


def _portal_snapshot(value: ReturnComputationInput, result, schedule_fa=None):
    tax = result.tax
    surcharge = tax.surcharge_normal + tax.surcharge_special
    tax_before_relief = result.gross_tax
    table_f_categories = [
        {
            "name": item.rate_category,
            "buckets": list(item.timing_after_setoff),
            "target": item.amount_after_setoff,
        }
        for item in result.capital_gain_buckets.buckets
    ]
    table_f_total = sum(
        (item.amount_after_setoff for item in result.capital_gain_buckets.buckets),
        Decimal("0"),
    )
    dividend_events = tuple(
        sorted(
            (
                item
                for item in value.dated_normal_qualifying_income
                if item.category == "dividend"
            ),
            key=lambda item: (item.accrual_date, item.amount),
        )
    )
    dividend_timing = [Decimal("0")] * 5
    for item in dividend_events:
        dividend_timing[timing_period(item.accrual_date)] += item.amount
    dividend_total = sum(
        (item.amount for item in dividend_events),
        Decimal("0"),
    )
    return {
        "regime": result.regime_name,
        "salary": {
            "section_17_1": {
                "components": [value.salary_income],
                "total": value.salary_income,
            },
            "section_17_2": {"components": [], "total": Decimal("0")},
            "section_17_3": {"components": [], "total": Decimal("0")},
            "gross_salary": value.salary_income,
        },
        "other_sources": {
            "dividend": {
                "components": [item.amount for item in dividend_events],
                "total": dividend_total,
                "timing_buckets": dividend_timing,
            },
            "interest": {"total": value.other_sources_interest_income},
            "other": {"total": value.other_sources_other_income},
            "total": value.other_sources_income,
        },
        "heads": {
            "salary": value.salary_income,
            "house_property": result.house_property_income,
            "capital_gains": value.normal_capital_gain_income
            + result.special_income,
            "other_sources": value.other_sources_income,
        },
        "part_b_ti": {
            "salary": value.salary_income,
            "house_property": result.house_property_income,
            "house_property_carryforward": result.house_property_carryforward,
            "capital_gains": value.normal_capital_gain_income
            + result.special_income,
            "other_sources": value.other_sources_income,
            "gross_total_income": result.gross_total_income,
            "deductions": result.deductions,
            "total_income": result.total_income,
        },
        "schedule_amt": {
            "adjusted_total_income": result.total_income,
            "amt": Decimal("0"),
        },
        "deemed_total_income": Decimal("0"),
        "tax_waterfall": {
            "gross_tax": tax.normal_tax_before_rebate + tax.special_tax,
            "rebate": tax.rebate,
            "surcharge": surcharge,
            "cess": tax.cess,
            "tax_before_relief": tax_before_relief,
            "relief": result.foreign_tax_credit,
            "tax_after_relief": result.net_tax_liability,
            "interest": result.interest_and_fee - value.fee_234f,
            "fee": value.fee_234f,
            "taxes_paid": result.total_tax_paid,
            "net_payable": result.balance_before_rounding,
        },
        "income_115bbe": Decimal("0"),
        "surcharge_115bbe": tax.surcharge_115bbe,
        "fsi": [
            {
                "country": line.country_code,
                "foreign_tax": line.actual_foreign_tax,
                "indian_tax_attributable": line.indian_tax_attributable,
                "treaty_cap": line.treaty_capped_tax,
                "relief": line.eligible_credit,
            }
            for line in value.foreign_tax_result.lines
        ],
        "schedule_112a": [],
        "splits": [
            {
                "name": "surcharge",
                "parts": [tax.surcharge_normal, tax.surcharge_special],
                "total": surcharge,
            }
        ],
        "table_f": {
            "categories": table_f_categories,
            "aggregate": table_f_total,
            "si_cg_total": table_f_total,
        },
        "schedule_fa": (
            schedule_fa
            if schedule_fa is not None
            else {"complete": False, "a2_rows": [], "a3_rows": [], "blockers": []}
        ),
    }


def _intake(args) -> int:
    rules = _rules(args.ay)
    manifest = scan_evidence(Path(args.source_directory))
    run_manifest = RunManifest(
        assessment_year=args.ay,
        evidence_manifest_sha256=manifest.content_sha256,
        engine_version=_engine_release(),
        rule_release=rules.authorities.computation_law.version,
        policy_release="policy:unapproved-explicit-alternatives-v1",
        adapter_release="%s+%s"
        % (
            rules.authorities.schema.version,
            rules.authorities.validation.version,
        ),
    )
    run_root = create_run(_workspace(args.workspace), run_manifest)
    _write_exact(
        run_root / "evidence-manifest.json",
        _manifest_payload(manifest),
    )
    occurrences = {
        "files": [
            {
                "evidence_id": item.evidence_id,
                "relative_path": item.relative_path,
            }
            for item in manifest.files
        ]
    }
    occurrence_hash = canonical_sha256(occurrences)
    _write_exact(
        run_root / ("evidence-occurrences-%s.json" % occurrence_hash[:16]),
        occurrences,
    )
    source_root = str(Path(args.source_directory).resolve())
    source_location_id = canonical_sha256(source_root)[:16]
    _write_exact(
        run_root / "source-locations" / ("%s.json" % source_location_id),
        {"source_root": source_root},
    )
    ay_root = _workspace(args.workspace) / ("ay-" + args.ay)
    (ay_root / "active-source.json").write_bytes(
        canonical_json_bytes(
            {
                "run_id": run_manifest.run_id,
                "source_location_id": source_location_id,
            }
        )
    )
    blockers = build_accessibility_blockers(manifest, args.ay)
    _write_exact(
        run_root / "blockers.json",
        {"blockers": [asdict(item) for item in blockers]},
    )

    store = EngineStore(run_root / "ledger.sqlite3")
    store.initialize()
    unique = {}
    for item in manifest.files:
        unique[item.evidence_id] = item
    for item in unique.values():
        store.upsert_evidence(
            {
                "evidence_id": item.evidence_id,
                "content_sha256": item.content_sha256,
                "source_type": item.source_type,
                "size_bytes": item.size_bytes,
                "accessibility": item.accessibility.value,
            }
        )
    for blocker in blockers:
        store.upsert_blocker(
            {
                "blocker_id": blocker.blocker_id,
                "ay": blocker.ay,
                "section": blocker.section,
                "severity": blocker.severity.value,
                "requirement": blocker.requirement,
                "reason": blocker.reason,
                "resolution_kind": blocker.resolution_kind,
                "status": "open",
            }
        )
    _emit(
        {
            "blocker_count": len(blockers),
            "evidence_file_count": len(manifest.files),
            "run_id": run_manifest.run_id,
        }
    )
    return 0


def _gaps(args) -> int:
    run_root = active_run(_workspace(args.workspace), args.ay)
    blockers_path = run_root / "blockers.json"
    data = (
        json.loads(blockers_path.read_text(encoding="utf-8"))
        if blockers_path.exists()
        else {"blockers": []}
    )
    blockers = data.get("blockers", [])
    event_blockers = (
        _load_json(run_root / "event-blockers.json").get("blockers", [])
        if (run_root / "event-blockers.json").exists()
        else []
    )
    reconciliations = (
        _load_json(run_root / "reconciliation-report.json")
        if (run_root / "reconciliation-report.json").exists()
        else {"open_reconciliations": 0}
    )
    policy_path = run_root / "policies.yaml"
    policies = load_policy_set(
        policy_path if policy_path.exists() else _policy_template_path()
    )
    policy_blockers = policies.approval_blockers(args.ay)
    resolution_kinds = {}
    for blocker in tuple(blockers) + tuple(event_blockers):
        kind = blocker.get("resolution_kind", "human-review")
        resolution_kinds[kind] = resolution_kinds.get(kind, 0) + 1
    if int(reconciliations.get("open_reconciliations", 0)):
        resolution_kinds["human-decision"] = (
            resolution_kinds.get("human-decision", 0)
            + int(reconciliations.get("open_reconciliations", 0))
        )
    if policy_blockers:
        resolution_kinds["policy-approval"] = (
            resolution_kinds.get("policy-approval", 0)
            + len(policy_blockers)
        )
    _emit(
        {
            "blocking": sum(
                1 for blocker in blockers if blocker.get("severity") == "blocking"
            )
            + sum(
                1
                for blocker in event_blockers
                if blocker.get("severity") == "blocking"
            )
            + int(reconciliations.get("open_reconciliations", 0))
            + len(policy_blockers),
            "evidence_blockers": len(blockers),
            "event_blockers": sum(
                1
                for blocker in event_blockers
                if blocker.get("severity") == "blocking"
            ),
            "open_reconciliations": int(
                reconciliations.get("open_reconciliations", 0)
            ),
            "policy_blockers": len(policy_blockers),
            "run_id": run_root.name,
            "resolution_kinds": dict(sorted(resolution_kinds.items())),
            "total": len(blockers)
            + sum(
                1
                for blocker in event_blockers
                if blocker.get("severity") == "blocking"
            )
            + int(reconciliations.get("open_reconciliations", 0))
            + len(policy_blockers),
        }
    )
    return 0


def _normalize(args) -> int:
    workspace = _workspace(args.workspace)
    run_root = active_run(workspace, args.ay)
    source_root = _source_root(workspace, args.ay, run_root)
    rules = _rules(args.ay)
    manifest = scan_evidence(source_root)
    run_manifest = _load_json(run_root / "run-manifest.json")
    if manifest.content_sha256 != run_manifest.get("evidence_manifest_sha256"):
        raise ValueError(
            "Source evidence changed after intake; create a new evidence run"
        )
    result = normalize_evidence(source_root, manifest, rules)
    canonical_ledger = canonical_ledger_bytes(
        result.events,
        result.capital_gain_records,
        result.schedule_fa_asset_records,
        result.foreign_tax_records,
    )
    existing_canonical = run_root / "ledger-canonical.json"
    if existing_canonical.exists() and existing_canonical.read_bytes() != canonical_ledger:
        # Checked before any ledger write so a different engine never leaves a mixed ledger.
        raise ValueError(
            "This run was normalized differently before (engine or evidence changed); "
            "run intake again to create a fresh evidence run"
        )
    store = EngineStore(run_root / "ledger.sqlite3")
    store.initialize()
    for event in result.events:
        store.upsert_event(
            {
                "event_id": event.event_id,
                "event_type": event.event_type,
                "event_date": event.event_date.isoformat(),
                "reporting_period": event.reporting_period,
                "institution": event.institution,
                "income_asset_type": event.income_asset_type,
                "currency": event.currency,
                "gross_amount": (
                    None if event.gross_amount is None else str(event.gross_amount)
                ),
                "cost_basis": (
                    None if event.cost_basis is None else str(event.cost_basis)
                ),
                "transfer_expense": (
                    None
                    if event.transfer_expense is None
                    else str(event.transfer_expense)
                ),
                "tax_withheld": (
                    None if event.tax_withheld is None else str(event.tax_withheld)
                ),
                "quantity": (
                    None if event.quantity is None else str(event.quantity)
                ),
                "security_id": event.security_id,
                "lot_id": event.lot_id,
                "exchange_rate": (
                    None if event.exchange_rate is None else str(event.exchange_rate)
                ),
                "exchange_rate_date": (
                    None
                    if event.exchange_rate_date is None
                    else event.exchange_rate_date.isoformat()
                ),
                "holding_period_days": event.holding_period_days,
                "indian_tax_classification": event.indian_tax_classification,
                "status": event.status.value,
            }
        )
        for provenance in event.provenance:
            assertion_id = source_assertion_id(
                provenance.source.evidence_id,
                provenance.source.locator,
                event.income_asset_type,
            )
            store.upsert_source_record(
                {
                    "assertion_id": assertion_id,
                    "evidence_id": provenance.source.evidence_id,
                    "locator": provenance.source.locator,
                    "fact_type": event.income_asset_type,
                    "value_json": canonical_json_bytes(
                        {
                            "event_id": event.event_id,
                            "gross_amount": event.gross_amount,
                        }
                    ).decode("utf-8"),
                    "parser_id": provenance.parser_id,
                    "parser_version": provenance.parser_version,
                }
            )
            store.link_assertion(event.event_id, assertion_id)
    for gain_record in result.capital_gain_records:
        store.upsert_capital_gain_record(
            {
                "record_id": gain_record.record_id,
                "category": gain_record.category,
                "acquisition_date": (
                    None
                    if gain_record.acquisition_date is None
                    else gain_record.acquisition_date.isoformat()
                ),
                "sale_date": (
                    None
                    if gain_record.sale_date is None
                    else gain_record.sale_date.isoformat()
                ),
                "sale_quarter": gain_record.sale_quarter,
                "gross_sale": str(gain_record.gross_sale),
                "cost_basis": str(gain_record.cost_basis),
                "transfer_expense": (
                    None
                    if gain_record.transfer_expense is None
                    else str(gain_record.transfer_expense)
                ),
                "disallowed_losses": (
                    None
                    if gain_record.disallowed_losses is None
                    else str(gain_record.disallowed_losses)
                ),
                "reported_gain": (
                    None
                    if gain_record.reported_gain is None
                    else str(gain_record.reported_gain)
                ),
            }
        )
        for provenance in gain_record.provenance:
            store.upsert_source_record(
                {
                    "assertion_id": source_assertion_id(
                        provenance.source.evidence_id,
                        provenance.source.locator,
                        "capital-gain",
                    ),
                    "evidence_id": provenance.source.evidence_id,
                    "locator": provenance.source.locator,
                    "fact_type": "capital-gain",
                    "value_json": canonical_json_bytes(
                        {
                            "record_id": gain_record.record_id,
                            "gross_sale": gain_record.gross_sale,
                        }
                    ).decode("utf-8"),
                    "parser_id": provenance.parser_id,
                    "parser_version": provenance.parser_version,
                }
            )
    for fa_record in result.schedule_fa_asset_records:
        store.upsert_schedule_fa_asset_record(
            {
                "record_id": fa_record.record_id,
                "section": fa_record.section,
                "country_code": fa_record.country_code,
                "country_name": fa_record.country_name,
                "entity_identity": fa_record.entity_identity,
                "acquisition_date": (
                    None
                    if fa_record.acquisition_date is None
                    else fa_record.acquisition_date.isoformat()
                ),
                "initial_value": (
                    None
                    if fa_record.initial_value is None
                    else str(fa_record.initial_value)
                ),
                "peak_value": (
                    None if fa_record.peak_value is None else str(fa_record.peak_value)
                ),
                "closing_value": (
                    None
                    if fa_record.closing_value is None
                    else str(fa_record.closing_value)
                ),
                "gross_income": (
                    None
                    if fa_record.gross_income is None
                    else str(fa_record.gross_income)
                ),
                "gross_proceeds": (
                    None
                    if fa_record.gross_proceeds is None
                    else str(fa_record.gross_proceeds)
                ),
                "account_id": fa_record.account_id,
                "account_status": fa_record.account_status,
                "account_opened_on": (
                    None
                    if fa_record.account_opened_on is None
                    else fa_record.account_opened_on.isoformat()
                ),
                "nature_of_amount": fa_record.nature_of_amount,
                "nature_of_entity": fa_record.nature_of_entity,
            }
        )
        for provenance in fa_record.provenance:
            store.upsert_source_record(
                {
                    "assertion_id": source_assertion_id(
                        provenance.source.evidence_id,
                        provenance.source.locator,
                        "schedule-fa",
                    ),
                    "evidence_id": provenance.source.evidence_id,
                    "locator": provenance.source.locator,
                    "fact_type": "schedule-fa",
                    "value_json": canonical_json_bytes(
                        {
                            "record_id": fa_record.record_id,
                            "section": fa_record.section,
                        }
                    ).decode("utf-8"),
                    "parser_id": provenance.parser_id,
                    "parser_version": provenance.parser_version,
                }
            )
    for tax_record in result.foreign_tax_records:
        store.upsert_foreign_tax_record(
            {
                "record_id": tax_record.record_id,
                "schedule": tax_record.schedule,
                "country_code": tax_record.country_code,
                "country_name": tax_record.country_name,
                "income_head": tax_record.income_head,
                "income": (
                    None if tax_record.income is None else str(tax_record.income)
                ),
                "income_stated_nil": tax_record.income_stated_nil,
                "foreign_tax": (
                    None
                    if tax_record.foreign_tax is None
                    else str(tax_record.foreign_tax)
                ),
                "foreign_tax_stated_nil": tax_record.foreign_tax_stated_nil,
                "indian_tax": (
                    None
                    if tax_record.indian_tax is None
                    else str(tax_record.indian_tax)
                ),
                "indian_tax_stated_nil": tax_record.indian_tax_stated_nil,
                "relief_claimed": (
                    None
                    if tax_record.relief_claimed is None
                    else str(tax_record.relief_claimed)
                ),
                "relief_claimed_stated_nil": tax_record.relief_claimed_stated_nil,
                "status": tax_record.status,
                "currency": tax_record.currency,
            }
        )
        for provenance in tax_record.provenance:
            store.upsert_source_record(
                {
                    "assertion_id": source_assertion_id(
                        provenance.source.evidence_id,
                        provenance.source.locator,
                        "foreign-tax",
                    ),
                    "evidence_id": provenance.source.evidence_id,
                    "locator": provenance.source.locator,
                    "fact_type": "foreign-tax",
                    "value_json": canonical_json_bytes(
                        {
                            "record_id": tax_record.record_id,
                            "schedule": tax_record.schedule,
                        }
                    ).decode("utf-8"),
                    "parser_id": provenance.parser_id,
                    "parser_version": provenance.parser_version,
                }
            )
    for blocker in result.blockers:
        store.upsert_blocker(
            {
                "blocker_id": blocker.blocker_id,
                "ay": blocker.ay,
                "section": blocker.section,
                "severity": blocker.severity.value,
                "requirement": blocker.requirement,
                "reason": blocker.reason,
                "resolution_kind": blocker.resolution_kind,
                "status": "open",
            }
        )
    _write_bytes_exact(run_root / "ledger-canonical.json", canonical_ledger)
    _write_exact(
        run_root / "event-blockers.json",
        {"blockers": [asdict(item) for item in result.blockers]},
    )
    _write_exact(
        run_root / "reconciliations.json",
        {"reconciliations": [asdict(item) for item in result.reconciliations]},
    )
    _emit(
        {
            "blocker_count": len(result.blockers),
            "capital_gain_record_count": len(result.capital_gain_records),
            "event_count": len(result.events),
            "foreign_tax_record_count": len(result.foreign_tax_records),
            "reconciliation_count": len(result.reconciliations),
            "run_id": run_root.name,
            "schedule_fa_asset_record_count": len(result.schedule_fa_asset_records),
            "status": "normalized",
        }
    )
    return 0


def _reconcile(args) -> int:
    run_root = active_run(_workspace(args.workspace), args.ay)
    data = _load_json(run_root / "blockers.json")
    reconciliation_data = (
        _load_json(run_root / "reconciliations.json")
        if (run_root / "reconciliations.json").exists()
        else {"reconciliations": []}
    )
    open_reconciliations = sum(
        1
        for item in reconciliation_data.get("reconciliations", [])
        if item.get("status") == "open"
    )
    report = {
        "blocking": _blocking_count(run_root),
        "open_reconciliations": open_reconciliations,
        "reconciliations": reconciliation_data.get("reconciliations", []),
        "run_id": run_root.name,
        "total_blockers": len(data.get("blockers", [])),
    }
    _write_exact(run_root / "reconciliation-report.json", report)
    _emit({"run_id": run_root.name, "status": "reconciled"})
    return 0


_DERIVATION_EVIDENCE_PAYLOAD = "return-input-builder-v1"


def _derivation_evidence_id() -> str:
    digest = hashlib.sha256(_DERIVATION_EVIDENCE_PAYLOAD.encode("utf-8")).hexdigest()
    return make_evidence_id("derivation", digest)


def _fetch_events(connection: sqlite3.Connection):
    rows = connection.execute(
        "SELECT event_id, event_type, event_date, institution, income_asset_type, "
        "indian_tax_classification, gross_amount, cost_basis, transfer_expense "
        "FROM economic_events"
    ).fetchall()
    events = []
    for (
        event_id,
        _event_type,
        event_date,
        institution,
        income_asset_type,
        indian_tax_classification,
        gross_amount,
        cost_basis,
        transfer_expense,
    ) in rows:
        events.append(
            EventFact(
                event_id=event_id,
                event_date=date.fromisoformat(event_date) if event_date else None,
                institution=institution or "",
                income_asset_type=income_asset_type or "",
                indian_tax_classification=indian_tax_classification or "",
                gross_amount=None if gross_amount is None else Decimal(gross_amount),
                cost_basis=None if cost_basis is None else Decimal(cost_basis),
                transfer_expense=(
                    None if transfer_expense is None else Decimal(transfer_expense)
                ),
            )
        )
    return events


def _fetch_capital_gain_records(connection: sqlite3.Connection):
    rows = connection.execute(
        "SELECT record_id, category, sale_date, reported_gain FROM capital_gain_records"
    ).fetchall()
    return [
        CapitalGainRecordFact(
            record_id=record_id,
            category=category,
            sale_date=date.fromisoformat(sale_date) if sale_date else None,
            reported_gain=None if reported_gain is None else Decimal(reported_gain),
        )
        for record_id, category, sale_date, reported_gain in rows
    ]


def _load_account_facts(run_root: Path):
    path = run_root / ACCOUNT_FACTS_FILENAME
    if not path.exists():
        return {}
    return account_facts_from_mapping(_load_json(path))


def _build_return_input(args) -> int:
    run_root = active_run(_workspace(args.workspace), args.ay)
    count = _ledger_blocking_count(run_root)
    if count:
        raise ValueError(
            "Run has %d blocking evidence/reconciliation issue(s); resolve them before "
            "building return-input.json" % count
        )
    policy_path = run_root / "policies.yaml"
    policies = load_policy_set(
        policy_path if policy_path.exists() else _policy_template_path()
    )
    manual_input_path = run_root / "foreign-tax-manual-input.json"
    manual_foreign_tax_inputs = (
        load_manual_foreign_tax_inputs(manual_input_path, args.ay)
        if manual_input_path.exists()
        else ()
    )
    rules = _rules(args.ay)
    calendar_year = int(args.ay.split("-")[0]) - 1

    with sqlite3.connect(str(run_root / "ledger.sqlite3")) as connection:
        events = _fetch_events(connection)
        capital_gain_records = _fetch_capital_gain_records(connection)
        schedule_fa_records = fetch_schedule_fa_asset_records(connection)
        known_evidence_ids = {
            row[0]
            for row in connection.execute("SELECT evidence_id FROM evidence_files")
        }
        fidelity_lots = fidelity_lot_event_count(connection)

    schedule_fa_snapshot = build_schedule_fa_snapshot(
        calendar_year=calendar_year,
        ay=args.ay,
        asset_records=schedule_fa_records,
        peak_policy_value=policies.require_approved("fa-peak-policy", args.ay),
        mapping_policy_value=policies.require_approved("fa-a3-mapping", args.ay),
        account_facts=_load_account_facts(run_root),
        fidelity_lot_event_count=fidelity_lots,
    )

    builder = ReturnInputBuilder(
        ay=args.ay,
        events=events,
        capital_gain_records=capital_gain_records,
        policies=policies,
        manual_foreign_tax_inputs=manual_foreign_tax_inputs,
        known_evidence_ids=known_evidence_ids,
        new_regime_standard_deduction=rules.new_regime.standard_deduction,
        old_regime_standard_deduction=rules.old_regime.standard_deduction,
        schedule_fa_complete=schedule_fa_snapshot.complete,
        schedule_fa_component_ids=schedule_fa_snapshot.used_record_ids,
    )
    result = builder.build()
    if not result.complete:
        summary = "; ".join(
            "%s [%s]: %s"
            % (blocker.blocker_id, blocker.resolution_kind, blocker.reason)
            for blocker in sorted(result.blockers, key=lambda item: item.blocker_id)
        )
        raise ValueError(
            "Return input has %d unresolved blocker(s): %s"
            % (len(result.blockers), summary)
        )

    store = EngineStore(run_root / "ledger.sqlite3")
    derivation_evidence_id = _derivation_evidence_id()
    store.upsert_evidence(
        {
            "evidence_id": derivation_evidence_id,
            "content_sha256": hashlib.sha256(
                _DERIVATION_EVIDENCE_PAYLOAD.encode("utf-8")
            ).hexdigest(),
            "source_type": "derivation",
            "size_bytes": len(_DERIVATION_EVIDENCE_PAYLOAD),
            "accessibility": "synthesized",
        }
    )
    return_input = {}
    derivations = {}
    field_derivations = {}
    for field_name in sorted(result.fields):
        field_source = result.fields[field_name]
        return_input[field_name] = field_source.value
        locator = "derived:%s:by=%s:from=%s" % (
            field_name,
            field_source.locator,
            ",".join(field_source.component_ids),
        )
        assertion_id = source_assertion_id(derivation_evidence_id, locator, field_name)
        store.upsert_source_record(
            {
                "assertion_id": assertion_id,
                "evidence_id": derivation_evidence_id,
                "locator": locator,
                "fact_type": field_name,
                "value_json": canonical_json_bytes(field_source.value).decode("utf-8"),
                "parser_id": "return-input-builder",
                "parser_version": "1.0.0",
            }
        )
        derivation_id = "derivation:%s" % field_name
        derivations[derivation_id] = {
            "operation": "source",
            "expected_fact_type": field_name,
            "output_sha256": canonical_sha256(field_source.value),
            "source_assertion_ids": [assertion_id],
            "underlying_record_ids": list(field_source.component_ids),
        }
        field_derivations[field_name] = derivation_id
    _write_exact(run_root / "return-input.json", return_input)
    _write_exact(run_root / "derivations.json", {"derivations": derivations})
    _write_exact(
        run_root / "return-input-provenance.json",
        {"complete": True, "field_derivations": field_derivations},
    )
    _write_exact(
        run_root / "schedule-fa.json",
        schedule_fa_snapshot_to_json(schedule_fa_snapshot),
    )
    _emit(
        {
            "run_id": run_root.name,
            "schedule_fa_complete": schedule_fa_snapshot.complete,
            "status": "return-input-built",
        }
    )
    return 0


def _compare_regimes(args) -> int:
    run_root = active_run(_workspace(args.workspace), args.ay)
    calculation_root = _calculation_root(run_root, args.ay)
    rules = _rules(args.ay)
    _, selected = _require_ready(run_root, args.ay)
    comparison = compare_regimes(
        _return_input(run_root, "old"),
        _return_input(run_root, "new"),
        rules,
        dict(selected),
    )
    _write_exact(calculation_root / "regime-comparison.json", asdict(comparison))
    _emit(
        {
            "calculation_id": calculation_root.name,
            "preferred_regime": comparison.preferred_regime,
            "run_id": run_root.name,
        }
    )
    return 0


def _compute(args) -> int:
    run_root = active_run(_workspace(args.workspace), args.ay)
    calculation_root = _calculation_root(run_root, args.ay)
    old_value = _return_input(run_root, "old")
    new_value = _return_input(run_root, "new")
    rules = _rules(args.ay)
    _, selected = _require_ready(run_root, args.ay)
    policies = dict(selected)
    comparison = compare_regimes(old_value, new_value, rules, policies)
    regime_name = policies["regime-election"]
    value = new_value if regime_name == "new" else old_value
    result = compute_return(value, rules, regime_name, policies)
    schedule_fa_path = run_root / "schedule-fa.json"
    schedule_fa = (
        _load_json(schedule_fa_path) if schedule_fa_path.exists() else None
    )
    _write_exact(calculation_root / "calculation.json", asdict(result))
    _write_exact(
        calculation_root / "portal-snapshot.json",
        _portal_snapshot(value, result, schedule_fa),
    )
    _emit(
        {
            "calculation_id": calculation_root.name,
            "regime": regime_name,
            "run_id": run_root.name,
            "status": "computed",
        }
    )
    return 0


def _explain(args) -> int:
    run_root = active_run(_workspace(args.workspace), args.ay)
    calculation_root = active_calculation(run_root)
    calculation = _load_json(calculation_root / "calculation.json")
    section = args.section.lower()
    if section in {"partb-tti", "part-b-tti"}:
        content = {
            key: calculation[key]
            for key in (
                "gross_tax",
                "foreign_tax_credit",
                "net_tax_liability",
                "interest_and_fee",
                "total_tax_paid",
                "balance_before_rounding",
                "balance_payable",
                "refund",
            )
        }
    elif section in {"partb-ti", "part-b-ti"}:
        content = {
            key: calculation[key]
            for key in (
                "gross_total_income",
                "deductions",
                "total_income",
                "normal_income",
                "special_income",
            )
        }
    else:
        raise ValueError("Unsupported explain section: %s" % args.section)
    name = "explain-%s.json" % args.section.replace("/", "-")
    _write_exact(
        calculation_root / name,
        {"section": args.section, "values": content},
    )
    _emit(
        {
            "calculation_id": calculation_root.name,
            "run_id": run_root.name,
            "section": args.section,
            "status": "explained",
        }
    )
    return 0


def _build_artifacts(args) -> int:
    run_root = active_run(_workspace(args.workspace), args.ay)
    calculation_root = active_calculation(run_root)
    calculation = _load_json(calculation_root / "calculation.json")
    fields = (
        "gross_total_income",
        "deductions",
        "total_income",
        "gross_tax",
        "foreign_tax_credit",
        "net_tax_liability",
        "interest_and_fee",
        "total_tax_paid",
        "balance_payable",
        "refund",
    )
    rows = tuple(
        {
            "field": field,
            "amount": Decimal(str(calculation[field])),
            "source": "calculation-snapshot",
            "provenance": "calculation:%s" % calculation_root.name,
        }
        for field in fields
    )
    csv_bytes = canonical_csv_bytes(
        rows,
        ("field", "amount", "source", "provenance"),
        sort_by=("field",),
    )
    _write_bytes_exact(calculation_root / "calculation-summary.csv", csv_bytes)
    sheets = [
        AuditSheet(
            name="Tax Summary",
            columns=(
                AuditColumn("field", "Field"),
                AuditColumn("amount", "Amount"),
                AuditColumn("source", "Source"),
                AuditColumn("provenance", "Provenance"),
            ),
            rows=rows,
            total_columns=(),
        )
    ]
    snapshot_path = calculation_root / "portal-snapshot.json"
    schedule_fa = (
        _load_json(snapshot_path).get("schedule_fa") if snapshot_path.exists() else None
    )
    if schedule_fa and schedule_fa.get("a3_rows"):
        sheets.append(
            schedule_fa_a3_audit_sheet(
                schedule_fa["a3_rows"],
                "schedule-fa-bridge",
                lambda _row: "run:%s" % run_root.name,
            )
        )
    workbook = build_audit_workbook_bytes(
        AuditWorkbookSpec(
            title="ITR deterministic audit",
            sheets=tuple(sheets),
            metadata={
                "assessment_year": args.ay,
                "calculation_id": calculation_root.name,
                "run_id": run_root.name,
            },
        )
    )
    _write_bytes_exact(calculation_root / "calculation-audit.xlsx", workbook)
    _emit(
        {
            "calculation_id": calculation_root.name,
            "run_id": run_root.name,
            "status": "artifacts-built",
        }
    )
    return 0


def _validate(args) -> int:
    run_root = active_run(_workspace(args.workspace), args.ay)
    calculation_root = active_calculation(run_root)
    snapshot = _load_json(calculation_root / "portal-snapshot.json")
    result = validate_business(snapshot)
    draft_path = calculation_root / "portal-draft.json"
    schema_path = calculation_root / "portal-schema.json"
    schema_result = None
    if draft_path.exists() and schema_path.exists():
        manifest = _load_json(
            calculation_root / "calculation-manifest.json"
        )
        schema_hash = hashlib.sha256(schema_path.read_bytes()).hexdigest()
        if manifest.get("portal_schema_sha256") != schema_hash:
            raise ValueError(
                "Portal schema is not bound to this calculation; rerun calculation"
            )
        schema_result = validate_schema(
            _load_json(draft_path),
            _load_json(schema_path),
        )
    report = {
        "business": {
            "issues": [asdict(issue) for issue in result.issues],
            "ok": result.ok,
        },
        "schema": (
            {
                "issues": [asdict(issue) for issue in schema_result.issues],
                "ok": schema_result.ok,
                "status": "validated",
            }
            if schema_result is not None
            else {
                "issues": [],
                "ok": False,
                "status": "not-provided",
            }
        ),
        "run_id": run_root.name,
    }
    report["calculation_id"] = calculation_root.name
    _write_exact(calculation_root / "validation-report.json", report)
    if not result.ok:
        raise ValueError("Business validation failed with %d issue(s)" % len(result.issues))
    if schema_result is not None and not schema_result.ok:
        raise ValueError(
            "Schema validation failed with %d issue(s)" % len(schema_result.issues)
        )
    _emit(
        {
            "calculation_id": calculation_root.name,
            "run_id": run_root.name,
            "status": (
                "valid"
                if schema_result is not None and schema_result.ok
                else "business-valid-schema-pending"
            ),
        }
    )
    return 0


def _diff(args) -> int:
    run_root = active_run(_workspace(args.workspace), args.ay)
    calculation_root = active_calculation(run_root)
    candidate = _load_json(calculation_root / "portal-snapshot.json")
    filed = _load_json(Path(args.against))
    adapter = "raw-json"
    if (
        isinstance(filed, dict)
        and isinstance(filed.get("ITR"), dict)
        and isinstance(filed["ITR"].get("ITR2"), dict)
    ):
        candidate = candidate_comparison_snapshot(candidate)
        filed = filed_itr2_comparison_snapshot(filed)
        adapter = "official-itr2-comparison-v1"
    entries = structural_diff(candidate, filed, redact=True)
    _write_exact(
        calculation_root / "filed-diff.json",
        {
            "calculation_id": calculation_root.name,
            "entries": [asdict(entry) for entry in entries],
            "adapter": adapter,
            "run_id": run_root.name,
        },
    )
    _emit(
        {
            "calculation_id": calculation_root.name,
            "difference_count": len(entries),
            "adapter": adapter,
            "run_id": run_root.name,
        }
    )
    return 0


EXIT_SCHEDULE_BLOCKED = 3


def _schedule(args) -> int:
    module = SCHEDULE_REGISTRY[args.schedule_id]
    workspace = _workspace(args.workspace)
    rules = _rules(args.ay)
    run_root = active_run(workspace, args.ay)
    if args.run_id is not None:
        if args.run_id != run_root.name:
            pinned = workspace / ("ay-" + args.ay) / "runs" / args.run_id
            if not args.run_id.startswith("run-") or "/" in args.run_id or not pinned.is_dir():
                raise ValueError("--run-id does not name an evidence run for AY %s" % args.ay)
            run_root = pinned
    run_manifest = _load_json(run_root / "run-manifest.json")
    if run_manifest.get("engine_version") != _engine_release():
        raise ValueError(
            "Evidence run was created by a different engine release; run intake and normalize "
            "again to create a fresh run"
        )
    # Explicit inputs only: a schedule build never reuses files left in the run directory.
    if args.policies:
        policy_path, policy_source = Path(args.policies).expanduser(), "explicit"
        if not policy_path.is_file():
            raise ValueError("--policies is not a readable file")
    else:
        policy_path, policy_source = _policy_template_path(), "template"
    outcome = run_schedule(
        module,
        assessment_year=args.ay,
        rules=rules,
        rule_release_sha256=hashlib.sha256(
            _rule_path(SUPPORTED_AYS[args.ay]).read_bytes()
        ).hexdigest(),
        engine_release=_engine_release(),
        run_root=run_root,
        policies=load_policy_set(policy_path),
        policy_source=policy_source,
        typed_input_paths={
            spec.name: getattr(args, "typed_input_" + spec.name.replace("-", "_"))
            for spec in module.typed_inputs
        },
        filed_path=args.compare_filed,
    )
    report = outcome.report
    _emit(
        {
            "blockers_by_resolution_kind": report["blockers_by_resolution_kind"],
            "blocking_count": report["blocking_count"],
            "build_id": outcome.build_id,
            "filed_comparison": report["filed_comparison"],
            "output_dir": outcome.build_root.relative_to(workspace).as_posix(),
            "review_required": report["review_required"],
            "run_id": run_root.name,
            "schedule_id": module.schedule_id,
            "status": outcome.status,
        }
    )
    return 0 if outcome.status == STATUS_COMPLETE else EXIT_SCHEDULE_BLOCKED


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="itr")
    subparsers = parser.add_subparsers(dest="command", required=True)

    intake = subparsers.add_parser("intake")
    intake.add_argument("--ay", required=True)
    intake.add_argument("--workspace")
    intake.add_argument("source_directory")
    intake.set_defaults(handler=_intake)

    schedule = subparsers.add_parser(
        "schedule",
        help="Build one ITR schedule from the active normalized evidence run",
    )
    schedule_parsers = schedule.add_subparsers(dest="schedule_id", required=True)
    for schedule_id in sorted(SCHEDULE_REGISTRY):
        module = SCHEDULE_REGISTRY[schedule_id]
        command = schedule_parsers.add_parser(schedule_id, help=module.title)
        command.add_argument("--ay", required=True)
        command.add_argument("--workspace")
        command.add_argument(
            "--run-id",
            help="Evidence run to build from (from `itr intake`); defaults to the AY's active run",
        )
        command.add_argument(
            "--compare-filed",
            metavar="PATH",
            help="Official filed ITR JSON to compare complete rows against (local report only)",
        )
        command.add_argument(
            "--policies",
            help="Reviewed policy YAML; when omitted the unapproved repository template is used",
        )
        for spec in module.typed_inputs:
            command.add_argument(
                "--" + spec.name,
                dest="typed_input_" + spec.name.replace("-", "_"),
                metavar="PATH",
                help="%s (schema %s); when omitted the input is absent"
                % (spec.description, spec.schema_filename),
            )
        command.set_defaults(handler=_schedule)

    for name in (
        "gaps",
        "normalize",
        "reconcile",
        "build-return-input",
        "compare-regimes",
        "compute",
        "explain",
        "build-artifacts",
        "validate",
        "diff",
    ):
        command = subparsers.add_parser(name)
        command.add_argument("--ay", required=True)
        command.add_argument("--workspace")
        if name == "explain":
            command.add_argument("--section", required=True)
        if name == "diff":
            command.add_argument("--against", required=True)
        handlers = {
            "gaps": _gaps,
            "normalize": _normalize,
            "reconcile": _reconcile,
            "build-return-input": _build_return_input,
            "compare-regimes": _compare_regimes,
            "compute": _compute,
            "explain": _explain,
            "build-artifacts": _build_artifacts,
            "validate": _validate,
            "diff": _diff,
        }
        command.set_defaults(handler=handlers[name])
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        return int(args.handler(args))
    except (ValueError, RuleValidationError) as error:
        sys.stderr.write(str(error) + "\n")
        return 2
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = (
            " (line %d, column %d)" % (mark.line + 1, mark.column + 1) if mark is not None else ""
        )
        sys.stderr.write("Policy YAML is malformed%s\n" % where)
        return 2
    except OSError as error:
        # Report the failure class only; OS messages can embed private local paths.
        sys.stderr.write("I/O error: %s\n" % (error.strerror or type(error).__name__))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
