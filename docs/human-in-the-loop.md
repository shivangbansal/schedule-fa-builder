# Automated and Human-in-the-Loop Boundary

## Purpose

The engine must state which work it performs deterministically and which work still needs a person
or an LLM-assisted review. A missing fact or unresolved judgment is never converted to zero and is
never hidden behind a successful-looking calculation.

## Fully deterministic and automated

When required inputs and approved policies are present, the engine performs:

- evidence hashing, duplicate detection, and immutable run identity;
- parsing for registered, tested source layouts;
- canonical ledger and provenance generation;
- source reconciliation without silently choosing a winner;
- versioned salary, capital-gain, Other Sources, tax, surcharge, cess, and interest calculations;
- source-wise FTC lower-of calculation after source facts and derived tax nodes are available;
- Schedule FA row arithmetic and completeness invariants;
- canonical artifact serialization, schema checks, business validation, and structural diffing; and
- byte-identical reruns for the same frozen inputs.

## Human or LLM-assisted steps

An LLM may help read, classify, or explain evidence, but a person remains responsible for approving
the result. LLM output is a lead until checked against the source.

| Step | Required actor | Engine behavior |
|---|---|---|
| Supply an unreadable/encrypted/scanned document | Human | `new-source-evidence` or `manual-data-entry` blocker |
| Enter a small typed fact that a reliable parser cannot extract | Human; LLM may assist reading | `manual-data-entry` blocker until entered with source provenance |
| Build support for a stable recurring layout | Developer/LLM with tests and review | `new-parser` blocker |
| Choose an unsettled legal or methodology policy | Human approval; professional advice when needed | `policy-approval` or `human-decision` blocker |
| Classify an ambiguous charge or transaction | Human; LLM may propose | `human-decision` blocker |
| Confirm DTAA article/rate or Rule 115 method | Human approval from official evidence | `policy-approval` blocker |
| Resolve conflicting source totals | Human | reconciliation stays open; no implicit source priority |
| Approve filing/payment/submission/e-verification | Human only | always outside the engine |

## Blocker resolution kinds

Every persisted blocker carries one of these machine-readable `resolution_kind` values:

- `new-parser`: a stable source layout exists but parser support is missing;
- `manual-data-entry`: a small typed fact must be entered from the cited evidence;
- `new-source-evidence`: the required document/export is absent or inaccessible;
- `human-decision`: evidence exists but classification or conflict resolution needs judgment;
- `policy-approval`: a legal/methodology alternative must be explicitly approved; or
- `human-review`: a person must review a condition that does not fit a narrower category.

The CLI and private blocker artifacts expose this field so the operator knows the next action.

## Typed manual inputs

Manual input is acceptable only when all of the following hold:

1. the source document is identified by evidence hash and locator;
2. the field uses a typed schema, currency, date/period, and source identifier;
3. the entry records who entered/reviewed it and why automation was not reliable;
4. the original blocker is closed explicitly rather than deleted; and
5. the value is re-parsed automatically in later years if a tested parser becomes available.

Do not paste PAN, account numbers, names, credentials, or real values into tracked fixtures or
documentation. Real typed inputs live only under `.local/` or another ignored private workspace.

### Form 1042-S boundary

The fixed IRS form layout is parsed deterministically: box 1 income code, box 2 gross income, and
box 7a federal tax withheld are extracted by coordinates and box 7a must reconcile to total
withholding. Repeated recipient/withholding-agent copies are deduplicated.

Form 1042-S amounts are annual USD totals. They are not silently treated as INR or assigned invented
transaction dates. If transaction-level statements and approved FX rules cannot derive INR gross
income/withholding, the engine emits `form1042s-inr-conversion-required` with
`resolution_kind=manual-data-entry`. The operator then supplies the one-time typed input described by
`policies/foreign-tax-manual-input.template.json`, bound to the PDF evidence hash and box locator.

## Annual operator expectation

Before accepting a run, review:

1. automated stages completed and their version identities;
2. every open blocker grouped by `resolution_kind`;
3. every manual/LLM-assisted fact and its source locator;
4. every approved policy and rejected alternative;
5. every unresolved reconciliation against the filed candidate; and
6. the explicit list of actions that still require a human outside the engine.

## Current documented capability gaps

These are explicit limitations, not silent assumptions:

- **Capital-gain timing for 234C:** the legacy quarterly extractor does not reconcile to filed
  capital-gain timing. A future year with non-zero 234C impact requires a corrected event-level
  bridge or reviewed typed timing input (`manual-data-entry` / `new-parser`).
- **Portal component rounding:** small component-display differences may remain while the final
  section 288B balance reconciles. Changing the rounding stage requires official-rule verification
  (`human-review`).
- **Old-regime historical scenarios:** stale prior comparison tables are not accepted as an oracle.
  The engine still computes both regimes, but any historical scenario comparison requires reviewed
  evidence inputs (`human-review`).
- **Full CLI acceptance:** the production command path and filed adapter are implemented. A real
  filing-ready run still requires every input blocker and policy approval to be resolved
  (`new-parser`, `manual-data-entry`, or `policy-approval` according to the blocker).
