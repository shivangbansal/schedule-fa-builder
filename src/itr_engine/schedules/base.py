"""Shared contract and runner for per-schedule builds.

A schedule module owns only its schedule-specific facts, schemas, and transformation. Everything
else - evidence runs, upstream blockers, policy approval, typed-input validation, provenance-bound
build identity, deterministic artifact writing, and the operator report - is shared here so a
future schedule plugs in without copying plumbing. See ``docs/schedules/README.md``.
"""

import hashlib
import json
import sqlite3
from decimal import Decimal
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import jsonschema

from ..canonical import canonical_json_bytes, canonical_sha256
from ..models import Blocker, BlockerSeverity
from ..policies import PolicySet
from ..rules import AssessmentYearRules
from ..run import ScheduleBuildManifest, publish_schedule_build

SCHEMA_ROOT = Path(__file__).resolve().parent / "schemas"

STATUS_COMPLETE = "complete"
STATUS_BLOCKED = "blocked"


@dataclass(frozen=True)
class TypedInput:
    """A reviewed, typed operator input a schedule needs but evidence cannot supply."""

    name: str
    schema_filename: str
    description: str


@dataclass(frozen=True)
class ScheduleContext:
    assessment_year: str
    rules: AssessmentYearRules
    run_root: Path
    ledger_path: Path
    approved_policies: Mapping[str, str]
    typed_inputs: Mapping[str, Optional[Any]]


@dataclass(frozen=True)
class ScheduleBuild:
    """Pure result of a schedule module. ``complete`` is the module's own verdict only."""

    complete: bool
    blockers: Tuple[Blocker, ...]
    artifacts: Tuple[Tuple[str, bytes], ...]
    consumed_inputs: Any
    summary: Mapping[str, Any]
    evidence_contributions: Mapping[str, Mapping[str, int]] = field(default_factory=dict)
    # Row data a filed-return comparison may read; None unless the build is complete.
    comparable: Optional[Mapping[str, Any]] = None


class ScheduleModule:
    """Interface every schedule module implements. Subclasses set the class attributes."""

    schedule_id: str = ""
    title: str = ""
    required_policies: Tuple[str, ...] = ()
    # Policies needed only for some evidence; the module blocks itself when it needs one.
    optional_policies: Tuple[str, ...] = ()
    typed_inputs: Tuple[TypedInput, ...] = ()
    artifact_filenames: Tuple[str, ...] = ()
    # Checks the engine cannot enforce yet; reported on every build so "complete" never
    # reads as "filing-ready".
    review_checks: Tuple[str, ...] = ()

    def blocks_schedule(self, blocker: Mapping[str, Any]) -> bool:
        """Return True when an upstream (intake/normalize) blocker can affect this schedule.

        In-scope upstream items always block this schedule, even when upstream recorded them
        as warnings, because they may hide this schedule's facts.
        """
        raise NotImplementedError

    def build(self, context: ScheduleContext) -> ScheduleBuild:
        raise NotImplementedError

    def compare_filed(
        self, comparable: Mapping[str, Any], filed: Mapping[str, Any]
    ) -> Optional[Mapping[str, Any]]:
        """Compare complete rows with a filed return; return None when unsupported."""
        return None


@dataclass(frozen=True)
class ScheduleOutcome:
    build_root: Path
    build_id: str
    status: str
    report: Mapping[str, Any]


def load_schema(filename: str) -> Mapping[str, Any]:
    return json.loads((SCHEMA_ROOT / filename).read_text(encoding="utf-8"))


def validate_against_schema(value: Any, schema_filename: str, label: str) -> None:
    schema = load_schema(schema_filename)
    validator = jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.FormatChecker()
    )
    errors = sorted(validator.iter_errors(value), key=lambda item: list(item.path))
    if errors:
        first = errors[0]
        location = "/".join(str(part) for part in first.path) or "<root>"
        # Name the failed constraint, never the offending value (it may be taxpayer data).
        # "required" names schema-defined keys only; user-supplied keys and values are withheld.
        detail = (
            first.message
            if first.validator == "required"
            else "failed %r constraint" % first.validator
        )
        raise ValueError(
            "%s does not match %s at %s: %s" % (label, schema_filename, location, detail)
        )


def _load_json(path: Path) -> Any:
    # Exact decimals only: binary floats would silently change amounts and break hashing.
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)


def _required_list(path: Path, key: str) -> List[Mapping[str, Any]]:
    """Read a required intake/normalize metadata list; absence fails closed."""
    if not path.is_file():
        raise ValueError(
            "Normalization metadata %s is missing; rerun intake and normalize" % path.name
        )
    data = _load_json(path)
    items = data.get(key) if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("Normalization metadata %s is malformed" % path.name)
    for index, item in enumerate(items):
        if key == "blockers":
            valid = (
                isinstance(item.get("blocker_id"), str)
                and bool(item["blocker_id"].strip())
                and isinstance(item.get("section"), str)
                and item.get("severity") in _SEVERITIES
            )
        else:
            valid = isinstance(item.get("status"), str) and bool(item["status"].strip())
        if not valid:
            raise ValueError(
                "Normalization metadata %s has a malformed entry at %s/%d" % (path.name, key, index)
            )
    return items


_SEVERITIES = frozenset(item.value for item in BlockerSeverity)


def _blocker_dict(blocker: Blocker, origin: str) -> Dict[str, Any]:
    return {
        "blocker_id": blocker.blocker_id,
        "origin": origin,
        "reason": blocker.reason,
        "requirement": blocker.requirement,
        "resolution_kind": blocker.resolution_kind,
        "section": blocker.section,
        "severity": blocker.severity.value,
    }


def _upstream_dict(item: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "blocker_id": str(item.get("blocker_id")),
        "origin": "upstream",
        "reason": str(item.get("reason", "")),
        "requirement": str(item.get("requirement", "")),
        "resolution_kind": str(item.get("resolution_kind") or "human-review"),
        "section": str(item.get("section", "")),
        "severity": BlockerSeverity.BLOCKING.value,
        "upstream_severity": str(item.get("severity", BlockerSeverity.BLOCKING.value)),
    }


def _resolve_typed_inputs(
    module: ScheduleModule,
    explicit_paths: Mapping[str, Optional[Path]],
) -> Tuple[Dict[str, Optional[Any]], Dict[str, Dict[str, Any]]]:
    """Load only explicitly supplied typed inputs; nothing is picked up implicitly."""
    values: Dict[str, Optional[Any]] = {}
    described: Dict[str, Dict[str, Any]] = {}
    for spec in module.typed_inputs:
        explicit = explicit_paths.get(spec.name)
        if explicit is None:
            values[spec.name] = None
            described[spec.name] = {"provided": False, "source": "absent"}
            continue
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise ValueError("Typed input --%s is not a readable file" % spec.name)
        try:
            data = _load_json(path)
        except json.JSONDecodeError as error:
            raise ValueError(
                "Typed input --%s is not valid JSON (line %d, column %d)"
                % (spec.name, error.lineno, error.colno)
            )
        validate_against_schema(data, spec.schema_filename, "Typed input --%s" % spec.name)
        values[spec.name] = data
        described[spec.name] = {
            "provided": True,
            "sha256": canonical_sha256(data),
            "source": "explicit",
        }
    return values, described


def _policy_state(
    module: ScheduleModule, policies: PolicySet, ay: str
) -> Tuple[Dict[str, str], Dict[str, Dict[str, str]], List[Blocker]]:
    approved: Dict[str, str] = {}
    described: Dict[str, Dict[str, str]] = {}
    blockers: List[Blocker] = []
    for decision_id in module.optional_policies:
        try:
            approved[decision_id] = policies.require_approved(decision_id, ay)
            described[decision_id] = {"status": "approved", "value": approved[decision_id]}
        except ValueError:
            described[decision_id] = {"status": "not-approved"}
    for decision_id in module.required_policies:
        try:
            value = policies.require_approved(decision_id, ay)
        except ValueError as error:
            described[decision_id] = {"status": "not-approved"}
            blockers.append(
                Blocker(
                    blocker_id="policy:%s" % decision_id,
                    ay=ay,
                    section=module.title,
                    severity=BlockerSeverity.BLOCKING,
                    requirement="Approved policy decision for AY %s: %s" % (ay, decision_id),
                    reason=str(error),
                    resolution_kind="policy-approval",
                )
            )
            continue
        approved[decision_id] = value
        described[decision_id] = {"status": "approved", "value": value}
    return approved, described, blockers


def run_schedule(
    module: ScheduleModule,
    *,
    assessment_year: str,
    rules: AssessmentYearRules,
    rule_release_sha256: str,
    engine_release: str,
    run_root: Path,
    policies: PolicySet,
    policy_source: str,
    typed_input_paths: Mapping[str, Optional[Path]],
    filed_path: Optional[Path] = None,
) -> ScheduleOutcome:
    """Build one schedule from an already-normalized evidence run.

    The runner never computes schedule values. It gates on approved policies, validates typed
    inputs, scopes upstream blockers through the module, calls the module's pure ``build``, and
    writes outputs into a content-addressed build directory. Row artifacts are written only when
    the schedule is complete; a blocked build writes the report and manifest only.
    """
    ledger_canonical = run_root / "ledger-canonical.json"
    ledger_path = run_root / "ledger.sqlite3"
    if not ledger_canonical.exists() or not ledger_path.exists():
        raise ValueError("Run normalize before building schedule %s" % module.schedule_id)

    typed_values, typed_described = _resolve_typed_inputs(module, typed_input_paths)
    filed_document = None
    filed_sha = None
    if filed_path is not None:
        path = Path(filed_path).expanduser()
        if not path.is_file():
            raise ValueError("--compare-filed is not a readable file")
        try:
            filed_document = _load_json(path)
        except json.JSONDecodeError:
            raise ValueError("--compare-filed is not valid JSON")
        filed_sha = canonical_sha256(filed_document)
    approved, policy_described, policy_blockers = _policy_state(
        module, policies, assessment_year
    )

    upstream_in_scope: List[Dict[str, Any]] = []
    out_of_scope = 0
    upstream_raw = _required_list(run_root / "blockers.json", "blockers") + _required_list(
        run_root / "event-blockers.json", "blockers"
    )
    for item in upstream_raw:
        if module.blocks_schedule(item):
            upstream_in_scope.append(_upstream_dict(item))
        else:
            out_of_scope += 1
    open_reconciliations = sum(
        1
        for item in _required_list(run_root / "reconciliations.json", "reconciliations")
        if item.get("status") == "open"
    )

    build: Optional[ScheduleBuild] = None
    if not policy_blockers:
        build = module.build(
            ScheduleContext(
                assessment_year=assessment_year,
                rules=rules,
                run_root=run_root,
                ledger_path=ledger_path,
                approved_policies=approved,
                typed_inputs=typed_values,
            )
        )

    merged: Dict[str, Dict[str, Any]] = {}
    for blocker in policy_blockers:
        merged[blocker.blocker_id] = _blocker_dict(blocker, "policy")
    if build is not None:
        for blocker in build.blockers:
            merged[blocker.blocker_id] = _blocker_dict(blocker, "schedule")
    for item in upstream_in_scope:
        merged.setdefault(item["blocker_id"], item)
    blockers = [merged[key] for key in sorted(merged)]
    blocking = [item for item in blockers if item["severity"] == BlockerSeverity.BLOCKING.value]

    complete = build is not None and build.complete and not blocking
    status = STATUS_COMPLETE if complete else STATUS_BLOCKED
    artifacts = tuple(sorted(build.artifacts)) if complete and build is not None else ()
    if complete:
        produced = tuple(name for name, _ in artifacts)
        if produced != tuple(sorted(module.artifact_filenames)):
            raise ValueError("Schedule module produced unexpected artifacts: %s" % (produced,))

    comparison = None
    if complete and filed_document is not None and build is not None:
        comparison = module.compare_filed(build.comparable, filed_document)
        if comparison is None:
            raise ValueError("Schedule %s does not support --compare-filed" % module.schedule_id)
        artifacts = tuple(sorted(artifacts + (("filed-comparison.json", canonical_json_bytes(comparison)),)))

    by_kind: Dict[str, int] = {}
    for item in blocking:
        by_kind[item["resolution_kind"]] = by_kind.get(item["resolution_kind"], 0) + 1

    with sqlite3.connect(str(ledger_path)) as connection:
        evidence_rows = connection.execute(
            "SELECT evidence_id, source_type, accessibility FROM evidence_files "
            "WHERE source_type != 'derivation' ORDER BY evidence_id"
        ).fetchall()
    contributions = build.evidence_contributions if build is not None else {}
    evidence = [
        {
            "accessibility": accessibility,
            "contributions": dict(sorted(contributions.get(evidence_id, {}).items())),
            "evidence_id": evidence_id,
            "source_type": source_type,
        }
        for evidence_id, source_type, accessibility in evidence_rows
    ]

    report = {
        "artifacts": [
            {"filename": name, "sha256": hashlib.sha256(content).hexdigest()}
            for name, content in artifacts
        ],
        "assessment_year": assessment_year,
        "blockers": blockers,
        "blockers_by_resolution_kind": dict(sorted(by_kind.items())),
        "blocking_count": len(blocking),
        "calculation_attempted": build is not None,
        "evidence": evidence,
        "filed_comparison": (
            None
            if filed_document is None
            else dict(comparison["summary"], status="compared")
            if comparison is not None
            else {"status": "not-compared-build-blocked"}
        ),
        "out_of_scope": {
            "open_reconciliations": open_reconciliations,
            "upstream_blockers": out_of_scope,
        },
        "policies": policy_described,
        "policy_source": policy_source,
        "review_checks": list(module.review_checks),
        "review_required": bool(module.review_checks),
        "schedule_id": module.schedule_id,
        "status": status,
        "summary": dict(build.summary) if build is not None else {},
        "title": module.title,
        "typed_inputs": typed_described,
    }
    validate_against_schema(report, "schedule-report.schema.json", "Schedule report")

    manifest = ScheduleBuildManifest(
        schedule_id=module.schedule_id,
        assessment_year=assessment_year,
        evidence_run_id=run_root.name,
        normalized_ledger_sha256=hashlib.sha256(ledger_canonical.read_bytes()).hexdigest(),
        rule_release_sha256=rule_release_sha256,
        policy_set_sha256=canonical_sha256(policies),
        selected_policies=tuple(sorted(approved.items())),
        typed_inputs_sha256=canonical_sha256(
            {name: typed_values[name] for name in sorted(typed_values)}
        ),
        schedule_inputs_sha256=canonical_sha256(
            build.consumed_inputs if build is not None else None
        ),
        invocation_sha256=canonical_sha256(
            {
                "filed_sha256": filed_sha,
                "policy_source": policy_source,
                "typed_inputs": typed_described,
            }
        ),
        upstream_blockers_sha256=canonical_sha256(
            {
                "in_scope": upstream_in_scope,
                "open_reconciliations": open_reconciliations,
                "out_of_scope": out_of_scope,
            }
        ),
        engine_version=engine_release,
    )
    files = dict(artifacts)
    files["report.json"] = canonical_json_bytes(report)
    build_root = publish_schedule_build(run_root, manifest, files)
    return ScheduleOutcome(
        build_root=build_root,
        build_id=manifest.build_id,
        status=status,
        report=report,
    )


def blocker_code(blocker_id: str) -> Optional[str]:
    """Return ``code`` from ``<kind>:<code>:<evidence-id>`` intake/parser blocker IDs."""
    parts = blocker_id.split(":", 2)
    return parts[1] if len(parts) == 3 else None
