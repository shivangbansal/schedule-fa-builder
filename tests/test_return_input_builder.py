import unittest
from datetime import date
from decimal import Decimal

from itr_engine.manual_inputs import ManualForeignTaxInput
from itr_engine.policies import load_policy_set
from itr_engine.return_input_builder import (
    CapitalGainRecordFact,
    EventFact,
    ReturnInputBuilder,
)


D = Decimal


def _approved(decision_id, value, evidence_refs=("synthetic-evidence",)):
    return {
        "decision_id": decision_id,
        "status": "approved",
        "value": value,
        "rationale": "synthetic",
        "approver": "synthetic-reviewer",
        "approved_at": "2026-07-13",
        "ay_scope": ["2026-27"],
        "evidence_refs": list(evidence_refs),
        "alternatives": ["synthetic-alternative"],
        "review_trigger": "synthetic",
    }


ALL_DECISIONS = (
    _approved("residential-status", "ROR"),
    _approved("filing-date", "2026-07-20"),
    _approved("activity-facts", "intraday_count=0;fno_count=0;other_business_income_present=false"),
    _approved("form67-state", "not-yet-due"),
    _approved("form67-acknowledgement-id", "none"),
    _approved("capital-loss-brought-forward", "brought_stcl=0;brought_ltcl=0"),
    _approved("interest-234a", "0"),
    _approved("fee-234f", "0"),
    _approved("house-property-income", "0"),
    _approved("old-regime-salary-income", "900000"),
    _approved("salary-exemptions-reviewed", "true"),
    _approved("tds-tcs", "0"),
    _approved("advance-tax-payments", "none"),
    _approved("self-assessment-payments", "none"),
)


def _policies(overrides=()):
    decisions = {item["decision_id"]: item for item in ALL_DECISIONS}
    for item in overrides:
        decisions[item["decision_id"]] = item
    return load_policy_set({"version": "policy:test", "decisions": list(decisions.values())})


def _manual_foreign_tax_input(source_id="foreign-1", evidence_id="evidence:pdf:" + "cd" * 32):
    return ManualForeignTaxInput(
        source_id=source_id,
        evidence_id=evidence_id,
        source_locator="page:1,box:2+7a",
        country_code="US",
        income_component="dividend",
        gross_income_inr=D("40000"),
        actual_foreign_tax_inr=D("10000"),
        treaty_rate=D("0.25"),
        income_article="Article 10",
        relief_article="Article 25",
        reviewed_by="synthetic-reviewer",
        reviewed_at="2026-07-13",
    )


class ReturnInputBuilderTests(unittest.TestCase):
    def _builder(self, **kwargs):
        defaults = dict(
            ay="2026-27",
            events=(),
            capital_gain_records=(),
            policies=_policies(),
            manual_foreign_tax_inputs=(),
            known_evidence_ids=(),
            new_regime_standard_deduction=D("75000"),
            old_regime_standard_deduction=D("50000"),
            schedule_fa_complete=True,
            schedule_fa_component_ids=(),
        )
        defaults.update(kwargs)
        return ReturnInputBuilder(**defaults)

    def test_happy_path_produces_every_required_field_with_no_blockers(self):
        events = (
            EventFact(
                event_id="event:salary:1",
                event_date=date(2025, 4, 1),
                institution="employer-aggregate",
                income_asset_type="salary",
                indian_tax_classification="salary",
                gross_amount=D("1500000"),
            ),
            EventFact(
                event_id="event:bank-interest:1",
                event_date=date(2025, 6, 1),
                institution="bank",
                income_asset_type="bank-interest",
                indian_tax_classification="other-sources",
                gross_amount=D("5000"),
            ),
            EventFact(
                event_id="event:dividend:1",
                event_date=date(2025, 12, 1),
                institution="domestic-broker",
                income_asset_type="domestic-dividend",
                indian_tax_classification="other-sources",
                gross_amount=D("50000"),
            ),
            EventFact(
                event_id="event:prefill:1",
                event_date=date(2025, 6, 1),
                institution="government-prefill",
                income_asset_type="bank-interest",
                indian_tax_classification="other-sources",
                gross_amount=D("0"),
            ),
            EventFact(
                event_id="event:disposal:stcg:1",
                event_date=date(2025, 5, 1),
                institution="domestic-broker",
                income_asset_type="equity",
                indian_tax_classification="stcg",
                gross_amount=D("100000"),
                cost_basis=D("80000"),
                transfer_expense=D("500"),
            ),
        )
        result = self._builder(
            events=events,
            manual_foreign_tax_inputs=(_manual_foreign_tax_input(),),
            known_evidence_ids=("evidence:pdf:" + "cd" * 32,),
        ).build()

        self.assertEqual(result.blockers, ())
        self.assertTrue(result.complete)
        for field_name in (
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
        ):
            self.assertIn(field_name, result.fields, field_name)

        buckets = result.fields["capital_gain_buckets"].value
        self.assertEqual(len(buckets), 1)
        self.assertEqual(buckets[0]["category"], "111A")
        self.assertEqual(Decimal(buckets[0]["timing"][buckets[0]["timing_dates"][0]["period"]]), D("19500"))

        other_sources_income = Decimal(result.fields["other_sources_income"].value)
        # domestic interest(5000) + dividend(50000) + domestic-other(0, prefill-confirmed)
        # + foreign dividend gross(40000, bridged as "other", no per-event date) = 95000
        self.assertEqual(other_sources_income, D("95000"))
        foreign_line = result.fields["foreign_tax_lines"].value[0]
        self.assertEqual(foreign_line["income_component"], "other")

    def test_missing_salary_event_blocks_without_inventing_zero(self):
        result = self._builder().build()
        self.assertFalse(result.complete)
        self.assertTrue(
            any(b.blocker_id == "return-input:salary-income-missing" for b in result.blockers)
        )
        self.assertNotIn("salary_income_by_regime", result.fields)

    def test_salary_is_per_user_and_does_not_double_apply_standard_deduction(self):
        event = EventFact(
            event_id="event:salary:1",
            event_date=date(2025, 4, 1),
            institution="employer-aggregate",
            income_asset_type="salary",
            indian_tax_classification="salary",
            gross_amount=D("1000000"),
        )

        result = self._builder(events=(event,)).build()

        self.assertEqual(
            result.fields["salary_income_by_regime"].value,
            {"new": "1000000", "old": "900000"},
        )

    def test_salary_exemption_review_is_required_per_user(self):
        policies = load_policy_set(
            {
                "version": "policy:test",
                "decisions": [
                    item
                    for item in [dict(entry) for entry in ALL_DECISIONS]
                    if item["decision_id"] != "salary-exemptions-reviewed"
                ],
            }
        )
        event = EventFact(
            event_id="event:salary:1",
            event_date=date(2025, 4, 1),
            institution="employer-aggregate",
            income_asset_type="salary",
            indian_tax_classification="salary",
            gross_amount=D("1000000"),
        )

        result = self._builder(events=(event,), policies=policies).build()

        blocker = next(
            item
            for item in result.blockers
            if item.blocker_id
            == "return-input:policy:salary-exemptions-reviewed"
        )
        self.assertEqual(blocker.resolution_kind, "policy-approval")

    def test_missing_other_sources_coverage_blocks_without_inventing_zero(self):
        events = (
            EventFact(
                event_id="event:salary:1",
                event_date=date(2025, 4, 1),
                institution="employer-aggregate",
                income_asset_type="salary",
                indian_tax_classification="salary",
                gross_amount=D("1000000"),
            ),
        )
        result = self._builder(events=events).build()
        self.assertFalse(result.complete)
        self.assertTrue(
            any(
                b.blocker_id == "return-input:other-sources-other-income-coverage"
                for b in result.blockers
            )
        )

    def test_unverified_manual_foreign_tax_evidence_blocks(self):
        events = (
            EventFact(
                event_id="event:salary:1",
                event_date=date(2025, 4, 1),
                institution="employer-aggregate",
                income_asset_type="salary",
                indian_tax_classification="salary",
                gross_amount=D("1000000"),
            ),
            EventFact(
                event_id="event:prefill:1",
                event_date=date(2025, 6, 1),
                institution="government-prefill",
                income_asset_type="bank-interest",
                indian_tax_classification="other-sources",
                gross_amount=D("0"),
            ),
        )
        result = self._builder(
            events=events,
            manual_foreign_tax_inputs=(_manual_foreign_tax_input(),),
            known_evidence_ids=("evidence:pdf:" + "00" * 32,),  # different evidence id
        ).build()
        self.assertFalse(result.complete)
        self.assertTrue(
            any(
                b.blocker_id == "return-input:foreign-tax-manual-input-evidence-unverified"
                for b in result.blockers
            )
        )
        self.assertNotIn("foreign_tax_lines", result.fields)

    def test_current_year_capital_loss_is_blocked_not_forced_into_a_bucket(self):
        events = (
            EventFact(
                event_id="event:salary:1",
                event_date=date(2025, 4, 1),
                institution="employer-aggregate",
                income_asset_type="salary",
                indian_tax_classification="salary",
                gross_amount=D("1000000"),
            ),
            EventFact(
                event_id="event:prefill:1",
                event_date=date(2025, 6, 1),
                institution="government-prefill",
                income_asset_type="bank-interest",
                indian_tax_classification="other-sources",
                gross_amount=D("0"),
            ),
            EventFact(
                event_id="event:disposal:stcg:loss",
                event_date=date(2025, 5, 1),
                institution="domestic-broker",
                income_asset_type="equity",
                indian_tax_classification="stcg",
                gross_amount=D("100"),
                cost_basis=D("500"),
                transfer_expense=D("10"),
            ),
        )
        result = self._builder(events=events).build()
        self.assertFalse(result.complete)
        self.assertTrue(
            any(
                b.blocker_id == "return-input:capital-gains-current-year-loss-unsupported"
                for b in result.blockers
            )
        )
        self.assertNotIn("capital_gain_buckets", result.fields)

    def test_unapproved_policy_decision_blocks_with_policy_approval_kind(self):
        overrides = (_approved("residential-status", "ROR"),)
        policies = load_policy_set(
            {
                "version": "policy:test",
                "decisions": [
                    item
                    for item in [dict(entry) for entry in ALL_DECISIONS]
                    if item["decision_id"] != "residential-status"
                ],
            }
        )
        events = (
            EventFact(
                event_id="event:salary:1",
                event_date=date(2025, 4, 1),
                institution="employer-aggregate",
                income_asset_type="salary",
                indian_tax_classification="salary",
                gross_amount=D("1000000"),
            ),
            EventFact(
                event_id="event:prefill:1",
                event_date=date(2025, 6, 1),
                institution="government-prefill",
                income_asset_type="bank-interest",
                indian_tax_classification="other-sources",
                gross_amount=D("0"),
            ),
        )
        result = self._builder(events=events, policies=policies).build()
        self.assertFalse(result.complete)
        blocker = next(
            b for b in result.blockers if b.blocker_id == "return-input:policy:residential-status"
        )
        self.assertEqual(blocker.resolution_kind, "policy-approval")

    def test_itr3_activity_is_named_as_unsupported_scope(self):
        result = self._builder(
            policies=_policies(
                (
                    _approved(
                        "activity-facts",
                        "intraday_count=0;fno_count=1;other_business_income_present=false",
                    ),
                )
            )
        ).build()

        blocker = next(
            item
            for item in result.blockers
            if item.blocker_id == "return-input:unsupported-itr-form"
        )
        self.assertEqual(blocker.resolution_kind, "human-review")
        self.assertEqual(result.fields["selected_itr_form"].value, "ITR-3")

    def test_missing_house_property_fact_is_a_named_policy_blocker(self):
        policies = load_policy_set(
            {
                "version": "policy:test",
                "decisions": [
                    item
                    for item in [dict(entry) for entry in ALL_DECISIONS]
                    if item["decision_id"] != "house-property-income"
                ],
            }
        )

        result = self._builder(policies=policies).build()

        blocker = next(
            item
            for item in result.blockers
            if item.blocker_id
            == "return-input:policy:house-property-income"
        )
        self.assertEqual(blocker.resolution_kind, "policy-approval")


if __name__ == "__main__":
    unittest.main()
