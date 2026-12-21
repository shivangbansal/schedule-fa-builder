"""Pure foreign-income, foreign-tax-credit, and Schedule FA calculators."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import Optional, Sequence, Tuple

from ..decimal_context import fixed_decimal_context

class ForeignValidationError(ValueError):
    """Raised when a foreign-tax calculation input is incomplete or inconsistent."""


def _require_text(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ForeignValidationError("%s is required" % field_name)


def _require_date(value: date, field_name: str) -> None:
    if not isinstance(value, date):
        raise ForeignValidationError("%s must be a date" % field_name)


def _require_decimal(value: Optional[Decimal], field_name: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise ForeignValidationError("%s must be a Decimal" % field_name)
    if not value.is_finite():
        raise ForeignValidationError("%s must be finite" % field_name)
    return value


def _require_non_negative(value: Optional[Decimal], field_name: str) -> Decimal:
    result = _require_decimal(value, field_name)
    if result < Decimal("0"):
        raise ForeignValidationError("%s must not be negative" % field_name)
    return result


def _month_end(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1).replace(day=1) - _ONE_DAY
    return date(value.year, value.month + 1, 1) - _ONE_DAY


_ONE_DAY = date(2000, 1, 2) - date(2000, 1, 1)


def _preceding_month_end(event_date: date, field_name: str) -> date:
    _require_date(event_date, field_name)
    return _month_end(date(event_date.year, event_date.month, 1) - _ONE_DAY)


def capital_gains_specified_date(transfer_date: date) -> date:
    """Return Rule 115's specified date for capital gains."""
    return _preceding_month_end(transfer_date, "transfer_date")


def dividend_specified_date(declared_distributed_or_paid_date: date) -> date:
    """Return Rule 115's specified date for a dividend."""
    return _preceding_month_end(
        declared_distributed_or_paid_date,
        "declared_distributed_or_paid_date",
    )


def interest_on_securities_specified_date(due_date: date) -> date:
    """Return Rule 115's specified date for interest on securities."""
    return _preceding_month_end(due_date, "due_date")


def other_os_specified_date(previous_year_end: date) -> date:
    """Return Rule 115's specified date for other income from other sources."""
    _require_date(previous_year_end, "previous_year_end")
    return previous_year_end


class ForeignShareConversionPolicy(str, Enum):
    SINGLE_NET_CONVERSION = "single-net-conversion"
    COMPONENT_CONVERSION = "component-conversion"


@dataclass(frozen=True)
class FxQuote:
    quote_date: date
    rate: Decimal
    source_id: str
    evidence_sha256: str

    def __post_init__(self) -> None:
        _require_date(self.quote_date, "FX quote_date")
        rate = _require_non_negative(self.rate, "FX rate")
        if rate == Decimal("0"):
            raise ForeignValidationError("FX rate must be greater than zero")
        _require_text(self.source_id, "FX source_id")
        if len(self.evidence_sha256) != 64:
            raise ForeignValidationError("FX evidence_sha256 must be a SHA-256 digest")
        try:
            int(self.evidence_sha256, 16)
        except ValueError:
            raise ForeignValidationError("FX evidence_sha256 must be hexadecimal")


@dataclass(frozen=True)
class ForeignShareGainInput:
    """Inputs for a foreign-share disposal under an explicitly selected policy."""

    lot_id: str
    transfer_date: date
    sale_proceeds_foreign: Decimal
    verified_employee_share_basis_foreign: Optional[Decimal]
    transfer_expense_foreign: Decimal
    transfer_quote: FxQuote
    policy_id: ForeignShareConversionPolicy
    basis_quote: Optional[FxQuote] = None


@dataclass(frozen=True)
class ForeignShareGainTraceStep:
    description: str
    amount: Decimal
    exchange_rate: Decimal
    amount_inr: Decimal


@dataclass(frozen=True)
class ForeignShareGainResult:
    policy_id: ForeignShareConversionPolicy
    specified_date: date
    gain_foreign: Decimal
    gain_inr: Decimal
    trace: Tuple[ForeignShareGainTraceStep, ...]


@fixed_decimal_context
def calculate_foreign_share_gain(
    calculation: ForeignShareGainInput,
    approved_policy: str,
) -> ForeignShareGainResult:
    """Calculate a foreign-share gain without selecting a filing policy by default."""
    _require_text(calculation.lot_id, "lot_id")
    specified_date = capital_gains_specified_date(calculation.transfer_date)
    sale_proceeds = _require_non_negative(
        calculation.sale_proceeds_foreign,
        "sale_proceeds_foreign",
    )
    basis = _require_non_negative(
        calculation.verified_employee_share_basis_foreign,
        "verified_employee_share_basis_foreign",
    )
    transfer_expense = _require_non_negative(
        calculation.transfer_expense_foreign,
        "transfer_expense_foreign",
    )
    if calculation.transfer_quote.quote_date != specified_date:
        raise ForeignValidationError(
            "transfer FX quote date must equal the Rule 115 specified date"
        )
    transfer_rate = calculation.transfer_quote.rate
    if not isinstance(calculation.policy_id, ForeignShareConversionPolicy):
        raise ForeignValidationError("policy_id must be a ForeignShareConversionPolicy")
    if approved_policy != calculation.policy_id.value:
        raise ForeignValidationError(
            "Foreign-share calculation policy conflicts with approved policy"
        )

    gain_foreign = sale_proceeds - transfer_expense - basis
    if calculation.policy_id == ForeignShareConversionPolicy.SINGLE_NET_CONVERSION:
        gain_inr = gain_foreign * transfer_rate
        trace = (
            ForeignShareGainTraceStep(
                description="net foreign-currency gain converted at transfer-month rate",
                amount=gain_foreign,
                exchange_rate=transfer_rate,
                amount_inr=gain_inr,
            ),
        )
    else:
        if calculation.basis_quote is None:
            raise ForeignValidationError("basis_quote is required")
        basis_rate = calculation.basis_quote.rate
        proceeds_inr = sale_proceeds * transfer_rate
        expense_inr = transfer_expense * transfer_rate
        basis_inr = basis * basis_rate
        gain_inr = proceeds_inr - expense_inr - basis_inr
        trace = (
            ForeignShareGainTraceStep(
                description="sale proceeds converted at transfer-month rate",
                amount=sale_proceeds,
                exchange_rate=transfer_rate,
                amount_inr=proceeds_inr,
            ),
            ForeignShareGainTraceStep(
                description="transfer expense converted at transfer-month rate",
                amount=transfer_expense,
                exchange_rate=transfer_rate,
                amount_inr=expense_inr,
            ),
            ForeignShareGainTraceStep(
                description="verified employee-share basis converted at basis rate",
                amount=basis,
                exchange_rate=basis_rate,
                amount_inr=basis_inr,
            ),
        )

    return ForeignShareGainResult(
        policy_id=calculation.policy_id,
        specified_date=specified_date,
        gain_foreign=gain_foreign,
        gain_inr=gain_inr,
        trace=trace,
    )


@dataclass(frozen=True)
class ForeignIncome:
    source_id: str
    gross_income: Decimal
    foreign_withholding: Decimal
    net_cash_received: Decimal


@dataclass(frozen=True)
class ForeignIncomeResult:
    source_id: str
    gross_income: Decimal
    foreign_withholding: Decimal
    net_cash_received: Decimal


@fixed_decimal_context
def calculate_gross_foreign_income(income: ForeignIncome) -> ForeignIncomeResult:
    """Validate and retain gross income, withholding, and net cash independently."""
    _require_text(income.source_id, "source_id")
    gross = _require_non_negative(income.gross_income, "gross_income")
    withholding = _require_non_negative(income.foreign_withholding, "foreign_withholding")
    net = _require_non_negative(income.net_cash_received, "net_cash_received")
    if gross - withholding != net:
        raise ForeignValidationError(
            "gross_income minus foreign_withholding must equal net_cash_received"
        )
    return ForeignIncomeResult(
        source_id=income.source_id,
        gross_income=gross,
        foreign_withholding=withholding,
        net_cash_received=net,
    )


@dataclass(frozen=True)
class ForeignTaxCreditInput:
    source_id: str
    actual_foreign_tax: Decimal
    treaty_capped_tax: Decimal
    indian_tax_attributable: Decimal


@dataclass(frozen=True)
class ForeignTaxCreditResult:
    source_id: str
    actual_foreign_tax: Decimal
    treaty_capped_tax: Decimal
    indian_tax_attributable: Decimal
    eligible_credit: Decimal


@fixed_decimal_context
def calculate_source_ftc(calculation: ForeignTaxCreditInput) -> ForeignTaxCreditResult:
    """Calculate Rule 128 credit for one source while preserving actual tax paid."""
    _require_text(calculation.source_id, "source_id")
    actual = _require_non_negative(calculation.actual_foreign_tax, "actual_foreign_tax")
    treaty_capped = _require_non_negative(
        calculation.treaty_capped_tax,
        "treaty_capped_tax",
    )
    attributable = _require_non_negative(
        calculation.indian_tax_attributable,
        "indian_tax_attributable",
    )
    return ForeignTaxCreditResult(
        source_id=calculation.source_id,
        actual_foreign_tax=actual,
        treaty_capped_tax=treaty_capped,
        indian_tax_attributable=attributable,
        eligible_credit=min(actual, treaty_capped, attributable).quantize(
            Decimal("1"),
            rounding=ROUND_HALF_UP,
        ),
    )


@dataclass(frozen=True)
class TreatyArticles:
    """Treaty provisions held by purpose rather than as a combined display string."""

    country_code: str
    income_article: str
    relief_article: str

    def __post_init__(self) -> None:
        _require_text(self.country_code, "country_code")
        _require_text(self.income_article, "income_article")
        _require_text(self.relief_article, "relief_article")
        if self.income_article.lower().count("article") != 1:
            raise ForeignValidationError("income_article must identify one article")
        if self.relief_article.lower().count("article") != 1:
            raise ForeignValidationError("relief_article must identify one article")


@dataclass(frozen=True)
class ForeignSourceTaxLine:
    source_id: str
    country_code: str
    income_head: str
    gross_income: Decimal
    actual_foreign_tax: Decimal
    treaty_capped_tax: Decimal
    indian_tax_attributable: Decimal
    articles: TreatyArticles

    def __post_init__(self) -> None:
        _require_text(self.source_id, "source_id")
        _require_text(self.country_code, "country_code")
        _require_text(self.income_head, "income_head")
        if self.articles.country_code != self.country_code:
            raise ForeignValidationError("Treaty article country must match source country")
        for field_name in (
            "gross_income",
            "actual_foreign_tax",
            "treaty_capped_tax",
            "indian_tax_attributable",
        ):
            _require_non_negative(getattr(self, field_name), field_name)
        if (
            min(
                self.actual_foreign_tax,
                self.treaty_capped_tax,
                self.indian_tax_attributable,
            )
            > 0
            and self.gross_income == 0
        ):
            raise ForeignValidationError(
                "eligible foreign tax credit requires positive gross income"
            )


@dataclass(frozen=True)
class ForeignSourceTaxResult:
    source_id: str
    country_code: str
    income_head: str
    gross_income: Decimal
    actual_foreign_tax: Decimal
    treaty_capped_tax: Decimal
    indian_tax_attributable: Decimal
    eligible_credit: Decimal
    articles: TreatyArticles


@dataclass(frozen=True)
class ForeignCountryTaxTotal:
    country_code: str
    gross_income: Decimal
    actual_foreign_tax: Decimal
    eligible_credit: Decimal


@dataclass(frozen=True)
class FsiTrResult:
    lines: Tuple[ForeignSourceTaxResult, ...]
    country_totals: Tuple[ForeignCountryTaxTotal, ...]
    total_eligible_credit: Decimal

    def __post_init__(self) -> None:
        source_ids = set()
        country_values = {}
        for line in self.lines:
            _require_text(line.source_id, "foreign tax result source_id")
            _require_text(line.country_code, "foreign tax result country_code")
            _require_text(line.income_head, "foreign tax result income_head")
            if line.source_id in source_ids:
                raise ForeignValidationError("duplicate foreign tax result source_id")
            source_ids.add(line.source_id)
            for field_name in (
                "gross_income",
                "actual_foreign_tax",
                "treaty_capped_tax",
                "indian_tax_attributable",
                "eligible_credit",
            ):
                _require_non_negative(getattr(line, field_name), field_name)
            expected_credit = min(
                line.actual_foreign_tax,
                line.treaty_capped_tax,
                line.indian_tax_attributable,
            ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            if line.eligible_credit != expected_credit:
                raise ForeignValidationError(
                    "foreign source eligible credit does not match lower-of caps"
                )
            country = country_values.setdefault(
                line.country_code,
                [Decimal("0"), Decimal("0"), Decimal("0")],
            )
            country[0] += line.gross_income
            country[1] += line.actual_foreign_tax
            country[2] += line.eligible_credit

        expected_country_totals = tuple(
            ForeignCountryTaxTotal(
                country_code=country_code,
                gross_income=values[0],
                actual_foreign_tax=values[1],
                eligible_credit=values[2],
            )
            for country_code, values in sorted(country_values.items())
        )
        if tuple(
            sorted(self.country_totals, key=lambda item: item.country_code)
        ) != expected_country_totals:
            raise ForeignValidationError(
                "foreign country totals do not match source lines"
            )
        expected_total = sum(
            (line.eligible_credit for line in self.lines),
            Decimal("0"),
        )
        if self.total_eligible_credit != expected_total:
            raise ForeignValidationError(
                "total eligible credit does not match source lines"
            )


@dataclass(frozen=True)
class Form67Row:
    source_id: str
    country_code: str
    income_head: str
    gross_income: Decimal
    actual_foreign_tax: Decimal
    eligible_credit_claimed: Decimal
    income_article: str
    relief_article: str


@fixed_decimal_context
def calculate_fsi_tr(
    lines: Sequence[ForeignSourceTaxLine],
) -> FsiTrResult:
    seen = set()
    results = []
    totals = {}
    for line in lines:
        if line.source_id in seen:
            raise ForeignValidationError("duplicate foreign source_id")
        seen.add(line.source_id)
        ftc = calculate_source_ftc(
            ForeignTaxCreditInput(
                source_id=line.source_id,
                actual_foreign_tax=line.actual_foreign_tax,
                treaty_capped_tax=line.treaty_capped_tax,
                indian_tax_attributable=line.indian_tax_attributable,
            )
        )
        result = ForeignSourceTaxResult(
            source_id=line.source_id,
            country_code=line.country_code,
            income_head=line.income_head,
            gross_income=line.gross_income,
            actual_foreign_tax=line.actual_foreign_tax,
            treaty_capped_tax=line.treaty_capped_tax,
            indian_tax_attributable=line.indian_tax_attributable,
            eligible_credit=ftc.eligible_credit,
            articles=line.articles,
        )
        results.append(result)
        country = totals.setdefault(
            line.country_code,
            [Decimal("0"), Decimal("0"), Decimal("0")],
        )
        country[0] += line.gross_income
        country[1] += line.actual_foreign_tax
        country[2] += ftc.eligible_credit
    ordered = tuple(sorted(results, key=lambda item: item.source_id))
    country_totals = tuple(
        ForeignCountryTaxTotal(
            country_code=country_code,
            gross_income=values[0],
            actual_foreign_tax=values[1],
            eligible_credit=values[2],
        )
        for country_code, values in sorted(totals.items())
    )
    return FsiTrResult(
        lines=ordered,
        country_totals=country_totals,
        total_eligible_credit=sum(
            (line.eligible_credit for line in ordered),
            Decimal("0"),
        ),
    )


def build_form67_rows(
    lines: Sequence[ForeignSourceTaxResult],
) -> Tuple[Form67Row, ...]:
    return tuple(
        Form67Row(
            source_id=line.source_id,
            country_code=line.country_code,
            income_head=line.income_head,
            gross_income=line.gross_income,
            actual_foreign_tax=line.actual_foreign_tax,
            eligible_credit_claimed=line.eligible_credit,
            income_article=line.articles.income_article,
            relief_article=line.articles.relief_article,
        )
        for line in sorted(lines, key=lambda item: item.source_id)
        if line.actual_foreign_tax > 0
    )


class Form67State(str, Enum):
    NOT_YET_DUE = "not-yet-due"
    FILED = "filed"
    ACKNOWLEDGED = "acknowledged"
    LATE = "late"
    INVALID = "invalid"


@dataclass(frozen=True)
class Form67Workflow:
    state: Form67State
    acknowledgement_id: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, Form67State):
            raise ForeignValidationError("state must be a Form67State")
        if self.acknowledgement_id is not None:
            _require_text(self.acknowledgement_id, "acknowledgement_id")
        if self.state == Form67State.ACKNOWLEDGED and self.acknowledgement_id is None:
            raise ForeignValidationError(
                "acknowledgement_id is required for an acknowledged Form 67"
            )

    @property
    def has_acknowledgement(self) -> bool:
        return self.acknowledgement_id is not None

    @property
    def itr_can_be_prepared(self) -> bool:
        """An acknowledgement is evidence, not an ITR-preparation prerequisite."""
        return self.state != Form67State.INVALID


class PeakValuationPolicy(str, Enum):
    CLOSING_PRICE = "closing-price"
    INTRADAY_HIGH = "intraday-high"


@dataclass(frozen=True)
class ScheduleFaAccount:
    account_id: str
    opened_on: date
    closed_on: Optional[date]
    status: str = "owner"


@dataclass(frozen=True)
class ScheduleFaA2Row:
    account_id: str
    peak_balance: Optional[Decimal]
    closing_balance: Optional[Decimal]
    gross_amount_paid_credited: Optional[Decimal]
    nature_of_amount: str = "N"


@dataclass(frozen=True)
class ScheduleFaA2Output:
    account_id: str
    status: str
    opened_on: date
    peak_balance: Decimal
    closing_balance: Decimal
    gross_amount_paid_credited: Decimal
    nature_of_amount: str


@dataclass(frozen=True)
class PeakPriceObservation:
    observed_on: date
    closing_value: Decimal
    intraday_high_value: Decimal


@dataclass(frozen=True)
class ForeignAssetLot:
    lot_id: str
    account_id: str
    entity_id: str
    nature_of_interest: str
    acquired_on: date
    disposed_on: Optional[date]
    initial_value: Optional[Decimal]
    closing_value: Optional[Decimal]
    gross_income: Optional[Decimal]
    sale_proceeds: Optional[Decimal]
    peak_observations: Tuple[PeakPriceObservation, ...]


@dataclass(frozen=True)
class ScheduleFaA3Mapping:
    """A reversible A3 aggregation: each row retains its source lot identifiers."""

    row_id: str
    account_id: str
    source_lot_ids: Tuple[str, ...]


@dataclass(frozen=True)
class ScheduleFaA3Row:
    row_id: str
    account_id: str
    entity_id: str
    nature_of_interest: str
    acquisition_date: date
    source_lot_ids: Tuple[str, ...]
    initial_value: Decimal
    peak_value: Decimal
    closing_value: Decimal
    gross_income: Decimal
    sale_proceeds: Decimal


@dataclass(frozen=True)
class ScheduleFaResult:
    calendar_year: int
    peak_valuation_policy: PeakValuationPolicy
    a2_rows: Tuple[ScheduleFaA2Output, ...]
    a3_rows: Tuple[ScheduleFaA3Row, ...]


def _year_bounds(calendar_year: int) -> Tuple[date, date]:
    if not isinstance(calendar_year, int) or isinstance(calendar_year, bool):
        raise ForeignValidationError("calendar_year must be an integer")
    return date(calendar_year, 1, 1), date(calendar_year, 12, 31)


def _is_in_calendar_year(
    start_date: date,
    end_date: Optional[date],
    calendar_year: int,
    field_name: str,
) -> bool:
    _require_date(start_date, "%s start date" % field_name)
    if end_date is not None:
        _require_date(end_date, "%s end date" % field_name)
        if end_date < start_date:
            raise ForeignValidationError("%s end date precedes start date" % field_name)
    year_start, year_end = _year_bounds(calendar_year)
    return start_date <= year_end and (end_date is None or end_date >= year_start)


def _unique_by_id(items: Sequence[object], field_name: str) -> dict:
    result = {}
    for item in items:
        identifier = getattr(item, field_name)
        _require_text(identifier, field_name)
        if identifier in result:
            raise ForeignValidationError("duplicate %s: %s" % (field_name, identifier))
        result[identifier] = item
    return result


def _lot_observations(
    lot: ForeignAssetLot,
    calendar_year: int,
    policy: PeakValuationPolicy,
) -> dict:
    if not lot.peak_observations:
        raise ForeignValidationError("peak observations are required for lot %s" % lot.lot_id)
    year_start, year_end = _year_bounds(calendar_year)
    existence_start = max(lot.acquired_on, year_start)
    existence_end = min(lot.disposed_on or year_end, year_end)
    values = {}
    for observation in lot.peak_observations:
        _require_date(observation.observed_on, "peak observation date")
        if not existence_start <= observation.observed_on <= existence_end:
            continue
        closing = _require_non_negative(
            observation.closing_value,
            "peak observation closing_value",
        )
        intraday = _require_non_negative(
            observation.intraday_high_value,
            "peak observation intraday_high_value",
        )
        if observation.observed_on in values:
            raise ForeignValidationError(
                "duplicate peak observation date for lot %s" % lot.lot_id
            )
        values[observation.observed_on] = (
            closing if policy == PeakValuationPolicy.CLOSING_PRICE else intraday
        )
    if not values:
        raise ForeignValidationError(
            "no peak observation falls within lot %s existence dates" % lot.lot_id
        )
    return values


def _group_peak(
    lots: Sequence[ForeignAssetLot],
    calendar_year: int,
    policy: PeakValuationPolicy,
) -> Decimal:
    observations = {
        lot.lot_id: _lot_observations(lot, calendar_year, policy) for lot in lots
    }
    candidate_dates = sorted(
        {observed_on for values in observations.values() for observed_on in values}
    )
    year_start, year_end = _year_bounds(calendar_year)
    totals = []
    for candidate_date in candidate_dates:
        total = Decimal("0")
        active_lots = 0
        for lot in lots:
            existence_start = max(lot.acquired_on, year_start)
            existence_end = min(lot.disposed_on or year_end, year_end)
            if existence_start <= candidate_date <= existence_end:
                active_lots += 1
                if candidate_date not in observations[lot.lot_id]:
                    raise ForeignValidationError(
                        "A3 aggregation is missing a peak observation for active lot %s on %s"
                        % (lot.lot_id, candidate_date.isoformat())
                    )
                total += observations[lot.lot_id][candidate_date]
        if active_lots:
            totals.append(total)
    if not totals:
        raise ForeignValidationError("A3 aggregation has no valid peak candidate")
    return max(totals)


def _validated_lot(
    lot: ForeignAssetLot,
    accounts: dict,
    calendar_year: int,
) -> bool:
    _require_text(lot.lot_id, "lot_id")
    _require_text(lot.account_id, "lot account_id")
    _require_text(lot.entity_id, "lot entity_id")
    _require_text(lot.nature_of_interest, "lot nature_of_interest")
    if lot.account_id not in accounts:
        raise ForeignValidationError("lot %s references an unknown account" % lot.lot_id)
    in_year = _is_in_calendar_year(
        lot.acquired_on,
        lot.disposed_on,
        calendar_year,
        "lot %s" % lot.lot_id,
    )
    if in_year:
        _require_non_negative(lot.initial_value, "lot initial_value")
        _require_non_negative(lot.closing_value, "lot closing_value")
        _require_non_negative(lot.gross_income, "lot gross_income")
        _require_non_negative(lot.sale_proceeds, "lot sale_proceeds")
    return in_year


@fixed_decimal_context
def calculate_schedule_fa(
    calendar_year: int,
    accounts: Tuple[ScheduleFaAccount, ...],
    lots: Tuple[ForeignAssetLot, ...],
    a2_rows: Tuple[ScheduleFaA2Row, ...],
    a3_mappings: Tuple[ScheduleFaA3Mapping, ...],
    peak_valuation_policy: PeakValuationPolicy,
    approved_peak_policy: str,
    approved_mapping_policy: str,
) -> ScheduleFaResult:
    """Build Schedule FA rows with explicit calendar-year and valuation policy inputs."""
    _year_bounds(calendar_year)
    if not isinstance(peak_valuation_policy, PeakValuationPolicy):
        raise ForeignValidationError(
            "peak_valuation_policy must be a PeakValuationPolicy"
        )
    if approved_peak_policy != peak_valuation_policy.value:
        raise ForeignValidationError(
            "Schedule FA peak policy conflicts with approved policy"
        )
    if approved_mapping_policy != "lot-ledger-reversible-aggregation":
        raise ForeignValidationError(
            "Schedule FA mapping policy is not approved/supported"
        )
    account_by_id = _unique_by_id(accounts, "account_id")
    active_account_ids = set()
    for account in accounts:
        _require_text(account.status, "account status")
        if _is_in_calendar_year(
            account.opened_on,
            account.closed_on,
            calendar_year,
            "account %s" % account.account_id,
        ):
            active_account_ids.add(account.account_id)

    a2_account_ids = set()
    a2_outputs = []
    for row in a2_rows:
        _require_text(row.account_id, "A2 account_id")
        peak_balance = _require_non_negative(row.peak_balance, "A2 peak_balance")
        closing_balance = _require_non_negative(
            row.closing_balance,
            "A2 closing_balance",
        )
        gross_amount = _require_non_negative(
            row.gross_amount_paid_credited,
            "A2 gross_amount_paid_credited",
        )
        if row.nature_of_amount not in {"I", "D", "S", "O", "N"}:
            raise ForeignValidationError("Invalid A2 nature_of_amount")
        if row.account_id not in account_by_id:
            raise ForeignValidationError("A2 row references an unknown account")
        if row.account_id in a2_account_ids:
            raise ForeignValidationError("duplicate A2 account_id: %s" % row.account_id)
        a2_account_ids.add(row.account_id)
        account = account_by_id[row.account_id]
        a2_outputs.append(
            ScheduleFaA2Output(
                account_id=row.account_id,
                status=account.status,
                opened_on=account.opened_on,
                peak_balance=peak_balance,
                closing_balance=closing_balance,
                gross_amount_paid_credited=gross_amount,
                nature_of_amount=row.nature_of_amount,
            )
        )
    if a2_account_ids != active_account_ids:
        raise ForeignValidationError(
            "A2 rows must cover every and only calendar-year foreign account"
        )

    lot_by_id = _unique_by_id(lots, "lot_id")
    active_lot_ids = set()
    for lot in lots:
        if _validated_lot(lot, account_by_id, calendar_year):
            active_lot_ids.add(lot.lot_id)

    mapped_lot_ids = set()
    a3_rows = []
    row_ids = set()
    for mapping in a3_mappings:
        _require_text(mapping.row_id, "A3 row_id")
        _require_text(mapping.account_id, "A3 account_id")
        if mapping.row_id in row_ids:
            raise ForeignValidationError("duplicate A3 row_id: %s" % mapping.row_id)
        if mapping.account_id not in active_account_ids:
            raise ForeignValidationError(
                "A3 row %s references a non-calendar-year account" % mapping.row_id
            )
        if not mapping.source_lot_ids:
            raise ForeignValidationError("A3 row %s has no source lots" % mapping.row_id)
        row_lots = []
        for lot_id in sorted(mapping.source_lot_ids):
            _require_text(lot_id, "A3 source lot_id")
            if lot_id not in active_lot_ids:
                raise ForeignValidationError(
                    "A3 row %s references a non-calendar-year lot" % mapping.row_id
                )
            if lot_id in mapped_lot_ids:
                raise ForeignValidationError(
                    "lot %s maps more than once to Schedule FA A3" % lot_id
                )
            lot = lot_by_id[lot_id]
            if lot.account_id != mapping.account_id:
                raise ForeignValidationError(
                    "A3 row %s aggregates lots from another account" % mapping.row_id
                )
            mapped_lot_ids.add(lot_id)
            row_lots.append(lot)
        row_ids.add(mapping.row_id)
        aggregation_keys = {
            (
                lot.entity_id,
                lot.nature_of_interest,
                lot.acquired_on,
            )
            for lot in row_lots
        }
        if len(aggregation_keys) != 1:
            raise ForeignValidationError(
                "A3 aggregation cannot discard entity, nature, or acquisition date"
            )
        entity_id, nature_of_interest, acquisition_date = next(iter(aggregation_keys))
        a3_rows.append(
            ScheduleFaA3Row(
                row_id=mapping.row_id,
                account_id=mapping.account_id,
                entity_id=entity_id,
                nature_of_interest=nature_of_interest,
                acquisition_date=acquisition_date,
                source_lot_ids=tuple(sorted(mapping.source_lot_ids)),
                initial_value=sum(
                    (_require_non_negative(lot.initial_value, "lot initial_value") for lot in row_lots),
                    Decimal("0"),
                ),
                peak_value=_group_peak(
                   row_lots,
                   calendar_year,
                   peak_valuation_policy,
                ),
                closing_value=sum(
                    (_require_non_negative(lot.closing_value, "lot closing_value") for lot in row_lots),
                    Decimal("0"),
                ),
                gross_income=sum(
                    (_require_non_negative(lot.gross_income, "lot gross_income") for lot in row_lots),
                    Decimal("0"),
                ),
                sale_proceeds=sum(
                    (_require_non_negative(lot.sale_proceeds, "lot sale_proceeds") for lot in row_lots),
                    Decimal("0"),
                ),
            )
        )
    if mapped_lot_ids != active_lot_ids:
        missing = sorted(active_lot_ids - mapped_lot_ids)
        unexpected = sorted(mapped_lot_ids - active_lot_ids)
        raise ForeignValidationError(
            "each calendar-year lot must map exactly once to A3; missing=%s unexpected=%s"
            % (missing, unexpected)
        )

    return ScheduleFaResult(
        calendar_year=calendar_year,
        peak_valuation_policy=peak_valuation_policy,
        a2_rows=tuple(sorted(a2_outputs, key=lambda item: item.account_id)),
        a3_rows=tuple(sorted(a3_rows, key=lambda item: item.row_id)),
    )
