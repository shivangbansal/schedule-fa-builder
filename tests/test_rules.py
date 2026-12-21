import unittest
from decimal import Decimal
from pathlib import Path

from itr_engine.rules import RuleValidationError, load_ay_rules


ROOT = Path(__file__).resolve().parents[1]


class RuleLoadingTests(unittest.TestCase):
    def test_ay_2025_26_periods_and_rate_transition(self):
        rules = load_ay_rules(ROOT / "rules" / "ay_2025_26.yaml")

        self.assertEqual(rules.assessment_year, "2025-26")
        self.assertEqual(rules.financial_year, "2024-25")
        self.assertEqual(rules.schedule_fa_calendar_year, 2024)
        self.assertEqual(rules.capital_gains.section_111a.pre_transition_rate, Decimal("0.15"))
        self.assertEqual(rules.capital_gains.section_111a.post_transition_rate, Decimal("0.20"))

    def test_ay_2026_27_new_regime_slabs(self):
        rules = load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml")

        self.assertEqual(rules.assessment_year, "2026-27")
        self.assertEqual(rules.schedule_fa_calendar_year, 2025)
        self.assertEqual(rules.new_regime.standard_deduction, Decimal("75000"))
        self.assertEqual(rules.new_regime.slabs[-1].rate, Decimal("0.30"))
        self.assertIsNone(rules.new_regime.slabs[-1].upper)

    def test_rules_have_separate_authority_versions(self):
        rules = load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml")

        self.assertTrue(rules.authorities.computation_law.version)
        self.assertTrue(rules.authorities.form.version)
        self.assertTrue(rules.authorities.schema.version)
        self.assertTrue(rules.authorities.validation.version)

    def test_invalid_slab_gap_is_rejected(self):
        with self.assertRaises(RuleValidationError):
            load_ay_rules(
                {
                    "assessment_year": "2099-00",
                    "financial_year": "2098-99",
                    "schedule_fa_calendar_year": 2098,
                    "authorities": {
                        "computation_law": {"version": "x", "source": "x"},
                        "form": {"version": "x", "source": "x"},
                        "schema": {"version": "x", "source": "x"},
                        "validation": {"version": "x", "source": "x"},
                    },
                    "new_regime": {
                        "standard_deduction": 0,
                        "rebate_threshold": 0,
                        "rebate_limit": 0,
                        "slabs": [
                            {"lower": 0, "upper": 100, "rate": 0},
                            {"lower": 101, "upper": None, "rate": 0.1},
                        ],
                    },
                    "old_regime": {
                        "standard_deduction": 0,
                        "rebate_threshold": 0,
                        "rebate_limit": 0,
                        "slabs": [{"lower": 0, "upper": None, "rate": 0}],
                    },
                    "capital_gains": {
                        "transition_date": None,
                        "section_111a": {
                            "pre_transition_rate": 0.2,
                            "post_transition_rate": 0.2,
                        },
                        "section_112a": {
                            "pre_transition_rate": 0.125,
                            "post_transition_rate": 0.125,
                            "annual_exemption": 125000,
                        },
                        "section_112_foreign": {
                            "pre_transition_rate": 0.125,
                            "post_transition_rate": 0.125,
                            "holding_months": 24,
                        },
                    },
                    "surcharge": {"bands": [], "special_income_cap": 0.15},
                    "cess_rate": 0.04,
                    "schedule_al_threshold": 10000000,
                    "advance_tax": {
                        "threshold": 10000,
                        "installments": [
                            {"due": "06-15", "target": 0.15, "months": 3}
                        ],
                    },
                }
            )


if __name__ == "__main__":
    unittest.main()
