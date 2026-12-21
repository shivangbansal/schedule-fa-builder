"""Content-addressed private run manifests."""

import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Tuple

from .canonical import (
    CANONICALIZATION_RELEASE,
    canonical_json_bytes,
    canonical_sha256,
)
from .decimal_context import DECIMAL_CONTEXT_RELEASE


@dataclass(frozen=True)
class RunManifest:
    assessment_year: str
    evidence_manifest_sha256: str
    engine_version: str
    rule_release: str
    policy_release: str
    adapter_release: str
    canonicalization_release: str = CANONICALIZATION_RELEASE
    decimal_context_release: str = DECIMAL_CONTEXT_RELEASE

    @property
    def run_id(self) -> str:
        return "run-" + canonical_sha256(self._identity_dict())[:24]

    def _identity_dict(self) -> Dict[str, str]:
        return {
            "adapter_release": self.adapter_release,
            "assessment_year": self.assessment_year,
            "canonicalization_release": self.canonicalization_release,
            "decimal_context_release": self.decimal_context_release,
            "engine_version": self.engine_version,
            "evidence_manifest_sha256": self.evidence_manifest_sha256,
            "policy_release": self.policy_release,
            "rule_release": self.rule_release,
        }

    def to_dict(self) -> Dict[str, str]:
        result = self._identity_dict()
        result["run_id"] = self.run_id
        return result


@dataclass(frozen=True)
class CalculationManifest:
    evidence_run_id: str
    normalized_ledger_sha256: str
    rule_release_sha256: str
    policy_set_sha256: str
    calculation_input_sha256: str
    provenance_sha256: str
    derivations_sha256: str
    readiness_sha256: str
    engine_version: str
    adapter_release: str
    portal_schema_sha256: str
    selected_policies: Tuple[Tuple[str, str], ...]
    schedule_fa_sha256: str = "pending"
    canonicalization_release: str = CANONICALIZATION_RELEASE
    decimal_context_release: str = DECIMAL_CONTEXT_RELEASE

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "selected_policies",
            tuple(sorted(self.selected_policies)),
        )

    @property
    def calculation_id(self) -> str:
        return "calc-" + canonical_sha256(self._identity_dict())[:24]

    def _identity_dict(self):
        return {
            "adapter_release": self.adapter_release,
            "calculation_input_sha256": self.calculation_input_sha256,
            "canonicalization_release": self.canonicalization_release,
            "decimal_context_release": self.decimal_context_release,
            "derivations_sha256": self.derivations_sha256,
            "engine_version": self.engine_version,
            "evidence_run_id": self.evidence_run_id,
            "normalized_ledger_sha256": self.normalized_ledger_sha256,
            "policy_set_sha256": self.policy_set_sha256,
            "portal_schema_sha256": self.portal_schema_sha256,
            "provenance_sha256": self.provenance_sha256,
            "readiness_sha256": self.readiness_sha256,
            "rule_release_sha256": self.rule_release_sha256,
            "schedule_fa_sha256": self.schedule_fa_sha256,
            "selected_policies": self.selected_policies,
        }

    def to_dict(self):
        result = self._identity_dict()
        result["calculation_id"] = self.calculation_id
        return result


def _write_exact(path: Path, content: bytes) -> None:
    if path.exists():
        if path.read_bytes() != content:
            raise ValueError("Refusing to overwrite different artifact: %s" % path.name)
        return
    path.write_bytes(content)


def create_run(workspace: Path, manifest: RunManifest) -> Path:
    ay_root = Path(workspace) / ("ay-" + manifest.assessment_year)
    run_root = ay_root / "runs" / manifest.run_id
    run_root.mkdir(parents=True, exist_ok=True)
    _write_exact(
        run_root / "run-manifest.json",
        canonical_json_bytes(manifest.to_dict()),
    )
    ay_root.mkdir(parents=True, exist_ok=True)
    (ay_root / "active-run.json").write_bytes(
        canonical_json_bytes({"run_id": manifest.run_id})
    )
    return run_root


def active_run(workspace: Path, assessment_year: str) -> Path:
    ay_root = Path(workspace) / ("ay-" + assessment_year)
    pointer = ay_root / "active-run.json"
    if not pointer.exists():
        raise ValueError("No active run for AY %s; run intake first" % assessment_year)
    data = json.loads(pointer.read_text(encoding="utf-8"))
    run_id = data.get("run_id")
    if not isinstance(run_id, str) or not run_id.startswith("run-"):
        raise ValueError("Invalid active run pointer")
    run_root = ay_root / "runs" / run_id
    if not run_root.is_dir():
        raise ValueError("Active run directory is missing")
    return run_root


def create_calculation(run_root: Path, manifest: CalculationManifest) -> Path:
    calculation_root = (
        Path(run_root) / "calculations" / manifest.calculation_id
    )
    calculation_root.mkdir(parents=True, exist_ok=True)
    _write_exact(
        calculation_root / "calculation-manifest.json",
        canonical_json_bytes(manifest.to_dict()),
    )
    (Path(run_root) / "active-calculation.json").write_bytes(
        canonical_json_bytes({"calculation_id": manifest.calculation_id})
    )
    return calculation_root


@dataclass(frozen=True)
class ScheduleBuildManifest:
    """Identity of one schedule build: every input that can change its outputs."""

    schedule_id: str
    assessment_year: str
    evidence_run_id: str
    normalized_ledger_sha256: str
    rule_release_sha256: str
    policy_set_sha256: str
    selected_policies: Tuple[Tuple[str, str], ...]
    typed_inputs_sha256: str
    invocation_sha256: str
    schedule_inputs_sha256: str
    upstream_blockers_sha256: str
    engine_version: str
    canonicalization_release: str = CANONICALIZATION_RELEASE
    decimal_context_release: str = DECIMAL_CONTEXT_RELEASE

    def __post_init__(self) -> None:
        if not self.schedule_id or not self.schedule_id.replace("-", "").isalnum():
            raise ValueError("schedule_id must be a non-empty slug")
        object.__setattr__(
            self,
            "selected_policies",
            tuple(sorted(self.selected_policies)),
        )

    @property
    def build_id(self) -> str:
        return "build-" + canonical_sha256(self._identity_dict())[:24]

    def _identity_dict(self):
        return {
            "assessment_year": self.assessment_year,
            "canonicalization_release": self.canonicalization_release,
            "decimal_context_release": self.decimal_context_release,
            "engine_version": self.engine_version,
            "evidence_run_id": self.evidence_run_id,
            "invocation_sha256": self.invocation_sha256,
            "normalized_ledger_sha256": self.normalized_ledger_sha256,
            "policy_set_sha256": self.policy_set_sha256,
            "rule_release_sha256": self.rule_release_sha256,
            "schedule_id": self.schedule_id,
            "schedule_inputs_sha256": self.schedule_inputs_sha256,
            "selected_policies": self.selected_policies,
            "typed_inputs_sha256": self.typed_inputs_sha256,
            "upstream_blockers_sha256": self.upstream_blockers_sha256,
        }

    def to_dict(self):
        result = self._identity_dict()
        result["build_id"] = self.build_id
        return result


def _directory_matches(directory: Path, files: Mapping[str, bytes]) -> bool:
    present = {path.name for path in directory.iterdir()}
    return present == set(files) and all(
        (directory / name).read_bytes() == content for name, content in files.items()
    )


def publish_schedule_build(
    run_root: Path,
    manifest: ScheduleBuildManifest,
    files: Mapping[str, bytes],
) -> Path:
    """Publish a complete schedule build atomically, then move the active pointer.

    The build is written to a private staging directory and renamed into place, so a reader
    never sees a partial build directory. An existing build with the same ID must contain
    exactly the same bytes. The active pointer is replaced last, and only after the build
    directory is verified.
    """
    contents = dict(files)
    if "build-manifest.json" in contents:
        raise ValueError("build-manifest.json is reserved")
    contents["build-manifest.json"] = canonical_json_bytes(manifest.to_dict())
    for name in contents:
        if not name or "/" in name or name.startswith("."):
            raise ValueError("Invalid schedule artifact name: %r" % name)
    schedule_root = Path(run_root) / "schedules" / manifest.schedule_id
    builds = schedule_root / "builds"
    final = builds / manifest.build_id
    builds.mkdir(parents=True, exist_ok=True)
    if not final.exists():
        staging = Path(
            tempfile.mkdtemp(prefix=".staging-%s-" % manifest.build_id, dir=str(builds))
        )
        try:
            for name, content in sorted(contents.items()):
                (staging / name).write_bytes(content)
            if not _directory_matches(staging, contents):
                raise ValueError("Schedule build staging verification failed")
            try:
                os.rename(str(staging), str(final))
            except OSError:
                if not final.is_dir():
                    raise
        finally:
            if staging.exists():
                shutil.rmtree(str(staging))
    if not _directory_matches(final, contents):
        raise ValueError(
            "Refusing to reuse schedule build %s with different content" % manifest.build_id
        )
    pointer = schedule_root / "active-build.json"
    handle, temporary = tempfile.mkstemp(prefix=".active-build.", dir=str(schedule_root))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(canonical_json_bytes({"build_id": manifest.build_id}))
        os.replace(temporary, str(pointer))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return final


def active_calculation(run_root: Path) -> Path:
    pointer = Path(run_root) / "active-calculation.json"
    if not pointer.exists():
        raise ValueError("No active calculation; run compute first")
    data = json.loads(pointer.read_text(encoding="utf-8"))
    calculation_id = data.get("calculation_id")
    if not isinstance(calculation_id, str) or not calculation_id.startswith("calc-"):
        raise ValueError("Invalid active calculation pointer")
    calculation_root = Path(run_root) / "calculations" / calculation_id
    if not calculation_root.is_dir():
        raise ValueError("Active calculation directory is missing")
    return calculation_root
