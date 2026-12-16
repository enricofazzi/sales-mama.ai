#!/usr/bin/env bash
# Telegram companion publisher (macOS / Linux): run every 10 minutes (cron / systemd timer) on a
# DEDICATED read-only clone. Pulls fast-forward only, then writes per-rep snapshots outside the repo,
# and only when the checkout is clean and exactly at its upstream (stale data is never labelled fresh).
# Snapshot folder: $MAMA_TELEGRAM_SNAPSHOTS (set the SAME folder for the bot), else the config default.
# Usage: publish.sh [--names]     (--names only after the manager/DPO agree, ADR-0011)
set -uo pipefail
cd "$(dirname "$0")/../.." || exit 1
OUT="${MAMA_TELEGRAM_SNAPSHOTS:-${MAMA_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/sales-mama}/telegram/snapshots}"
git pull --ff-only --quiet || { echo "pull failed: snapshots not refreshed (the bot says data is unavailable after 15 min)"; exit 1; }
exec python3 scripts/rep_digest.py --all --require-clean-upstream --out "$OUT" "$@"
