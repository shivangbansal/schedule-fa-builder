# Agent guide

Deterministic, evidence-first Schedule FA builder for Indian income-tax returns. Read `README.md`
and `docs/schedules/schedule-fa.md` first.

- Python is the only authority for values, completeness, and blockers. Never compute, convert,
  round, infer, or edit tax values in prompts.
- Evidence directories are read-only; stage copies. Real data and outputs stay in gitignored paths.
- Never print or commit PAN, Aadhaar, account numbers, credentials, or document passwords.
- A missing source is a named blocker, never a silent zero; a source conflict has no implicit
  winner.
- Policies and account facts are human decisions; never mark anything approved on someone's behalf.
- Never fill, upload, submit, e-verify, pay, or post anything on the income-tax portal.
- Keep tax rules versioned by assessment year; never rewrite a historical rule version.
- Tests use synthetic fixtures only.
