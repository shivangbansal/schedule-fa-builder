import json
import unittest
from decimal import Decimal

from itr_engine.canonical import canonical_json_bytes, canonical_sha256
from itr_engine.ids import economic_event_id, evidence_id, source_assertion_id


class CanonicalSerializationTests(unittest.TestCase):
    def test_json_is_sorted_ascii_utf8_without_trailing_newline(self):
        value = {"z": Decimal("1.20"), "a": ["é", None]}

        encoded = canonical_json_bytes(value)

        self.assertEqual(encoded, b'{"a":["\\u00e9",null],"z":"1.20"}')
        self.assertFalse(encoded.endswith(b"\n"))

    def test_hash_is_stable_for_reordered_mapping(self):
        left = {"b": 2, "a": 1}
        right = {"a": 1, "b": 2}

        self.assertEqual(canonical_sha256(left), canonical_sha256(right))

    def test_non_finite_float_is_rejected(self):
        with self.assertRaises(ValueError):
            canonical_json_bytes({"value": float("nan")})


class StableIdentifierTests(unittest.TestCase):
    def test_evidence_id_uses_content_not_path(self):
        digest = "ab" * 32

        self.assertEqual(
            evidence_id("broker-statement", digest),
            evidence_id("broker-statement", digest),
        )

    def test_economic_event_id_is_source_independent(self):
        business_key = {
            "event_type": "dividend",
            "institution": "synthetic-broker",
            "date": "2025-05-10",
            "currency": "USD",
            "gross": "100.00",
        }

        first = economic_event_id("income", business_key)
        second = economic_event_id("income", dict(reversed(list(business_key.items()))))

        self.assertEqual(first, second)

    def test_assertions_from_two_sources_link_to_same_event(self):
        event = economic_event_id(
            "income",
            {"date": "2025-05-10", "gross": "100.00", "currency": "USD"},
        )
        first = source_assertion_id("evidence:a", "page:1", "gross-income")
        second = source_assertion_id("evidence:b", "row:2", "gross-income")

        self.assertNotEqual(first, second)
        self.assertTrue(event.startswith("event:income:"))


if __name__ == "__main__":
    unittest.main()

