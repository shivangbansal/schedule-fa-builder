import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from itr_engine.intake import Accessibility, scan_evidence


class IntakeTests(unittest.TestCase):
    def test_manifest_is_sorted_deduplicated_and_path_independent(self):
        with tempfile.TemporaryDirectory() as first_dir, tempfile.TemporaryDirectory() as second_dir:
            first = Path(first_dir)
            second = Path(second_dir)
            (first / "b.txt").write_text("same", encoding="utf-8")
            (first / "a.txt").write_text("same", encoding="utf-8")
            (second / "renamed.txt").write_text("same", encoding="utf-8")

            manifest = scan_evidence(first)
            renamed = scan_evidence(second)

            self.assertEqual(len(manifest.files), 2)
            self.assertEqual(manifest.files[0].evidence_id, manifest.files[1].evidence_id)
            self.assertEqual(manifest.content_sha256, renamed.content_sha256)
            self.assertEqual(
                [item.relative_path for item in manifest.files],
                ["a.txt", "b.txt"],
            )

    def test_scan_does_not_modify_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "statement.csv"
            source.write_bytes(b"date,amount\n2025-04-01,1\n")
            before = (source.read_bytes(), source.stat().st_mtime_ns)

            scan_evidence(root)

            after = (source.read_bytes(), source.stat().st_mtime_ns)
            self.assertEqual(before, after)

    def test_hex_encoded_json_is_not_treated_as_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ais.json").write_text("7b2261223a317d", encoding="ascii")

            manifest = scan_evidence(root)

            self.assertEqual(manifest.files[0].accessibility, Accessibility.ENCODED)
            self.assertEqual(manifest.files[0].blocker_code, "encoded-json")

    def test_encrypted_ooxml_container_is_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            encrypted = root / "broker.xlsx"
            encrypted.write_bytes(
                bytes.fromhex("D0CF11E0A1B11AE1")
                + b"\x00" * 64
                + b"EncryptionInfo"
                + b"\x00" * 8
                + b"EncryptedPackage"
            )

            manifest = scan_evidence(root)

            self.assertEqual(manifest.files[0].accessibility, Accessibility.ENCRYPTED)
            self.assertEqual(manifest.files[0].blocker_code, "encrypted-ooxml")

    def test_manifest_ignores_ds_store(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".DS_Store").write_bytes(b"junk")
            (root / "real.csv").write_text("a,b\n", encoding="utf-8")

            manifest = scan_evidence(root)

            self.assertEqual([item.relative_path for item in manifest.files], ["real.csv"])

    def test_host_accessibility_probe_does_not_change_evidence_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scan.pdf").write_bytes(b"%PDF-1.4 synthetic")

            with patch(
                "itr_engine.intake._pdf_accessibility",
                return_value=(Accessibility.SCANNED, "image-only-pdf"),
            ):
                scanned = scan_evidence(root)
            with patch(
                "itr_engine.intake._pdf_accessibility",
                return_value=(Accessibility.READABLE, None),
            ):
                readable = scan_evidence(root)

            self.assertEqual(scanned.content_sha256, readable.content_sha256)


if __name__ == "__main__":
    unittest.main()
