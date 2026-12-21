# Schedule Modules: Architecture and Extension Contract

Schedule FA is the first schedule packaged as a standalone module. This document defines the
boundary every future schedule module must follow. It does not promise that any other schedule
exists; today the registry contains only `fa`.

## Layers

```text
evidence dir (read-only)
  -> itr intake       shared: hashing, accessibility blockers, content-addressed run   (intake.py, run.py)
  -> itr normalize    shared: parsers -> typed ledger + provenance + upstream blockers   (parsers/, normalization.py, ledger.py, store.py)
  -> itr schedule <id>
       shared runner  (schedules/base.py)
         - resolves policies (explicit --policies file, else the unapproved template;
           nothing is reused implicitly from the run directory)
         - gates on the module's required policies (unapproved -> policy blockers, no build)
         - validates typed inputs against the module's JSON Schemas
         - scopes upstream blockers through the module
         - calls the module's pure build()
         - fails closed if intake/normalize metadata is missing
         - optionally compares complete rows with a filed return (module hook)
         - stages report.json + build-manifest.json (+ row artifacts only when complete),
           renames the staged directory to run/schedules/<id>/builds/<build-id>/, and only then
           replaces the active-build pointer
       schedule module (schedules/<module>.py)
         - reads its typed ledger facts
         - calls the existing deterministic calculator unchanged
         - serializes its own artifacts and provenance
```

The full-return path (`build-return-input -> compute -> ...`) is unchanged and still consumes
Schedule FA through the same bridge. A schedule build does not replace it; it lets one schedule
be prepared and reviewed while unrelated sections of the return are still blocked.

## What is shared (do not copy into a module)

| Concern | Where |
|---|---|
| Evidence discovery, hashing, accessibility blockers | `intake.py`, `reconcile.build_accessibility_blockers` |
| Parsing and normalization into typed ledger tables | `parsers/`, `normalization.py`, `store.py` |
| Provenance model (`EvidenceRef`, `Provenance`, `source_records`) | `models.py`, `store.py` |
| Policy decisions and approval rules | `policies.py` |
| Run and schedule-build identity, atomic immutable publication | `run.py` (`ScheduleBuildManifest`, `publish_schedule_build`) |
| Canonical JSON/CSV/XLSX serialization | `canonical.py`, `artifacts.py` |
| Report shape and validation | `schedules/schemas/schedule-report.schema.json` |
| CLI plumbing (`itr schedule <id>`, typed-input flags, exit codes) | `cli.py` (`_schedule`) |

## The contract a module implements

A module subclasses `schedules.base.ScheduleModule` and is registered in
`schedules/__init__.py`.

| Member | Meaning |
|---|---|
| `schedule_id` | CLI slug (`itr schedule <schedule_id>`) and build directory name. |
| `title` | Human title used in reports and policy blockers. |
| `required_policies` | Policy decision IDs that must be approved for the AY before `build()` runs. |
| `optional_policies` | Decisions needed only for some evidence (for example `fa-dividend-entitlement` when broker lots exist). The runner passes the approved ones; the module blocks itself when it needs a missing one. |
| `typed_inputs` | `TypedInput(name, schema_filename, description)` per reviewed operator input. Each becomes an explicit `--<name>` flag; the runner validates it against `schedules/schemas/<schema_filename>` and reports failures without echoing values. |
| `artifact_filenames` | Exact artifact set written when complete. The runner rejects any other set. |
| `review_checks` | Human checks the engine cannot enforce yet. Printed in every report so a complete build is never read as filing-ready. |
| `blocks_schedule(blocker)` | Pure predicate over an upstream intake/normalize blocker. Return `True` for anything that can hide or corrupt this schedule's facts; in-scope items block even if upstream recorded them as warnings. Be conservative: unreadable and unparsed evidence blocks. |
| `build(context)` | Pure function of the ledger, approved policies, typed inputs, and AY rules. Returns `ScheduleBuild(complete, blockers, artifacts, consumed_inputs, summary, evidence_contributions, comparable)`. |
| `compare_filed(comparable, filed)` | Optional. Compares complete rows with an official filed return for `--compare-filed`; returns a document whose `summary` holds counts and booleans only. |

Rules a module must follow:

1. **No new arithmetic in the module.** Calculation lives in an independently tested function
   under `compute/` (or an existing bridge). The module only reads facts, calls it, and
   serializes.
2. **Missing facts are named blockers**, with one of the `resolution_kind` values defined in
   [human-in-the-loop.md](../human-in-the-loop.md). Never default a missing fact.
3. **`consumed_inputs` must contain every fact the outputs depend on.** Its hash is part of the
   build ID, so identical inputs reproduce identical bytes and any change creates a new build.
4. **`summary` holds counts and policy names only**, never amounts or identities; it is printed
   to operators and agents.
5. **Artifacts carry row-level provenance** back to `evidence_id` + locator.
6. **Schemas live under `schedules/schemas/`** and are validated at build time.
7. **Tests:** a scope test for `blocks_schedule`, at least one complete and one blocked synthetic
   scenario under `examples/<schedule>/` with committed expected outputs, and a test that the
   sample inputs are reproducible from their generator.

## Worked example: how Schedule AL would plug in (not implemented)

Schedule AL is a useful example because it exercises a gap in today's contract.

- **Calculator:** already exists and is tested: `compute.al.compute_schedule_al(total_income,
  threshold, assets)`. A module would call it unchanged.
- **Facts:** no parser produces assets/liabilities. They would arrive as a typed input
  `--assets` (`schedule-al-assets.schema.json`: `asset_id`, `category`, `total_cost`,
  `ownership_share`, `related_liability`, plus `source`/`reviewed_by`/`reviewed_at`) until a
  tested parser exists. Upstream scope would be intake `access:*` blockers only.
- **Threshold:** must come from the versioned AY rule file (`rules/ay_*.yaml`), never from the
  module. Adding it is a rule-release change.
- **The gap:** applicability depends on `total_income`, which only exists after the full-return
  `compute` stage. The current `ScheduleContext` gives modules the ledger only. Supporting AL
  would mean adding a declared dependency, for example `depends_on = ("calculation",)`, with the
  runner reading the active calculation's `calculation.json`, binding its hash into the
  `ScheduleBuildManifest`, and emitting a named blocker when no calculation exists. Until that is
  designed and reviewed, AL stays out of the registry.

The sketch, for orientation only:

```python
class ScheduleAlModule(ScheduleModule):
    schedule_id = "al"
    title = "Schedule AL"
    required_policies = ()
    typed_inputs = (TypedInput("assets", "schedule-al-assets.schema.json",
                               "Reviewed asset/liability facts"),)
    artifact_filenames = ("schedule-al.json", "schedule-al-provenance.json")

    def blocks_schedule(self, blocker):
        return str(blocker.get("blocker_id", "")).startswith("access:")

    def build(self, context):
        ...  # read typed assets + bound total_income, call compute_schedule_al, serialize
```

## Adding a module: checklist

1. Confirm the calculator exists and is tested; if not, build and test it first under `compute/`.
2. Decide every input's source: ledger table, typed input, policy, or AY rule. Anything else is a
   blocker.
3. Add the module, its schemas, and registry entry.
4. Add synthetic examples, expected outputs, and tests per rule 7.
5. Document scope and limitations in `docs/schedules/<schedule>.md` and link it from
   [supported-scope.md](../supported-scope.md).
6. Record the design decision in `07-decisions-log.md`.
