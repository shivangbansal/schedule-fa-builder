import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from itr_engine.cli import main
from itr_engine.schedules import REGISTRY, get_module
from itr_engine.schedules.base import validate_against_schema
from itr_engine.schedules.schedule_fa import NO_EVIDENCE_CODE

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "schedule-fa"
SYNTHETIC = EXAMPLES / "inputs-synthetic"
SAMPLE_XLSX = SYNTHETIC / "indmoney" / "indmoney-consolidated-sample.xlsx"
SAMPLE_LOTS = SYNTHETIC / "fidelity" / "fidelity-open-lots-sample.csv"
VALUATION = SYNTHETIC / "valuation-inputs.json"
POLICIES = EXAMPLES / "policies.yaml"
# INDMoney-only runs must not declare a lot account whose export is not staged.
ACCOUNT_FACTS = SYNTHETIC / "account-facts-indmoney-only.json"


def _load_example_module(name):
    spec = importlib.util.spec_from_file_location(name, EXAMPLES / ("%s.py" % name))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(argv):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class _Workspace:
    """Fresh evidence dir + workspace; intake and normalize through the real CLI."""

    def __init__(self, test):
        self._evidence = tempfile.TemporaryDirectory()
        self._workspace = tempfile.TemporaryDirectory()
        test.addCleanup(self._evidence.cleanup)
        test.addCleanup(self._workspace.cleanup)
        self.evidence = Path(self._evidence.name)
        self.workspace = Path(self._workspace.name)
        self.common = ["--ay", "2026-27", "--workspace", str(self.workspace)]

    def add(self, name, content):
        (self.evidence / name).write_bytes(content)

    def normalize(self):
        for argv in (["intake"] + self.common + [str(self.evidence)], ["normalize"] + self.common):
            code, _, stderr = _run(argv)
            assert code == 0, stderr

    def schedule(self, *extra):
        code, stdout, stderr = _run(["schedule", "fa"] + self.common + list(extra))
        summary = json.loads(stdout) if stdout else None
        report = None
        if summary:
            report = json.loads(
                (self.workspace / summary["output_dir"] / "report.json").read_text()
            )
        return code, summary, report, stderr


class ScheduleFaScopeTests(unittest.TestCase):
    def test_upstream_scope_blocks_only_what_can_hide_schedule_fa_facts(self):
        module = get_module("fa")
        cases = {
            ("access:unreadable-pdf:evidence:pdf:x", "Intake"): True,
            ("parser:unrecognized-schedule-fa-row:evidence:zip:x", "Schedule FA"): True,
            ("parser:conflicting-a2-field:evidence:zip:x", "Schedule FA"): True,
            ("parser:indmoney-schedule-fa-period-mismatch:evidence:zip:x", "Schedule FA"): True,
            ("parser:unrecognized-indmoney-row:evidence:zip:x", "Capital Gains"): False,
            ("parser:malformed-data-row:evidence:zip:x", "Capital Gains"): False,
            ("event:event:foreign-asset-lot:x:security_id", "schedule-fa-a3"): False,
            ("event:event:foreign-asset-lot:x:quantity", "schedule-fa-a3"): True,
            ("parser:parser-failure:evidence:csv:x", "Intake"): True,
            ("parser:unsupported-readable-pdf:evidence:pdf:x", "Intake"): True,
            ("schedule-fa:record:peak_value", "Schedule FA"): True,
            ("parser:trade-exit-date-missing:evidence:zip:x", "Capital Gains"): False,
            ("parser:indmoney-trading-not-normalized:evidence:zip:x", "Business Income"): False,
            ("parser:bank-institution-identity-missing:evidence:csv:x", "Other Sources"): False,
            ("event:event:salary:x:gross_amount", "salary"): False,
        }
        for (blocker_id, section), expected in cases.items():
            with self.subTest(blocker_id=blocker_id):
                self.assertIs(
                    module.blocks_schedule({"blocker_id": blocker_id, "section": section}),
                    expected,
                )

    def test_registry_exposes_schedule_fa_only(self):
        self.assertEqual(sorted(REGISTRY), ["fa"])
        with self.assertRaisesRegex(ValueError, "Unknown schedule"):
            get_module("os")


class ScheduleFaCliTests(unittest.TestCase):
    def test_unrelated_blocker_is_out_of_scope_but_unreadable_evidence_blocks(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.add("bank.csv", b"Date,Description,Credit,Debit\n2025-06-30,Interest credit,12,\n")
        run.normalize()
        code, summary, report, _ = run.schedule(
            "--policies", str(POLICIES), "--account-facts", str(ACCOUNT_FACTS)
        )
        self.assertEqual((code, summary["status"]), (0, "complete"))
        self.assertEqual(report["out_of_scope"]["upstream_blockers"], 1)

        blocked = _Workspace(self)
        blocked.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        blocked.add("statement.pdf", b"%PDF-1.4 unreadable")
        blocked.normalize()
        code, summary, report, _ = blocked.schedule(
            "--policies", str(POLICIES), "--account-facts", str(ACCOUNT_FACTS)
        )
        self.assertEqual((code, summary["status"]), (3, "blocked"))
        self.assertEqual(
            [(item["origin"], item["blocker_id"].split(":")[0]) for item in report["blockers"]],
            [("upstream", "access")],
        )
        build_dir = blocked.workspace / summary["output_dir"]
        self.assertEqual(
            sorted(path.name for path in build_dir.iterdir()),
            ["build-manifest.json", "report.json"],
        )

    def test_no_foreign_asset_evidence_is_a_named_blocker_not_an_empty_schedule(self):
        run = _Workspace(self)
        run.add("bank.csv", b"Date,Description,Credit,Debit\n")
        run.normalize()
        code, _, report, _ = run.schedule("--policies", str(POLICIES))
        self.assertEqual(code, 3)
        self.assertEqual(
            [(item["blocker_id"], item["resolution_kind"]) for item in report["blockers"]],
            [("schedule-fa:%s" % NO_EVIDENCE_CODE, "new-source-evidence")],
        )

    def test_invalid_typed_input_fails_before_any_build(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        valid = json.loads(ACCOUNT_FACTS.read_text())
        unreviewed = json.loads(json.dumps(valid))
        del unreviewed["accounts"][0]["reviewed_by"]
        duplicated = json.loads(json.dumps(valid))
        duplicated["accounts"].append(dict(valid["accounts"][0], opened_on="2022-01-01"))
        for label, payload, message in (
            ("unreviewed", unreviewed, "reviewed_by"),
            ("duplicate", duplicated, "Duplicate Schedule FA account fact at accounts/1"),
        ):
            with self.subTest(label):
                path = run.workspace / ("%s.json" % label)
                path.write_text(json.dumps(payload))
                code, summary, _, stderr = run.schedule(
                    "--policies", str(POLICIES), "--account-facts", str(path)
                )
                self.assertEqual(code, 2)
                self.assertIsNone(summary)
                self.assertIn(message, stderr)
        self.assertFalse(
            any(run.workspace.glob("ay-2026-27/runs/*/schedules/fa/builds/*/report.json"))
        )

    def test_malformed_blocker_entry_fails_closed(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        run_root = next(run.workspace.glob("ay-2026-27/runs/run-*"))
        (run_root / "event-blockers.json").write_text('{"blockers":[{}]}')
        code, summary, _, stderr = run.schedule(
            "--policies", str(POLICIES), "--account-facts", str(ACCOUNT_FACTS)
        )
        self.assertEqual((code, summary), (2, None))
        self.assertIn("malformed entry at blockers/0", stderr)

    def test_run_id_pins_the_confirmed_evidence_run(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        first_run = next(run.workspace.glob("ay-2026-27/runs/run-*")).name
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        Path(other.name, "bank.csv").write_bytes(b"Date,Description,Credit,Debit\n")
        for argv in (["intake"] + run.common + [other.name], ["normalize"] + run.common):
            self.assertEqual(_run(argv)[0], 0)
        args = ("--policies", str(POLICIES), "--account-facts", str(ACCOUNT_FACTS))
        active_code, active, _, _ = run.schedule(*args)
        pinned_code, pinned, report, _ = run.schedule("--run-id", first_run, *args)
        self.assertNotEqual(active["run_id"], first_run)
        self.assertEqual(active_code, 3)
        self.assertEqual((pinned_code, pinned["run_id"]), (0, first_run))
        self.assertTrue(pinned["review_required"])
        bad_code, _, _, stderr = run.schedule("--run-id", "run-missing", *args)
        self.assertEqual(bad_code, 2)
        self.assertIn("--run-id", stderr)

    def test_malformed_policy_and_unknown_keys_are_reported_without_input_text(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        policy = run.workspace / "broken-policy.yaml"
        policy.write_text("decisions: [unclosed\n")
        code, _, _, stderr = run.schedule("--policies", str(policy))
        self.assertEqual(code, 2)
        self.assertIn("Policy YAML is malformed (line", stderr)
        self.assertNotIn(str(run.workspace), stderr)
        payload = json.loads(ACCOUNT_FACTS.read_text())
        payload["accounts"][0]["PRIVATE-ID-9876"] = "x"
        facts = run.workspace / "extra-key.json"
        facts.write_text(json.dumps(payload))
        code, _, _, stderr = run.schedule(
            "--policies", str(POLICIES), "--account-facts", str(facts)
        )
        self.assertEqual(code, 2)
        self.assertNotIn("PRIVATE-ID-9876", stderr)

    def test_missing_normalization_metadata_fails_closed(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        run_root = next(run.workspace.glob("ay-2026-27/runs/run-*"))
        (run_root / "event-blockers.json").unlink()
        code, summary, _, stderr = run.schedule(
            "--policies", str(POLICIES), "--account-facts", str(ACCOUNT_FACTS)
        )
        self.assertEqual((code, summary), (2, None))
        self.assertIn("event-blockers.json is missing", stderr)

    def test_files_left_in_the_run_directory_are_never_reused(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        run_root = next(run.workspace.glob("ay-2026-27/runs/run-*"))
        (run_root / "policies.yaml").write_bytes(POLICIES.read_bytes())
        (run_root / "schedule-fa-account-facts.json").write_bytes(ACCOUNT_FACTS.read_bytes())
        code, _, report, _ = run.schedule()
        self.assertEqual(code, 3)
        self.assertEqual(report["policy_source"], "template")
        self.assertEqual(report["typed_inputs"]["account-facts"]["source"], "absent")
        self.assertFalse(report["calculation_attempted"])

    def test_in_scope_upstream_warning_blocks_schedule_fa(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.add("custody-statement.txt", b"Foreign custody statement\n")
        run.normalize()
        code, _, report, _ = run.schedule(
            "--policies", str(POLICIES), "--account-facts", str(ACCOUNT_FACTS)
        )
        self.assertEqual(code, 3)
        upstream = [item for item in report["blockers"] if item["origin"] == "upstream"]
        self.assertEqual(
            [(item["severity"], item["upstream_severity"]) for item in upstream],
            [("blocking", "warning")],
        )

    def test_invalid_typed_input_value_is_not_echoed(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        payload = json.loads(ACCOUNT_FACTS.read_text())
        payload["accounts"][0]["opened_on"] = "SECRET-1234-NOT-A-DATE"
        path = run.workspace / "bad-date.json"
        path.write_text(json.dumps(payload))
        code, _, _, stderr = run.schedule(
            "--policies", str(POLICIES), "--account-facts", str(path)
        )
        self.assertEqual(code, 2)
        self.assertIn("accounts/0/opened_on", stderr)
        self.assertNotIn("SECRET-1234", stderr)

    def test_failed_publish_leaves_no_build_and_no_active_pointer(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        with mock.patch("itr_engine.run.os.rename", side_effect=OSError("disk full")):
            code, summary, _, _ = run.schedule(
                "--policies", str(POLICIES), "--account-facts", str(ACCOUNT_FACTS)
            )
        self.assertEqual((code, summary), (2, None))
        schedule_root = next(run.workspace.glob("ay-2026-27/runs/run-*")) / "schedules" / "fa"
        self.assertFalse((schedule_root / "active-build.json").exists())
        self.assertEqual(list((schedule_root / "builds").iterdir()), [])

    def test_rerun_is_byte_identical_and_stdout_has_no_values_or_paths(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        args = ("--policies", str(POLICIES), "--account-facts", str(ACCOUNT_FACTS))
        first_code, first, _, _ = run.schedule(*args)
        build_dir = run.workspace / first["output_dir"]
        before = {path.name: path.read_bytes() for path in build_dir.iterdir()}
        second_code, second, _, _ = run.schedule(*args)
        after = {path.name: path.read_bytes() for path in build_dir.iterdir()}

        self.assertEqual((first_code, second_code), (0, 0))
        self.assertEqual(first, second)
        self.assertEqual(before, after)
        stdout = json.dumps(first)
        for forbidden in ("250000", "Example Custodian", str(run.evidence), str(run.workspace)):
            self.assertNotIn(forbidden, stdout)


class ScheduleFaExampleTests(unittest.TestCase):
    """End-to-end: committed synthetic inputs -> real CLI -> committed expected outputs."""

    def test_sample_evidence_is_reproducible_from_generator(self):
        generator = _load_example_module("generate_samples")
        for path, content in generator.sample_files().items():
            with self.subTest(path=path.name):
                self.assertEqual(path.read_bytes(), content)

    def test_every_scenario_matches_expected_outputs(self):
        runner = _load_example_module("run_examples")
        scenarios = runner.scenario_dirs()
        self.assertEqual(
            [path.name for path in scenarios],
            [
                "fidelity-and-indmoney",
                "fidelity-typed-a2-below-holdings",
                "fidelity-valuation-inputs-missing",
                "indmoney-only",
                "unapproved-policies",
            ],
        )
        for scenario_dir in scenarios:
            with self.subTest(scenario=scenario_dir.name), tempfile.TemporaryDirectory() as tmp:
                result = runner.run_scenario(scenario_dir, Path(tmp))
                self.assertEqual(result["exit_code"], result["expected_exit"])
                self.assertEqual(
                    runner.produced_files(result["build_dir"]),
                    runner.expected_files(scenario_dir),
                )

    def test_indmoney_values_and_account_facts_trace_to_the_source_sheet(self):
        expected = EXAMPLES / "scenarios" / "indmoney-only" / "expected"
        snapshot = json.loads((expected / "schedule-fa.json").read_text())
        validate_against_schema(snapshot, "schedule-fa.schema.json", "expected schedule-fa.json")
        self.assertEqual(
            [
                (row["account_id"], row["status"], row["opened_on"], row["nature_of_amount"],
                 row["peak_balance"], row["closing_balance"], row["gross_amount_paid_credited"])
                for row in snapshot["a2_rows"]
            ],
            [("indmoney", "BENEFICIAL_OWNER", "2024-04-16", "I", "250000", "180000", "1500")],
        )
        self.assertEqual(
            sorted(
                (row["entity_id"], row["nature_of_interest"], row["acquisition_date"],
                 row["initial_value"], row["peak_value"], row["closing_value"],
                 row["gross_income"], row["sale_proceeds"])
                for row in snapshot["a3_rows"]
            ),
            [
                ("Example Bond ETF", "Listed ETF units", "2025-02-10", "50000", "62000", "0",
                 "300", "61000"),
                ("Example Global Equity ETF", "Listed ETF units", "2024-05-15", "100000",
                 "145000", "130000", "2000", "0"),
            ],
        )
        provenance = json.loads((expected / "schedule-fa-provenance.json").read_text())
        self.assertEqual(
            [item["locator"] for item in provenance["a2_rows"]["indmoney"]["source_fields"]],
            ["sheet:Schedule FA,row:12"],
        )
        self.assertEqual(
            sorted(item["locator"] for items in provenance["a3_rows"].values() for item in items),
            ["sheet:Schedule FA,row:17", "sheet:Schedule FA,row:18"],
        )

    def test_fidelity_lots_are_valued_from_evidence_and_compared_with_filed(self):
        expected = EXAMPLES / "scenarios" / "fidelity-and-indmoney" / "expected"
        snapshot = json.loads((expected / "schedule-fa.json").read_text())
        fidelity = sorted(
            (row for row in snapshot["a3_rows"] if row["account_id"] == "fidelity"),
            key=lambda row: row["acquisition_date"],
        )
        # The lot acquired after 31 December is outside the schedule.
        self.assertEqual([row["acquisition_date"] for row in fidelity], ["2023-03-15", "2025-09-15"])
        # Independent check: initial value = cost basis x reviewed manual FX rate (82.10).
        self.assertEqual(fidelity[0]["initial_value"], "82100")
        report = json.loads((expected / "report.json").read_text())
        self.assertEqual(
            report["filed_comparison"],
            {
                "a2_accounts_equal": 1, "a2_ambiguous_pairs": 0, "a2_engine_accounts": 2,
                "a2_filed_accounts": 2, "a3_engine_rows": 4, "a3_entity_names_matched": 4,
                "a3_filed_rows": 4, "a3_matched_rows": 4, "scoped_fields_equal": False,
                "status": "compared",
            },
        )
        comparison = json.loads((expected / "filed-comparison.json").read_text())
        fidelity_a2 = next(item for item in comparison["a2"]["accounts"] if item["account_id"] == "fidelity")
        self.assertEqual(
            {name: field["equal"] for name, field in fidelity_a2["fields"].items()},
            {"closing_balance": True, "gross_amount_paid_credited": True, "peak_balance": False, "status": True},
        )

    def test_blocked_examples_name_their_blockers(self):
        scenarios = EXAMPLES / "scenarios"

        def blockers(name):
            report = json.loads((scenarios / name / "expected" / "report.json").read_text())
            return report, sorted(
                (item["origin"], item["resolution_kind"], item["blocker_id"].split(":")[1])
                for item in report["blockers"]
            )

        _, found = blockers("fidelity-valuation-inputs-missing")
        self.assertEqual(
            found, [("schedule", "new-source-evidence", "schedule-fa-valuation-inputs-missing")]
        )
        _, found = blockers("fidelity-typed-a2-below-holdings")
        self.assertEqual(
            found,
            [
                ("schedule", "human-decision", "schedule-fa-a2-below-holdings"),
                ("schedule", "human-decision", "schedule-fa-a2-below-holdings"),
            ],
        )
        report, found = blockers("unapproved-policies")
        self.assertFalse(report["calculation_attempted"])
        self.assertEqual(report["policy_source"], "template")
        self.assertEqual(
            found,
            [("policy", "policy-approval", "fa-a3-mapping"),
             ("policy", "policy-approval", "fa-peak-policy")],
        )


class ScheduleFaIngestionTests(unittest.TestCase):
    """Engine fixes surfaced by the real vendor layout, exercised through the CLI."""

    def _sheet(self, rows):
        from openpyxl import Workbook

        workbook = Workbook()
        workbook.remove(workbook.active)
        sheet = workbook.create_sheet("Schedule FA")
        for row in rows:
            sheet.append(row)
        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    def _a3_rows(self):
        return [
            ["A3 Details of Foreign Equity and Debt Interest"],
            [],
            ["Country Name", "Country Code", "Name of the entity", "Nature of entity",
             "Date of acquiring interest", "Initial value of investment", "Peak value of investment",
             "Closing Balance", "Total gross amount paid/credited to the holding during the period",
             "Total gross proceeds from sale or redemption of investment during the period"],
            ["United States of America", "2", "Example Fund", "ETF", "2024-05-15", 10, 20, 15, 1, 0],
        ]

    def _report(self, workbook_bytes, *extra):
        run = _Workspace(self)
        run.add("indmoney.xlsx", workbook_bytes)
        run.normalize()
        return run.schedule("--policies", str(POLICIES), "--account-facts", str(ACCOUNT_FACTS), *extra)

    def test_schedule_fa_as_on_date_must_be_31_december(self):
        for label, rows, code in (
            ("missing", self._a3_rows(), "indmoney-schedule-fa-as-on-missing"),
            ("short", [["Report as on date", "30th June, 2025"]] + self._a3_rows(),
             "indmoney-schedule-fa-period-mismatch"),
        ):
            with self.subTest(label):
                exit_code, _, report, _ = self._report(self._sheet(rows))
                self.assertEqual(exit_code, 3)
                self.assertIn(code, [item["blocker_id"].split(":")[1] for item in report["blockers"]])

    def test_unrecognized_row_in_a_long_schedule_fa_sheet_blocks(self):
        rows = [["Report as on date", "31st December, 2025"]] + self._a3_rows()
        rows += [[]] * 8 + [["Some unsupported table", "x", "y"], ["Example", 1, 2]]
        exit_code, _, report, _ = self._report(self._sheet(rows))
        self.assertEqual(exit_code, 3)
        self.assertIn(
            "unrecognized-schedule-fa-row",
            [item["blocker_id"].split(":")[1] for item in report["blockers"]],
        )

    def test_two_columns_resolving_to_one_field_block(self):
        rows = [
            ["Report as on date", "31st December, 2025"],
            ["A2"],
            [],
            ["Country Name", "Country Code", "Name of financial institution", "Peak balance",
             "Closing balance", "Gross income", "Gross amount paid credited"],
            ["United States of America", "2", "Example", 10, 5, 1, 2],
        ]
        exit_code, _, report, _ = self._report(self._sheet(rows))
        self.assertEqual(exit_code, 3)
        self.assertIn(
            "conflicting-schedule-fa-header",
            [item["blocker_id"].split(":")[1] for item in report["blockers"]],
        )

    def test_conflicting_repeated_a2_field_blocks(self):
        rows = [
            ["Report as on date", "31st December, 2025"],
            ["A2"],
            ["Country code", "2"],
            ["Peak balance", 100],
            ["Peak balance", 120],
        ]
        exit_code, _, report, _ = self._report(self._sheet(rows))
        self.assertEqual(exit_code, 3)
        self.assertIn(
            "conflicting-a2-field", [item["blocker_id"].split(":")[1] for item in report["blockers"]]
        )

    def test_identical_broker_lots_stay_distinct(self):
        run = _Workspace(self)
        run.add(
            "lots.csv",
            b"Date acquired,Quantity,Cost basis,Cost basis/share,Value,Gain/loss,"
            b"Sale availability date\nMAR-15-2023,1,100.00,100.00,120.00,20.00,-\n"
            b"MAR-15-2023,1,100.00,100.00,120.00,20.00,-\n",
        )
        run.normalize()
        _, _, report, _ = run.schedule("--policies", str(POLICIES))
        self.assertEqual(report["summary"]["foreign_asset_lot_count"], 2)


class ScheduleFaLotAccountTests(unittest.TestCase):
    """Lot-account safeguards, run end to end on the synthetic Fidelity sample."""

    def setUp(self):
        self.generator = _load_example_module("generate_samples")

    def _build(self, facts=None, valuation=None, extra_files=(), filed=None, lots=None):
        run = _Workspace(self)
        run.add("lots.csv", lots if lots is not None else SAMPLE_LOTS.read_bytes())
        for name, content in extra_files:
            run.add(name, content)
        run.normalize()
        facts_path = run.workspace / "facts.json"
        facts_path.write_text(json.dumps(facts or self.generator.account_facts()[0]))
        valuation_path = run.workspace / "valuation.json"
        valuation_path.write_text(json.dumps(valuation or self.generator.valuation_inputs()))
        args = ["--policies", str(POLICIES), "--account-facts", str(facts_path),
                "--valuation-inputs", str(valuation_path)]
        if filed is not None:
            filed_path = run.workspace / "filed.json"
            filed_path.write_text(json.dumps(filed))
            args += ["--compare-filed", str(filed_path)]
        return run.schedule(*args)

    def _codes(self, report):
        return sorted(item["blocker_id"].split(":")[1] for item in report["blockers"])

    def test_sample_lot_account_completes(self):
        exit_code, _, report, _ = self._build()
        self.assertEqual((exit_code, report["summary"]["valued_lot_count"]), (0, 2))

    def test_closed_lot_export_blocks_even_without_proceeds(self):
        closed = (b"Date acquired,Date sold,Quantity,Cost basis,Proceeds\n"
                  b"2024-01-02,2025-02-03,1,20,\n")
        exit_code, _, report, _ = self._build(extra_files=[("closed.csv", closed)])
        self.assertEqual(exit_code, 3)
        self.assertIn("schedule-fa-closed-lots-unsupported", self._codes(report))

    def test_a_second_unbound_export_blocks_instead_of_doubling_rows(self):
        exit_code, _, report, _ = self._build(extra_files=[("copy.csv", SAMPLE_LOTS.read_bytes() + b"\n")])
        self.assertEqual(exit_code, 3)
        self.assertIn("schedule-fa-lot-export-unbound", self._codes(report))

    def test_year_end_quantity_must_reconcile(self):
        facts = self.generator.account_facts()[0]
        facts["accounts"][1]["lots"]["year_end_quantity"] = "15"
        exit_code, _, report, _ = self._build(facts=facts)
        self.assertEqual(exit_code, 3)
        self.assertIn("schedule-fa-lot-year-end-quantity-mismatch", self._codes(report))

    def test_market_data_currency_must_match_the_lots(self):
        valuation = self.generator.valuation_inputs()
        valuation["fx"]["currency"] = "EUR"
        valuation["securities"][0]["currency"] = "EUR"
        exit_code, _, report, _ = self._build(valuation=valuation)
        self.assertEqual(exit_code, 3)
        self.assertIn("schedule-fa-security-market-data-mismatch", self._codes(report))

    def test_declared_lot_account_without_its_export_blocks(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        facts = run.workspace / "facts.json"
        facts.write_text(json.dumps(self.generator.account_facts()[0]))
        exit_code, _, report, _ = run.schedule(
            "--policies", str(POLICIES), "--account-facts", str(facts),
            "--valuation-inputs", str(VALUATION),
        )
        self.assertEqual(exit_code, 3)
        self.assertIn("schedule-fa-lot-export-unbound", self._codes(report))

    def test_prior_year_dividends_do_not_mean_zero_this_year(self):
        valuation = self.generator.valuation_inputs()
        valuation["securities"][0]["dividends"] = [
            {"ex_date": "2024-11-20", "pay_date": "2024-12-11", "per_share": "0.5"}
        ]
        exit_code, _, report, _ = self._build(valuation=valuation)
        self.assertEqual(exit_code, 3)
        self.assertIn("schedule-fa-dividends-undeclared", self._codes(report))

    def test_empty_dividend_list_needs_a_declaration(self):
        valuation = self.generator.valuation_inputs()
        valuation["securities"][0]["dividends"] = []
        exit_code, _, report, _ = self._build(valuation=valuation)
        self.assertEqual(exit_code, 3)
        self.assertIn("schedule-fa-dividends-undeclared", self._codes(report))

    def test_comparison_is_row_linked_and_rejects_malformed_rows(self):
        filed = json.loads((SYNTHETIC / "filed-itr2-sample.json").read_text())
        rows = filed["ITR"]["ITR2"]["ScheduleFA"]["DtlsForeignEquityDebtInterest"]
        fidelity = [row for row in rows if row["NatureOfEntity"] == "Listed equity shares"]
        etf = [row for row in rows if row["NatureOfEntity"] == "Listed ETF units"]
        fidelity[0]["NatureOfEntity"], etf[0]["NatureOfEntity"] = etf[0]["NatureOfEntity"], fidelity[0]["NatureOfEntity"]
        run_args = dict(extra_files=[("indmoney.xlsx", SAMPLE_XLSX.read_bytes())])
        _, summary, _, _ = self._build(filed=filed, **run_args)
        self.assertEqual(summary["filed_comparison"]["a3_matched_rows"], 2)
        rows.append({})
        exit_code, summary, _, stderr = self._build(filed=filed, **run_args)
        self.assertEqual((exit_code, summary), (2, None))
        self.assertIn("lacks required fields", stderr)

    def test_renormalize_with_a_different_ledger_fails_before_writing(self):
        import sqlite3

        run = _Workspace(self)
        run.add("lots.csv", SAMPLE_LOTS.read_bytes())
        run.normalize()
        run_root = next(run.workspace.glob("ay-2026-27/runs/run-*"))
        (run_root / "ledger-canonical.json").write_text('{"events":[]}')
        with sqlite3.connect(str(run_root / "ledger.sqlite3")) as connection:
            connection.execute("DELETE FROM economic_events")
        code, _, stderr = _run(["normalize"] + run.common)
        self.assertEqual(code, 2)
        self.assertIn("run intake again", stderr)
        with sqlite3.connect(str(run_root / "ledger.sqlite3")) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM economic_events").fetchone()[0], 0)

    def test_runs_from_a_different_engine_release_are_refused(self):
        run = _Workspace(self)
        run.add("indmoney.xlsx", SAMPLE_XLSX.read_bytes())
        run.normalize()
        manifest_path = next(run.workspace.glob("ay-2026-27/runs/run-*")) / "run-manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["engine_version"] = "0.0.0+older"
        manifest_path.write_text(json.dumps(manifest))
        exit_code, summary, _, stderr = run.schedule("--policies", str(POLICIES))
        self.assertEqual((exit_code, summary), (2, None))
        self.assertIn("different engine release", stderr)


if __name__ == "__main__":
    unittest.main()
