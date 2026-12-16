"""PreToolUse hook on Bash: under the nightly runner (env MAMA_RUNNER), only the runner policy's commands.

Outside the runner it does nothing (exit 0). With MAMA_RUNNER set, a Bash command runs only if
runner_policy.permits() allows it: one of the named scripts or the two git commands, with no shell
operators (; & | ` $ < > newline) and no `..`. Anything else, or a hook payload it cannot read,
exits 2 (blocked). This is the second lock behind the runner's --allowedTools, which Claude Code
matches by text: `python3 scripts/find.py > scripts/sync.py` must never run.

Claude Code runs it from .claude/settings.json (matcher Bash, onFailure block).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))


def main() -> int:
    if not os.environ.get("MAMA_RUNNER", "").strip():
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        cmd = str(((payload.get("tool_input") or {}) if isinstance(payload, dict) else {}).get("command", ""))
    except ValueError:
        print("Sales Mama runner guard: unreadable hook payload; command blocked", file=sys.stderr)
        return 2
    try:
        import runner_policy
        ok = runner_policy.permits("Bash", cmd.strip())
    except Exception as exc:  # noqa: BLE001
        print(f"Sales Mama runner guard: internal error ({type(exc).__name__}); command blocked", file=sys.stderr)
        return 2
    if ok:
        return 0
    print(f"Sales Mama runner guard: the nightly runner may not run `{cmd.strip()[:120]}` "
          "(only the scripts in scripts/runner_policy.py, no shell operators)", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
