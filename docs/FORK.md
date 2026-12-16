# The `hardened` branch

`hardened` is an unofficial fork branch of [neam-lang/sales-mama.ai](https://github.com/neam-lang/sales-mama.ai)
(Apache-2.0). It is not the upstream product. It is kept as a stack of small, themed
commits on top of upstream `main`, so each step can be offered upstream as its own PR.

## What is in the stack
`git log --oneline upstream/main..hardened` lists it. In order:
1. Upstream PRs #2–#4 (allocate on Python 3.12, suppression fails closed, benchmark runner).
2. WhatsApp template rule 5 and the live-market check on send.
3. Telegram rep companion (ADR-0011, `proposed`; read-only digest).
4. Phase 0: declared dependencies and `doctor.py --preflight`; eval and benchmark on a fixed date;
   hooks that run a real Python and a write guard that fails closed; send gates for every
   interpreter name.
5. Phase 1: Windows CI, outbox at-most-once, fresh suppression and the team pause switch,
   Graph API version from config, and the items listed in the commit log.

## Keeping it current
- CI runs on Ubuntu and Windows for every push to `hardened`.
- `upstream-drift.yml` checks every Monday that the stack still rebases cleanly on upstream
  `main`. It never pushes. When it goes red, rebase by hand:
  `git fetch upstream && git rebase upstream/main`, fix each conflict in its own commit, run
  `python scripts/selftest.py`, then push with `--force-with-lease` to the fork only.

## Do not use this branch as a team repo
`scripts/sync.py` (the session Stop hook) commits `wiki/ raw/ log/ reps/` and pushes to the
branch's upstream. Opening Claude Code inside a checkout of `hardened` that tracks the fork would
push demo data there. Use a separate team repo for real work.
