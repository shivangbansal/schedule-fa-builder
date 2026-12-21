---
name: schedule-fa
description: Prepare and explain an Indian ITR Schedule FA (foreign assets, A2/A3) for an assessment year from Fidelity and INDMoney evidence by running the deterministic itr-deterministic-engine CLI. Use when asked to build, rebuild, check, or explain Schedule FA, its blockers, or its provenance. The skill never computes, edits, or invents Schedule FA values, and never fills, uploads, submits, or e-verifies anything on the income-tax portal.
---

# Schedule FA (deterministic engine wrapper)

You are a thin operator around the Python engine. **Python is the only authority for Schedule FA
values, completeness, and blockers.** Your job is limited to:

1. collecting the assessment year and the evidence location;
2. discovering and classifying candidate input files (read-only) and getting the human to confirm
   the evidence set;
3. invoking the CLI exactly as written below;
4. presenting the engine's status, blockers, and artifact locations, and explaining what each
   blocker needs.

## Hard boundaries

- **No LLM calculation.** Never add, convert, round, estimate, infer, or "fix" any amount, date,
  peak, closing value, FX rate, or row. Never hand-edit engine outputs or the ledger. If a value
  looks wrong, report it as a question with its provenance locator; do not correct it.
- **Silence is not zero.** A blocked build has no rows. Never describe a blocked Schedule FA as
  empty, nil, or "nothing to report".
- **Evidence is read-only.** Never modify, rename, move, or delete files in the user's evidence
  directory. Copy selected files into a staging directory. Never try document passwords.
- **Privacy.** Do not print PAN, Aadhaar, passport, account numbers, names, addresses, or amounts
  in chat unless the user asks for a specific value. Keep the workspace in a gitignored location
  (default `<repo>/.local`). Never copy real evidence or outputs into tracked paths
  (for example `examples/`).
- **Human decisions and typed facts stay human.** Never write, edit, or "fill in" a policy file or
  an account-facts file. The user supplies both. You may explain what each decision means, show
  the schema or the repository template, and point out a missing field, but the user creates the
  file and records themselves as approver/reviewer. Never mark anything `approved`.
- **Portal work is a separate, explicit step.** Do not open the e-filing portal, upload JSON,
  fill Schedule FA online, submit, e-verify, pay, or post anything as part of this skill. If asked,
  stop and say that portal filling is a separate operational task that needs the user's explicit
  approval for each action.

## Supported scope (verify, do not assume)

- Assessment years that have a rule file in `rules/` (today `2025-26` and `2026-27`). Any other
  AY: stop and say it is unsupported until a reviewed rule release exists.
- INDMoney consolidated XLSX with a `Schedule FA` sheet as on 31 December: A2 status, opening
  date, and amounts come from the source.
- Fidelity open-lots CSV: valued by the engine from `--valuation-inputs` (daily prices for every
  exchange session, the exchange holidays, an FX series, dividends) and a reviewed lot-account
  mapping in `--account-facts` that binds the exact export (`export_sha256`) and states the
  31 December quantity from the statement (`year_end_quantity`). Lots sold during the year are
  not supported and block. Fidelity Schedule FA is standalone-only (`itr schedule fa`).
- Everything else is out of scope for this skill. Full details: `docs/schedules/schedule-fa.md`.

## Step 1 - Collect inputs (one batched question)

Ask in a single `ask_user` form for anything not already given:

- assessment year (`2025-26` or `2026-27`);
- the evidence directory (or files) to search;
- the path of the user's reviewed policy file (or "none yet": omit `--policies`; the engine then
  uses the unapproved repository template and reports the two FA policies as blockers);
- the path of the user's reviewed account-facts JSON (or "none yet": omit `--account-facts`);
- for Fidelity lots: the path of a `valuation-inputs.json`, or whether they want it built with
  `python -m itr_engine.tools.fa_valuation_inputs` (ask separately before any `--fetch-*` network
  call; the dividend schedule, exchange-holiday list, and any manual FX rates must come from the
  user with a source). You may compute `shasum -a 256` of the confirmed export for the user to
  place in `export_sha256`; that is a file hash, not a tax value;
- optionally, the filed ITR JSON to compare against (`--compare-filed`).

The CLI never picks these up implicitly from the run directory, so "none yet" always means
absent.

## Step 2 - Locate the engine

From the repository root, prefer an installed CLI, else the repo virtualenv:

```bash
command -v itr >/dev/null && ITR="itr" || ITR="env PYTHONPATH=src .venv/bin/python -m itr_engine.cli"
$ITR schedule fa --help >/dev/null || echo "engine unavailable"
```

If neither works, stop and point to the installation section of `docs/schedules/schedule-fa.md`.

## Step 3 - Discover and classify candidate evidence (read-only)

List files under the evidence location. Classify only by file type, header row, and sheet names;
do not print cell values.

| Class | Signature | Action |
|---|---|---|
| Fidelity open lots | `.csv`, header contains `Date acquired`, no `Date sold` | include |
| Fidelity closed lots | `.csv`, header contains `Date acquired` and `Date sold` | include |
| INDMoney consolidated report | `.xlsx`, has a `Schedule FA` sheet (A2/A3 blocks) | include |
| Possible foreign-asset evidence in an unsupported format (foreign broker or custody statements, other foreign-account exports, PDFs mentioning foreign holdings) | - | **unresolved**: list it as unsupported Schedule FA evidence; the user decides; never exclude it silently |
| Password-protected / encrypted / unreadable | - | **unresolved**: report it; never try passwords |
| Clearly domestic or unrelated (Indian bank, Zerodha, Form 16, AIS, 26AS) | - | exclude, with the reason |

Header inspection helpers (print structure only):

```bash
head -n 1 "<file.csv>"
.venv/bin/python -c "import sys,openpyxl;print(openpyxl.load_workbook(sys.argv[1],read_only=True).sheetnames)" "<file.xlsx>"
```

Present the include, unresolved, and exclude lists with one-line reasons and get explicit
confirmation of the exact file set before running. Unresolved items stay listed as open gaps in
your final summary even if the user proceeds, because the engine cannot see files you do not stage.
Every unreadable or unsupported file you do stage blocks Schedule FA.

## Step 4 - Stage and run (exact commands)

Run as one script that stops on the first failure. Never continue after a failed step: a later
command would silently use an older active run.

```bash
set -euo pipefail
AY=2026-27                                  # from step 1
WS="$PWD/.local/schedule-fa"                # gitignored workspace
STAGE="$WS/staging/ay-$AY-$(date +%Y%m%d-%H%M%S)-$$"
mkdir -p "$STAGE"
for f in "<confirmed file 1>" "<confirmed file 2>"; do
  dest="$STAGE/$(basename "$f")"
  if [ -e "$dest" ]; then echo "staging name collision: $(basename "$f")" >&2; exit 1; fi
  cp -p "$f" "$dest"
done
EXPECTED=2                                  # number of confirmed files

INTAKE=$($ITR intake --ay "$AY" --workspace "$WS" "$STAGE")
echo "$INTAKE"
RUN_ID=$(printf '%s' "$INTAKE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["run_id"])')
COUNT=$(printf '%s' "$INTAKE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["evidence_file_count"])')
if [ "$COUNT" != "$EXPECTED" ]; then echo "evidence count $COUNT != $EXPECTED" >&2; exit 1; fi
$ITR normalize --ay "$AY" --workspace "$WS"
set +e
$ITR schedule fa --ay "$AY" --workspace "$WS" --run-id "$RUN_ID" \
    [--policies <user's policies.yaml>] [--account-facts <user's account-facts.json>] \
    [--valuation-inputs <valuation-inputs.json>] [--compare-filed <filed ITR JSON>]
echo "exit=$?"
```

Before presenting anything, verify that the `run_id` printed by `schedule fa` equals `RUN_ID`.
If it differs, stop and report it; do not interpret the build. Record `RUN_ID` and the confirmed
file list in your summary; later reruns must use the same `RUN_ID`.

`schedule fa` prints one JSON line and exits:

- `0` - **engine-complete review output**: no engine blockers and row artifacts written. It is not
  filing-ready until the user works through every item in `report.json` `review_checks`.
- `3` - blocked; only `report.json` and `build-manifest.json` written.
- `2` - error (unsupported AY, malformed typed input, incomplete normalization, a run created by
  a different engine release (re-run `intake` and `normalize`), I/O failure).
  Report the error message; the engine names the failed field or constraint without echoing
  input values. Do not retry with altered inputs.

The build directory is `$WS/<output_dir>` from the JSON line.

## Step 5 - Present the result

Read `$WS/<output_dir>/report.json` and present:

1. status, AY/calendar year, and `blocking_count`;
2. a table of blockers: `blocker_id`, `origin` (schedule / policy / upstream), `resolution_kind`,
   and the next action from the playbook below;
3. the evidence table: each evidence file's `contributions` (FA records, foreign-asset lots).
   Flag any included file that contributed nothing;
4. `review_required` and `out_of_scope` counts (these do not block Schedule FA; `itr gaps` lists them);
5. the `review_checks` list, every time, including on complete builds;
6. with `--compare-filed`: the `filed_comparison` counts (`a3_matched_rows`, `a2_accounts_equal`,
   `a2_ambiguous_pairs`, `a3_entity_names_matched`) and that `scoped_fields_equal` covers only the
   comparison scope in `filed-comparison.json`. Read per-field differences only if the user asks,
   and present them as differences, never as corrections to either side;
7. when complete: the artifact list (`schedule-fa.json`, `schedule-fa-a2.csv`,
   `schedule-fa-a3.csv`, `schedule-fa-provenance.json`, `schedule-fa-audit.xlsx`) and row counts
   from `summary`. Values are read from the artifacts, never recomputed.

If `calculation_attempted` is `false`, say that more schedule blockers may appear after the
policies are approved.

## Blocker playbook

| Blocker (code part of `blocker_id`) | Who resolves | Next action |
|---|---|---|
| `policy:fa-peak-policy`, `policy:fa-a3-mapping` | user | Explain the decision and alternatives and point to `policies/template.yaml`; the user writes and approves the policy file. |
| `schedule-fa-account-opening-date-missing`, `schedule-fa-account-fact-missing:*` | user | Explain `schedule-fa-account-facts.schema.json`; the user creates the file from a document they identify. |
| `schedule-fa-account-fact-conflict:*` | user | The source and the account facts disagree; show both locators; the user decides. |
| `policy:fa-dividend-entitlement` | user | Explain on-or-before vs before the ex-date; the user approves one. |
| `schedule-fa-valuation-inputs-missing`, `schedule-fa-valuation:*`, `schedule-fa-security-market-data-mismatch`, `schedule-fa-dividends-undeclared` | user | Supply or fix `valuation-inputs.json` (a missing session price, FX date, holiday, currency, or dividend declaration). |
| `schedule-fa-lot-export-unbound`, `schedule-fa-lot-year-end-quantity-mismatch` | user | Stage only the bound export, or update `export_sha256` / `year_end_quantity` from the statement; a mismatch can mean a lot sold after year end. |
| `schedule-fa-a2-method-missing:*`, `schedule-fa-a2-below-holdings:*` | user | Choose `derived-from-lots` or `typed` A2; a typed balance below the valued holdings needs an explicit decision. |
| `schedule-fa-lot-disposals-unattested`, `schedule-fa-closed-lots-unsupported` | user / developer | Sold lots are not supported yet; say so plainly. |
| `indmoney-schedule-fa-as-on-missing`, `indmoney-schedule-fa-period-mismatch` | user | Supply the INDMoney report as on 31 December of the calendar year. |
| `schedule-fa-no-foreign-asset-evidence` | user | Supply the missing Fidelity/INDMoney evidence; never accept an empty schedule. |
| `fidelity-schedule-fa-valuation-inputs-missing` | user | Fidelity lots exist but no lot account is declared; add `lots` and `a2` to the account facts. |
| `schedule-fa:<record>:<field>` | user / developer | Field missing in the INDMoney sheet or unmapped header; show the locator from the ledger, ask. |
| `access:*` (unreadable evidence) | user | Supply a readable export, or remove the file from the confirmed set if it is not FA evidence. |
| `parser:unsupported-readable-pdf` / `unsupported-readable-artifact` / `unsupported-json` | user / developer | Staged file has no parser. If it is FA evidence, it needs a tested parser; otherwise the user removes it from the set. |
| `parser:unrecognized-schedule-fa-row` / `malformed-schedule-fa-row` / `parser-failure` | developer | Unsupported layout; needs a tested parser change. |
| `parser:conflicting-a2-field` | user | The INDMoney A2 block states one field twice with different values; the user decides. |
| `schedule-fa:calculation:invalid` | user + developer | Internal inconsistency reported by the calculator; quote the reason, do not patch data. |

## Step 6 - Re-run

- Changed policies or account facts: re-run only `schedule fa`, always with
  `--run-id <the confirmed RUN_ID>`; never rely on the workspace's active run, which another
  intake may have moved. The build is content-addressed; identical inputs reproduce identical
  bytes.
- Changed evidence: stage a new directory and re-run `intake` and `normalize` first.

## Try it on synthetic data

```bash
env PYTHONPATH=src .venv/bin/python examples/schedule-fa/run_examples.py
```

All five scenarios (`indmoney-only`, `fidelity-and-indmoney`, `fidelity-valuation-inputs-missing`,
`fidelity-typed-a2-below-holdings`, `unapproved-policies`) must report the expected exit codes and
match `expected/`.
