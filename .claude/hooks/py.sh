#!/bin/sh
# Run a Sales Mama script with a real Python 3.10+.
# Hooks must not depend on `python3` alone: on Windows it is often the Microsoft
# Store stub, which exits 49, and Claude Code lets the action through when a
# hook fails to run. Try python3, then python, then the py launcher; if none
# works, exit 127 so a hook with "onFailure": "block" stops the action.
for c in python3 python "py -3"; do
  # </dev/null: the probe must not eat the hook JSON meant for the script
  if $c -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' </dev/null >/dev/null 2>&1; then
    exec $c "$@"
  fi
done
echo "Sales Mama: no working Python 3.10+ (tried python3, python, py -3). Run: python scripts/doctor.py --preflight" >&2
exit 127
