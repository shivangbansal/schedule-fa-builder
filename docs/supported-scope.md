# Supported Scope

This matrix is the up-front contract for a new taxpayer profile. It lists what the engine currently
automates, what it accepts through a typed reviewed input, and what blocks. Resolution actors and
blocker categories are defined once in [human-in-the-loop.md](human-in-the-loop.md).

## Income heads and filing scope

| Area | Current support | New taxpayer requirement | Blocker when incomplete |
|---|---|---|---|
| Salary / Form 24Q prefill | Parsed and normalized; new-regime taxable salary is evidence-derived | Provide readable prefill/Form 16 data; approve old-regime salary and exemption review separately | `new-source-evidence`, `manual-data-entry`, or `policy-approval` |
| Section 10 exemptions, including 10(14) | Generic evidence amount is preserved; eligibility/sub-limits require per-user review | Review source line, statutory eligibility, and limit; never copy a filed return | `salary-exemptions-not-reviewed` |
| House property | Compute primitives exist; no complete evidence parser | Enter reviewed typed income/loss or add a parser | `policy-approval` / `new-parser` |
| Domestic capital gains | Zerodha trades parse; tax calculation exists | Resolve allowable transfer expenses and security identity | `manual-data-entry` / `new-parser` |
| Foreign capital gains | INDMoney typed rows and foreign-share primitives exist | Provide verified basis, Rule 115 policy, dated disposal facts | `policy-approval` / `manual-data-entry` |
| Bank interest | Supported CSV and legacy XLS layouts | Add a parser for a different bank layout | `new-parser` |
| Dividends / other sources | Dated Zerodha/INDMoney/Fidelity events supported where readable | Resolve missing dates and source conflicts | `manual-data-entry` / `human-decision` |
| FTC / Form 67 | Source facts, typed manual bridge, compute-derived Indian tax, lower-of caps | Provide reviewed INR source facts and approve treaty/article policy | `manual-data-entry` / `policy-approval` |
| Schedule FA (standalone build) | `itr schedule fa` builds A2/A3 from the normalized ledger; see [schedules/schedule-fa.md](schedules/schedule-fa.md) | Approve the FA policies; supply reviewed account facts | blocker-specific; report lists each |
| Schedule FA - INDMoney A2/A3 | Typed from the vendor `Schedule FA` sheet, including A2 status, opening date, and nature; sheet must be as on 31 December | Provide the consolidated report | `indmoney-schedule-fa-*`, `*-schedule-fa-row` |
| Schedule FA - Fidelity open lots | Valued per lot from evidence-bound prices, FX, and dividends (`--valuation-inputs`) with a reviewed lot-account mapping; A2 derived from lots or typed | Supply valuation inputs and lot-account facts; approve `fa-dividend-entitlement` | `schedule-fa-valuation-*`, `schedule-fa-a2-*` |
| Schedule FA - lots sold during the year | Not supported | Extend disposal-date normalization and valuation | `schedule-fa-closed-lots-unsupported` (`new-parser`) |
| Intraday / F&O / other business income | Form eligibility detects ITR-3; filing artifacts unsupported | Use an ITR-3-capable implementation | `unsupported-itr-form` (`human-review`) |
| ITR-2 portal artifacts | Supported after all inputs/policies are ready | Resolve every blocker before compute | blocker-specific |
| ITR-3 and other return forms | Not supported | Extend form/schedule/artifact layers | `human-review` / `new-parser` |

## Registered source parsers

| Source family | Registered layouts | Status |
|---|---|---|
| Government prefill / Form 24Q / Form 26AS aggregate JSON | Expected portal prefill structure | Automated |
| Domestic bank | Label-based CSV; supported legacy XLS | Automated for registered layouts |
| Zerodha | Tax P&L/tradewise/dividend/debit-credit XLSX | Parsed; some downstream expense allocation remains blocked |
| Fidelity | Open/closed lots CSV; supported statement text | Open lots valued for Schedule FA; closed lots block Schedule FA |
| INDMoney | Consolidated XLSX including income, gains, FA, FSI/Form 67/TR | Automated for tested layouts; trading remains blocked |
| IRS Form 1042-S | Fixed box-coordinate PDF with copy deduplication/invariants | Automated USD extraction; reviewed INR conversion may be required |
| Unknown broker, bank, PDF, CSV, XLS/XLSX layout | No registered parser | Named blocker; never treated as zero |

## Per-user decisions, never defaults

- Both regimes are computed from that user's inputs; the election is an approved policy.
- Residential status is an approved evidence-backed decision.
- Old-regime salary and section 10 exemption eligibility are reviewed per taxpayer.
- Rule 115 method, Schedule FA peak/mapping policy, DTAA article/rate, and ambiguous charge
  classification are explicit approved decisions.
- Activity facts determine ITR-2 versus ITR-3; an ITR-3 result blocks this engine's artifact path.

Values shown in policy templates are proposed examples, not active defaults. A new taxpayer onboards
by adding evidence, a tested parser, or a provenance-bound typed input - never by editing tax logic
or hardcoding their figures in `src/`, `rules/`, tests, or documentation.

## Known generality limits

Schedule FA-specific limits are listed in
[schedules/schedule-fa.md](schedules/schedule-fa.md#limitations-explicit-not-assumptions).

- Fidelity Schedule FA disposals in the calendar year (closed lots), and more than one lot account.
- Event-level capital-gain timing for general section 234C scenarios.
- Exact portal component-rounding stages.
- Historical old-regime scenario oracles.

These limits do not become implicit assumptions. They remain named blockers/open questions until
the corresponding parser, model, official rule, or reviewed typed input exists.
