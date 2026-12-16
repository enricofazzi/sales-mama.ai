#!/usr/bin/env bash
# Sales Mama nightly run (macOS / Linux). Scheduled by `mama-setup --runner`.
# Runner-safe (scripts/runner_policy.py): it runs as `nightly-bot` (role rep, not the
# manager), writes only wiki/ raw/ log/, runs only the listed scripts and shares work only
# through scripts/sync.py. It refuses to start when `runner_policy.py --check` fails.
# Usage: runner/nightly.sh ["/mama-nightly dry-run"]   (default prompt: /mama-nightly)
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
# cron and launchd start with a bare PATH; add the usual install locations.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
# Identity nightly-bot: scripts and the write guard read MAMA_RUNNER; send.py and connect.py refuse (ADR-0007).
export MAMA_RUNNER=1
export GIT_AUTHOR_NAME="Sales Mama nightly-bot" GIT_AUTHOR_EMAIL="nightly-bot@sales-mama.invalid"
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
mkdir -p runner/logs
TS=$(date +%Y%m%d-%H%M)
PROMPT="${1:-/mama-nightly}"
SUFFIX=""; [[ "$PROMPT" == *dry-run* ]] && SUFFIX="-dry-run"
if ! mkdir runner/logs/.lock 2>/dev/null; then
  echo "$TS skipped: another run holds runner/logs/.lock" >> runner/logs/runs.log
  exit 1
fi
trap 'rmdir runner/logs/.lock' EXIT

PY=""
for c in python3 python "py -3"; do
  if $c -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' </dev/null >/dev/null 2>&1; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "$TS refused: no working Python 3.10+ (run python scripts/doctor.py --preflight)" >> runner/logs/runs.log
  exit 1
fi
if ! CHECK=$($PY scripts/runner_policy.py --check 2>&1); then
  { echo "$TS refused: not runner-safe"; echo "$CHECK"; } >> runner/logs/runs.log
  exit 1
fi
ALLOWED=$($PY scripts/runner_policy.py --allowed)
DENIED=$($PY scripts/runner_policy.py --disallowed)

claude -p "$PROMPT" \
  --setting-sources project \
  --permission-mode dontAsk \
  --permission-prompts none \
  --allowedTools "$ALLOWED" \
  --disallowedTools "$DENIED" \
  --output-format json > "runner/logs/$TS$SUFFIX.json" 2>&1
CODE=$?
echo "$TS prompt=\"$PROMPT\" exit=$CODE log=runner/logs/$TS$SUFFIX.json" >> runner/logs/runs.log
exit $CODE

# Codex: not runner-safe (no write-guard hook, and workspace-write lets it change scripts/).
# Do not schedule Codex as the nightly runner.
