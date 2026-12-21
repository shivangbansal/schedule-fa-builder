"""Tests for deterministic artifact builders and the read-only portal adapter.

These tests are written before the implementation and encode the known filing
mistakes the engine must make hard or impossible (see
docs/mistakes-and-preventions.md and docs/learnings-*). Synthetic fixtures only.
"""

import hashlib
import io
import json
import os
import re
import unittest
import zipfile
from datetime import date
from decimal import Decimal

from itr_engine import artifacts, portal


# --------------------------------------------------------------------------- #
# Deterministic CSV / JSON artifact bytes
# --------------------------------------------------------------------------- #


class CanonicalCsvTests(unittest.TestCase):
    columns = ("event_id", "amount", "event_date", "source")

    def _records(self):
        return [
            {
                "event_id": "b",
                "amount": Decimal("1234.50"),
                "event_date": date(2025, 5, 10),
                "source": "evidence:synthetic-broker",
            },
            {
                "event_id": "a",
                "amount": Decimal("10"),
                "event_date": date(2025, 4, 1),
                "source": "evidence:synthetic-bank",
            },
        ]

    def test_csv_is_lf_utf8_with_fixed_field_order_and_row_sort(self):
        encoded = artifacts.canonical_csv_bytes(self._records(), self.columns)

        self.assertIsInstance(encoded, bytes)
        # UTF-8, LF newlines only (no CR), no trailing timestamp line.
        self.assertNotIn(b"\r", encoded)
        text = encoded.decode("utf-8")
        lines = text.split("\n")
        self.assertEqual(lines[0], "event_id,amount,event_date,source")
        # Rows are sorted deterministically, so 'a' precedes 'b'.
        self.assertEqual(
            lines[1], "a,10,2025-04-01,evidence:synthetic-bank"
        )
        self.assertEqual(
            lines[2], "b,1234.50,2025-05-10,evidence:synthetic-broker"
        )

    def test_csv_row_order_is_input_independent(self):
        records = self._records()
        shuffled = list(reversed(records))

        self.assertEqual(
            artifacts.canonical_csv_bytes(records, self.columns),
            artifacts.canonical_csv_bytes(shuffled, self.columns),
        )

    def test_csv_quotes_fields_with_separators_or_newlines(self):
        rows = [{"a": "x,y", "b": 'has "quote"'}]

        encoded = artifacts.canonical_csv_bytes(rows, ("a", "b")).decode("utf-8")

        self.assertEqual(encoded.split("\n")[1], '"x,y","has ""quote"""')

    def test_csv_rejects_float(self):
        with self.assertRaises(TypeError):
            artifacts.canonical_csv_bytes([{"a": 1.5}], ("a",))


class CanonicalJsonArtifactTests(unittest.TestCase):
    def test_json_is_minified_and_differs_from_pretty(self):
        value = {"z": Decimal("1.20"), "a": [1, None]}

        minified = artifacts.canonical_json_bytes(value)

        self.assertEqual(minified, b'{"a":[1,null],"z":"1.20"}')
        self.assertNotIn(b"\n", minified)
        self.assertNotEqual(minified, json.dumps(value, default=str, indent=2).encode())


# --------------------------------------------------------------------------- #
# Deterministic XLSX audit workbook bytes
# --------------------------------------------------------------------------- #


def _audit_spec():
    salary = artifacts.AuditSheet(
        name="Salary",
        columns=(
            artifacts.AuditColumn("field", "Field"),
            artifacts.AuditColumn("amount", "Amount"),
            artifacts.AuditColumn("source", "Source"),
            artifacts.AuditColumn("provenance", "Provenance"),
        ),
        rows=(
            {
                "field": "17(1) basic",
                "amount": Decimal("1000000"),
                "source": "evidence:form16",
                "provenance": "parser:salary@1",
            },
            {
                "field": "17(2) perquisite",
                "amount": Decimal("50000"),
                "source": "evidence:form12ba",
                "provenance": "parser:salary@1",
            },
        ),
        total_columns=("amount",),
    )
    return artifacts.AuditWorkbookSpec(
        title="AY2026-27 Audit",
        sheets=(salary,),
        metadata={"assessment_year": "2026-27", "engine_version": "0.1.0"},
    )


class AuditWorkbookTests(unittest.TestCase):
    def test_workbook_is_byte_identical_on_rerun(self):
        first = artifacts.build_audit_workbook_bytes(_audit_spec())
        second = artifacts.build_audit_workbook_bytes(_audit_spec())

        self.assertEqual(first, second)

    def test_workbook_row_order_is_input_independent(self):
        spec = _audit_spec()
        shuffled_sheet = artifacts.AuditSheet(
            name=spec.sheets[0].name,
            columns=spec.sheets[0].columns,
            rows=tuple(reversed(spec.sheets[0].rows)),
            total_columns=spec.sheets[0].total_columns,
        )
        shuffled = artifacts.AuditWorkbookSpec(
            title=spec.title, sheets=(shuffled_sheet,), metadata=spec.metadata
        )

        self.assertEqual(
            artifacts.build_audit_workbook_bytes(spec),
            artifacts.build_audit_workbook_bytes(shuffled),
        )

    def test_workbook_zip_members_have_normalized_timestamps_and_order(self):
        data = artifacts.build_audit_workbook_bytes(_audit_spec())
        archive = zipfile.ZipFile(io.BytesIO(data))

        names = archive.namelist()
        self.assertEqual(names[0], "[Content_Types].xml")
        self.assertEqual(names, sorted(names, key=artifacts._member_sort_key))
        for info in archive.infolist():
            self.assertEqual(info.date_time, artifacts.FIXED_ZIP_DATETIME)
        core = archive.read("docProps/core.xml").decode("utf-8")
        timestamps = re.findall(r"<dcterms:(?:created|modified)[^>]*>([^<]+)<", core)
        self.assertEqual(timestamps, ["1980-01-01T00:00:00Z", "1980-01-01T00:00:00Z"])

    def test_workbook_uses_arial_font_and_provenance_columns(self):
        data = artifacts.build_audit_workbook_bytes(_audit_spec())
        archive = zipfile.ZipFile(io.BytesIO(data))

        styles = archive.read("xl/styles.xml").decode("utf-8")
        self.assertIn("Arial", styles)
        # The Salary total uses a SUM formula (no formula error).
        worksheets = [
            archive.read(name).decode("utf-8")
            for name in archive.namelist()
            if name.startswith("xl/worksheets/") and name.endswith(".xml")
        ]
        self.assertTrue(any("SUM(" in sheet for sheet in worksheets))

    def test_workbook_requires_source_and_provenance_columns(self):
        with self.assertRaises(ValueError):
            artifacts.AuditSheet(
                name="Bad",
                columns=(artifacts.AuditColumn("amount", "Amount"),),
                rows=({"amount": Decimal("1")},),
            )


# --------------------------------------------------------------------------- #
# Portal schema vs business validation
# --------------------------------------------------------------------------- #


PERMISSIVE_SCHEMA = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "type": "object",
    "required": ["regime", "part_b_ti"],
    "properties": {
        "regime": {"type": "string", "enum": ["new", "old"]},
        "part_b_ti": {"type": "object"},
    },
}


def _valid_snapshot():
    return {
        "regime": "new",
        "salary": {
            "section_17_1": {
                "components": [Decimal("900000"), Decimal("100000")],
                "total": Decimal("1000000"),
            },
            "section_17_2": {
                "components": [Decimal("50000")],
                "total": Decimal("50000"),
            },
            "section_17_3": {"components": [], "total": Decimal("0")},
            "gross_salary": Decimal("1050000"),
        },
        "other_sources": {
            "dividend": {
                "components": [Decimal("6000"), Decimal("4000")],
                "total": Decimal("10000"),
                "timing_buckets": [
                    Decimal("2000"),
                    Decimal("2000"),
                    Decimal("2000"),
                    Decimal("2000"),
                    Decimal("2000"),
                ],
            },
            "interest": {"total": Decimal("5000")},
            "other": {"total": Decimal("0")},
            "total": Decimal("15000"),
        },
        "heads": {
            "salary": Decimal("1050000"),
            "house_property": Decimal("0"),
            "capital_gains": Decimal("0"),
            "other_sources": Decimal("15000"),
        },
        "part_b_ti": {
            "salary": Decimal("1050000"),
            "house_property": Decimal("0"),
            "capital_gains": Decimal("0"),
            "other_sources": Decimal("15000"),
            "gross_total_income": Decimal("1065000"),
            "deductions": Decimal("65000"),
            "total_income": Decimal("1000000"),
        },
        "schedule_amt": {"adjusted_total_income": Decimal("1000000"), "amt": Decimal("0")},
        "deemed_total_income": Decimal("0"),
        "tax_waterfall": {
            "gross_tax": Decimal("100000"),
            "rebate": Decimal("0"),
            "surcharge": Decimal("0"),
            "cess": Decimal("4000"),
            "tax_before_relief": Decimal("104000"),
            "relief": Decimal("4000"),
            "tax_after_relief": Decimal("100000"),
            "interest": Decimal("0"),
            "fee": Decimal("0"),
            "taxes_paid": Decimal("100000"),
            "net_payable": Decimal("0"),
        },
        "income_115bbe": Decimal("0"),
        "surcharge_115bbe": Decimal("0"),
        "fsi": [
            {
                "country": "US",
                "foreign_tax": Decimal("1500"),
                "indian_tax_attributable": Decimal("1000"),
                "treaty_cap": Decimal("2500"),
                "relief": Decimal("1000"),
            }
        ],
        "schedule_112a": [
            {
                "isin": "INE000A01001",
                "name": "Synthetic Fund",
                "sale_consideration": Decimal("120000"),
                "cost_of_acquisition": Decimal("100000"),
                "fair_market_value": Decimal("110000"),
            }
        ],
        "table_f": {
            "categories": [
                {
                    "name": "LTCG_112A",
                    "buckets": [
                        Decimal("4000"),
                        Decimal("4000"),
                        Decimal("4000"),
                        Decimal("4000"),
                        Decimal("4000"),
                    ],
                    "target": Decimal("20000"),
                }
            ],
            "aggregate": Decimal("20000"),
            "si_cg_total": Decimal("20000"),
        },
        "splits": [
            {
                "name": "surcharge",
                "parts": [Decimal("0"), Decimal("0")],
                "total": Decimal("0"),
            }
        ],
    }


class SchemaVsBusinessTests(unittest.TestCase):
    def test_valid_snapshot_passes_both_layers(self):
        snapshot = _valid_snapshot()

        schema_result = portal.validate_schema(snapshot, PERMISSIVE_SCHEMA)
        business_result = portal.validate_business(snapshot)

        self.assertTrue(schema_result.ok, schema_result.issues)
        self.assertTrue(business_result.ok, business_result.issues)
        self.assertEqual(schema_result.layer, "schema")
        self.assertEqual(business_result.layer, "business")

    def test_schema_valid_can_still_business_fail(self):
        # M-008: schema validity is not portal acceptance.
        snapshot = _valid_snapshot()
        snapshot["other_sources"]["dividend"]["timing_buckets"][0] = Decimal("999")

        schema_result = portal.validate_schema(snapshot, PERMISSIVE_SCHEMA)
        business_result = portal.validate_business(snapshot)

        self.assertTrue(schema_result.ok)
        self.assertFalse(business_result.ok)
        self.assertIn(
            "OS_DIVIDEND_TIMING_SUM",
            {issue.code for issue in business_result.issues},
        )

    def test_schema_layer_reports_missing_required_field(self):
        snapshot = _valid_snapshot()
        del snapshot["part_b_ti"]

        schema_result = portal.validate_schema(snapshot, PERMISSIVE_SCHEMA)

        self.assertFalse(schema_result.ok)
        self.assertTrue(schema_result.issues)

    def test_part_b_total_income_allows_section_288a_rounding(self):
        snapshot = _valid_snapshot()
        snapshot["other_sources"]["other"]["total"] = Decimal("5")
        snapshot["other_sources"]["total"] = Decimal("15005")
        snapshot["heads"]["other_sources"] = Decimal("15005")
        snapshot["part_b_ti"]["other_sources"] = Decimal("15005")
        snapshot["part_b_ti"]["gross_total_income"] = Decimal("1065005")
        snapshot["part_b_ti"]["total_income"] = Decimal("1000010")
        snapshot["schedule_amt"]["adjusted_total_income"] = Decimal("1000010")

        result = portal.validate_business(snapshot)
        codes = {issue.code for issue in result.issues}

        self.assertNotIn("PARTB_TOTAL_INCOME", codes)
        self.assertNotIn("PARTB_GTI_SUM", codes)

    def test_decimal_schema_type_matches_canonical_portal_bytes(self):
        string_schema = {
            "type": "object",
            "properties": {"amount": {"type": "string"}},
        }
        integer_schema = {
            "type": "object",
            "properties": {"amount": {"type": "integer"}},
        }

        string_result = portal.validate_schema(
            {"amount": Decimal("10")},
            string_schema,
        )
        integer_result = portal.validate_schema(
            {"amount": Decimal("10")},
            integer_schema,
        )

        self.assertTrue(string_result.ok, string_result.issues)
        self.assertFalse(integer_result.ok)


class BusinessRuleTests(unittest.TestCase):
    def _codes(self, snapshot):
        return {issue.code for issue in portal.validate_business(snapshot).issues}

    def test_salary_component_sum_enforced(self):
        # M-011: aggregate-only salary must fail.
        snapshot = _valid_snapshot()
        snapshot["salary"]["section_17_1"]["components"] = []
        self.assertIn("SALARY_COMPONENTS_MISSING", self._codes(snapshot))

    def test_salary_component_sum_mismatch(self):
        snapshot = _valid_snapshot()
        snapshot["salary"]["section_17_1"]["total"] = Decimal("999999")
        self.assertIn("SALARY_17_1_COMPONENT_SUM", self._codes(snapshot))

    def test_os_dividend_component_and_total(self):
        # M-012: components must sum to the dividend total.
        snapshot = _valid_snapshot()
        snapshot["other_sources"]["dividend"]["components"] = [Decimal("1")]
        self.assertIn("OS_DIVIDEND_COMPONENT_SUM", self._codes(snapshot))

    def test_os_missing_dividend_components(self):
        snapshot = _valid_snapshot()
        snapshot["other_sources"]["dividend"].pop("components")
        self.assertIn("OS_DIVIDEND_COMPONENTS_MISSING", self._codes(snapshot))

    def test_five_dividend_timing_buckets_required(self):
        snapshot = _valid_snapshot()
        snapshot["other_sources"]["dividend"]["timing_buckets"] = [Decimal("10000")]
        codes = self._codes(snapshot)
        self.assertIn("OS_DIVIDEND_TIMING_COUNT", codes)

    def test_part_b_ti_bridge(self):
        snapshot = _valid_snapshot()
        snapshot["part_b_ti"]["salary"] = Decimal("1")
        codes = self._codes(snapshot)
        self.assertIn("PARTB_HEAD_BRIDGE", codes)

    def test_new_regime_amt_and_deemed_must_be_zero(self):
        snapshot = _valid_snapshot()
        snapshot["schedule_amt"]["amt"] = Decimal("5000")
        snapshot["deemed_total_income"] = Decimal("7000")
        codes = self._codes(snapshot)
        self.assertIn("NEW_REGIME_AMT_NONZERO", codes)
        self.assertIn("NEW_REGIME_DEEMED_NONZERO", codes)

    def test_new_regime_check_skipped_for_old_regime(self):
        snapshot = _valid_snapshot()
        snapshot["regime"] = "old"
        snapshot["schedule_amt"]["amt"] = Decimal("5000")
        snapshot["deemed_total_income"] = Decimal("7000")
        codes = self._codes(snapshot)
        self.assertNotIn("NEW_REGIME_AMT_NONZERO", codes)

    def test_tax_waterfall(self):
        snapshot = _valid_snapshot()
        snapshot["tax_waterfall"]["net_payable"] = Decimal("123")
        self.assertIn("WATERFALL_NET", self._codes(snapshot))

    def test_split_fields_sum(self):
        snapshot = _valid_snapshot()
        snapshot["splits"][0]["parts"] = [Decimal("1"), Decimal("2")]
        self.assertIn("SPLIT_SUM", self._codes(snapshot))

    def test_fsi_relief_is_lower_of(self):
        # M-016/M-017/OLMQ-016: eligible relief cannot exceed the caps.
        snapshot = _valid_snapshot()
        snapshot["fsi"][0]["relief"] = Decimal("1500")  # exceeds Indian attributable 1000
        self.assertIn("FSI_RELIEF_LOWER_OF", self._codes(snapshot))

    def test_surcharge_115bbe_zero_without_115bbe_income(self):
        # M-010: non-115BBE income cannot populate a 115BBE field.
        snapshot = _valid_snapshot()
        snapshot["surcharge_115bbe"] = Decimal("5000")
        self.assertIn("SURCHARGE_115BBE_NONZERO", self._codes(snapshot))

    def test_schedule_112a_requires_sale_and_cost_detail(self):
        # M-013: no placeholder/aggregate-only rows.
        snapshot = _valid_snapshot()
        snapshot["schedule_112a"][0].pop("cost_of_acquisition")
        self.assertIn("SCHEDULE_112A_MISSING_DETAIL", self._codes(snapshot))

    def test_schedule_112a_rejects_placeholder_row(self):
        snapshot = _valid_snapshot()
        snapshot["schedule_112a"][0]["isin"] = "CONSOLIDATED"
        self.assertIn("SCHEDULE_112A_PLACEHOLDER", self._codes(snapshot))

    def test_table_f_crosswalk_hook(self):
        # M-014: each category's five buckets sum to its target.
        snapshot = _valid_snapshot()
        snapshot["table_f"]["categories"][0]["buckets"][0] = Decimal("9999")
        self.assertIn("TABLE_F_BUCKET_SUM", self._codes(snapshot))

    def test_table_f_aggregate_bridges_to_si_cg(self):
        snapshot = _valid_snapshot()
        snapshot["table_f"]["si_cg_total"] = Decimal("1")
        self.assertIn("TABLE_F_SI_CG", self._codes(snapshot))


# --------------------------------------------------------------------------- #
# Three-byte digest model
# --------------------------------------------------------------------------- #


def _sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


class DigestModelTests(unittest.TestCase):
    def _config(self):
        return portal.DigestConfig(
            pointer="/digest",
            placeholder="0" * 64,
            algorithm=_sha256_hex,
        )

    def test_three_distinct_byte_identities(self):
        data = {"regime": "new", "digest": None, "amount": Decimal("10")}

        payload = portal.build_portal_payload(data, self._config())

        # 1. preimage carries the placeholder, not the digest.
        self.assertIn(b"0" * 64, payload.portal_digest_preimage)
        # 2. preimage and final bytes differ.
        self.assertNotEqual(payload.portal_digest_preimage, payload.final_emitted_bytes)
        # embedded digest is over the preimage.
        self.assertEqual(payload.embedded_digest, _sha256_hex(payload.portal_digest_preimage))
        self.assertIn(payload.embedded_digest.encode(), payload.final_emitted_bytes)
        # 3. external artifact hash is over the final bytes.
        self.assertEqual(payload.artifact_sha256, _sha256_hex(payload.final_emitted_bytes))
        self.assertNotEqual(payload.artifact_sha256, payload.embedded_digest)

    def test_writer_emits_exactly_final_bytes(self):
        data = {"digest": None, "value": Decimal("1")}
        payload = portal.build_portal_payload(data, self._config())
        out = os.path.join(os.path.dirname(__file__), "_scratch_portal.json")
        try:
            portal.write_artifact(out, payload)
            with open(out, "rb") as handle:
                written = handle.read()
        finally:
            if os.path.exists(out):
                os.remove(out)

        self.assertEqual(written, payload.final_emitted_bytes)
        self.assertEqual(_sha256_hex(written), payload.artifact_sha256)

    def test_pretty_serialization_invalidates_digest(self):
        # M-009: hashing minified but writing pretty must not match.
        data = {"digest": None, "value": Decimal("1")}
        config = self._config()

        minified = portal.build_portal_payload(data, config)

        def pretty(value):
            return json.dumps(portal._to_jsonable(value), indent=2, sort_keys=True).encode("utf-8")

        pretty_payload = portal.build_portal_payload(data, config, serializer=pretty)

        self.assertNotEqual(minified.embedded_digest, pretty_payload.embedded_digest)
        self.assertNotEqual(minified.final_emitted_bytes, pretty_payload.final_emitted_bytes)

    def test_digest_is_deterministic(self):
        data = {"digest": None, "b": Decimal("2"), "a": Decimal("1")}
        config = self._config()
        self.assertEqual(
            portal.build_portal_payload(data, config).final_emitted_bytes,
            portal.build_portal_payload(dict(data), config).final_emitted_bytes,
        )


# --------------------------------------------------------------------------- #
# Structural filed-return diff
# --------------------------------------------------------------------------- #


class StructuralDiffTests(unittest.TestCase):
    def test_diff_uses_stable_json_pointers(self):
        candidate = {"a": Decimal("1"), "b": {"c": Decimal("2")}, "only_new": 1}
        filed = {"a": Decimal("1"), "b": {"c": Decimal("3")}, "only_old": 1}

        entries = portal.structural_diff(candidate, filed)
        pointers = [entry.pointer for entry in entries]

        self.assertEqual(pointers, sorted(pointers))
        by_pointer = {entry.pointer: entry for entry in entries}
        self.assertEqual(by_pointer["/b/c"].op, "changed")
        self.assertEqual(by_pointer["/only_new"].op, "added")
        self.assertEqual(by_pointer["/only_old"].op, "removed")

    def test_diff_redacts_values_by_default(self):
        candidate = {"pan_like": "SECRET-VALUE"}
        filed = {"pan_like": "OTHER-VALUE"}

        entries = portal.structural_diff(candidate, filed)
        entry = entries[0]

        self.assertNotIn("SECRET-VALUE", repr(entry))
        self.assertNotIn("OTHER-VALUE", repr(entry))
        # Redacted values are fingerprints, not raw values.
        self.assertNotEqual(entry.candidate, "SECRET-VALUE")

    def test_diff_can_disable_redaction(self):
        entries = portal.structural_diff({"a": "x"}, {"a": "y"}, redact=False)
        self.assertEqual(entries[0].candidate, "x")
        self.assertEqual(entries[0].filed, "y")

    def test_diff_makes_no_ground_truth_claim(self):
        entries = portal.structural_diff({"a": 1}, {"a": 2})
        # Neutral op vocabulary only; no "correct"/"wrong"/"expected".
        self.assertEqual(entries[0].op, "changed")


# --------------------------------------------------------------------------- #
# Read-only safety boundary
# --------------------------------------------------------------------------- #


class SafetyBoundaryTests(unittest.TestCase):
    def test_no_irreversible_public_capability(self):
        forbidden = {"upload", "submit", "pay", "payment", "everify", "verify", "post", "transmit"}
        for name in dir(portal):
            if name.startswith("_"):
                continue
            tokens = set(portal._action_tokens(name))
            self.assertFalse(
                forbidden & tokens,
                "portal exposes irreversible capability: %s" % name,
            )

    def test_capabilities_are_generation_and_validation_only(self):
        self.assertEqual(
            portal.CAPABILITIES,
            ("business-validate", "diff", "schema-validate", "serialize"),
        )
        portal.assert_read_only()


if __name__ == "__main__":
    unittest.main()
