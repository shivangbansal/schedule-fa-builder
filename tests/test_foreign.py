from datetime import date
from decimal import Decimal
import unittest
import json
import tempfile
from pathlib import Path

from itr_engine.compute.foreign import (
    ForeignAssetLot,
    ForeignIncome,
    ForeignShareConversionPolicy,
    ForeignShareGainInput,
    ForeignTaxCreditInput,
    ForeignSourceTaxLine,
    FsiTrResult,
    FxQuote,
    ForeignValidationError,
    Form67State,
    Form67Workflow,
    PeakPriceObservation,
    PeakValuationPolicy,
    ScheduleFaA2Row,
    ScheduleFaA3Mapping,
    ScheduleFaAccount,
    TreatyArticles,
    calculate_foreign_share_gain,
    calculate_gross_foreign_income,
    calculate_schedule_fa,
    calculate_source_ftc,
    calculate_fsi_tr,
    build_form67_rows,
    capital_gains_specified_date,
    dividend_specified_date,
    interest_on_securities_specified_date,
    other_os_specified_date,
)
from itr_engine.manual_inputs import load_manual_foreign_tax_inputs


D = Decimal


class Rule115SpecifiedDateTests(unittest.TestCase):
    def test_income_character_selects_required_specified_date(self):
        self.assertEqual(capital_gains_specified_date(date(2025, 5, 1)), date(2025, 4, 30))
        self.assertEqual(dividend_specified_date(date(2025, 1, 31)), date(2024, 12, 31))
        self.assertEqual(
            interest_on_securities_specified_date(date(2025, 3, 15)),
            date(2025, 2, 28),
        )
        self.assertEqual(other_os_specified_date(date(2025, 3, 31)), date(2025, 3, 31))


class ForeignShareGainTests(unittest.TestCase):
    def test_explicit_single_net_conversion_returns_trace_and_policy(self):
        result = calculate_foreign_share_gain(
            ForeignShareGainInput(
                lot_id="lot-1",
                transfer_date=date(2025, 5, 12),
                sale_proceeds_foreign=D("140"),
                verified_employee_share_basis_foreign=D("100"),
                transfer_expense_foreign=D("5"),
                transfer_quote=FxQuote(
                    quote_date=date(2025, 4, 30),
                    rate=D("80"),
                    source_id="sbi-ttbr",
                    evidence_sha256="ab" * 32,
                ),
                policy_id=ForeignShareConversionPolicy.SINGLE_NET_CONVERSION,
            ),
            approved_policy="single-net-conversion",
        )

        self.assertEqual(result.policy_id, ForeignShareConversionPolicy.SINGLE_NET_CONVERSION)
        self.assertEqual(result.specified_date, date(2025, 4, 30))
        self.assertEqual(result.gain_foreign, D("35"))
        self.assertEqual(result.gain_inr, D("2800"))
        self.assertEqual(result.trace[0].amount, D("35"))

    def test_component_conversion_is_explicit_and_uses_basis_rate(self):
        result = calculate_foreign_share_gain(
            ForeignShareGainInput(
                lot_id="lot-2",
                transfer_date=date(2025, 5, 12),
                sale_proceeds_foreign=D("140"),
                verified_employee_share_basis_foreign=D("100"),
                transfer_expense_foreign=D("5"),
                transfer_quote=FxQuote(
                    date(2025, 4, 30), D("80"), "sbi-ttbr", "ab" * 32
                ),
                basis_quote=FxQuote(
                    date(2024, 6, 1), D("70"), "basis-rate", "cd" * 32
                ),
                policy_id=ForeignShareConversionPolicy.COMPONENT_CONVERSION,
            ),
            approved_policy="component-conversion",
        )

        self.assertEqual(result.policy_id, ForeignShareConversionPolicy.COMPONENT_CONVERSION)
        self.assertEqual(result.gain_inr, D("3800"))

    def test_foreign_share_gain_requires_verified_employee_share_basis(self):
        with self.assertRaises(ForeignValidationError):
            calculate_foreign_share_gain(
                ForeignShareGainInput(
                    lot_id="lot-3",
                    transfer_date=date(2025, 5, 12),
                    sale_proceeds_foreign=D("140"),
                    verified_employee_share_basis_foreign=None,
                    transfer_expense_foreign=D("0"),
                    transfer_quote=FxQuote(
                        date(2025, 4, 30), D("80"), "sbi-ttbr", "ab" * 32
                    ),
                    policy_id=ForeignShareConversionPolicy.SINGLE_NET_CONVERSION,
                ),
                approved_policy="single-net-conversion",
            )

    def test_rule115_quote_date_must_equal_specified_date(self):
        with self.assertRaises(ForeignValidationError):
            calculate_foreign_share_gain(
                ForeignShareGainInput(
                    lot_id="lot-wrong-rate-date",
                    transfer_date=date(2025, 5, 12),
                    sale_proceeds_foreign=D("140"),
                    verified_employee_share_basis_foreign=D("100"),
                    transfer_expense_foreign=D("0"),
                    transfer_quote=FxQuote(
                        date(2025, 5, 12), D("80"), "spot-rate", "ab" * 32
                    ),
                    policy_id=ForeignShareConversionPolicy.SINGLE_NET_CONVERSION,
                ),
                approved_policy="single-net-conversion",
            )

    def test_foreign_calculator_rejects_policy_manifest_mismatch(self):
        with self.assertRaises(ForeignValidationError):
            calculate_foreign_share_gain(
                ForeignShareGainInput(
                    lot_id="lot-policy",
                    transfer_date=date(2025, 5, 12),
                    sale_proceeds_foreign=D("140"),
                    verified_employee_share_basis_foreign=D("100"),
                    transfer_expense_foreign=D("0"),
                    transfer_quote=FxQuote(
                        date(2025, 4, 30), D("80"), "sbi-ttbr", "ab" * 32
                    ),
                    policy_id=ForeignShareConversionPolicy.SINGLE_NET_CONVERSION,
                ),
                approved_policy="component-conversion",
            )


class ForeignIncomeAndFtcTests(unittest.TestCase):
    def test_manual_foreign_tax_input_is_typed_and_ay_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "foreign-tax.json"
            path.write_text(
                json.dumps(
                    {
                        "version": "foreign-tax-manual-input-v1",
                        "assessment_year": "2026-27",
                        "entries": [
                            {
                                "source_id": "source-1",
                                "evidence_id": "evidence:pdf:synthetic",
                                "source_locator": "page:1,box:2+7a",
                                "country_code": "US",
                                "income_component": "dividend",
                                "gross_income_inr": "100",
                                "actual_foreign_tax_inr": "25",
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

            result = load_manual_foreign_tax_inputs(path, "2026-27")

            self.assertEqual(result[0].gross_income_inr, D("100"))
            self.assertEqual(result[0].actual_foreign_tax_inr, D("25"))
    def test_fsi_result_rejects_untraced_aggregate_credit(self):
        with self.assertRaises(ForeignValidationError):
            FsiTrResult(
                lines=(),
                country_totals=(),
                total_eligible_credit=D("1"),
            )

    def test_fsi_credit_requires_positive_included_income(self):
        with self.assertRaises(ForeignValidationError):
            calculate_fsi_tr(
                (
                    ForeignSourceTaxLine(
                        source_id="zero-income-credit",
                        country_code="US",
                        income_head="other-sources",
                        gross_income=D("0"),
                        actual_foreign_tax=D("10"),
                        treaty_capped_tax=D("10"),
                        indian_tax_attributable=D("10"),
                        articles=TreatyArticles(
                            "US",
                            "Article 10",
                            "Article 25",
                        ),
                    ),
                )
            )

    def test_gross_income_preserves_withholding_and_cash_identity(self):
        result = calculate_gross_foreign_income(
            ForeignIncome(
                source_id="dividend-1",
                gross_income=D("100"),
                foreign_withholding=D("15"),
                net_cash_received=D("85"),
            )
        )

        self.assertEqual(result.gross_income, D("100"))
        self.assertEqual(result.foreign_withholding, D("15"))
        self.assertEqual(result.net_cash_received, D("85"))

    def test_gross_income_rejects_broken_cash_identity(self):
        with self.assertRaises(ForeignValidationError):
            calculate_gross_foreign_income(
                ForeignIncome(
                    source_id="dividend-2",
                    gross_income=D("100"),
                    foreign_withholding=D("15"),
                    net_cash_received=D("84"),
                )
            )

    def test_ftc_keeps_full_tax_separate_from_eligible_credit(self):
        result = calculate_source_ftc(
            ForeignTaxCreditInput(
                source_id="interest-1",
                actual_foreign_tax=D("30"),
                treaty_capped_tax=D("20"),
                indian_tax_attributable=D("25"),
            )
        )

        self.assertEqual(result.actual_foreign_tax, D("30"))
        self.assertEqual(result.treaty_capped_tax, D("20"))
        self.assertEqual(result.eligible_credit, D("20"))

    def test_ftc_applies_treaty_cap_and_rejects_negative_amounts(self):
        capped = calculate_source_ftc(
            ForeignTaxCreditInput(
                source_id="dividend-3",
                actual_foreign_tax=D("25"),
                treaty_capped_tax=D("10"),
                indian_tax_attributable=D("40"),
            )
        )
        self.assertEqual(capped.eligible_credit, D("10"))
        with self.assertRaises(ForeignValidationError):
            calculate_source_ftc(
                ForeignTaxCreditInput(
                    source_id="dividend-4",
                    actual_foreign_tax=D("-1"),
                    treaty_capped_tax=D("10"),
                    indian_tax_attributable=D("10"),
                )
            )

    def test_ftc_source_credit_rounds_to_whole_rupees(self):
        result = calculate_source_ftc(
            ForeignTaxCreditInput(
                source_id="rounded-credit",
                actual_foreign_tax=D("100"),
                treaty_capped_tax=D("10.4"),
                indian_tax_attributable=D("20"),
            )
        )

        self.assertEqual(result.eligible_credit, D("10"))

    def test_treaty_income_and_relief_articles_are_separate(self):
        articles = TreatyArticles(
            country_code="US",
            income_article="Article 10",
            relief_article="Article 25",
        )

        self.assertEqual(articles.income_article, "Article 10")
        self.assertEqual(articles.relief_article, "Article 25")
        self.assertNotIn("Article 25", articles.income_article)

    def test_fsi_tr_aggregates_after_source_wise_caps(self):
        result = calculate_fsi_tr(
            (
                ForeignSourceTaxLine(
                    source_id="dividend-1",
                    country_code="US",
                    income_head="other-sources",
                    gross_income=D("100"),
                    actual_foreign_tax=D("25"),
                    treaty_capped_tax=D("25"),
                    indian_tax_attributable=D("30"),
                    articles=TreatyArticles("US", "Article 10", "Article 25"),
                ),
                ForeignSourceTaxLine(
                    source_id="interest-1",
                    country_code="US",
                    income_head="other-sources",
                    gross_income=D("10"),
                    actual_foreign_tax=D("0"),
                    treaty_capped_tax=D("0"),
                    indian_tax_attributable=D("3"),
                    articles=TreatyArticles("US", "Article 11", "Article 25"),
                ),
            )
        )

        self.assertEqual(result.country_totals[0].gross_income, D("110"))
        self.assertEqual(result.country_totals[0].actual_foreign_tax, D("25"))
        self.assertEqual(result.country_totals[0].eligible_credit, D("25"))
        self.assertEqual(len(build_form67_rows(result.lines)), 1)


class Form67WorkflowTests(unittest.TestCase):
    def test_workflow_models_all_states_without_acknowledgement_prerequisite(self):
        states = {
            Form67State.NOT_YET_DUE,
            Form67State.FILED,
            Form67State.ACKNOWLEDGED,
            Form67State.LATE,
            Form67State.INVALID,
        }
        self.assertEqual({state for state in Form67State}, states)
        filed = Form67Workflow(state=Form67State.FILED, acknowledgement_id=None)
        self.assertTrue(filed.itr_can_be_prepared)
        self.assertFalse(filed.has_acknowledgement)


class ScheduleFaTests(unittest.TestCase):
    def _account(self):
        return ScheduleFaAccount(
            account_id="broker-1",
            opened_on=date(2024, 6, 1),
            closed_on=None,
        )

    def _lot(self, **changes):
        values = {
            "lot_id": "lot-1",
            "account_id": "broker-1",
            "entity_id": "issuer-1",
            "nature_of_interest": "listed-equity",
            "acquired_on": date(2024, 6, 1),
            "disposed_on": None,
            "initial_value": D("100"),
            "closing_value": D("120"),
            "gross_income": D("5"),
            "sale_proceeds": D("0"),
            "peak_observations": (
                PeakPriceObservation(
                    observed_on=date(2025, 6, 1),
                    closing_value=D("125"),
                    intraday_high_value=D("150"),
                ),
            ),
        }
        values.update(changes)
        return ForeignAssetLot(**values)

    def _calculate(self, lots=None, a2_rows=None, mappings=None, policy=None):
        return calculate_schedule_fa(
            calendar_year=2025,
            accounts=(self._account(),),
            lots=(self._lot(),) if lots is None else lots,
            a2_rows=(
                ScheduleFaA2Row(
                    account_id="broker-1",
                    peak_balance=D("150"),
                    closing_balance=D("120"),
                    gross_amount_paid_credited=D("5"),
                ),
            )
            if a2_rows is None
            else a2_rows,
            a3_mappings=(
                ScheduleFaA3Mapping(
                    row_id="a3-1",
                    account_id="broker-1",
                    source_lot_ids=("lot-1",),
                ),
            )
            if mappings is None
            else mappings,
            peak_valuation_policy=PeakValuationPolicy.CLOSING_PRICE
            if policy is None
            else policy,
            approved_peak_policy=(
                PeakValuationPolicy.CLOSING_PRICE.value
                if policy is None
                else policy.value
            ),
            approved_mapping_policy="lot-ledger-reversible-aggregation",
        )

    def test_calendar_year_membership_is_not_financial_year_membership(self):
        result = self._calculate()
        self.assertEqual(result.calendar_year, 2025)
        self.assertEqual(result.a3_rows[0].source_lot_ids, ("lot-1",))

        fy_only_lot = self._lot(
            lot_id="lot-fy-only",
            acquired_on=date(2026, 1, 1),
            disposed_on=None,
        )
        result = self._calculate(
            lots=(fy_only_lot,),
            mappings=(),
        )
        self.assertEqual(result.a3_rows, ())

    def test_a2_is_independent_and_cannot_be_omitted(self):
        with self.assertRaises(ForeignValidationError):
            self._calculate(a2_rows=())

    def test_a2_output_preserves_opening_status_and_amount_nature(self):
        result = self._calculate()

        self.assertEqual(result.a2_rows[0].opened_on, date(2024, 6, 1))
        self.assertEqual(result.a2_rows[0].status, "owner")
        self.assertEqual(result.a2_rows[0].nature_of_amount, "N")

    def test_every_calendar_year_lot_maps_once(self):
        with self.assertRaises(ForeignValidationError):
            self._calculate(mappings=())

        duplicate = ScheduleFaA3Mapping(
            row_id="a3-2",
            account_id="broker-1",
            source_lot_ids=("lot-1",),
        )
        with self.assertRaises(ForeignValidationError):
            self._calculate(
                mappings=(
                    ScheduleFaA3Mapping(
                        row_id="a3-1",
                        account_id="broker-1",
                        source_lot_ids=("lot-1",),
                    ),
                    duplicate,
                )
            )

    def test_missing_a3_gross_income_or_sale_proceeds_is_an_error(self):
        with self.assertRaises(ForeignValidationError):
            self._calculate(lots=(self._lot(gross_income=None),))
        with self.assertRaises(ForeignValidationError):
            self._calculate(lots=(self._lot(sale_proceeds=None),))

    def test_peak_policy_is_explicit_and_closing_price_is_not_intraday_high(self):
        closing = self._calculate()
        intraday = self._calculate(policy=PeakValuationPolicy.INTRADAY_HIGH)
        self.assertEqual(closing.a3_rows[0].peak_value, D("125"))
        self.assertEqual(intraday.a3_rows[0].peak_value, D("150"))

    def test_peak_observations_outside_lot_existence_are_ignored(self):
        result = self._calculate(
            lots=(
                self._lot(
                    disposed_on=date(2025, 5, 31),
                    peak_observations=(
                        PeakPriceObservation(
                            observed_on=date(2025, 5, 1),
                            closing_value=D("125"),
                            intraday_high_value=D("150"),
                        ),
                        PeakPriceObservation(
                            observed_on=date(2025, 6, 1),
                            closing_value=D("500"),
                            intraday_high_value=D("600"),
                        ),
                    ),
                ),
            )
        )

        self.assertEqual(result.a3_rows[0].peak_value, D("125"))

    def test_aggregated_peak_is_maximum_daily_group_value_not_sum_of_lot_maxima(self):
        first = self._lot(
            lot_id="lot-1",
            peak_observations=(
                PeakPriceObservation(date(2025, 5, 1), D("100"), D("110")),
                PeakPriceObservation(date(2025, 6, 1), D("50"), D("60")),
            ),
        )
        second = self._lot(
            lot_id="lot-2",
            initial_value=D("80"),
            closing_value=D("90"),
            gross_income=D("2"),
            sale_proceeds=D("0"),
            peak_observations=(
                PeakPriceObservation(date(2025, 5, 1), D("40"), D("45")),
                PeakPriceObservation(date(2025, 6, 1), D("100"), D("120")),
            ),
        )
        result = self._calculate(
            lots=(first, second),
            mappings=(
                ScheduleFaA3Mapping(
                    row_id="a3-aggregate",
                    account_id="broker-1",
                    source_lot_ids=("lot-1", "lot-2"),
                ),
            ),
        )

        self.assertEqual(result.a3_rows[0].peak_value, D("150"))
        self.assertEqual(result.a3_rows[0].entity_id, "issuer-1")
        self.assertEqual(result.a3_rows[0].acquisition_date, date(2024, 6, 1))

    def test_aggregation_cannot_discard_different_acquisition_dates(self):
        with self.assertRaises(ForeignValidationError):
            self._calculate(
                lots=(
                    self._lot(lot_id="lot-1"),
                    self._lot(lot_id="lot-2", acquired_on=date(2025, 1, 1)),
                ),
                mappings=(
                    ScheduleFaA3Mapping(
                        row_id="a3-aggregate",
                        account_id="broker-1",
                        source_lot_ids=("lot-1", "lot-2"),
                    ),
                ),
            )

    def test_a2_values_are_required_not_silent_zeroes(self):
        with self.assertRaises(ForeignValidationError):
            self._calculate(
                a2_rows=(
                    ScheduleFaA2Row(
                        account_id="broker-1",
                        peak_balance=None,
                        closing_balance=D("120"),
                        gross_amount_paid_credited=D("5"),
                    ),
                )
            )

    def test_schedule_fa_output_order_is_input_independent(self):
        account_1 = self._account()
        account_2 = ScheduleFaAccount("broker-2", date(2024, 1, 1), None)
        lot_1 = self._lot(lot_id="lot-1")
        lot_2 = self._lot(
            lot_id="lot-2",
            account_id="broker-2",
            entity_id="issuer-2",
        )
        a2_1 = ScheduleFaA2Row("broker-1", D("150"), D("120"), D("5"))
        a2_2 = ScheduleFaA2Row("broker-2", D("140"), D("110"), D("4"))
        map_1 = ScheduleFaA3Mapping("row-1", "broker-1", ("lot-1",))
        map_2 = ScheduleFaA3Mapping("row-2", "broker-2", ("lot-2",))

        first = calculate_schedule_fa(
            2025,
            (account_1, account_2),
            (lot_1, lot_2),
            (a2_1, a2_2),
            (map_1, map_2),
            PeakValuationPolicy.CLOSING_PRICE,
            approved_peak_policy="closing-price",
            approved_mapping_policy="lot-ledger-reversible-aggregation",
        )
        second = calculate_schedule_fa(
            2025,
            (account_2, account_1),
            (lot_2, lot_1),
            (a2_2, a2_1),
            (map_2, map_1),
            PeakValuationPolicy.CLOSING_PRICE,
            approved_peak_policy="closing-price",
            approved_mapping_policy="lot-ledger-reversible-aggregation",
        )

        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
