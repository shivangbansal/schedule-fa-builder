# Determinism Contract

## 1. Guarantee

For a supported assessment year:

```text
same evidence snapshot
+ same parser and normalization versions
+ same AY rule release
+ same approved policy-decision set
+ same artifact-adapter release
+ same engine, canonicalization, and decimal-context releases
= identical canonical ledger, calculations, schedules, and deterministic artifacts
```

The guarantee does not depend on the current date, host locale, filesystem traversal order,
network availability, portal state, mutable caches, or an earlier filed return.

## 2. Deterministic input set

A run is defined by an immutable run manifest containing:

- assessment year and financial year;
- evidence-manifest hash;
- every evidence content hash and logical evidence ID;
- parser package versions and parser configuration hashes;
- normalization-rule release;
- AY tax-rule release;
- policy-decision-set version and hash;
- portal schema, business-rule, and serializer adapter versions;
- market-price and foreign-exchange evidence hashes;
- engine version;
- canonicalization/wire-format version;
- decimal precision and rounding-context version;
- fixed timezone and locale; and
- command and requested output set.

Absolute local paths, file modification times, directory enumeration order, and machine-specific
temporary paths are not canonical inputs. Private provenance may retain the original source path,
but canonical outputs refer to a stable evidence ID and content hash.

Real-evidence hashes and path correlators remain in private run manifests. Tracked documentation and
fixtures use synthetic evidence IDs/hashes only.

## 3. Evidence immutability

The engine never modifies source evidence. Intake records:

- content hash;
- byte size;
- media type;
- logical source type;
- reporting period;
- institution or issuer class;
- discovery path in the private manifest;
- encryption/readability state; and
- duplicate-content relationships.

If a source file changes, it is a new evidence version. A prior run continues to refer to the
original content hash.

## 4. Provenance contract

Every source fact and every calculated value carries a provenance trace with:

- source evidence ID and content hash;
- source page, sheet, table, row, cell, or record locator;
- parser name and version;
- extracted source value and unit in the private audit trace;
- normalization rule ID and version;
- canonical event or fact IDs consumed;
- tax rule ID and version;
- policy decision ID and version, when applicable;
- calculation expression and intermediate operands;
- rounding rule ID and stage;
- output schedule and field mapping; and
- review status.

A value without a complete trace is not eligible for a filing artifact.

## 5. Canonical ledger

The query database is an index and working store. The determinism oracle is a canonical export of
the normalized records, not incidental SQLite page layout.

Canonical records are:

- encoded as UTF-8;
- serialized with a versioned field order;
- sorted by stable primary keys;
- represented with decimal strings, never binary floating point;
- explicit about currency, unit, sign, and nullability;
- explicit about financial year, calendar year, event date, and reporting period;
- free of timestamps generated at run time; and
- terminated according to a versioned serialization rule.

The canonical ledger export and calculation trace each receive a SHA-256 digest.

## 6. Stable identifiers

Identifiers are derived from stable inputs, not database row order:

- evidence ID: content hash plus source-type namespace;
- source record ID: evidence ID plus source locator;
- source assertion ID: source record ID plus asserted fact type;
- normalized economic-event ID: event-type namespace plus a source-independent canonical business
  key;
- evidence link ID: economic-event ID plus source assertion ID;
- reconciliation ID: compared fact type plus canonically sorted participating assertion IDs;
- policy decision ID: explicit human-authored identifier;
- calculation node ID: schedule, rule ID, and role-labelled operands, sorting only operand
  collections whose semantics are unordered; and
- artifact ID: run-manifest hash plus adapter and output type.

Duplicate ingestion of the same evidence cannot create duplicate assertions or economic events.
Two independent sources describing the same event link to one event; disagreement creates a
reconciliation item rather than two economic events.

## 7. Missing evidence

Missing evidence never becomes zero, blank, nil, or "not applicable" by default.

Each missing requirement creates a blocker with:

- blocker ID;
- affected AY and ITR section;
- required fact or document;
- reason it is required;
- acceptable evidence criteria;
- downstream calculations and artifacts blocked;
- severity;
- owner; and
- resolution status.

Only an explicit rule can establish a genuine zero. That rule must identify the evidence or
factual condition proving zero.

## 8. Conflicting sources

Conflicting facts create a reconciliation item containing:

- fact being reconciled;
- source-specific values and scopes;
- period and unit alignment;
- duplicate, timing, gross/net, and classification checks;
- source-quality observations;
- correction status;
- proposed resolution;
- policy decision, if a judgement remains; and
- effect on each schedule and tax result.

The evidence hierarchy guides investigation but never silently selects a winner.

## 9. Policy decisions

Judgement choices are versioned run inputs. A policy decision records:

- decision ID;
- AY and factual scope;
- status: proposed, approved, superseded, or rejected;
- approver and approval date;
- question decided;
- options considered;
- selected method;
- rationale and supporting evidence;
- known legal or evidentiary uncertainty;
- expiry or review trigger; and
- affected tests and outputs.

Changing a decision produces a new run; it never mutates a historical result.

## 10. Rule versioning

Law, form, portal, and serialization rules are separate:

| Rule family | Examples |
|---|---|
| Tax law | slabs, surcharge, capital-gain rates, Rule 115, Rule 128, 234B/234C |
| Classification | ITR eligibility, income head, holding period, deductible expense |
| Form | schedule applicability, required rows, field semantics |
| Portal | schema release, business validations, upload compatibility |
| Serialization | canonical JSON bytes, digest/signature algorithm |

Every rule has an ID, effective period, source citation, version, test cases, and supersession
history. Historical releases are immutable.

## 11. Arithmetic and rounding

- Use decimal arithmetic with an engine-defined precision and rounding mode.
- Preserve source precision before applying a named rule.
- Round only at documented statutory or form boundaries.
- Store pre-round value, post-round value, and rounding rule in the trace.
- Never use a balancing amount merely to force a schedule total without a reconciliation item.
- Reordering input records must not alter a total.

## 12. Time and period semantics

The engine uses explicit period types:

- financial year;
- assessment year;
- calendar year;
- transaction date;
- accrual/payment date;
- valuation date;
- Rule 115 specified date;
- advance-tax instalment period; and
- filing/payment date.

The default business timezone is `Asia/Kolkata`. Date inference is prohibited when the legal
result depends on the date; missing dates create blockers or approved estimated-date policies.

## 13. Network and reference data

Frozen calculations do not fetch live data. Market prices, foreign-exchange rates, schemas, and
validation packages are ingested as evidence with source URL, retrieval time, content hash, and
applicable date. A later network response cannot change an existing run.

## 14. Idempotent commands

Each CLI command:

- reads immutable inputs;
- writes to a content-addressed or run-specific directory;
- refuses to overwrite a different artifact at the same identity;
- produces the same canonical bytes on rerun;
- records blockers and reconciliation items consistently; and
- performs no payment, submission, filing, or e-verification action.

Commands may update a private query database only through deterministic upserts keyed by stable
IDs.

## 15. Artifact determinism

Canonical CSV, JSON, YAML, and ledger exports have fixed:

- field and sheet order;
- row sort order;
- newline convention;
- character encoding;
- decimal and date formatting;
- empty/null representation;
- metadata fields; and
- archive member order and timestamps, where archives are produced.

Excel workbooks must normalize workbook metadata, calculation settings, style IDs, sheet order,
and timestamps before byte identity is claimed. Until proven, the canonical cell export and
workbook semantic hash are the determinism oracle.

Portal upload bytes are generated by a versioned serializer with three distinct byte identities:

1. `portal_digest_preimage`: canonical bytes with the adapter-defined digest placeholder;
2. `final_emitted_bytes`: canonical bytes after inserting the embedded digest; and
3. `artifact_sha256`: an external hash of `final_emitted_bytes`.

The embedded digest is computed over its specified preimage; the file writer emits exactly
`final_emitted_bytes`. The external artifact hash proves the final file bytes and is not confused
with the embedded digest.

## 16. Portal boundary

Tax calculators do not read portal state or schema-shaped JSON. The portal adapter consumes a
frozen calculation snapshot and produces:

- schema-shaped data;
- official-schema validation results;
- separate portal business-rule results;
- canonical serialization and digest;
- automation input packs; and
- compatibility observations.

Portal acceptance is evidence about adapter compatibility, not proof that the tax method or source
facts are correct.

## 17. Safety boundary

The engine has no capability to:

- pay tax;
- submit Form 67;
- submit an ITR;
- proceed to verification;
- e-verify; or
- post messages or records externally.

Preparation artifacts end at a review checkpoint. Any future operational tool must be a separate
capability with an explicit human approval state and hard stop before every irreversible action.

## 18. Required determinism tests

The acceptance suite must prove:

1. identical reruns produce identical canonical ledger, trace, schedules, and hashes;
2. shuffled input file and row order does not change outputs;
3. duplicate evidence does not duplicate events;
4. a changed evidence byte changes the manifest and affected outputs;
5. a changed AY rule or policy decision creates a distinct run;
6. missing evidence creates a stable named blocker;
7. conflicts create stable reconciliation items;
8. no source fact or output lacks provenance;
9. locale, timezone environment, and host path do not change canonical outputs;
10. no live network call occurs during a frozen run;
11. portal serialization produces the specified `portal_digest_preimage`, emits the specified
    `final_emitted_bytes`, and makes `artifact_sha256` equal the hash of the emitted bytes; and
12. no command can invoke an irreversible filing action.

## 19. Claim threshold

The project may claim determinism only after:

- all supported schedules satisfy this contract;
- historical and current anonymized regression suites pass;
- a private real-evidence rerun produces the same canonical hashes twice;
- every exception and policy decision is explicit; and
- the final validation report identifies remaining legal and human judgement.
