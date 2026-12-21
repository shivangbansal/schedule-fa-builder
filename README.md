# Deterministic Schedule FA builder (Indian ITR)

Builds a provenance-bound **Schedule FA** (foreign assets: A2 custodial accounts, A3 equity
interests) for an Indian income-tax return from INDMoney and Fidelity evidence, using a
deterministic Python engine. A Copilot CLI skill (`/schedule-fa`) can drive it, but every value,
peak, conversion, and blocker comes from Python - never from an LLM.

> Not tax advice. The output is a review artifact. You remain responsible for every figure you
> file. The engine never fills, uploads, submits, or e-verifies anything on the income-tax portal.

## What it does

- Reads the INDMoney consolidated report's `Schedule FA` sheet (as on 31 December) and the
  Fidelity open-lots CSV.
- Values each Fidelity lot from evidence-bound market data you supply (daily prices, exchange
  holidays, an FX series such as SBI TT buying rates, the dividend schedule), rounding half-up to
  the rupee per lot.
- Produces `schedule-fa.json`, A2/A3 CSVs, a provenance map, an audit workbook, and a report of
  every blocker with who must resolve it. Missing or conflicting facts block; nothing is defaulted.
- Optionally compares the result with a filed ITR-2 JSON, row by row.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
PYTHONPATH=src .venv/bin/python examples/schedule-fa/run_examples.py   # synthetic demo
```

Full guide (install, inputs, outputs, method, limitations, next-year steps):
[docs/schedules/schedule-fa.md](docs/schedules/schedule-fa.md).

## Data safety

- Keep real evidence and outputs in a gitignored folder (the default workspace is `.local/`).
- Never commit real statements, account numbers, PAN, or outputs. Everything under `examples/` is
  synthetic.

## Layout

- `src/itr_engine/` - engine (parsers, normalization, ledger, valuation, Schedule FA module, CLI)
- `src/itr_engine/schedules/` - schedule contract, Schedule FA module, JSON Schemas
- `src/itr_engine/tools/fa_valuation_inputs.py` - builds valuation inputs from market data
- `.github/skills/schedule-fa/SKILL.md` - the Copilot skill
- `examples/schedule-fa/` - synthetic inputs, scenarios, expected outputs
- `docs/` - Schedule FA guide, schedule-module contract, human-in-the-loop boundary, determinism
  contract, supported scope
- `rules/`, `policies/` - versioned assessment-year rules and the policy template

## Tests

```bash
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests
```

The engine also contains earlier, more general ITR-2 components (salary, capital gains, tax
computation). They are included because Schedule FA shares their ingestion layer, but only
Schedule FA is the supported, documented surface of this package.

## License

MIT - see [LICENSE](LICENSE). Not tax advice; see the disclaimer above.
