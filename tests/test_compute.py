import unittest
from datetime import date
from decimal import Context, Decimal, localcontext
from pathlib import Path

from itr_engine.compute.capital_gains import (
    CapitalGainTransaction,
    GainSection,
    Schedule112ATransaction,
    compute_capital_gains,
    compute_schedule_112a,
)
from itr_engine.compute.al import AssetLiability, compute_schedule_al
from itr_engine.compute.deductions import DeductionClaim, compute_via
from itr_engine.compute.eligibility import ActivityFacts, applicable_itr_form
from itr_engine.compute.interest import (
    AdvanceTaxPayment,
    QualifyingIncomeTax,
    SelfAssessmentPayment,
    compute_234b,
    compute_234c,
)
from itr_engine.compute.losses import (
    GainBucket,
    apply_capital_loss_buckets,
    apply_capital_losses,
)
from itr_engine.compute.other_sources import OtherSourceEvent, compute_other_sources
from itr_engine.compute.property import (
    PropertyFacts,
    apply_house_property_setoff,
    compute_house_property,
)
from itr_engine.compute.salary import (
    HraPeriod,
    SalaryInput,
    compute_hra,
    compute_hra_periods,
    compute_salary,
)
from itr_engine.compute.tax import (
    SpecialIncomeInput,
    compute_tax,
    rate_special_incomes,
)
from itr_engine.compute.tax_paid import Challan, classify_challans
from itr_engine.rules import load_ay_rules


ROOT = Path(__file__).resolve().parents[1]
AY25 = load_ay_rules(ROOT / "rules" / "ay_2025_26.yaml")
AY26 = load_ay_rules(ROOT / "rules" / "ay_2026_27.yaml")
D = Decimal


class EligibilityTests(unittest.TestCase):
    def test_intraday_or_fno_requires_itr3_even_for_loss(self):
        self.assertEqual(
            applicable_itr_form(ActivityFacts(intraday_count=1, fno_count=0)),
            "ITR-3",
        )
        self.assertEqual(
            applicable_itr_form(ActivityFacts(intraday_count=0, fno_count=1)),
            "ITR-3",
        )
        self.assertEqual(
            applicable_itr_form(ActivityFacts(intraday_count=0, fno_count=0)),
            "ITR-2",
        )


class SalaryTests(unittest.TestCase):
    def test_salary_components_and_standard_deduction_reconcile(self):
        result = compute_salary(
            SalaryInput(
                section_17_1={"basic": D("1000000"), "bonus": D("100000")},
                section_17_2={"stock_perquisite": D("200000")},
                section_17_3={},
                exemptions={},
                section_16_deductions={},
            ),
            AY26.new_regime,
        )

        self.assertEqual(result.gross_salary, D("1300000"))
        self.assertEqual(result.standard_deduction, D("75000"))
        self.assertEqual(result.taxable_salary, D("1225000"))

    def test_hra_is_zero_in_new_regime_and_uses_40_percent_outside_four_metros(self):
        self.assertEqual(
            compute_hra(
                actual_hra=D("200000"),
                rent=D("300000"),
                salary=D("600000"),
                is_metro=False,
                new_regime=True,
            ),
            D("0"),
        )
        self.assertEqual(
            compute_hra(
                actual_hra=D("200000"),
                rent=D("300000"),
                salary=D("600000"),
                is_metro=False,
                new_regime=False,
            ),
            D("200000"),
        )

    def test_hra_is_summed_per_homogeneous_period_not_annualized(self):
        result = compute_hra_periods(
            (
                HraPeriod(D("100"), D("200"), D("300"), True),
                HraPeriod(D("100"), D("30"), D("300"), False),
            ),
            new_regime=False,
        )

        self.assertEqual(result.total_exemption, D("100"))
        self.assertEqual(result.period_exemptions, (D("100"), D("0")))


class DeductionTests(unittest.TestCase):
    def test_new_regime_rejects_non_preserved_deduction(self):
        result = compute_via(
            claims=(DeductionClaim("80C", D("100000")),),
            limits={"80C": D("150000")},
            allowed_sections=set(),
        )

        self.assertEqual(result.allowed_total, D("0"))
        self.assertEqual(result.disallowed["80C"], D("100000"))


class PropertyTests(unittest.TestCase):
    def test_vacant_plot_does_not_create_house_property_income(self):
        result = compute_house_property(
            PropertyFacts(
                is_building_or_appurtenant_land=False,
                ownership_share=D("0.50"),
                annual_rent=D("0"),
                municipal_tax=D("0"),
                interest_on_borrowed_capital=D("0"),
            )
        )

        self.assertFalse(result.schedule_applicable)
        self.assertEqual(result.income, D("0"))

    def test_schedule_al_uses_strict_threshold_and_ownership_share(self):
        not_required = compute_schedule_al(
            total_income=D("10000000"),
            threshold=AY26.schedule_al_threshold,
            assets=(),
        )
        required = compute_schedule_al(
            total_income=D("10000001"),
            threshold=AY26.schedule_al_threshold,
            assets=(
                AssetLiability(
                    asset_id="property-1",
                    category="immovable-property",
                    total_cost=D("1000"),
                    ownership_share=D("0.50"),
                    related_liability=D("200"),
                ),
            ),
        )

        self.assertFalse(not_required.applicable)
        self.assertTrue(required.applicable)
        self.assertEqual(required.asset_cost, D("500"))
        self.assertEqual(required.related_liability, D("100"))

    def test_house_property_loss_setoff_is_regime_aware(self):
        new = apply_house_property_setoff(D("-300000"), "new")
        old = apply_house_property_setoff(D("-300000"), "old")

        self.assertEqual(new.current_year_setoff, D("0"))
        self.assertEqual(new.carried_forward_loss, D("300000"))
        self.assertEqual(old.current_year_setoff, D("-200000"))
        self.assertEqual(old.carried_forward_loss, D("100000"))


class CapitalGainTests(unittest.TestCase):
    def test_transfer_expense_is_separate_and_stt_is_not_deducted(self):
        result = compute_capital_gains(
            (
                CapitalGainTransaction(
                    event_id="sale-1",
                    section=GainSection.SECTION_111A,
                    sale_date=date(2025, 5, 1),
                    consideration=D("1000"),
                    cost=D("600"),
                    transfer_expense=D("50"),
                    stt=D("10"),
                ),
            ),
            AY26,
        )

        line = result.lines[0]
        self.assertEqual(line.consideration, D("1000"))
        self.assertEqual(line.taxable_gain, D("350"))
        self.assertEqual(line.stt_disallowed, D("10"))
        self.assertEqual(sum(result.table_f[GainSection.SECTION_111A]), D("350"))

    def test_ay2025_26_rate_changes_on_23_july(self):
        result = compute_capital_gains(
            (
                CapitalGainTransaction(
                    event_id="before",
                    section=GainSection.SECTION_111A,
                    sale_date=date(2024, 7, 22),
                    consideration=D("100"),
                    cost=D("0"),
                    transfer_expense=D("0"),
                    stt=D("0"),
                ),
                CapitalGainTransaction(
                    event_id="after",
                    section=GainSection.SECTION_111A,
                    sale_date=date(2024, 7, 23),
                    consideration=D("100"),
                    cost=D("0"),
                    transfer_expense=D("0"),
                    stt=D("0"),
                ),
            ),
            AY25,
        )

        self.assertEqual(result.lines[0].rate, D("0.15"))
        self.assertEqual(result.lines[1].rate, D("0.20"))

    def test_schedule_112a_preserves_sale_cost_and_grandfathering_details(self):
        result = compute_schedule_112a(
            (
                Schedule112ATransaction(
                    event_id="listed-sale-1",
                    security_id="SYNTHETIC-ISIN",
                    acquisition_date=date(2017, 1, 1),
                    sale_date=date(2025, 5, 1),
                    quantity=D("10"),
                    sale_price_per_unit=D("100"),
                    actual_cost=D("400"),
                    fmv_2018_per_unit=D("80"),
                    transfer_expense=D("25"),
                    stt=D("5"),
                ),
            ),
            AY26,
        )

        row = result.rows[0]
        self.assertEqual(row.consideration, D("1000"))
        self.assertEqual(row.deemed_cost, D("800"))
        self.assertEqual(row.transfer_expense, D("25"))
        self.assertEqual(row.stt_disallowed, D("5"))
        self.assertEqual(row.gain, D("175"))

    def test_pre_2018_schedule_112a_row_requires_fmv(self):
        with self.assertRaises(ValueError):
            compute_schedule_112a(
                (
                    Schedule112ATransaction(
                        event_id="listed-sale-2",
                        security_id="SYNTHETIC-ISIN",
                        acquisition_date=date(2017, 1, 1),
                        sale_date=date(2025, 5, 1),
                        quantity=D("1"),
                        sale_price_per_unit=D("100"),
                        actual_cost=D("40"),
                        fmv_2018_per_unit=None,
                        transfer_expense=D("0"),
                        stt=D("1"),
                    ),
                ),
                AY26,
            )


class OtherSourcesTests(unittest.TestCase):
    def test_dividend_uses_five_timing_periods_and_gross_amount(self):
        result = compute_other_sources(
            (
                OtherSourceEvent(
                    event_id="dividend-1",
                    kind="dividend",
                    date=date(2026, 3, 20),
                    gross_amount=D("100"),
                    withholding=D("25"),
                ),
            )
        )

        self.assertEqual(result.gross_total, D("100"))
        self.assertEqual(result.withholding_total, D("25"))
        self.assertEqual(result.dividend_periods, (D("0"), D("0"), D("0"), D("0"), D("100")))


class LossTests(unittest.TestCase):
    def test_ltcl_offsets_only_ltcg_and_stcl_can_offset_both(self):
        result = apply_capital_losses(
            stcg=D("100"),
            ltcg=D("200"),
            current_stcl=D("150"),
            current_ltcl=D("100"),
            brought_stcl=D("0"),
            brought_ltcl=D("0"),
        )

        self.assertEqual(result.stcg_after_setoff, D("0"))
        self.assertEqual(result.ltcg_after_setoff, D("50"))
        self.assertEqual(result.carried_ltcl, D("0"))

    def test_bucket_loss_engine_preserves_rate_and_timing_crosswalk(self):
        result = apply_capital_loss_buckets(
            buckets=(
                GainBucket(
                    "st-111a",
                    "short",
                    "111A",
                    (D("40"), D("0"), D("0"), D("0"), D("0")),
                ),
                GainBucket(
                    "lt-112a",
                    "long",
                    "112A",
                    (D("0"), D("0"), D("0"), D("60"), D("0")),
                ),
            ),
            current_stcl=D("50"),
            current_ltcl=D("20"),
            brought_stcl=D("0"),
            brought_ltcl=D("0"),
            stcl_allocation_policy="short-first",
            timing_allocation_policy="latest-first",
            bucket_allocation_order=("st-111a", "lt-112a"),
        )

        by_id = {item.bucket_id: item for item in result.buckets}
        self.assertEqual(by_id["st-111a"].amount_after_setoff, D("0"))
        self.assertEqual(by_id["lt-112a"].amount_after_setoff, D("30"))
        self.assertEqual(
            sum(by_id["lt-112a"].timing_after_setoff, D("0")),
            D("30"),
        )


class TaxTests(unittest.TestCase):
    def test_new_regime_slabs_and_special_income_are_separate(self):
        result = compute_tax(
            normal_income=D("1300000"),
            special_incomes=rate_special_incomes(
                (
                    SpecialIncomeInput(
                        "111A",
                        D("100000"),
                        date(2025, 5, 1),
                    ),
                ),
                AY26,
            ),
            total_income=D("1400000"),
            regime=AY26.new_regime,
            surcharge_rules=AY26.surcharge,
            cess_rate=AY26.cess_rate,
            regime_name="new",
        )

        self.assertEqual(result.normal_tax_before_rebate, D("75000"))
        self.assertEqual(result.special_tax, D("20000"))
        self.assertEqual(result.rebate, D("0"))
        self.assertEqual(result.surcharge_115bbe, D("0"))

    def test_112a_exemption_is_applied_by_rule_engine(self):
        rated = rate_special_incomes(
            (
                SpecialIncomeInput(
                    "112A",
                    D("200000"),
                    date(2025, 5, 1),
                ),
            ),
            AY26,
        )

        self.assertEqual(rated[0].amount, D("200000"))
        self.assertEqual(rated[0].taxable_amount, D("75000"))
        self.assertEqual(rated[0].rate, D("0.125"))

    def test_unused_basic_exemption_reduces_eligible_special_gain(self):
        rated = rate_special_incomes(
            (
                SpecialIncomeInput(
                    "111A",
                    D("100000"),
                    date(2025, 5, 1),
                ),
            ),
            AY26,
        )
        result = compute_tax(
            normal_income=D("100000"),
            special_incomes=rated,
            total_income=D("200000"),
            regime=AY26.new_regime,
            surcharge_rules=AY26.surcharge,
            cess_rate=AY26.cess_rate,
            regime_name="new",
            basic_exemption_order=AY26.special_basic_exemption_order,
        )

        self.assertEqual(result.special_tax, D("0"))

    def test_tax_does_not_depend_on_ambient_decimal_precision(self):
        kwargs = dict(
            normal_income=D("123456789.12"),
            special_incomes=(),
            total_income=D("123456790"),
            regime=AY26.new_regime,
            surcharge_rules=AY26.surcharge,
            cess_rate=AY26.cess_rate,
            regime_name="new",
        )
        with localcontext(Context(prec=6)):
            low_precision = compute_tax(**kwargs)
        with localcontext(Context(prec=28)):
            normal_precision = compute_tax(**kwargs)

        self.assertEqual(low_precision, normal_precision)

    def test_new_regime_rebate_marginal_relief_avoids_tax_cliff(self):
        result = compute_tax(
            normal_income=D("1200100"),
            special_incomes=(),
            total_income=D("1200100"),
            regime=AY26.new_regime,
            surcharge_rules=AY26.surcharge,
            cess_rate=AY26.cess_rate,
            regime_name="new",
        )

        self.assertEqual(result.normal_tax, D("100"))

    def test_ay2025_new_regime_rebate_marginal_relief_avoids_tax_cliff(self):
        result = compute_tax(
            normal_income=D("700100"),
            special_incomes=(),
            total_income=D("700100"),
            regime=AY25.new_regime,
            surcharge_rules=AY25.surcharge,
            cess_rate=AY25.cess_rate,
            regime_name="new",
        )

        self.assertEqual(result.normal_tax, D("100"))

    def test_surcharge_marginal_relief_caps_tax_at_threshold_plus_excess(self):
        result = compute_tax(
            normal_income=D("5010000"),
            special_incomes=(),
            total_income=D("5010000"),
            regime=AY26.new_regime,
            surcharge_rules=AY26.surcharge,
            cess_rate=AY26.cess_rate,
            regime_name="new",
        )

        self.assertEqual(result.surcharge_normal, D("7000"))

    def test_surcharge_marginal_relief_accounts_for_lower_band_surcharge(self):
        for threshold in (D("10000000"), D("20000000")):
            at_threshold = compute_tax(
                normal_income=threshold,
                special_incomes=(),
                total_income=threshold,
                regime=AY26.new_regime,
                surcharge_rules=AY26.surcharge,
                cess_rate=AY26.cess_rate,
                regime_name="new",
            )
            above = compute_tax(
                normal_income=threshold + D("10000"),
                special_incomes=(),
                total_income=threshold + D("10000"),
                regime=AY26.new_regime,
                surcharge_rules=AY26.surcharge,
                cess_rate=AY26.cess_rate,
                regime_name="new",
            )
            at_before_cess = (
                at_threshold.normal_tax
                + at_threshold.special_tax
                + at_threshold.surcharge_normal
                + at_threshold.surcharge_special
            )
            above_before_cess = (
                above.normal_tax
                + above.special_tax
                + above.surcharge_normal
                + above.surcharge_special
            )

            self.assertEqual(above_before_cess, at_before_cess + D("10000"))


class InterestTests(unittest.TestCase):
    def test_q4_capital_gain_does_not_create_pre_accrual_234c(self):
        result = compute_234c(
            assessed_tax=D("20000"),
            payments=(
                AdvanceTaxPayment(date=date(2026, 3, 31), amount=D("20000")),
            ),
            qualifying_income_taxes=(
                QualifyingIncomeTax(
                    category="capital-gain",
                    accrual_date=date(2026, 3, 20),
                    attributable_tax=D("20000"),
                ),
            ),
            financial_year_start=2025,
            rules=AY26.advance_tax,
        )

        self.assertEqual(result.installments[0].interest, D("0"))
        self.assertEqual(result.installments[1].interest, D("0"))
        self.assertEqual(result.installments[2].interest, D("0"))
        self.assertEqual(result.installments[3].interest, D("0"))

    def test_surplus_paid_by_15_march_covers_later_qualifying_income(self):
        result = compute_234c(
            assessed_tax=D("20000"),
            payments=(
                AdvanceTaxPayment(date=date(2026, 3, 15), amount=D("20000")),
            ),
            qualifying_income_taxes=(
                QualifyingIncomeTax(
                    category="capital-gain",
                    accrual_date=date(2026, 3, 20),
                    attributable_tax=D("20000"),
                ),
            ),
            financial_year_start=2025,
            rules=AY26.advance_tax,
        )

        self.assertEqual(result.total_interest, D("0"))

    def test_section_2_22_e_dividend_is_not_proviso_eligible(self):
        with self.assertRaises(ValueError):
            compute_234c(
                assessed_tax=D("20000"),
                payments=(),
                qualifying_income_taxes=(
                    QualifyingIncomeTax(
                        category="dividend-2-22-e",
                        accrual_date=date(2026, 3, 20),
                        attributable_tax=D("100"),
                    ),
                ),
                financial_year_start=2025,
                rules=AY26.advance_tax,
            )

    def test_234b_reduces_base_after_self_assessment_payment(self):
        result = compute_234b(
            assessed_tax=D("100000"),
            advance_tax=D("0"),
            self_assessment_payments=(
                SelfAssessmentPayment(date=date(2026, 6, 10), amount=D("40000")),
            ),
            assessment_year_start=2026,
            filing_date=date(2026, 7, 20),
        )

        self.assertEqual(result.interest, D("4200"))
        self.assertEqual(result.remaining_tax, D("60000"))

    def test_234b_not_due_at_ninety_percent_advance_tax(self):
        result = compute_234b(
            assessed_tax=D("100000"),
            advance_tax=D("90000"),
            self_assessment_payments=(),
            assessment_year_start=2026,
            filing_date=date(2026, 7, 20),
        )

        self.assertEqual(result.interest, D("0"))

    def test_rule_119a_rounds_234b_base_down_to_hundreds(self):
        result = compute_234b(
            assessed_tax=D("100199"),
            advance_tax=D("0"),
            self_assessment_payments=(),
            assessment_year_start=2026,
            filing_date=date(2026, 6, 30),
        )

        self.assertEqual(result.interest, D("3003"))

    def test_rule_119a_rounds_234c_shortfall_base_down_to_hundreds(self):
        result = compute_234c(
            assessed_tax=D("10999"),
            payments=(),
            qualifying_income_taxes=(),
            financial_year_start=2025,
            rules=AY26.advance_tax,
        )

        self.assertEqual(result.installments[2].interest, D("246"))


class TaxPaidTests(unittest.TestCase):
    def test_challan_identity_cannot_be_claimed_twice(self):
        challan = Challan(
            bsr_code="0000000",
            deposit_date=date(2026, 4, 1),
            serial_number="00001",
            amount=D("100"),
            assessment_year="2026-27",
            status="cin-confirmed",
        )

        with self.assertRaises(ValueError):
            classify_challans((challan, challan), financial_year_start=2025)


if __name__ == "__main__":
    unittest.main()
