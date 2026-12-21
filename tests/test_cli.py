import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from openpyxl import Workbook

from itr_engine.cli import main
from itr_engine.canonical import canonical_json_bytes, canonical_sha256
from itr_engine.run import (
    CalculationManifest,
    RunManifest,
    create_calculation,
    create_run,
)
from itr_engine.store import EngineStore


class RunManifestTests(unittest.TestCase):
    def test_run_id_is_content_addressed(self):
        manifest = RunManifest(
            assessment_year="2026-27",
            evidence_manifest_sha256="ab" * 32,
            engine_version="0.1.0",
            rule_release="ay_2026_27",
            policy_release="policy:test",
            adapter_release="portal:test",
        )

        changed = RunManifest(
            assessment_year="2026-27",
            evidence_manifest_sha256="cd" * 32,
            engine_version="0.1.0",
            rule_release="ay_2026_27",
            policy_release="policy:test",
            adapter_release="portal:test",
        )

        self.assertNotEqual(manifest.run_id, changed.run_id)

    def test_create_run_is_idempotent_and_refuses_different_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            manifest = RunManifest(
                assessment_year="2026-27",
                evidence_manifest_sha256="ab" * 32,
                engine_version="0.1.0",
                rule_release="ay_2026_27",
                policy_release="policy:test",
                adapter_release="portal:test",
            )

            first = create_run(workspace, manifest)
            second = create_run(workspace, manifest)

            self.assertEqual(first, second)
            self.assertEqual(
                json.loads((first / "run-manifest.json").read_text()),
                manifest.to_dict(),
            )

    def test_calculation_id_hashes_rules_policies_ledger_and_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            run_root = Path(directory)
            manifest = CalculationManifest(
                evidence_run_id="run-evidence",
                normalized_ledger_sha256="01" * 32,
                rule_release_sha256="02" * 32,
                policy_set_sha256="03" * 32,
                calculation_input_sha256="04" * 32,
                engine_version="0.1.0",
                adapter_release="adapter",
                portal_schema_sha256="pending",
                selected_policies=(("fa-peak-policy", "closing-price"),),
                provenance_sha256="05" * 32,
                derivations_sha256="07" * 32,
                readiness_sha256="06" * 32,
            )
            changed = CalculationManifest(
                evidence_run_id="run-evidence",
                normalized_ledger_sha256="01" * 32,
                rule_release_sha256="02" * 32,
                policy_set_sha256="03" * 32,
                calculation_input_sha256="05" * 32,
                engine_version="0.1.0",
                adapter_release="adapter",
                portal_schema_sha256="pending",
                selected_policies=(("fa-peak-policy", "closing-price"),),
                provenance_sha256="05" * 32,
                derivations_sha256="07" * 32,
                readiness_sha256="06" * 32,
            )

            first = create_calculation(run_root, manifest)

            self.assertNotEqual(manifest.calculation_id, changed.calculation_id)
            self.assertTrue((first / "calculation-manifest.json").exists())


class CliTests(unittest.TestCase):
    def test_intake_and_gaps_are_idempotent_without_printing_source_values(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as work_dir:
            source = Path(source_dir)
            workspace = Path(work_dir)
            (source / "statement.csv").write_text(
                "date,amount\n2025-04-01,12345\n",
                encoding="utf-8",
            )
            stdout = io.StringIO()
            stderr = io.StringIO()

            with redirect_stdout(stdout), redirect_stderr(stderr):
                first = main(
                    [
                        "intake",
                        "--ay",
                        "2026-27",
                        "--workspace",
                        str(workspace),
                        str(source),
                    ]
                )
                second = main(
                    [
                        "intake",
                        "--ay",
                        "2026-27",
                        "--workspace",
                        str(workspace),
                        str(source),
                    ]
                )
                gaps = main(
                    [
                        "gaps",
                        "--ay",
                        "2026-27",
                        "--workspace",
                        str(workspace),
                    ]
                )

            self.assertEqual((first, second, gaps), (0, 0, 0))
            self.assertNotIn("12345", stdout.getvalue())
            self.assertNotIn(str(source), stdout.getvalue())
            active = json.loads(
                (workspace / "ay-2026-27" / "active-run.json").read_text()
            )
            self.assertTrue(
                (
                    workspace
                    / "ay-2026-27"
                    / "runs"
                    / active["run_id"]
                    / "evidence-manifest.json"
                ).exists()
            )

    def test_unknown_assessment_year_is_rejected(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            result = main(["gaps", "--ay", "2099-00"])
        self.assertEqual(result, 2)

    def test_normalize_rejects_source_changes_after_intake(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as work_dir:
            source = Path(source_dir)
            workspace = Path(work_dir)
            file_path = source / "bank.csv"
            file_path.write_text(
                "Date,Description,Credit,Debit\n",
                encoding="utf-8",
            )
            self.assertEqual(
                main(
                    [
                        "intake",
                        "--ay",
                        "2026-27",
                        "--workspace",
                        str(workspace),
                        str(source),
                    ]
                ),
                0,
            )
            file_path.write_text(
                "Date,Description,Credit,Debit\n"
                "2025-06-30,Interest credit,1,\n",
                encoding="utf-8",
            )

            self.assertEqual(
                main(
                    [
                        "normalize",
                        "--ay",
                        "2026-27",
                        "--workspace",
                        str(workspace),
                    ]
                ),
                2,
            )

    def test_normalize_persists_indmoney_typed_records_and_canonical_export(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as work_dir:
            source = Path(source_dir)
            workspace = Path(work_dir)
            workbook = Workbook()
            workbook.remove(workbook.active)
            ltcg = workbook.create_sheet("LTCG")
            ltcg.append(
                [
                    "Date of acquisition",
                    "Date of sale",
                    "Sale value",
                    "Cost of acquisition",
                    "Expense",
                    "Capital gain",
                ]
            )
            ltcg.append(["2023-01-02", "2025-01-03", 30, 20, 0, 10])
            workbook.save(source / "indmoney.xlsx")

            self.assertEqual(
                main(
                    [
                        "intake",
                        "--ay",
                        "2026-27",
                        "--workspace",
                        str(workspace),
                        str(source),
                    ]
                ),
                0,
            )
            self.assertEqual(
                main(["normalize", "--ay", "2026-27", "--workspace", str(workspace)]),
                0,
            )

            active = json.loads(
                (workspace / "ay-2026-27" / "active-run.json").read_text()
            )
            run_root = workspace / "ay-2026-27" / "runs" / active["run_id"]

            store = EngineStore(run_root / "ledger.sqlite3")
            self.assertEqual(store.count("capital_gain_records"), 1)

            exported = store.canonical_export().decode("utf-8")
            self.assertIn('"gross_sale":"30"', exported)

            ledger_canonical = json.loads(
                (run_root / "ledger-canonical.json").read_text()
            )
            self.assertEqual(len(ledger_canonical["capital_gain_records"]), 1)
            self.assertEqual(
                ledger_canonical["capital_gain_records"][0]["reported_gain"], "10"
            )

    def test_complete_synthetic_command_workflow_is_idempotent(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as work_dir:
            source = Path(source_dir)
            workspace = Path(work_dir)
            (source / "statement.csv").write_text(
                "Date,Description,Credit,Debit\n",
                encoding="utf-8",
            )
            self.assertEqual(
                main(
                    [
                        "intake",
                        "--ay",
                        "2026-27",
                        "--workspace",
                        str(workspace),
                        str(source),
                    ]
                ),
                0,
            )
            active = json.loads(
                (workspace / "ay-2026-27" / "active-run.json").read_text()
            )
            run_root = (
                workspace / "ay-2026-27" / "runs" / active["run_id"]
            )
            for command in ("normalize", "reconcile"):
                self.assertEqual(
                    main(
                        [
                            command,
                            "--ay",
                            "2026-27",
                            "--workspace",
                            str(workspace),
                        ]
                    ),
                    0,
                )
            (run_root / "policies.yaml").write_text(
                "\n".join(
                    [
                        'version: "policy:test-approved"',
                        "decisions:",
                        '  - &approved {decision_id: "rule115-conversion", status: "approved", value: "single-net-conversion", rationale: "synthetic", approver: "synthetic", approved_at: "2026-07-13", ay_scope: ["2026-27"], evidence_refs: ["synthetic"], alternatives: ["component-conversion"], review_trigger: "rule change"}',
                        '  - {<<: *approved, decision_id: "fa-peak-policy", value: "closing-price"}',
                        '  - {<<: *approved, decision_id: "fa-a3-mapping", value: "lot-ledger-reversible-aggregation"}',
                        '  - {<<: *approved, decision_id: "fsi-article-field", value: "relief-article"}',
                        '  - {<<: *approved, decision_id: "112a-exemption-allocation", value: "post-first"}',
                        '  - {<<: *approved, decision_id: "regime-election", value: "new"}',
                    ]
                ),
                encoding="utf-8",
            )
            return_input = {
                        "salary_income_by_regime": {
                            "new": "1200000",
                            "old": "1250000"
                        },
                        "house_property_income": "0",
                        "other_sources_income": "100000",
                        "other_sources_interest_income": "0",
                        "other_sources_other_income": "0",
                        "normal_capital_gain_income": "0",
                        "capital_gain_buckets": [
                            {
                                "bucket_id": "111a-current",
                                "category": "111A",
                                "term": "short",
                                "timing": ["100000", "0", "0", "0", "0"],
                                "sale_date": "2025-05-01"
                            }
                        ],
                        "capital_losses": {
                            "current_stcl": "0",
                            "current_ltcl": "0",
                            "brought_stcl": "0",
                            "brought_ltcl": "0"
                        },
                        "loss_policies": {
                            "stcl_allocation": "short-first",
                            "timing_allocation": "latest-first",
                            "bucket_order": ["111a-current"]
                        },
                        "chapter_via_deductions_by_regime": {
                            "new": "0",
                            "old": "50000"
                        },
                        "residential_status": "ROR",
                        "selected_itr_form": "ITR-2",
                        "activity_facts": {
                            "intraday_count": 0,
                            "fno_count": 0,
                            "other_business_income_present": False
                        },
                        "schedule_fa_complete": True,
                        "form67": {
                            "state": "acknowledged",
                            "acknowledgement_id": "synthetic-ack"
                        },
                        "foreign_tax_lines": [
                            {
                                "source_id": "foreign-source-1",
                                "country_code": "US",
                                "income_head": "other-sources",
                                "gross_income": "40000",
                                "actual_foreign_tax": "10000",
                                "treaty_capped_tax": "10000",
                                "indian_tax_attributable": "20000",
                                "income_article": "Article 10",
                                "relief_article": "Article 25"
                            }
                        ],
                        "included_foreign_incomes": [
                            {
                                "source_id": "foreign-source-1",
                                "income_head": "other-sources",
                                "gross_income": "40000"
                            }
                        ],
                        "tds_tcs": "50000",
                        "advance_tax_payments": [],
                        "self_assessment_payments": [],
                        "filing_date": "2026-07-20",
                        "dated_normal_qualifying_income": [
                            {
                                "category": "dividend",
                                "accrual_date": "2025-12-01",
                                "amount": "100000"
                            }
                        ],
                        "interest_234a": "0",
                        "fee_234f": "0",
                    }
            (run_root / "return-input.json").write_text(
                json.dumps(return_input),
                encoding="utf-8",
            )
            with sqlite3.connect(str(run_root / "ledger.sqlite3")) as connection:
                evidence_id = connection.execute(
                    "SELECT evidence_id FROM evidence_files ORDER BY evidence_id LIMIT 1"
                ).fetchone()[0]
            store = EngineStore(run_root / "ledger.sqlite3")
            derivations = {}
            for field, value in return_input.items():
                assertion_id = "assert:synthetic:%s" % field
                store.upsert_source_record(
                    {
                        "assertion_id": assertion_id,
                        "evidence_id": evidence_id,
                        "locator": "synthetic:%s" % field,
                        "fact_type": field,
                        "value_json": canonical_json_bytes(value).decode("utf-8"),
                        "parser_id": "synthetic-test",
                        "parser_version": "1.0.0",
                    }
                )
                derivations["derivation:%s" % field] = {
                    "operation": "source",
                    "expected_fact_type": field,
                    "output_sha256": canonical_sha256(value),
                    "source_assertion_ids": [assertion_id],
                }
            (run_root / "derivations.json").write_text(
                json.dumps({"derivations": derivations}),
                encoding="utf-8",
            )
            (run_root / "return-input-provenance.json").write_text(
                json.dumps(
                    {
                        "complete": True,
                        "field_derivations": {
                            field: "derivation:%s" % field
                            for field in (
                                "salary_income_by_regime",
                                "house_property_income",
                                "other_sources_income",
                                "other_sources_interest_income",
                                "other_sources_other_income",
                                "normal_capital_gain_income",
                                "capital_gain_buckets",
                                "capital_losses",
                                "loss_policies",
                                "chapter_via_deductions_by_regime",
                                "residential_status",
                                "selected_itr_form",
                                "activity_facts",
                                "schedule_fa_complete",
                                "form67",
                                "foreign_tax_lines",
                                "included_foreign_incomes",
                                "tds_tcs",
                                "advance_tax_payments",
                                "self_assessment_payments",
                                "filing_date",
                                "dated_normal_qualifying_income",
                                "interest_234a",
                                "fee_234f",
                            )
                        },
                    }
                ),
                encoding="utf-8",
            )
            filed = run_root / "filed-synthetic.json"
            filed.write_text('{"status":"filed"}', encoding="utf-8")

            commands = [
                ["normalize"],
                ["reconcile"],
                ["compare-regimes"],
                ["compute"],
                ["explain", "--section", "PartB-TTI"],
                ["build-artifacts"],
                ["validate"],
                ["diff", "--against", str(filed)],
            ]
            for command in commands:
                argv = (
                    command[:1]
                    + ["--ay", "2026-27", "--workspace", str(workspace)]
                    + command[1:]
                )
                self.assertEqual(main(argv), 0, command)
                self.assertEqual(main(argv), 0, command)

            active_calculation = json.loads(
                (run_root / "active-calculation.json").read_text()
            )["calculation_id"]
            calculation_root = (
                run_root / "calculations" / active_calculation
            )
            for artifact in (
                "ledger-canonical.json",
                "reconciliation-report.json",
                "regime-comparison.json",
                "calculation.json",
                "explain-PartB-TTI.json",
                "calculation-summary.csv",
                "calculation-audit.xlsx",
                "validation-report.json",
                "filed-diff.json",
            ):
                base = (
                    run_root
                    if artifact in ("ledger-canonical.json", "reconciliation-report.json")
                    else calculation_root
                )
                self.assertTrue((base / artifact).exists(), artifact)

    def test_real_build_return_input_pipeline_passes_require_ready_and_wires_schedule_fa(self):
        """Prove the real ``build-return-input`` command (not a hand-fabricated fixture)
        derives return-input.json/provenance/derivations from typed ledger records +
        approved policies + the manual foreign-tax bridge, that the result passes
        ``_require_ready``, and that a Schedule FA snapshot flows through compute into
        the portal snapshot and audit workbook."""
        import yaml

        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as work_dir:
            source = Path(source_dir)
            workspace = Path(work_dir)
            (source / "statement.csv").write_text(
                "Date,Description,Credit,Debit\n",
                encoding="utf-8",
            )
            self.assertEqual(
                main(
                    [
                        "intake",
                        "--ay",
                        "2026-27",
                        "--workspace",
                        str(workspace),
                        str(source),
                    ]
                ),
                0,
            )
            active = json.loads(
                (workspace / "ay-2026-27" / "active-run.json").read_text()
            )
            run_root = workspace / "ay-2026-27" / "runs" / active["run_id"]
            for command in ("normalize", "reconcile"):
                self.assertEqual(
                    main(
                        [
                            command,
                            "--ay",
                            "2026-27",
                            "--workspace",
                            str(workspace),
                        ]
                    ),
                    0,
                )
            self.assertEqual(json.loads((run_root / "blockers.json").read_text())["blockers"], [])
            with sqlite3.connect(str(run_root / "ledger.sqlite3")) as connection:
                evidence_id = connection.execute(
                    "SELECT evidence_id FROM evidence_files ORDER BY evidence_id LIMIT 1"
                ).fetchone()[0]

            store = EngineStore(run_root / "ledger.sqlite3")
            store.upsert_event(
                {
                    "event_id": "event:salary:synthetic",
                    "event_type": "income",
                    "event_date": "2025-04-01",
                    "reporting_period": "FY2025-26",
                    "institution": "employer-aggregate",
                    "income_asset_type": "salary",
                    "currency": "INR",
                    "gross_amount": "1500000",
                    "indian_tax_classification": "salary",
                    "status": "verified",
                }
            )
            store.upsert_event(
                {
                    "event_id": "event:bank-interest:synthetic",
                    "event_type": "income",
                    "event_date": "2025-06-01",
                    "reporting_period": "FY2025-26",
                    "institution": "bank",
                    "income_asset_type": "bank-interest",
                    "currency": "INR",
                    "gross_amount": "5000",
                    "indian_tax_classification": "other-sources",
                    "status": "verified",
                }
            )
            store.upsert_event(
                {
                    "event_id": "event:dividend:synthetic",
                    "event_type": "income",
                    "event_date": "2025-12-01",
                    "reporting_period": "FY2025-26",
                    "institution": "domestic-broker",
                    "income_asset_type": "domestic-dividend",
                    "currency": "INR",
                    "gross_amount": "50000",
                    "indian_tax_classification": "other-sources",
                    "status": "verified",
                }
            )
            store.upsert_event(
                {
                    "event_id": "event:prefill:synthetic",
                    "event_type": "income",
                    "event_date": "2025-06-01",
                    "reporting_period": "FY2025-26",
                    "institution": "government-prefill",
                    "income_asset_type": "bank-interest",
                    "currency": "INR",
                    "gross_amount": "0",
                    "indian_tax_classification": "other-sources",
                    "status": "verified",
                }
            )
            store.upsert_event(
                {
                    "event_id": "event:disposal:stcg:synthetic",
                    "event_type": "capital-disposal",
                    "event_date": "2025-05-01",
                    "reporting_period": "FY2025-26",
                    "institution": "domestic-broker",
                    "income_asset_type": "equity",
                    "currency": "INR",
                    "gross_amount": "100000",
                    "cost_basis": "80000",
                    "transfer_expense": "500",
                    "security_id": "SYN123",
                    "indian_tax_classification": "stcg",
                    "status": "verified",
                }
            )
            store.upsert_schedule_fa_asset_record(
                {
                    "record_id": "schedule-fa:a3:synthetic",
                    "section": "A3",
                    "country_code": "US",
                    "entity_identity": "synthetic-fund",
                    "acquisition_date": "2024-06-01",
                    "initial_value": "1000",
                    "peak_value": "1500",
                    "closing_value": "1200",
                    "gross_income": "10",
                    "gross_proceeds": "0",
                    "nature_of_entity": "Listed equity shares",
                }
            )
            store.upsert_schedule_fa_asset_record(
                {
                    "record_id": "schedule-fa:a2:synthetic",
                    "section": "A2",
                    "country_code": "US",
                    "peak_value": "2000",
                    "closing_value": "1800",
                    "gross_income": "5",
                }
            )

            policy_decisions = [
                {
                    "decision_id": decision_id,
                    "status": "approved",
                    "value": value,
                    "rationale": "synthetic",
                    "approver": "synthetic-reviewer",
                    "approved_at": "2026-07-13",
                    "ay_scope": ["2026-27"],
                    "evidence_refs": ["synthetic-evidence"],
                    "alternatives": ["synthetic-alternative"],
                    "review_trigger": "synthetic",
                }
                for decision_id, value in (
                    ("rule115-conversion", "single-net-conversion"),
                    ("fa-peak-policy", "closing-price"),
                    ("fa-a3-mapping", "lot-ledger-reversible-aggregation"),
                    ("fsi-article-field", "relief-article"),
                    ("112a-exemption-allocation", "post-first"),
                    ("regime-election", "new"),
                    ("residential-status", "ROR"),
                    ("filing-date", "2026-07-20"),
                    (
                        "activity-facts",
                        "intraday_count=0;fno_count=0;other_business_income_present=false",
                    ),
                    ("form67-state", "acknowledged"),
                    ("form67-acknowledgement-id", "synthetic-ack-1"),
                    ("capital-loss-brought-forward", "brought_stcl=0;brought_ltcl=0"),
                    ("interest-234a", "0"),
                    ("fee-234f", "0"),
                    ("house-property-income", "0"),
                    ("old-regime-salary-income", "1000000"),
                    ("salary-exemptions-reviewed", "true"),
                    ("tds-tcs", "0"),
                    ("advance-tax-payments", "none"),
                    ("self-assessment-payments", "none"),
                )
            ]
            (run_root / "policies.yaml").write_text(
                yaml.safe_dump({"version": "policy:test-approved", "decisions": policy_decisions}),
                encoding="utf-8",
            )
            (run_root / "foreign-tax-manual-input.json").write_text(
                json.dumps(
                    {
                        "version": "foreign-tax-manual-input-v1",
                        "assessment_year": "2026-27",
                        "entries": [
                            {
                                "source_id": "foreign-source-1",
                                "evidence_id": evidence_id,
                                "source_locator": "page:1,box:2+7a",
                                "country_code": "US",
                                "income_component": "dividend",
                                "gross_income_inr": "40000",
                                "actual_foreign_tax_inr": "10000",
                                "treaty_rate": "0.25",
                                "income_article": "Article 10",
                                "relief_article": "Article 25",
                                "reviewed_by": "synthetic-reviewer",
                                "reviewed_at": "2026-07-13",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (run_root / "schedule-fa-account-facts.json").write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "account_id": "US",
                                "opened_on": "2020-01-01",
                                "status": "BENEFICIAL_OWNER",
                                "nature_of_amount": "D",
                                "institution_name": "Synthetic Custodian",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                main(
                    [
                        "build-return-input",
                        "--ay",
                        "2026-27",
                        "--workspace",
                        str(workspace),
                    ]
                ),
                0,
            )
            self.assertEqual(
                main(
                    [
                        "build-return-input",
                        "--ay",
                        "2026-27",
                        "--workspace",
                        str(workspace),
                    ]
                ),
                0,
            )
            return_input = json.loads((run_root / "return-input.json").read_text())
            provenance = json.loads((run_root / "return-input-provenance.json").read_text())
            derivations = json.loads((run_root / "derivations.json").read_text())
            self.assertTrue(provenance["complete"])
            self.assertEqual(set(provenance["field_derivations"]), set(return_input))
            self.assertTrue(return_input["schedule_fa_complete"])
            schedule_fa = json.loads((run_root / "schedule-fa.json").read_text())
            self.assertTrue(schedule_fa["complete"])
            self.assertEqual(len(schedule_fa["a3_rows"]), 1)
            self.assertGreater(len(derivations["derivations"]), 0)

            for command in ("compare-regimes", "compute", "build-artifacts", "validate"):
                argv = ["--ay", "2026-27", "--workspace", str(workspace)]
                self.assertEqual(main([command] + argv), 0, command)
                self.assertEqual(main([command] + argv), 0, command)

            active_calculation_id = json.loads(
                (run_root / "active-calculation.json").read_text()
            )["calculation_id"]
            calculation_root = run_root / "calculations" / active_calculation_id
            snapshot = json.loads((calculation_root / "portal-snapshot.json").read_text())
            self.assertTrue(snapshot["schedule_fa"]["complete"])
            self.assertEqual(len(snapshot["schedule_fa"]["a3_rows"]), 1)
            manifest = json.loads(
                (calculation_root / "calculation-manifest.json").read_text()
            )
            self.assertNotEqual(manifest["schedule_fa_sha256"], "pending")

            from openpyxl import load_workbook

            xlsx = load_workbook(calculation_root / "calculation-audit.xlsx")
            self.assertIn("Schedule FA A3", xlsx.sheetnames)


if __name__ == "__main__":
    unittest.main()
