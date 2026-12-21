"""Run every Schedule FA example scenario through the real CLI and compare expected outputs.

Each scenario stages its listed evidence files into a fresh directory, then runs ``itr intake`` ->
``itr normalize`` -> ``itr schedule fa`` in a fresh temporary workspace, exactly as the skill does. Expected outputs exclude run/build IDs and engine
release hashes, which legitimately change with the Python runtime or engine source; every
evidence ID, row ID, amount, blocker, and artifact hash is compared byte-for-byte.

Usage:
  python examples/schedule-fa/run_examples.py            # check, exit 1 on any difference
  python examples/schedule-fa/run_examples.py --update   # rewrite expected/ after review
"""

import argparse
import contextlib
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from itr_engine.cli import main as itr_main

ROOT = Path(__file__).resolve().parent
SCENARIOS = ROOT / "scenarios"
AY = "2026-27"
# The audit workbook is covered by its sha256 in report.json; *.xlsx is not tracked in expected/.
COMPARED_SUFFIXES = (".json", ".csv")


def scenario_dirs() -> List[Path]:
    return sorted(path.parent for path in SCENARIOS.glob("*/scenario.json"))


def _resolve(base: Path, value: Optional[str]) -> Optional[Path]:
    return None if value is None else (base / value).resolve()


def _run(argv: List[str]) -> Tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = itr_main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def run_scenario(scenario_dir: Path, workspace: Path) -> Dict[str, object]:
    spec = json.loads((scenario_dir / "scenario.json").read_text(encoding="utf-8"))
    evidence = workspace / "staged-evidence"
    evidence.mkdir(parents=True)
    for name in spec["evidence_files"]:
        source = ROOT / name
        target = evidence / source.name
        if target.exists():
            raise RuntimeError("staging collision in %s: %s" % (scenario_dir.name, source.name))
        shutil.copyfile(str(source), str(target))
    common = ["--ay", AY, "--workspace", str(workspace)]
    code, stdout, stderr = _run(["intake"] + common + [str(evidence)])
    if code != 0:
        raise RuntimeError("intake failed for %s: %s" % (scenario_dir.name, stderr))
    run_id = json.loads(stdout)["run_id"]
    code, _, stderr = _run(["normalize"] + common)
    if code != 0:
        raise RuntimeError("normalize failed for %s: %s" % (scenario_dir.name, stderr))
    argv = ["schedule", "fa"] + common + ["--run-id", run_id]
    for key, flag in (
        ("policies", "--policies"),
        ("account_facts", "--account-facts"),
        ("valuation_inputs", "--valuation-inputs"),
        ("compare_filed", "--compare-filed"),
    ):
        path = _resolve(ROOT, spec.get(key))
        if path is not None:
            argv += [flag, str(path)]
    code, stdout, stderr = _run(argv)
    if code not in (0, 3):
        raise RuntimeError("schedule fa failed for %s: %s" % (scenario_dir.name, stderr))
    summary = json.loads(stdout)
    return {
        "build_dir": workspace / summary["output_dir"],
        "exit_code": code,
        "expected_exit": spec["expected_exit"],
        "stdout": stdout,
        "summary": summary,
    }


def produced_files(build_dir: Path) -> Dict[str, bytes]:
    return {
        path.name: path.read_bytes()
        for path in sorted(build_dir.iterdir())
        if path.suffix in COMPARED_SUFFIXES and path.name != "build-manifest.json"
    }


def expected_files(scenario_dir: Path) -> Dict[str, bytes]:
    expected = scenario_dir / "expected"
    if not expected.is_dir():
        return {}
    return {path.name: path.read_bytes() for path in sorted(expected.iterdir()) if path.is_file()}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--update", action="store_true", help="rewrite expected outputs")
    args = parser.parse_args(argv)
    failures = []
    for scenario_dir in scenario_dirs():
        with tempfile.TemporaryDirectory() as directory:
            result = run_scenario(scenario_dir, Path(directory))
            produced = produced_files(result["build_dir"])
        if result["exit_code"] != result["expected_exit"]:
            failures.append(
                "%s: exit %s, expected %s"
                % (scenario_dir.name, result["exit_code"], result["expected_exit"])
            )
        if args.update:
            expected = scenario_dir / "expected"
            expected.mkdir(exist_ok=True)
            for stale in expected.iterdir():
                stale.unlink()
            for name, content in produced.items():
                (expected / name).write_bytes(content)
        elif produced != expected_files(scenario_dir):
            failures.append("%s: outputs differ from expected/" % scenario_dir.name)
        print(
            "%-24s exit=%s status=%s blocking=%s"
            % (
                scenario_dir.name,
                result["exit_code"],
                result["summary"]["status"],
                result["summary"]["blocking_count"],
            )
        )
    for failure in failures:
        sys.stderr.write(failure + "\n")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
