# Evals

Built from Phase 1 onward and run with `python3 scripts/eval.py` after every phase and every change to AGENTS.md, a skill or `knowledge/`. Targets are in PLAN.md §16.

| Path | What goes here | Built in |
|---|---|---|
| `golden_accounts/` | 10 accounts per live market with hand-verified facts, expected signals and expected recommendation (one `.md` each, account template + an `## Expected` section) | Phase 1–3 |
| `labeled_replies.csv` | ~40 real, anonymised replies per market with the correct class | Phase 4 |
| `labeled_matches.csv` | ~50 scanned items per market with the correct account (or `new` / `reject`); optional trailing columns `reg_id,domain,city,note` give resolve.py the same evidence the scan had. `source: synthetic` marks hand-made hard cases against fictional accounts | Phase 2 |
| `allocation_cases/` | small pools with known-correct constraints (market, territory, capacity) | Phase 6 |
| `fixtures/` | frozen copies of each golden account's page (`fixtures/wiki/accounts/<id>.md`) and of the `raw/` files it cites, as of the golden's `as_of` date. The regression suite reads these, never the live `wiki/` | Phase 3 |

`eval.py` prints PASS / FAIL / PENDING per PLAN.md §16 row (`--json` for mama-weekly). PENDING names the phase that makes a row measurable.

Two gates:

| Command | Reads | On a FAIL | Used by |
|---|---|---|---|
| `eval.py --suite regression` | `evals/` (golden accounts, labelled sets, `fixtures/`), the skills' and console's A2UI examples, `knowledge/` as config. Never `wiki/` or `log/` | exit 1 (blocks) | code CI (`.github/workflows/ci.yml`) |
| `eval.py --suite data` | the team's live `wiki/` and `log/` | `WARN` line, exit 0; `--strict` exits 1 | CI (informative step), `mama-weekly`, nightly health |
| `eval.py` (= `--suite all`) | both | exit 1, exactly as before the split | phase gates, local runs |

So a broken page in `wiki/` never fails a code PR, but shows up in the `data` report; a broken golden fails `regression`. Golden recommendations must match 100% in `regression` (the math is deterministic, ADR-0003); the ≥ 80% target applies to the live pages in `data`. When you add or change a golden account, refresh its frozen page: copy `wiki/accounts/<id>.md` and the `raw/` files its `## Signals` cite into `fixtures/` (same relative paths), and set `as_of` to the date the expectation was written. Golden accounts: copy `golden_accounts/_template.md` to `golden_accounts/<id>.md` (files starting with `_` are skipped). Fictional or anonymised data only until ADR-0005 is accepted.

Rule (from `docs/LEARNINGS.md`): when the pilot finds a mistake, add the failing case here first, then fix it.
