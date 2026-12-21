"""Read-only portal adapter: schema/business validation, digest, and diff.

This adapter consumes a *frozen* calculation snapshot and produces schema-shaped
validation results, portal business-rule results, a three-identity serialization
digest, and a structural diff against a filed return. It has no capability to
upload, pay, submit, e-verify, or otherwise take an irreversible action
(``docs/determinism-contract.md`` sections 16-17).

Two validation layers are kept strictly separate (M-008 / L-PORTAL-001):

- ``validate_schema`` checks structural conformance to a JSON Schema.
- ``validate_business`` checks portal business rules that a schema-valid
  instance can still fail.

The business rules encode anonymized versions of prior filing mistakes
(M-010 .. M-018, L-PARTB-001, L-OS-001, OLMQ-016 .. OLMQ-018).
"""

import copy
import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

from jsonschema import Draft4Validator

from .canonical import canonical_json_bytes

__all__ = [
    "ValidationIssue",
    "ValidationResult",
    "validate_schema",
    "validate_business",
    "DigestConfig",
    "PortalPayload",
    "build_portal_payload",
    "write_artifact",
    "DiffEntry",
    "structural_diff",
    "CAPABILITIES",
    "assert_read_only",
]

# The adapter's entire surface. No entry names an irreversible action.
CAPABILITIES = ("business-validate", "diff", "schema-validate", "serialize")

_IRREVERSIBLE_VERBS = frozenset(
    {
        "upload",
        "submit",
        "pay",
        "payment",
        "everify",
        "verify",
        "efile",
        "post",
        "transmit",
    }
)

_112A_REQUIRED = ("isin", "name", "sale_consideration", "cost_of_acquisition")
_112A_PLACEHOLDERS = {"", "consolidated", "aggregate", "placeholder"}


# --------------------------------------------------------------------------- #
# Value helpers
# --------------------------------------------------------------------------- #


def _dec(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError("Boolean is not a monetary value")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        raise TypeError("Floating-point values are forbidden; use Decimal")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        return Decimal(value)
    raise TypeError("Unsupported numeric value: %s" % type(value).__name__)


def _dec_sum(values: Sequence[Any]) -> Decimal:
    total = Decimal(0)
    for value in values:
        component = _dec(value)
        if component is not None:
            total += component
    return total


def _to_jsonable(value: Any) -> Any:
    """Return the exact JSON value represented by canonical portal bytes."""
    return json.loads(canonical_json_bytes(value).decode("utf-8"))


# --------------------------------------------------------------------------- #
# JSON pointer utilities (RFC 6901)
# --------------------------------------------------------------------------- #


def _escape_token(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _split_pointer(pointer: str) -> List[str]:
    if pointer == "":
        return []
    if not pointer.startswith("/"):
        raise ValueError("JSON pointer must start with '/': %r" % pointer)
    tokens = pointer.split("/")[1:]
    return [token.replace("~1", "/").replace("~0", "~") for token in tokens]


def _set_pointer(document: Any, pointer: str, value: Any) -> Any:
    tokens = _split_pointer(pointer)
    if not tokens:
        raise ValueError("Cannot replace the whole document via digest pointer")
    result = copy.deepcopy(document)
    cursor = result
    for token in tokens[:-1]:
        if isinstance(cursor, list):
            cursor = cursor[int(token)]
        else:
            cursor = cursor[token]
    last = tokens[-1]
    if isinstance(cursor, list):
        cursor[int(last)] = value
    else:
        cursor[last] = value
    return result


def _pointer_from_path(path: Sequence[Any]) -> str:
    if not path:
        return ""
    return "".join("/" + _escape_token(str(part)) for part in path)


# --------------------------------------------------------------------------- #
# Validation results
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ValidationIssue:
    code: str
    pointer: str
    message: str


@dataclass(frozen=True)
class ValidationResult:
    layer: str
    ok: bool
    issues: Tuple[ValidationIssue, ...]


def _result(layer: str, issues: List[ValidationIssue]) -> ValidationResult:
    ordered = tuple(
        sorted(issues, key=lambda issue: (issue.code, issue.pointer, issue.message))
    )
    return ValidationResult(layer=layer, ok=not ordered, issues=ordered)


def validate_schema(instance: Any, schema: Mapping[str, Any]) -> ValidationResult:
    """Structural JSON Schema (Draft-04) validation only.

    Passing this layer is *not* portal acceptance (M-008).
    """
    validator = Draft4Validator(schema)
    issues: List[ValidationIssue] = []
    for error in validator.iter_errors(_to_jsonable(instance)):
        issues.append(
            ValidationIssue(
                code="SCHEMA",
                pointer=_pointer_from_path(list(error.absolute_path)),
                message=error.message,
            )
        )
    return _result("schema", issues)


# --------------------------------------------------------------------------- #
# Business rules
# --------------------------------------------------------------------------- #


def _add(issues: List[ValidationIssue], code: str, pointer: str, message: str) -> None:
    issues.append(ValidationIssue(code=code, pointer=pointer, message=message))


def _rule_salary(snapshot: Mapping[str, Any], issues: List[ValidationIssue]) -> None:
    salary = snapshot.get("salary")
    if not isinstance(salary, Mapping):
        return
    section_codes = {
        "section_17_1": "SALARY_17_1_COMPONENT_SUM",
        "section_17_2": "SALARY_17_2_COMPONENT_SUM",
        "section_17_3": "SALARY_17_3_COMPONENT_SUM",
    }
    for key, sum_code in section_codes.items():
        section = salary.get(key)
        if not isinstance(section, Mapping):
            continue
        total = _dec(section.get("total"))
        components = section.get("components")
        base = "/salary/%s" % key
        if components is None or len(components) == 0:
            if total is not None and total != 0:
                _add(
                    issues,
                    "SALARY_COMPONENTS_MISSING",
                    base + "/components",
                    "Salary %s has a non-zero total but no component rows" % key,
                )
            continue
        if total is not None and _dec_sum(components) != total:
            _add(
                issues,
                sum_code,
                base,
                "Salary %s components do not sum to the reported total" % key,
            )

    gross = _dec(salary.get("gross_salary"))
    if gross is not None:
        totals = [
            salary.get(key, {}).get("total")
            for key in ("section_17_1", "section_17_2", "section_17_3")
            if isinstance(salary.get(key), Mapping)
        ]
        if totals and _dec_sum(totals) != gross:
            _add(
                issues,
                "SALARY_GROSS_SUM",
                "/salary/gross_salary",
                "Gross salary does not equal the sum of 17(1)/17(2)/17(3) totals",
            )


def _rule_other_sources(
    snapshot: Mapping[str, Any], issues: List[ValidationIssue]
) -> None:
    other = snapshot.get("other_sources")
    if not isinstance(other, Mapping):
        return
    dividend = other.get("dividend")
    if isinstance(dividend, Mapping):
        total = _dec(dividend.get("total"))
        components = dividend.get("components")
        if components is None:
            _add(
                issues,
                "OS_DIVIDEND_COMPONENTS_MISSING",
                "/other_sources/dividend/components",
                "Dividend income lacks component rows",
            )
        elif total is not None and _dec_sum(components) != total:
            _add(
                issues,
                "OS_DIVIDEND_COMPONENT_SUM",
                "/other_sources/dividend/components",
                "Dividend components do not sum to the dividend total",
            )
        buckets = dividend.get("timing_buckets")
        if buckets is None:
            _add(
                issues,
                "OS_DIVIDEND_TIMING_MISSING",
                "/other_sources/dividend/timing_buckets",
                "Dividend timing buckets are missing",
            )
        else:
            if len(buckets) != 5:
                _add(
                    issues,
                    "OS_DIVIDEND_TIMING_COUNT",
                    "/other_sources/dividend/timing_buckets",
                    "Dividend timing must use exactly five periods",
                )
            if total is not None and _dec_sum(buckets) != total:
                _add(
                    issues,
                    "OS_DIVIDEND_TIMING_SUM",
                    "/other_sources/dividend/timing_buckets",
                    "Dividend timing buckets do not sum to the annual total",
                )

    total_os = _dec(other.get("total"))
    if total_os is not None:
        component_totals = [
            other.get(key, {}).get("total")
            for key in ("dividend", "interest", "other")
            if isinstance(other.get(key), Mapping)
        ]
        if component_totals and _dec_sum(component_totals) != total_os:
            _add(
                issues,
                "OS_TOTAL_SUM",
                "/other_sources/total",
                "Other Sources components do not sum to the OS total",
            )


def _rule_part_b_ti(
    snapshot: Mapping[str, Any], issues: List[ValidationIssue]
) -> None:
    part_b = snapshot.get("part_b_ti")
    if not isinstance(part_b, Mapping):
        return
    heads = snapshot.get("heads")
    if isinstance(heads, Mapping):
        for head in ("salary", "house_property", "capital_gains", "other_sources"):
            projected = _dec(part_b.get(head))
            source = _dec(heads.get(head))
            if projected is not None and source is not None and projected != source:
                _add(
                    issues,
                    "PARTB_HEAD_BRIDGE",
                    "/part_b_ti/%s" % head,
                    "Part B-TI %s does not bridge to the computed head total" % head,
                )
        head_values = [
            heads.get(head)
            for head in ("salary", "house_property", "capital_gains", "other_sources")
            if heads.get(head) is not None
        ]
        gti = _dec(part_b.get("gross_total_income"))
        if gti is not None and head_values and _dec_sum(head_values) != gti:
            _add(
                issues,
                "PARTB_GTI_SUM",
                "/part_b_ti/gross_total_income",
                "Gross total income does not equal the sum of head totals",
            )

    gti = _dec(part_b.get("gross_total_income"))
    deductions = _dec(part_b.get("deductions"))
    total_income = _dec(part_b.get("total_income"))
    if None not in (gti, deductions, total_income):
        unrounded = max(gti - deductions, Decimal("0"))
        expected_total = (
            (unrounded / Decimal("10")).quantize(
                Decimal("1"),
                rounding=ROUND_HALF_UP,
            )
            * Decimal("10")
        )
        if total_income != expected_total:
            _add(
                issues,
                "PARTB_TOTAL_INCOME",
                "/part_b_ti/total_income",
                "Total income does not equal the section 288A-rounded amount",
            )


def _rule_new_regime(
    snapshot: Mapping[str, Any], issues: List[ValidationIssue]
) -> None:
    if snapshot.get("regime") != "new":
        return
    schedule_amt = snapshot.get("schedule_amt")
    if isinstance(schedule_amt, Mapping):
        amt = _dec(schedule_amt.get("amt"))
        if amt is not None and amt != 0:
            _add(
                issues,
                "NEW_REGIME_AMT_NONZERO",
                "/schedule_amt/amt",
                "AMT is inapplicable under the new regime and must be zero",
            )
    deemed = _dec(snapshot.get("deemed_total_income"))
    if deemed is not None and deemed != 0:
        _add(
            issues,
            "NEW_REGIME_DEEMED_NONZERO",
            "/deemed_total_income",
            "Deemed total income header must be zero under the new regime",
        )


def _rule_tax_waterfall(
    snapshot: Mapping[str, Any], issues: List[ValidationIssue]
) -> None:
    waterfall = snapshot.get("tax_waterfall")
    if not isinstance(waterfall, Mapping):
        return
    gross = _dec(waterfall.get("gross_tax"))
    rebate = _dec(waterfall.get("rebate"))
    surcharge = _dec(waterfall.get("surcharge"))
    cess = _dec(waterfall.get("cess"))
    before = _dec(waterfall.get("tax_before_relief"))
    relief = _dec(waterfall.get("relief"))
    after = _dec(waterfall.get("tax_after_relief"))
    interest = _dec(waterfall.get("interest"))
    fee = _dec(waterfall.get("fee"))
    paid = _dec(waterfall.get("taxes_paid"))
    net = _dec(waterfall.get("net_payable"))

    if None not in (gross, rebate, surcharge, cess, before):
        if before != gross - rebate + surcharge + cess:
            _add(
                issues,
                "WATERFALL_BEFORE_RELIEF",
                "/tax_waterfall/tax_before_relief",
                "Tax before relief does not match gross - rebate + surcharge + cess",
            )
    if None not in (before, relief, after) and after != before - relief:
        _add(
            issues,
            "WATERFALL_AFTER_RELIEF",
            "/tax_waterfall/tax_after_relief",
            "Tax after relief does not equal tax before relief minus relief",
        )
    if None not in (after, interest, fee, paid, net):
        if net != after + interest + fee - paid:
            _add(
                issues,
                "WATERFALL_NET",
                "/tax_waterfall/net_payable",
                "Net payable does not match the tax/interest/fee/paid waterfall",
            )


def _rule_splits(snapshot: Mapping[str, Any], issues: List[ValidationIssue]) -> None:
    splits = snapshot.get("splits")
    if not isinstance(splits, Sequence):
        return
    for index, split in enumerate(splits):
        if not isinstance(split, Mapping):
            continue
        parts = split.get("parts")
        total = _dec(split.get("total"))
        if parts is not None and total is not None and _dec_sum(parts) != total:
            _add(
                issues,
                "SPLIT_SUM",
                "/splits/%d" % index,
                "Split parts do not sum to the reported total",
            )


def _rule_fsi(snapshot: Mapping[str, Any], issues: List[ValidationIssue]) -> None:
    fsi = snapshot.get("fsi")
    if not isinstance(fsi, Sequence):
        return
    for index, line in enumerate(fsi):
        if not isinstance(line, Mapping):
            continue
        relief = _dec(line.get("relief"))
        caps = [
            value
            for value in (
                _dec(line.get("foreign_tax")),
                _dec(line.get("indian_tax_attributable")),
                _dec(line.get("treaty_cap")),
            )
            if value is not None
        ]
        if relief is not None and caps and relief > min(caps):
            _add(
                issues,
                "FSI_RELIEF_LOWER_OF",
                "/fsi/%d/relief" % index,
                "FSI relief exceeds the lower of foreign tax, Indian attributable, and treaty cap",
            )


def _rule_115bbe(snapshot: Mapping[str, Any], issues: List[ValidationIssue]) -> None:
    income = _dec(snapshot.get("income_115bbe"))
    surcharge = _dec(snapshot.get("surcharge_115bbe"))
    if surcharge is None:
        return
    if (income is None or income == 0) and surcharge != 0:
        _add(
            issues,
            "SURCHARGE_115BBE_NONZERO",
            "/surcharge_115bbe",
            "Surcharge under section 115BBE must be zero without 115BBE income",
        )


def _rule_schedule_112a(
    snapshot: Mapping[str, Any], issues: List[ValidationIssue]
) -> None:
    rows = snapshot.get("schedule_112a")
    if not isinstance(rows, Sequence):
        return
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            continue
        base = "/schedule_112a/%d" % index
        isin = row.get("isin")
        if isin is None or (
            isinstance(isin, str) and isin.strip().lower() in _112A_PLACEHOLDERS
        ):
            _add(
                issues,
                "SCHEDULE_112A_PLACEHOLDER",
                base + "/isin",
                "Schedule 112A row uses a placeholder/consolidated identifier",
            )
        missing = [
            key
            for key in _112A_REQUIRED
            if key not in row or row.get(key) in (None, "")
        ]
        if missing:
            _add(
                issues,
                "SCHEDULE_112A_MISSING_DETAIL",
                base,
                "Schedule 112A row is missing required sale/cost detail: %s"
                % ", ".join(sorted(missing)),
            )


def _rule_table_f(snapshot: Mapping[str, Any], issues: List[ValidationIssue]) -> None:
    table_f = snapshot.get("table_f")
    if not isinstance(table_f, Mapping):
        return
    categories = table_f.get("categories") or []
    target_total = Decimal(0)
    have_targets = False
    for index, category in enumerate(categories):
        if not isinstance(category, Mapping):
            continue
        base = "/table_f/categories/%d" % index
        buckets = category.get("buckets")
        target = _dec(category.get("target"))
        if buckets is not None:
            if len(buckets) != 5:
                _add(
                    issues,
                    "TABLE_F_BUCKET_COUNT",
                    base + "/buckets",
                    "Table F category must use exactly five timing buckets",
                )
            if target is not None and _dec_sum(buckets) != target:
                _add(
                    issues,
                    "TABLE_F_BUCKET_SUM",
                    base + "/buckets",
                    "Table F category buckets do not sum to its target field",
                )
        if target is not None:
            have_targets = True
            target_total += target

    aggregate = _dec(table_f.get("aggregate"))
    si_cg_total = _dec(table_f.get("si_cg_total"))
    if aggregate is not None and have_targets and aggregate != target_total:
        _add(
            issues,
            "TABLE_F_AGGREGATE",
            "/table_f/aggregate",
            "Table F aggregate does not equal the sum of category targets",
        )
    if aggregate is not None and si_cg_total is not None and aggregate != si_cg_total:
        _add(
            issues,
            "TABLE_F_SI_CG",
            "/table_f/si_cg_total",
            "Table F aggregate does not reconcile to the SI/CG total",
        )


_BUSINESS_RULES = (
    _rule_salary,
    _rule_other_sources,
    _rule_part_b_ti,
    _rule_new_regime,
    _rule_tax_waterfall,
    _rule_splits,
    _rule_fsi,
    _rule_115bbe,
    _rule_schedule_112a,
    _rule_table_f,
)


def validate_business(snapshot: Mapping[str, Any]) -> ValidationResult:
    """Portal business-rule validation over a frozen calculation snapshot.

    A schema-valid snapshot can still fail here (M-008). Rules are pure and
    deterministic; issue order does not depend on input ordering.
    """
    issues: List[ValidationIssue] = []
    for rule in _BUSINESS_RULES:
        rule(snapshot, issues)
    return _result("business", issues)


# --------------------------------------------------------------------------- #
# Three-identity serialization digest (M-009 / L-PORTAL-001)
# --------------------------------------------------------------------------- #


Serializer = Callable[[Any], bytes]


@dataclass(frozen=True)
class DigestConfig:
    pointer: str
    placeholder: str
    algorithm: Callable[[bytes], str]


@dataclass(frozen=True)
class PortalPayload:
    portal_digest_preimage: bytes
    embedded_digest: str
    final_emitted_bytes: bytes
    artifact_sha256: str


def build_portal_payload(
    data: Mapping[str, Any],
    config: DigestConfig,
    serializer: Serializer = canonical_json_bytes,
) -> PortalPayload:
    """Produce the three distinct byte identities for a portal artifact.

    1. ``portal_digest_preimage``: canonical bytes carrying the digest
       placeholder.
    2. ``final_emitted_bytes``: canonical bytes after inserting the embedded
       digest, computed over the preimage.
    3. ``artifact_sha256``: an external SHA-256 over the final emitted bytes.

    The embedded ``algorithm`` is caller-supplied and is not asserted to be any
    official standard. The writer emits exactly ``final_emitted_bytes``.
    """
    preimage_document = _set_pointer(data, config.pointer, config.placeholder)
    preimage = serializer(preimage_document)

    embedded_digest = config.algorithm(preimage)

    final_document = _set_pointer(data, config.pointer, embedded_digest)
    final_bytes = serializer(final_document)

    if preimage == final_bytes:
        raise ValueError(
            "Digest placeholder must differ from the embedded digest bytes"
        )

    artifact_sha256 = hashlib.sha256(final_bytes).hexdigest()
    return PortalPayload(
        portal_digest_preimage=preimage,
        embedded_digest=embedded_digest,
        final_emitted_bytes=final_bytes,
        artifact_sha256=artifact_sha256,
    )


def write_artifact(path: str, payload: PortalPayload) -> str:
    """Write exactly ``final_emitted_bytes`` and return the external SHA-256.

    This is a local file writer only; it performs no upload or submission.
    """
    with open(path, "wb") as handle:
        handle.write(payload.final_emitted_bytes)
    return payload.artifact_sha256


# --------------------------------------------------------------------------- #
# Structural filed-return diff (redaction-friendly, no ground truth)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DiffEntry:
    pointer: str
    op: str  # "added" | "removed" | "changed"
    candidate: Any
    filed: Any


_MISSING = object()


def _flatten(document: Any, prefix: str, sink: dict) -> None:
    if isinstance(document, Mapping):
        for key in document:
            _flatten(document[key], prefix + "/" + _escape_token(str(key)), sink)
    elif isinstance(document, (list, tuple)):
        for index, item in enumerate(document):
            _flatten(item, prefix + "/" + str(index), sink)
    else:
        sink[prefix] = document


def _fingerprint(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json_bytes(value)).hexdigest()[:16]


def _present(value: Any, redact: bool) -> Any:
    if value is _MISSING:
        return None
    return _fingerprint(value) if redact else value


def structural_diff(
    candidate: Mapping[str, Any],
    filed: Mapping[str, Any],
    redact: bool = True,
) -> Tuple[DiffEntry, ...]:
    """Return a structural diff keyed by stable JSON pointers.

    The diff makes no ground-truth claim: it reports neutral ``added`` /
    ``removed`` / ``changed`` operations between the independent candidate and
    the filed return. When ``redact`` is true (default), leaf values are
    replaced by content fingerprints so no raw evidence value is exposed.
    """
    candidate_leaves: dict = {}
    filed_leaves: dict = {}
    _flatten(candidate, "", candidate_leaves)
    _flatten(filed, "", filed_leaves)

    pointers = set(candidate_leaves) | set(filed_leaves)
    entries: List[DiffEntry] = []
    for pointer in pointers:
        left = candidate_leaves.get(pointer, _MISSING)
        right = filed_leaves.get(pointer, _MISSING)
        if left is _MISSING:
            op = "removed"
        elif right is _MISSING:
            op = "added"
        elif left != right:
            op = "changed"
        else:
            continue
        entries.append(
            DiffEntry(
                pointer=pointer,
                op=op,
                candidate=_present(left, redact),
                filed=_present(right, redact),
            )
        )

    entries.sort(key=lambda entry: entry.pointer)
    return tuple(entries)


# --------------------------------------------------------------------------- #
# Read-only safety boundary
# --------------------------------------------------------------------------- #


def _action_tokens(name: str) -> Tuple[str, ...]:
    """Split an identifier into lowercase word tokens (snake_case + camelCase).

    ``PortalPayload`` -> ``("portal", "payload")`` so a benign name like
    "payload" is never confused with the irreversible verb "pay".
    """
    tokens: List[str] = []
    for chunk in name.split("_"):
        current = ""
        for character in chunk:
            if character.isupper() and current:
                tokens.append(current)
                current = character
            else:
                current += character
        if current:
            tokens.append(current)
    return tuple(token.lower() for token in tokens if token)


def assert_read_only() -> None:
    """Fail loudly if any public name would expose an irreversible action."""
    for name in globals():
        if name.startswith("_"):
            continue
        if _IRREVERSIBLE_VERBS & set(_action_tokens(name)):
            raise AssertionError(
                "Portal adapter must not expose irreversible capability: %s" % name
            )
