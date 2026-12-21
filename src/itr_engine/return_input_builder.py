"""Deterministic, source-linked builder for return-input.json / provenance / derivations.

``ReturnInputBuilder`` turns typed ledger facts (already loaded from the run's active
SQLite store), approved policies, and the reviewed manual foreign-tax bridge into the
exact JSON shape ``cli._return_input`` already parses. For every ``ReturnComputationInput``
field it either finds a real, non-fabricated derivation (a sum over real ledger records, an
approved policy decision, or a pure function of another already-derived field) or it emits a
named :class:`~itr_engine.models.Blocker` and leaves the field out entirely -- it never
substitutes an invented zero or copies a value from a filed return.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .compute.capital_gains import timing_period
from .compute.eligibility import ActivityFacts, applicable_itr_form
from .manual_inputs import ManualForeignTaxInput, unverifiable_evidence_source_ids
from .models import Blocker, BlockerSeverity
from .policies import PolicySet

ZERO = Decimal("0")

REQUIRED_FIELDS = (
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

# Domestic (STT-paid, listed-equity) disposal classifications map onto the special-rate
# buckets the engine already knows how to tax; everything else that reaches capital gains
# via a foreign broker is not STT-paid and is therefore taxed at slab rate (normal income).
DOMESTIC_DISPOSAL_CATEGORY = {"stcg": ("111A", "short"), "ltcg": ("112A", "long")}
FOREIGN_LTCG_CATEGORY = ("112-foreign", "long")


@dataclass(frozen=True)
class FieldSource:
    """A field value plus the real ledger/policy facts it was derived from."""

    value: object
    locator: str
    component_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class EventFact:
    event_id: str
    event_date: Optional[date]
    institution: str
    income_asset_type: str
    indian_tax_classification: str
    gross_amount: Optional[Decimal]
    cost_basis: Optional[Decimal] = None
    transfer_expense: Optional[Decimal] = None


@dataclass(frozen=True)
class CapitalGainRecordFact:
    record_id: str
    category: str
    sale_date: Optional[date]
    reported_gain: Optional[Decimal]


@dataclass(frozen=True)
class BuildResult:
    fields: Dict[str, FieldSource]
    blockers: Tuple[Blocker, ...]

    @property
    def complete(self) -> bool:
        return not self.blockers and set(self.fields) == set(REQUIRED_FIELDS)


def _parse_kv(value: str) -> Dict[str, str]:
    result = {}
    for chunk in value.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        key, _, raw = chunk.partition("=")
        result[key.strip()] = raw.strip()
    return result


class ReturnInputBuilder:
    def __init__(
        self,
        ay: str,
        events: Sequence[EventFact],
        capital_gain_records: Sequence[CapitalGainRecordFact],
        policies: PolicySet,
        manual_foreign_tax_inputs: Sequence[ManualForeignTaxInput],
        known_evidence_ids: Sequence[str],
        new_regime_standard_deduction: Decimal,
        old_regime_standard_deduction: Decimal,
        schedule_fa_complete: bool,
        schedule_fa_component_ids: Sequence[str] = (),
    ) -> None:
        self._ay = ay
        self._events = tuple(events)
        self._capital_gain_records = tuple(capital_gain_records)
        self._policies = policies
        self._manual_foreign_tax_inputs = tuple(manual_foreign_tax_inputs)
        self._known_evidence_ids = frozenset(known_evidence_ids)
        self._new_std_ded = new_regime_standard_deduction
        self._old_std_ded = old_regime_standard_deduction
        self._schedule_fa_complete = schedule_fa_complete
        self._schedule_fa_component_ids = tuple(sorted(schedule_fa_component_ids))
        self._fields: Dict[str, FieldSource] = {}
        self._blockers: List[Blocker] = []

    def build(self) -> BuildResult:
        self._derive_other_sources_and_dividends()
        self._derive_salary()
        self._derive_chapter_via_deductions()
        self._derive_capital_gains()
        self._derive_foreign_tax()
        self._derive_administrative_policy_fields()
        self._derive_activity_facts_and_itr_form()
        self._derive_manual_data_entry_facts()
        self._finalize_other_sources_aggregate()
        self._fields["schedule_fa_complete"] = FieldSource(
            value=self._schedule_fa_complete,
            locator="schedule-fa-bridge:complete=%s" % self._schedule_fa_complete,
            component_ids=self._schedule_fa_component_ids,
        )
        return BuildResult(fields=dict(self._fields), blockers=tuple(self._blockers))

    def _block(self, blocker_id, section, requirement, reason, resolution_kind):
        self._blockers.append(
            Blocker(
                blocker_id="return-input:%s" % blocker_id,
                ay=self._ay,
                section=section,
                severity=BlockerSeverity.BLOCKING,
                requirement=requirement,
                reason=reason,
                resolution_kind=resolution_kind,
            )
        )

    def _policy_value(self, decision_id: str) -> Optional[str]:
        try:
            return self._policies.require_approved(decision_id, self._ay)
        except ValueError as error:
            self._block(
                "policy:%s" % decision_id,
                "Policy",
                "Approved policy decision: %s" % decision_id,
                str(error),
                "policy-approval",
            )
            return None

    # ------------------------------------------------------------------
    # Other Sources (interest / dividend / other) + dividend timing
    # ------------------------------------------------------------------
    def _require_dated(self, events: Sequence[EventFact], section: str) -> List[EventFact]:
        """Split events into those with a usable event_date, blocking the rest.

        A missing event_date is a genuine ledger-normalization gap (not currently
        enforced by ``ledger.missing_event_blockers`` for every event type), so it must
        surface here rather than crash on ``timing_period``/``.isoformat()``.
        """
        dated = []
        for event in events:
            if event.event_date is None:
                self._block(
                    "event-date-missing:%s" % event.event_id,
                    section,
                    "event_date for %s" % event.event_id,
                    "economic_events row has no event_date; timing cannot be derived",
                    "manual-data-entry",
                )
                continue
            dated.append(event)
        return dated

    def _require_gross_amount(self, events: Sequence[EventFact], section: str) -> List[EventFact]:
        """Split events into those with a usable gross_amount, blocking the rest.

        ``ledger.missing_event_blockers`` already requires this for an "income" event,
        but this derivation must not depend on that gate alone, and must never silently
        sum ``None`` as zero.
        """
        valued = []
        for event in events:
            if event.gross_amount is None:
                self._block(
                    "gross-amount-missing:%s" % event.event_id,
                    section,
                    "gross_amount for %s" % event.event_id,
                    "economic_events row has no gross_amount; treating it as zero would "
                    "understate income",
                    "manual-data-entry",
                )
                continue
            valued.append(event)
        return valued

    def _derive_other_sources_and_dividends(self) -> None:
        domestic = self._require_gross_amount(
            [
                event
                for event in self._events
                if event.indian_tax_classification == "other-sources"
            ],
            "Other Sources",
        )
        interest_events = [e for e in domestic if e.income_asset_type == "bank-interest"]
        dividend_events = self._require_dated(
            [e for e in domestic if e.income_asset_type == "domestic-dividend"],
            "Other Sources",
        )
        other_events = [
            e
            for e in domestic
            if e.income_asset_type not in ("bank-interest", "domestic-dividend")
        ]
        prefill_events = [e for e in domestic if e.institution == "government-prefill"]

        interest_total = sum((e.gross_amount for e in interest_events), ZERO)
        dividend_total = sum((e.gross_amount for e in dividend_events), ZERO)
        other_total = sum((e.gross_amount for e in other_events), ZERO)

        self._fields["other_sources_interest_income"] = FieldSource(
            value=str(interest_total),
            locator="sum:other-sources:bank-interest",
            component_ids=tuple(sorted(e.event_id for e in interest_events)),
        )

        if other_events:
            self._fields["other_sources_other_income"] = FieldSource(
                value=str(other_total),
                locator="sum:other-sources:other",
                component_ids=tuple(sorted(e.event_id for e in other_events)),
            )
        elif prefill_events:
            self._fields["other_sources_other_income"] = FieldSource(
                value=str(ZERO),
                locator=(
                    "zero:other-sources:other:confirmed-by-government-prefill-coverage"
                ),
                component_ids=tuple(sorted(e.event_id for e in prefill_events)),
            )
        else:
            self._block(
                "other-sources-other-income-coverage",
                "Other Sources",
                "Confirmed absence of Other Sources income beyond interest/dividend",
                "No government-prefill (AIS/26AS) source event exists to positively confirm "
                "there is no further Other Sources income; treating it as zero without that "
                "confirmation would be a silent zero",
                "new-source-evidence",
            )

        dividend_income = tuple(
            {
                "category": "dividend",
                "accrual_date": event.event_date.isoformat(),
                "amount": str(event.gross_amount),
                "source_id": event.event_id,
            }
            for event in sorted(
                dividend_events, key=lambda item: (item.event_date, item.event_id)
            )
        )
        self._dividend_dated_income = dividend_income
        self._dividend_ids = tuple(sorted(e.event_id for e in dividend_events))
        self._interest_ids = tuple(sorted(e.event_id for e in interest_events))
        self._other_ids = tuple(sorted(e.event_id for e in (other_events or prefill_events)))
        self._other_sources_totals = {
            "interest": interest_total,
            "dividend": dividend_total,
            "other": other_total if (other_events or prefill_events) else None,
        }

    # ------------------------------------------------------------------
    # Salary
    # ------------------------------------------------------------------
    def _derive_salary(self) -> None:
        salary_events = self._require_gross_amount(
            [e for e in self._events if e.indian_tax_classification == "salary"],
            "Salary",
        )
        if not salary_events:
            self._block(
                "salary-income-missing",
                "Salary",
                "At least one normalized salary source event",
                "No economic_events row with indian_tax_classification='salary' exists",
                "new-source-evidence",
            )
            return
        new_regime_taxable_salary = sum(
            (e.gross_amount for e in salary_events),
            ZERO,
        )
        ids = tuple(sorted(e.event_id for e in salary_events))
        exemption_review = self._policy_value("salary-exemptions-reviewed")
        old_regime_raw = self._policy_value("old-regime-salary-income")
        if exemption_review is None or old_regime_raw is None:
            return
        if exemption_review.strip().lower() != "true":
            self._block(
                "salary-exemptions-not-reviewed",
                "Salary",
                "Reviewed section 10 exemption eligibility and limits",
                (
                    "Salary exemptions, including section 10(14), require "
                    "per-taxpayer evidence review before filing"
                ),
                "policy-approval",
            )
            return
        try:
            old_regime_salary = Decimal(old_regime_raw)
        except Exception:
            self._block(
                "old-regime-salary-invalid",
                "Salary",
                "Typed old-regime taxable salary",
                "Approved old-regime salary is not a valid decimal",
                "manual-data-entry",
            )
            return
        if old_regime_salary < ZERO:
            self._block(
                "old-regime-salary-negative",
                "Salary",
                "Non-negative old-regime taxable salary",
                "Approved old-regime salary cannot be negative",
                "manual-data-entry",
            )
            return
        self._fields["salary_income_by_regime"] = FieldSource(
            value={
                "new": str(new_regime_taxable_salary),
                "old": str(old_regime_salary),
            },
            locator=(
                "sum:salary:new-regime-taxable;"
                "policy:old-regime-salary-income;"
                "policy:salary-exemptions-reviewed"
            ),
            component_ids=ids,
        )

    def _derive_chapter_via_deductions(self) -> None:
        # New regime structurally disallows Chapter VI-A (a rule fact, not a claim).
        # Old regime deductions require investment-proof evidence; the ledger has no such
        # fact_type, and an unclaimed deduction is legitimately zero (not a missing fact).
        self._fields["chapter_via_deductions_by_regime"] = FieldSource(
            value={"new": str(ZERO), "old": str(ZERO)},
            locator="rule:new-regime-disallows-chapter-via;old-regime-no-claim-evidence",
        )

    # ------------------------------------------------------------------
    # Capital gains
    # ------------------------------------------------------------------
    def _derive_capital_gains(self) -> None:
        domestic_disposals_dated = self._require_dated(
            [
                e
                for e in self._events
                if e.indian_tax_classification in DOMESTIC_DISPOSAL_CATEGORY
            ],
            "Capital Gains",
        )
        domestic_disposals = []
        for event in domestic_disposals_dated:
            # gross_amount/cost_basis/transfer_expense are all required at the ledger
            # level for a capital-disposal event (ledger.REQUIRED_FIELDS), but this
            # derivation must not silently default a missing value to zero even if that
            # upstream gate is ever bypassed or extended.
            missing = [
                name
                for name in ("gross_amount", "cost_basis", "transfer_expense")
                if getattr(event, name) is None
            ]
            if missing:
                self._block(
                    "capital-disposal-field-missing:%s:%s" % (event.event_id, ",".join(missing)),
                    "Capital Gains",
                    "%s for %s" % (", ".join(missing), event.event_id),
                    "economic_events row is missing %s; treating it as zero would "
                    "misstate the gain" % ", ".join(missing),
                    "manual-data-entry",
                )
                continue
            domestic_disposals.append(event)
        groups: Dict[Tuple[str, str], List[Tuple[str, date, Decimal]]] = {}
        for event in domestic_disposals:
            key = DOMESTIC_DISPOSAL_CATEGORY[event.indian_tax_classification]
            gain = event.gross_amount - event.cost_basis - event.transfer_expense
            groups.setdefault(key, []).append((event.event_id, event.event_date, gain))

        foreign_ltcg_all = [r for r in self._capital_gain_records if r.category.startswith("ltcg")]
        foreign_ltcg = []
        for record in foreign_ltcg_all:
            if record.sale_date is None:
                self._block(
                    "capital-gain-record-sale-date-missing:%s" % record.record_id,
                    "Capital Gains",
                    "sale_date for %s" % record.record_id,
                    "capital_gain_records row has no sale_date; timing cannot be derived",
                    "manual-data-entry",
                )
                continue
            foreign_ltcg.append(record)
        foreign_stcg = [r for r in self._capital_gain_records if r.category.startswith("stcg")]
        if foreign_ltcg:
            groups.setdefault(FOREIGN_LTCG_CATEGORY, []).extend(
                (record.record_id, record.sale_date, record.reported_gain)
                for record in foreign_ltcg
            )

        buckets = []
        loss_groups = []
        for (rate_category, term), items in sorted(groups.items()):
            net = sum((item[2] for item in items), ZERO)
            if net < ZERO:
                loss_groups.append(rate_category)
                continue
            timing = [ZERO] * 5
            timing_dates: Dict[int, date] = {}
            for _record_id, event_date, amount in items:
                period = timing_period(event_date)
                timing[period] += amount
                if period not in timing_dates or event_date > timing_dates[period]:
                    timing_dates[period] = event_date
            buckets.append(
                {
                    "bucket_id": "%s-current" % rate_category.lower(),
                    "category": rate_category,
                    "term": term,
                    "timing": [str(value) for value in timing],
                    "timing_dates": [
                        {"period": period, "date": timing_dates[period].isoformat()}
                        for period in sorted(timing_dates)
                    ],
                }
            )

        if loss_groups:
            self._block(
                "capital-gains-current-year-loss-unsupported",
                "Capital Gains",
                "Filing-path support for a current-year capital loss in rate-category %s"
                % ", ".join(sorted(loss_groups)),
                "finalize_capital_gains only accepts zero current/brought-forward loss "
                "magnitudes for an actual filing computation (aggregate loss set-off via "
                "dated capital-loss buckets is not yet implemented); this run has a net "
                "current-year loss in at least one rate category",
                "human-review",
            )
            return

        bucket_ids = tuple(sorted(item["bucket_id"] for item in buckets))
        component_ids = tuple(
            sorted(
                {event_id for items in groups.values() for event_id, _d, _a in items}
            )
        )
        self._fields["capital_gain_buckets"] = FieldSource(
            value=buckets,
            locator="grouped-sum:capital-disposal:by-rate-category",
            component_ids=component_ids,
        )
        self._fields["capital_losses"] = FieldSource(
            value={
                "current_stcl": "0",
                "current_ltcl": "0",
                "brought_stcl": "0",
                "brought_ltcl": "0",
            },
            locator="rule:finalize-capital-gains-requires-zero-aggregate-loss-magnitudes",
        )
        self._fields["loss_policies"] = FieldSource(
            value={
                "stcl_allocation": "short-first",
                "timing_allocation": "latest-first",
                "bucket_order": list(bucket_ids),
            },
            locator="default:no-current-year-loss-to-allocate",
        )

        normal_cg_total = sum((r.reported_gain for r in foreign_stcg), ZERO)
        self._fields["normal_capital_gain_income"] = FieldSource(
            value=str(normal_cg_total),
            locator="sum:foreign-non-stt-stcg:slab-rate",
            component_ids=tuple(sorted(r.record_id for r in foreign_stcg)),
        )

    # ------------------------------------------------------------------
    # Foreign tax / FTC bridge
    # ------------------------------------------------------------------
    def _derive_foreign_tax(self) -> None:
        domestic_total = self._other_sources_totals
        if not self._manual_foreign_tax_inputs:
            self._fields["foreign_tax_lines"] = FieldSource(value=[], locator="no-manual-foreign-tax-input")
            self._fields["included_foreign_incomes"] = FieldSource(
                value=[], locator="no-manual-foreign-tax-input"
            )
            return
        bad_evidence = unverifiable_evidence_source_ids(
            self._manual_foreign_tax_inputs, self._known_evidence_ids
        )
        if bad_evidence:
            self._block(
                "foreign-tax-manual-input-evidence-unverified",
                "Schedule FSI",
                "Manual foreign-tax input evidence_id present in the active evidence table",
                "evidence_id does not match any evidence_files row in the active run for "
                "source_id(s): %s" % ", ".join(bad_evidence),
                "manual-data-entry",
            )
            return
        foreign_tax_lines = []
        included_foreign_incomes = []
        added_interest = ZERO
        added_other = ZERO
        for entry in self._manual_foreign_tax_inputs:
            treaty_capped_tax = entry.gross_income_inr * entry.treaty_rate
            # An annual 1042-S bridge has no per-event date, so a "dividend"/
            # "dividend-annual" compute component (which requires removing matching
            # amounts from the dated_normal_qualifying_income pool, per
            # return_calc.py:_remove_foreign_source) cannot be satisfied without
            # inventing a transaction date. "other" is the compute graph's flat-scalar
            # component: it only ever adjusts other_sources_other_income and the
            # aggregate, which this annual bridge can do honestly regardless of the
            # entry's real-world dividend/interest/other character.
            compute_component = (
                "interest" if entry.income_component == "interest" else "other"
            )
            foreign_tax_lines.append(
                {
                    "source_id": entry.source_id,
                    "country_code": entry.country_code,
                    "income_head": "other-sources",
                    "income_component": compute_component,
                    "gross_income": str(entry.gross_income_inr),
                    "actual_foreign_tax": str(entry.actual_foreign_tax_inr),
                    "treaty_capped_tax": str(treaty_capped_tax),
                    "income_article": entry.income_article,
                    "relief_article": entry.relief_article,
                }
            )
            included_foreign_incomes.append(
                {
                    "source_id": entry.source_id,
                    "income_head": "other-sources",
                    "gross_income": str(entry.gross_income_inr),
                }
            )
            if compute_component == "interest":
                added_interest += entry.gross_income_inr
            else:
                added_other += entry.gross_income_inr
        ids = tuple(sorted(entry.source_id for entry in self._manual_foreign_tax_inputs))
        self._fields["foreign_tax_lines"] = FieldSource(
            value=foreign_tax_lines,
            locator="manual-foreign-tax-input:bridged",
            component_ids=ids,
        )
        self._fields["included_foreign_incomes"] = FieldSource(
            value=included_foreign_incomes,
            locator="manual-foreign-tax-input:bridged",
            component_ids=ids,
        )
        # Fold the bridged foreign gross income into the India-taxable Other Sources
        # aggregate. Per-event timing is not available from an annual 1042-S bridge, so
        # a genuinely foreign dividend is bridged here as "other" (see compute_component
        # above), not as dated dividend income -- a documented capability gap (this
        # slice does not get its own 234C dividend timing bucket), not a silent drop.
        if added_other:
            if domestic_total["other"] is None:
                self._block(
                    "other-sources-other-income-coverage-with-foreign-bridge",
                    "Other Sources",
                    "A confirmed domestic 'other' Other Sources total to combine with the "
                    "foreign-tax bridge's non-interest component",
                    "The manual foreign-tax input has a non-interest income_component but "
                    "the domestic Other Sources 'other' total is itself blocked, so they "
                    "cannot be safely combined",
                    "new-source-evidence",
                )
            else:
                domestic_total["other"] = domestic_total["other"] + added_other
        domestic_total["interest"] = domestic_total["interest"] + added_interest
        self._foreign_bridge_ids = ids

    # ------------------------------------------------------------------
    # Small administrative/methodology facts sourced from approved policy
    # ------------------------------------------------------------------
    def _derive_administrative_policy_fields(self) -> None:
        residential_status = self._policy_value("residential-status")
        if residential_status is not None:
            self._fields["residential_status"] = FieldSource(
                value=residential_status, locator="policy:residential-status"
            )
        filing_date = self._policy_value("filing-date")
        if filing_date is not None:
            self._fields["filing_date"] = FieldSource(
                value=filing_date, locator="policy:filing-date"
            )
        form67_state = self._policy_value("form67-state")
        form67_ack = self._policy_value("form67-acknowledgement-id")
        if form67_state is not None and form67_ack is not None:
            self._fields["form67"] = FieldSource(
                value={
                    "state": form67_state,
                    "acknowledgement_id": None if form67_ack == "none" else form67_ack,
                },
                locator="policy:form67-state,form67-acknowledgement-id",
            )
        interest_234a = self._policy_value("interest-234a")
        if interest_234a is not None:
            self._fields["interest_234a"] = FieldSource(
                value=interest_234a, locator="policy:interest-234a"
            )
        fee_234f = self._policy_value("fee-234f")
        if fee_234f is not None:
            self._fields["fee_234f"] = FieldSource(value=fee_234f, locator="policy:fee-234f")
        brought_forward = self._policy_value("capital-loss-brought-forward")
        # Recorded for audit visibility; finalize_capital_gains requires these at zero
        # for an actual filing computation (see _derive_capital_gains), so this policy
        # only needs to affirmatively confirm there is nothing to carry forward.
        if brought_forward is not None:
            parsed = _parse_kv(brought_forward)
            if parsed.get("brought_stcl") != "0" or parsed.get("brought_ltcl") != "0":
                self._block(
                    "capital-loss-brought-forward-unsupported",
                    "Capital Gains",
                    "Zero brought-forward capital loss (or a dated-loss-bucket filing path)",
                    "Approved policy capital-loss-brought-forward declares a non-zero "
                    "carry-forward, which finalize_capital_gains cannot apply to an actual "
                    "filing computation yet",
                    "human-review",
                )

    # ------------------------------------------------------------------
    # Activity facts + ITR form (selected_itr_form is a pure function of activity_facts)
    # ------------------------------------------------------------------
    def _derive_activity_facts_and_itr_form(self) -> None:
        raw = self._policy_value("activity-facts")
        if raw is None:
            return
        parsed = _parse_kv(raw)
        try:
            facts = ActivityFacts(
                intraday_count=int(parsed.get("intraday_count", "0")),
                fno_count=int(parsed.get("fno_count", "0")),
                other_business_income_present=parsed.get(
                    "other_business_income_present", "false"
                ).strip().lower()
                == "true",
            )
        except ValueError as error:
            self._block(
                "activity-facts-invalid",
                "Policy",
                "A well-formed activity-facts policy value",
                str(error),
                "policy-approval",
            )
            return
        self._fields["activity_facts"] = FieldSource(
            value={
                "intraday_count": facts.intraday_count,
                "fno_count": facts.fno_count,
                "other_business_income_present": facts.other_business_income_present,
            },
            locator="policy:activity-facts",
        )
        selected_form = applicable_itr_form(facts)
        self._fields["selected_itr_form"] = FieldSource(
            value=selected_form,
            locator="computed:applicable_itr_form(activity_facts)",
        )
        if selected_form != "ITR-2":
            self._block(
                "unsupported-itr-form",
                "Form Eligibility",
                "ITR-2-compatible activity profile",
                (
                    "%s is required by the reviewed activity facts; this engine "
                    "does not generate filing artifacts for that form"
                    % selected_form
                ),
                "human-review",
            )

    # ------------------------------------------------------------------
    # Small typed facts the ledger has no parser/fact_type for yet. These are entered
    # via an approved, evidence-cited policy decision (Form 26AS/AIS/challans/no-property
    # attestation) -- the same "manual-data-entry" pattern docs/human-in-the-loop.md
    # already sanctions for a small typed fact a reliable parser cannot extract.
    # ------------------------------------------------------------------
    def _derive_manual_data_entry_facts(self) -> None:
        house_property = self._policy_value("house-property-income")
        if house_property is not None:
            self._fields["house_property_income"] = FieldSource(
                value=house_property, locator="policy:house-property-income"
            )
        tds_tcs = self._policy_value("tds-tcs")
        if tds_tcs is not None:
            self._fields["tds_tcs"] = FieldSource(value=tds_tcs, locator="policy:tds-tcs")
        for field_name, decision_id in (
            ("advance_tax_payments", "advance-tax-payments"),
            ("self_assessment_payments", "self-assessment-payments"),
        ):
            raw = self._policy_value(decision_id)
            if raw is None:
                continue
            try:
                payments = self._parse_payment_list(raw)
            except ValueError as error:
                self._block(
                    "%s-invalid" % decision_id,
                    "Policy",
                    "A well-formed %s policy value" % decision_id,
                    str(error),
                    "policy-approval",
                )
                continue
            self._fields[field_name] = FieldSource(
                value=payments, locator="policy:%s" % decision_id
            )

    @staticmethod
    def _parse_payment_list(raw: str) -> List[dict]:
        raw = raw.strip()
        if not raw or raw.lower() == "none":
            return []
        payments = []
        for chunk in raw.split(";"):
            chunk = chunk.strip()
            if not chunk:
                continue
            payment_date, _, amount = chunk.partition(":")
            date.fromisoformat(payment_date.strip())
            Decimal(amount.strip())
            payments.append({"date": payment_date.strip(), "amount": amount.strip()})
        return payments

    def _finalize_other_sources_aggregate(self) -> None:
        # dated_normal_qualifying_income and the Other Sources aggregate depend on the
        # dividend/interest/other totals finalized above (including any foreign bridge).
        totals = self._other_sources_totals
        if totals["other"] is None:
            return  # already blocked in _derive_other_sources_and_dividends
        aggregate = totals["interest"] + totals["dividend"] + totals["other"]
        self._fields["other_sources_income"] = FieldSource(
            value=str(aggregate),
            locator="sum:other-sources:interest+dividend+other(+foreign-bridge)",
            component_ids=tuple(
                sorted(set(self._dividend_ids) | set(getattr(self, "_foreign_bridge_ids", ())))
            ),
        )
        self._fields["other_sources_interest_income"] = FieldSource(
            value=str(totals["interest"]),
            locator="sum:other-sources:bank-interest(+foreign-bridge)",
            component_ids=self._fields["other_sources_interest_income"].component_ids,
        )
        if "other_sources_other_income" in self._fields:
            self._fields["other_sources_other_income"] = FieldSource(
                value=str(totals["other"]),
                locator=self._fields["other_sources_other_income"].locator
                + "(+foreign-bridge)",
                component_ids=self._fields["other_sources_other_income"].component_ids,
            )
        self._fields["dated_normal_qualifying_income"] = FieldSource(
            value=list(self._dividend_dated_income),
            locator="events:other-sources:domestic-dividend",
            component_ids=self._dividend_ids,
        )
