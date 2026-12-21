# Schedule FA: Deterministic Build and Copilot Skill

Prepare a provenance-bound Indian ITR **Schedule FA** (foreign assets: A2 custodial accounts, A3
equity interests) from INDMoney and Fidelity evidence. The Python engine is the only authority
for values, completeness, and blockers. The Copilot skill at
[`.github/skills/schedule-fa/SKILL.md`](../../.github/skills/schedule-fa/SKILL.md) only discovers
inputs, runs the CLI, and explains results.

The module architecture and how future schedules plug in are described in
[README.md](README.md).

## Boundary: who does what

| Step | Python engine | Copilot skill (LLM) | Human |
|---|---|---|---|
| Find candidate files | - | Lists and classifies by header/sheet name | Confirms the evidence set |
| Hash, parse, normalize evidence | Yes | - | - |
| Fetch public market data (prices, FX) | Tool, only with `--fetch-*` | Runs the tool only with approval | Approves the network call |
| Dividend schedule, manual FX rates, account facts | Validates typed inputs | May help read a cited document | Supplies and reviews the files |
| Decide Schedule FA policies | Enforces approval | Explains options | Approves |
| Lot valuation, peaks, closings, totals, A2/A3 rows | **Only here** | Never | Reviews |
| Blockers, completeness, filed comparison | **Only here** | Explains next action | Resolves |
| Portal entry, upload, submit, e-verify, pay | Never | Never | Separate, explicitly approved step |

The skill must not compute, convert, round, infer, or edit any Schedule FA value. A blocked build
has no rows, and is never presented as an empty or nil schedule.

## Install

Requires Python 3.9 or newer (verified on 3.9.6 and 3.13).

```bash
git clone <repository-url> itr-deterministic-engine
cd itr-deterministic-engine
python3 -m venv .venv
.venv/bin/python -m pip install .          # installs the `itr` command and pinned dependencies
.venv/bin/itr schedule fa --help
```

For development, install editable (`.venv/bin/python -m pip install -e .`) and run the suite with
`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests`.

To use the skill, open Copilot CLI in the repository; project skills under `.github/skills/` are
discovered automatically. Invoke it with `/schedule-fa` or by asking for Schedule FA.

## Invocation

```bash
AY=2026-27
WS=.local/schedule-fa                 # gitignored; never a tracked path
itr intake    --ay $AY --workspace $WS <staged-evidence-dir>      # prints run_id
itr normalize --ay $AY --workspace $WS
itr schedule fa --ay $AY --workspace $WS --run-id <run_id> \
    --policies <policies.yaml> --account-facts <account-facts.json> \
    [--valuation-inputs <valuation-inputs.json>] [--compare-filed <filed ITR JSON>]
```

| Flag | When omitted |
|---|---|
| `--run-id` | The AY's active run (the most recent intake). Pin it whenever another intake could have run in the same workspace |
| `--policies` | The repository template is used (all decisions `proposed`), so the build reports policy blockers |
| `--account-facts` | Absent: facts the sources do not state are blocked, never defaulted |
| `--valuation-inputs` | Absent: broker lots cannot be valued and are blocked |
| `--compare-filed` | No comparison |

Inputs are explicit only: files left in the run directory are never picked up. A run must be
created by the same engine release that builds the schedule; after upgrading the engine, run
`intake` and `normalize` again (the new run gets a new ID).

Exit codes: `0` engine-complete (no engine blockers; still subject to the report's
`review_checks`), `3` blocked (report written), `2` error (nothing published). Standard output is
one JSON line with status, `review_required`, blocker counts by resolution kind, the filed
comparison summary (counts and booleans), and the build directory relative to the workspace. It
never contains amounts, names, or source paths.

### Try it on synthetic data

```bash
PYTHONPATH=src .venv/bin/python examples/schedule-fa/run_examples.py
```

| Scenario | Inputs | Expected |
|---|---|---|
| `indmoney-only` | INDMoney sheet in the real vendor layout | exit 0; A2 status, opening date, and amounts come from the source |
| `fidelity-and-indmoney` | INDMoney sheet + Fidelity open lots + market data + synthetic filed return | exit 0; A3 4/4 rows match the filed return; Fidelity A2 peak differs (filed used a month-end value) |
| `fidelity-valuation-inputs-missing` | Fidelity lots without market data | exit 3; `schedule-fa-valuation-inputs-missing` |
| `fidelity-typed-a2-below-holdings` | Typed Fidelity A2 below the valued holdings | exit 3; two `schedule-fa-a2-below-holdings` human decisions |
| `unapproved-policies` | Repository policy template | exit 3; policy blockers, calculation not attempted |

Every name, amount, price, and rate in `examples/schedule-fa/` is invented.
`generate_samples.py` regenerates the sample inputs byte-for-byte, and `run_examples.py --update`
rewrites `expected/` only after an intended, reviewed engine change.

## Inputs

### Evidence (read-only; stage copies)

| Source | Format | Result |
|---|---|---|
| INDMoney consolidated report | `.xlsx` with a `Schedule FA` sheet: `Report as on date`, tabular A2 (status, account opening date, peak, closing, gross with a nature/amount sub-header) and A3 (nature of entity, acquisition date, initial, peak, closing, income, proceeds) | Typed A2/A3 records with sheet/row provenance; account number and taxpayer identity rows are recognized and never stored |
| Fidelity open lots | `.csv` with `Date acquired`, `Quantity`, `Cost basis` | One typed lot per row (identical lots stay distinct) |
| Fidelity closed lots | `.csv` with `Date sold` | Parsed, but Schedule FA blocks: disposal valuation is not supported yet |

Every row of the INDMoney `Schedule FA` sheet must be recognized; unrecognized or conflicting
rows block. The sheet must be **as on 31 December** of the Schedule FA calendar year.

### Policies (`--policies`)

Decisions must be `approved` for the AY, with approver, date, evidence references,
alternatives, and review trigger (see `policies.py`):

| Decision | Values | Needed when |
|---|---|---|
| `fa-peak-policy` | `closing-price`, `intraday-high` | always |
| `fa-a3-mapping` | `lot-ledger-reversible-aggregation` | always |
| `fa-dividend-entitlement` | `on-or-before-ex-date`, `before-ex-date` | broker lots are valued |

### Account facts (`--account-facts`)

Schema: [`schedule-fa-account-facts.schema.json`](../../src/itr_engine/schedules/schemas/schedule-fa-account-facts.schema.json).
One entry per foreign custodial account. Accounts are identified by source: `indmoney` for
INDMoney rows, and the declared lot account (for example `fidelity`) for broker lots. Facts the
source states (INDMoney A2 status, opening date, nature of amount) may be omitted; if both state a
fact they must agree.

```json
{
  "version": "schedule-fa-account-facts-v2",
  "accounts": [
    {"account_id": "indmoney", "nature_of_entity_map": {"ETF": "Listed ETF units"},
     "source": "<document>", "reviewed_by": "<person>", "reviewed_at": "2026-07-01"},
    {"account_id": "fidelity", "opened_on": "2020-01-15", "status": "BENEFICIAL_OWNER",
     "nature_of_amount": "D", "institution_name": "<institution>",
     "lots": {"security_id": "<ticker>", "entity_name": "<issuer>",
              "nature_of_entity": "Listed equity shares", "disposals_in_year": "none",
              "export_sha256": "<shasum -a 256 of the open-lots CSV>",
              "year_end_quantity": "<shares held on 31 December per the statement>"},
     "a2": {"method": "derived-from-lots"},
     "source": "<document and page>", "reviewed_by": "<person>", "reviewed_at": "2026-07-01"}
  ]
}
```

`export_sha256` binds the lot account to one exact open-lots export; any other staged lot export
blocks rather than being added. `year_end_quantity` must equal the export's lots acquired by
31 December (compared at the statement's precision); a mismatch blocks, because it means a lot
sold after year end, a duplicate export, or a typo.

A2 for a lot account is one of:

- `derived-from-lots`: the engine computes peak (highest daily total), closing, and gross income
  from the valued lots. It covers the holdings only; cash in the account is not included.
- `typed`: `peak_balance`, `closing_balance`, `gross_amount_paid_credited`, and `basis` from a
  cited source (for example statements). A typed peak or closing below the evidence-valued
  holdings blocks as a human decision unless `below_holdings_accepted` is set.

Never put account numbers in this file. Duplicate `account_id`s are rejected.

### Valuation inputs (`--valuation-inputs`)

Schema: [`schedule-fa-valuation-inputs.schema.json`](../../src/itr_engine/schedules/schemas/schedule-fa-valuation-inputs.schema.json).
Daily prices (close and high) for every exchange session of the calendar year, the exchange's
full-day holidays with their source, an FX series (for example SBI TT buying rates) covering
every acquisition, price, and dividend-pay date, reviewed manual FX rates for dates the series
lacks, and the per-share dividend schedule. The schedule must list at least one dividend paid in
the calendar year, or set `no_dividends_declared` (never both). Quotes on a declared holiday or
weekend, and quotes without 0 < close <= high, block. Build it
with:

```bash
python -m itr_engine.tools.fa_valuation_inputs --year 2025 --security-id <ticker> \
    --fx-sbi-csv <sbi.csv> | --fetch-sbi \
    --prices-csv <Date,Close,High csv> | --prices-yahoo-json <file> | --fetch-yahoo <symbol> \
    --dividends-csv <ex_date,pay_date,per_share csv> | --no-dividends --dividend-source "<source>" \
    --exchange-holidays-csv <date csv> --exchange-holidays-source "<exchange calendar>" \
    --sbi-same-day first|last|reject [--expect-symbol <symbol>] \
    [--manual-fx-csv <date,rate,source csv>] --reviewed-by "<person>" --reviewed-at <date> \
    --out valuation-inputs.json
```

`--fetch-*` flags make network calls to public sources; without them the tool is offline. Every
source is recorded with its SHA-256. SBI can publish more than one rate card on a day;
`--sbi-same-day` is a required, explicit choice of the first or last positive rate, or `reject`;
differing rates with the same timestamp are always rejected, and the number of affected dates is
recorded. Saved price JSON is checked against `--currency`
(and `--expect-symbol`).

**Valuation method** (`compute/fa_valuation.py`): initial value = cost basis x FX on the
acquisition date; daily value = quantity x close (or high) x FX that day for each exchange
session held in the calendar year; peak = the highest daily value, with the year-end value also a
candidate when 31 December is not a session; closing = quantity x last close on or before 31
December x FX on 31 December; gross income = sum of quantity x per-share dividend x FX on the pay
date for each dividend **paid** in the year that the lot was entitled to under the approved
ex-date rule. FX is the latest published rate on or before the date, within `max_lookback_days`.
Every value is rounded half-up to the rupee per lot. A missing session price or a stale FX rate
blocks; nothing is interpolated.

## Outputs

Written to `<workspace>/ay-<AY>/runs/<run-id>/schedules/fa/builds/<build-id>/`:

| File | When | Contents |
|---|---|---|
| `build-manifest.json` | always | Build identity: evidence run, ledger, rule file, policies, typed inputs, invocation (including the filed-return hash), consumed facts, upstream blockers, engine release |
| `report.json` | always | Status, blockers with origin and `resolution_kind`, per-evidence contributions, out-of-scope counts, policy and typed-input state, `review_checks`, filed-comparison summary, artifact hashes |
| `schedule-fa.json` | complete | A2 rows (institution, status, opening date, peak, closing, gross, nature) and A3 rows |
| `schedule-fa-a2.csv`, `schedule-fa-a3.csv` | complete | Canonical CSV rows with provenance |
| `schedule-fa-provenance.json` | complete | Row -> evidence ID and locator; lot rows also carry the valuation-inputs hash; A2 rows cite the account-facts entry and method |
| `schedule-fa-audit.xlsx` | complete | Byte-stable review workbook (A2 and A3 sheets) |
| `filed-comparison.json` | complete with `--compare-filed` | Row-linked A3 match (dates, amounts, nature of entity; entity names counted separately), A3 totals, A2 per-field match with ambiguous pairs flagged, and the comparison scope. Local only; may contain amounts |

The build ID is content-addressed over everything that can change the outputs. Re-running with
identical inputs reproduces identical bytes. A build is staged and renamed into place before the
active pointer moves, so a failure never leaves a partial active build.

## Validation

Beyond the synthetic scenarios and tests, the engine has been validated against real-world exports
of both supported formats and an official filed ITR-2 JSON, using the row-level `--compare-filed`
check. Keep any such real inputs and outputs in a gitignored folder such as `.local/`.

## Next year

1. **Rules.** Add a reviewed `rules/ay_YYYY_YY.yaml` for the new assessment year (it sets
   `schedule_fa_calendar_year`). Supported years are discovered from these files; no code change.
   From tax year 2026-27 the return provisions sit in the Income-tax Act, 2025, so confirm the
   official form and Schedule FA field names before adding the rule release.
3. **Evidence.** Export the INDMoney consolidated report as on 31 December of the new calendar
   year and a fresh Fidelity open-lots CSV (and closed lots if anything was sold).
4. **Market data.** Rebuild `valuation-inputs.json` for the new calendar year with the tool
   above: the year's exchange holidays from the exchange calendar, and the year's dividend
   schedule from the issuer's published history.
5. **Account facts and policies.** Copy last year's files; update `export_sha256` for the new
   export, `year_end_quantity` from the 31 December statement, and `reviewed_at`; re-approve the
   policies for the new AY (approvals are AY-scoped); record any new account.
6. **Run** the three commands, resolve each blocker, review every `review_checks` item, then
   compare with the prior year's filed schedule for continuity (same accounts, carried lots).

## Supported scope

- Assessment years with a rule file (`2025-26`, `2026-27`).
- INDMoney A2/A3 rows from the vendor `Schedule FA` sheet.
- One broker lot account of open lots in a single security, valued from evidence-bound market
  data.
- Other ITR sections are out of scope and counted, not evaluated, in `out_of_scope`.

## Limitations (explicit, not assumptions)

1. **Disposals.** Lots sold during the calendar year are not valued; a staged closed-lot export
   blocks, and lot accounts must attest `disposals_in_year: none`.
2. **Standalone only for broker lots.** The full-return path (`build-return-input` -> `compute`)
   does not consume lot valuation yet; Fidelity Schedule FA is produced by `itr schedule fa`.
3. **One lot account, one security.** Broker lot exports carry no account or security identity;
   the reviewed mapping supplies both, so more than one lot account blocks.
4. **Lot-account A2 is holdings-only when derived.** Cash in the custodial account is not
   evidenced; use `typed` A2 from statements to include it.
5. **Dividend income is per-share based.** Lot income applies the reviewed dividend schedule and
   entitlement rule; confirm it against dividends actually credited.
6. **INDMoney values are vendor-reported.** They are validated and mapped, not re-derived.
7. **Repeated A3 rows** are emitted as separate holdings even when they conflict, because genuine
   separate lots can share entity and date.
8. **Conservative upstream scope.** Any unreadable or unsupported staged file blocks Schedule FA.
9. **Portal filling is out of scope.** The engine produces review artifacts, not a portal upload.

Items the engine cannot detect are repeated in every `report.json` as `review_checks`, with
`review_required: true`.
