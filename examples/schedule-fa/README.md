# Schedule FA examples (synthetic)

Every name, date, amount, price, and rate here is invented. See
[docs/schedules/schedule-fa.md](../../docs/schedules/schedule-fa.md) for what each scenario
demonstrates.

```bash
PYTHONPATH=src .venv/bin/python examples/schedule-fa/run_examples.py           # check
PYTHONPATH=src .venv/bin/python examples/schedule-fa/generate_samples.py --check
```

- `policies.yaml`: synthetic approvals for the three Schedule FA decisions. Never reuse them.
- `inputs-synthetic/`: generator-reproducible evidence (an INDMoney workbook in the real vendor
  layout and a Fidelity open-lots CSV), valuation inputs, account facts, and a synthetic filed
  return for the comparison demo.
- `scenarios/<name>/scenario.json`: the evidence files to stage, typed inputs, and expected exit
  code. The runner stages the files into a fresh directory, exactly like the skill.
- `scenarios/<name>/expected/`: expected `report.json` and, for complete builds, the JSON/CSV
  artifacts and filed comparison. The audit workbook is pinned by its hash in `report.json`.

Never place real evidence or real outputs in this directory.
