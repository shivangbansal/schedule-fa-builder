import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from itr_engine.cli import _portal_snapshot
from itr_engine.compute.return_calc import (
    DatedNormalQualifyingIncome,
    ForeignTaxSourceFact,
    IncludedForeignIncome,
    ReturnComputationInput,
    compare_regimes,
    compute_return,
    derive_fsi_tr_from_compute_graph,
    finalize_capital_gains,
    round_section_288a,
    round_section_288b,
)
from itr_engine.compute.interest import AdvanceTaxPayment, SelfAssessmentPayment
from itr_engine.compute.losses import GainBucket
from itr_engine.compute.foreign import (
    ForeignSourceTaxLine,
    Form67State,
    Form67Workflow,
    TreatyArticles,
    calculate_fsi_tr,
)
from itr_engine.compute.eligibility import ActivityFacts
from itr_engine.rules import load_ay_rules


ROOT = Path(__file__).resolve().parents[1]
RULES = load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml")
D = Decimal


class RoundingTests(unittest.TestCase):
    def test_sections_288a_and_288b_round_to_nearest_ten(self):
        self.assertEqual(round_section_288a(D("1014")), D("1010"))
        self.assertEqual(round_section_288a(D("1015")), D("1020"))
        self.assertEqual(round_section_288b(D("5")), D("10"))


class ReturnCalculationTests(unittest.TestCase):
    def _foreign(self, credit="10000"):
        if D(credit) == 0:
            return calculate_fsi_tr(())
        return calculate_fsi_tr(
            (
                ForeignSourceTaxLine(
                    source_id="foreign-source-1",
                    country_code="US",
                    income_head="other-sources",
                    gross_income=D("40000"),
                    actual_foreign_tax=D(credit),
                    treaty_capped_tax=D(credit),
                    indian_tax_attributable=D("20000"),
                    articles=TreatyArticles(
                        "US",
                        "Article 10",
                        "Article 25",
                    ),
                ),
            )
        )

    def _capital(self, amount="100000"):
        return finalize_capital_gains(
            buckets=(
                GainBucket(
                    "111a-current",
                    "short",
                    "111A",
                    (D(amount), D("0"), D("0"), D("0"), D("0")),
                ),
            ),
            sale_dates=(("111a-current", date(2025, 5, 1)),),
            current_stcl=D("0"),
            current_ltcl=D("0"),
            brought_stcl=D("0"),
            brought_ltcl=D("0"),
            stcl_allocation_policy="short-first",
            timing_allocation_policy="latest-first",
            bucket_allocation_order=("111a-current",),
        )

    def _input(self):
        return ReturnComputationInput(
            salary_income=D("1200000"),
            house_property_income=D("0"),
            other_sources_income=D("100000"),
            normal_capital_gain_income=D("0"),
            finalized_capital_gains=self._capital(),
            chapter_via_deductions=D("0"),
            foreign_tax_result=self._foreign(),
            included_foreign_incomes=(
                IncludedForeignIncome(
                    source_id="foreign-source-1",
                    income_head="other-sources",
                    gross_income=D("40000"),
                ),
            ),
            residential_status="ROR",
            schedule_fa_complete=True,
            form67_workflow=Form67Workflow(
                Form67State.ACKNOWLEDGED,
                "synthetic-ack",
            ),
            activity_facts=ActivityFacts(0, 0),
            selected_itr_form="ITR-2",
            tds_tcs=D("50000"),
            advance_tax_payments=(),
            self_assessment_payments=(),
            filing_date=date(2026, 7, 20),
            dated_normal_qualifying_income=(
                DatedNormalQualifyingIncome(
                    "dividend",
                    date(2025, 12, 1),
                    D("40000"),
                    source_id="foreign-source-1",
                ),
                DatedNormalQualifyingIncome(
                    "dividend",
                    date(2025, 12, 1),
                    D("60000"),
                ),
            ),
            interest_234a=D("0"),
            fee_234f=D("0"),
        )

    def test_part_b_ti_tti_and_payment_waterfall_reconcile(self):
        result = compute_return(
            self._input(),
            rules=RULES,
            regime_name="new",
        )

        self.assertEqual(result.gross_total_income, D("1400000"))
        self.assertEqual(result.total_income, D("1400000"))
        self.assertEqual(
            result.net_tax_liability,
            result.gross_tax - D("10000"),
        )
        self.assertEqual(
            result.balance_before_rounding,
            result.net_tax_liability
            + result.interest_and_fee
            - D("50000"),
        )
        self.assertEqual(result.balance_payable % D("10"), D("0"))

    def test_portal_snapshot_projects_actual_other_sources_breakdown(self):
        base = self._input()
        value = ReturnComputationInput(
            **{
                **base.__dict__,
                "other_sources_income": D("120000"),
                "other_sources_interest_income": D("15000"),
                "other_sources_other_income": D("5000"),
            }
        )
        result = compute_return(value, RULES, "new")

        snapshot = _portal_snapshot(value, result)

        self.assertEqual(
            snapshot["other_sources"]["dividend"]["components"],
            [D("40000"), D("60000")],
        )
        self.assertEqual(
            snapshot["other_sources"]["dividend"]["total"],
            D("100000"),
        )
        self.assertEqual(
            snapshot["other_sources"]["dividend"]["timing_buckets"],
            [D("0"), D("0"), D("100000"), D("0"), D("0")],
        )
        self.assertEqual(
            snapshot["other_sources"]["interest"]["total"],
            D("15000"),
        )
        self.assertEqual(
            snapshot["other_sources"]["other"]["total"],
            D("5000"),
        )
        self.assertEqual(snapshot["other_sources"]["total"], D("120000"))

    def test_ftc_requires_exact_included_income_source_bridge(self):
        value = self._input()

        with self.assertRaisesRegex(
            ValueError,
            "Foreign tax source is not bridged to included income",
        ):
            ReturnComputationInput(
                **{
                    **value.__dict__,
                    "included_foreign_incomes": (),
                }
            )

        with self.assertRaisesRegex(
            ValueError,
            "Foreign tax source bridge does not match",
        ):
            ReturnComputationInput(
                **{
                    **value.__dict__,
                    "included_foreign_incomes": (
                        IncludedForeignIncome(
                            source_id="foreign-source-1",
                            income_head="other-sources",
                            gross_income=D("39999"),
                        ),
                    ),
                }
            )

        overclaimed_head = ReturnComputationInput(
            **{
                **value.__dict__,
                "other_sources_income": D("39999"),
                "dated_normal_qualifying_income": (),
                "other_sources_interest_income": D("39999"),
            }
        )
        with self.assertRaisesRegex(
            ValueError,
            "Included foreign income exceeds return income head",
        ):
            compute_return(overclaimed_head, RULES, "new")

    def test_indian_tax_attributable_is_derived_per_source(self):
        value = self._input()
        value = ReturnComputationInput(
            **{
                **value.__dict__,
                "foreign_tax_result": calculate_fsi_tr(()),
            }
        )

        result = derive_fsi_tr_from_compute_graph(
            value,
            (
                ForeignTaxSourceFact(
                    source_id="foreign-source-1",
                    country_code="US",
                    income_head="other-sources",
                    income_component="dividend",
                    gross_income=D("40000"),
                    actual_foreign_tax=D("10000"),
                    treaty_capped_tax=D("10000"),
                    articles=TreatyArticles(
                        "US",
                        "Article 10",
                        "Article 25",
                    ),
                ),
            ),
            RULES,
            "new",
        )

        self.assertGreater(result.lines[0].indian_tax_attributable, D("0"))
        self.assertEqual(
            result.lines[0].eligible_credit,
            min(
                result.lines[0].actual_foreign_tax,
                result.lines[0].treaty_capped_tax,
                result.lines[0].indian_tax_attributable,
            ),
        )

    def test_regime_comparison_is_two_independent_computations(self):
        comparison = compare_regimes(self._input(), self._input(), RULES)

        self.assertEqual(comparison.new.regime_name, "new")
        self.assertEqual(comparison.old.regime_name, "old")
        self.assertIn(comparison.preferred_regime, {"new", "old"})

    def test_deductions_do_not_reduce_special_rate_income(self):
        value = ReturnComputationInput(
            salary_income=D("50"),
            house_property_income=D("0"),
            other_sources_income=D("0"),
            normal_capital_gain_income=D("0"),
            finalized_capital_gains=self._capital("100"),
            chapter_via_deductions=D("100"),
            foreign_tax_result=self._foreign("0"),
            residential_status="ROR",
            schedule_fa_complete=True,
            form67_workflow=Form67Workflow(Form67State.NOT_YET_DUE),
            activity_facts=ActivityFacts(0, 0),
            selected_itr_form="ITR-2",
            tds_tcs=D("0"),
            advance_tax_payments=(),
            self_assessment_payments=(),
            filing_date=date(2026, 7, 20),
            dated_normal_qualifying_income=(),
            interest_234a=D("0"),
            fee_234f=D("0"),
        )

        result = compute_return(value, RULES, "old")

        self.assertEqual(result.deductions, D("50"))
        self.assertEqual(result.special_income, D("100"))
        self.assertEqual(result.total_income, D("100"))
        self.assertEqual(result.normal_income, D("0"))

    def test_house_property_loss_is_recomputed_per_regime(self):
        value = self._input()
        value = ReturnComputationInput(
            **{
                **value.__dict__,
                "house_property_income": D("-300000"),
            }
        )

        new = compute_return(value, RULES, "new")
        old = compute_return(value, RULES, "old")

        self.assertEqual(new.house_property_carryforward, D("300000"))
        self.assertEqual(old.house_property_carryforward, D("100000"))

    def test_portal_snapshot_projects_house_property_setoff_not_raw_loss(self):
        base = self._input()
        value = ReturnComputationInput(
            **{
                **base.__dict__,
                "house_property_income": D("-300000"),
            }
        )
        result = compute_return(value, RULES, "new")

        snapshot = _portal_snapshot(value, result)

        self.assertEqual(snapshot["heads"]["house_property"], D("0"))
        self.assertEqual(snapshot["part_b_ti"]["house_property"], D("0"))
        self.assertEqual(
            snapshot["part_b_ti"]["house_property_carryforward"],
            D("300000"),
        )

    def test_finalized_capital_gains_preserve_post_setoff_timing(self):
        finalized = finalize_capital_gains(
            buckets=(
                GainBucket(
                    "111a-multi",
                    "short",
                    "111A",
                    (D("40"), D("0"), D("0"), D("60"), D("0")),
                ),
            ),
            sale_dates=(),
            timing_dates=(
                ("111a-multi", 0, date(2025, 6, 1)),
                ("111a-multi", 3, date(2026, 1, 1)),
            ),
            current_stcl=D("0"),
            current_ltcl=D("0"),
            brought_stcl=D("0"),
            brought_ltcl=D("0"),
            stcl_allocation_policy="short-first",
            timing_allocation_policy="latest-first",
            bucket_allocation_order=("111a-multi",),
        )

        self.assertEqual(
            [(item.amount, item.sale_date) for item in finalized.special_inputs],
            [(D("40"), date(2025, 6, 1)), (D("60"), date(2026, 1, 1))],
        )

    def test_filing_finalization_blocks_undated_capital_losses(self):
        with self.assertRaises(ValueError):
            finalize_capital_gains(
                buckets=(
                    GainBucket(
                        "111a-current",
                        "short",
                        "111A",
                        (D("100"), D("0"), D("0"), D("0"), D("0")),
                    ),
                ),
                sale_dates=(("111a-current", date(2025, 5, 1)),),
                current_stcl=D("1"),
                current_ltcl=D("0"),
                brought_stcl=D("0"),
                brought_ltcl=D("0"),
                stcl_allocation_policy="short-first",
                timing_allocation_policy="latest-first",
                bucket_allocation_order=("111a-current",),
            )

    def test_return_blocks_incompatible_itr_form(self):
        with self.assertRaises(ValueError):
            ReturnComputationInput(
                **{
                    **self._input().__dict__,
                    "activity_facts": ActivityFacts(1, 0),
                    "selected_itr_form": "ITR-2",
                }
            )


if __name__ == "__main__":
    unittest.main()
