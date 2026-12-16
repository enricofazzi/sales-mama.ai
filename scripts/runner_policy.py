"""Runner-safe policy for the unattended nightly runner (roadmap 1.5).

The nightly run reads untrusted web pages with nobody watching. This file is
the ONE place that says what that run may do, and checks that the repo keeps
to it, so "an injected page -> the agent writes scripts/x.py -> runs it ->
pushes it" cannot happen:

- identity `nightly-bot` (role rep, never the manager): runner/nightly.* set
  MAMA_RUNNER=1, which mama_common.current_user() and guard.py honour;
- writes only under wiki/, log/ and (new files) raw/: the allow rules below,
  plus guard.py, which blocks everything else under MAMA_RUNNER;
- Bash only for a fixed list of scripts (never `scripts/*`), `git pull
  --rebase --autostash` and `git status`; no `git add/commit/push`: the only
  way out is scripts/sync.py, which stages wiki/ raw/ log/ reps/ only;
- no subagent (scout, researcher, vam, verifier) has Bash, and none is told
  to run a script: the skills that spawn them run the scripts themselves.

    python3 scripts/runner_policy.py --check       # exit 1 and list what is missing
    python3 scripts/runner_policy.py --allowed     # value for claude --allowedTools
    python3 scripts/runner_policy.py --disallowed  # value for claude --disallowedTools

runner/nightly.* refuse to start claude when --check fails, and
`mama-setup --runner` refuses to write or schedule anything (ADR-0007).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

INTERPRETERS = ("python3", "python", "py -3")
# Scripts the nightly skills (mama-nightly, mama-scan, mama-vam) run. Exact names: a
# pattern like `scripts/*` would also run a file the model managed to drop there.
RUNNER_SCRIPTS = ("find.py", "fetch_dataset.py", "resolve.py", "score.py", "allocate.py",
                  "lint.py", "build_books.py", "sync.py")
# Claude Code matches file paths only with Edit(...) rules, which cover Write too (a Write(path) rule is
# ignored with a warning: checked live with claude 2.1.348). guard.py keeps existing raw/ files immutable.
WRITE_ALLOW = ("Edit(wiki/**)", "Edit(log/**)", "Edit(raw/**)")
OTHER_ALLOW = ("Bash(git pull --rebase --autostash)", "Bash(git status)", "Bash(git status *)",
               "WebSearch", "WebFetch", "Read", "Glob", "Grep", "Agent", "Skill")
PROTECTED = ("scripts/**", ".claude/**", ".agents/**", ".codex/**", "knowledge/**", "runner/**",
             "integrations/**", "reps/**", "AGENTS.md", "CLAUDE.md")
GIT_DENY = ("Bash(git push)", "Bash(git push *)", "Bash(git add *)", "Bash(git commit *)",
            "Bash(git remote *)", "Bash(git config *)", "Bash(git reset *)", "Bash(git checkout *)")
SHELL_META = re.compile(r"[;&|`$<>\n]|\.\.")
RUNNER_FILES = ("runner/nightly.sh", "runner/nightly.ps1")
FORBIDDEN_IN_RUNNER = ("acceptEdits", "bypassPermissions", "--permission-mode auto", "dangerously-skip-permissions",
                       "git push", "Bash(", "codex exec")


def allowed() -> list[str]:
    out = list(OTHER_ALLOW) + list(WRITE_ALLOW)
    for py in INTERPRETERS:
        for s in RUNNER_SCRIPTS:
            out += [f"Bash({py} scripts/{s})", f"Bash({py} scripts/{s} *)"]
    return out


def disallowed() -> list[str]:
    out = list(GIT_DENY)
    for py in INTERPRETERS + ("py",):
        out += [f"Bash({py} scripts/send.py *)", f"Bash({py} scripts/connect.py *)"]
    for p in PROTECTED:
        out.append(f"Edit({p})")
    return out


def _rule_matches(rule: str, tool: str, arg: str) -> bool:
    """A simple model of a Claude Code permission rule: `Tool` or `Tool(pattern)`,
    where a trailing ` *` also matches the bare command and `**` any path."""
    m = re.fullmatch(r"(\w+)(?:\((.*)\))?", rule)
    if not m or m.group(1) != tool:
        return False
    pat = m.group(2)
    if pat is None:
        return True
    if tool == "Bash":
        if pat.endswith(" *") and arg == pat[:-2]:
            return True
        return fnmatch.fnmatchcase(arg, pat)
    return fnmatch.fnmatchcase(arg.replace("\\", "/"), pat.replace("**", "*"))


def permits(tool: str, arg: str = "") -> bool:
    """Would the runner's flags let this call through without a prompt? Deny wins;
    commands with shell operators or `..` are treated as not allowed (conservative)."""
    if tool == "Bash" and SHELL_META.search(arg):
        return False
    if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        if ".." in arg.replace("\\", "/").split("/"):
            return False
        tool = "Edit"  # Edit(path) rules cover every file-editing tool
    if any(_rule_matches(r, tool, arg) for r in disallowed()):
        return False
    return any(_rule_matches(r, tool, arg) for r in allowed())


def _code_lines(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def check(root: Path) -> list[str]:
    """Everything that keeps the runner from being runner-safe; [] = safe."""
    problems: list[str] = []
    # 1. The policy itself.
    for rule in allowed():
        if rule in ("Bash", "Edit", "Write") or re.search(r"git (push|add|commit)", rule) or \
                re.search(r"scripts/\*|send\.py|connect\.py", rule):
            problems.append(f"policy: allow rule `{rule}` is too broad")
    for rule in allowed() + disallowed():
        if rule.startswith(("Write(", "MultiEdit(")):
            problems.append(f"policy: `{rule}` is ignored by Claude Code; use Edit(path)")
    if not any("scripts/sync.py" in r for r in allowed()):
        problems.append("policy: scripts/sync.py (the only way to push) is not allowed")
    # 2. The runner files take their flags from here and refuse when this check fails.
    for rel in RUNNER_FILES:
        p = root / rel
        if not p.is_file():
            problems.append(f"{rel}: missing")
            continue
        code = _code_lines(p.read_text(encoding="utf-8"))
        # --setting-sources project: the machine's ~/.claude and .claude/settings.local.json allow rules
        # would otherwise be added to the runner's.
        for need in ("MAMA_RUNNER", "--setting-sources project", "--permission-mode dontAsk", "--permission-prompts none",
                     "runner_policy.py --check", "runner_policy.py --allowed", "runner_policy.py --disallowed"):
            if need not in code:
                problems.append(f"{rel}: does not use `{need}`")
        for bad in FORBIDDEN_IN_RUNNER:
            if bad in code:
                problems.append(f"{rel}: contains `{bad}`")
    # 3. Subagents: no Bash, and no instruction to run a script.
    agents = sorted((root / ".claude" / "agents").glob("*.md"))
    if not agents:
        problems.append(".claude/agents: no agent files")
    import mama_common as mc
    for a in agents:
        page = mc.read_page(a, root)
        tools = {t.strip() for t in str(((page.meta if page else None) or {}).get("tools") or "").split(",")}
        if "Bash" in tools:
            problems.append(f".claude/agents/{a.name}: has Bash")
        if re.search(r"python3? scripts/|py -3 scripts/", a.read_text(encoding="utf-8")):
            problems.append(f".claude/agents/{a.name}: tells the agent to run a script")
    for a in sorted((root / ".codex" / "agents").glob("*.toml")):
        if re.search(r"python3? scripts/|py -3 scripts/", a.read_text(encoding="utf-8")):
            problems.append(f".codex/agents/{a.name}: tells the agent to run a script")
    # 4. The write guard runs before every write and blocks when it cannot run.
    try:
        cfg = json.loads((root / ".claude" / "settings.json").read_text(encoding="utf-8"))
        hooks = [h for g in (cfg.get("hooks") or {}).get("PreToolUse") or []
                 if {"Edit", "Write"} <= set(str(g.get("matcher", "")).split("|"))
                 for h in g.get("hooks", []) if "guard.py" in h.get("command", "")]
        if not any(h.get("onFailure") == "block" for h in hooks):
            problems.append(".claude/settings.json: no blocking guard.py hook on Edit|Write")
        bash = [h for g in (cfg.get("hooks") or {}).get("PreToolUse") or []
                if "Bash" in str(g.get("matcher", "")).split("|")
                for h in g.get("hooks", []) if "runner_bash_guard.py" in h.get("command", "")]
        if not any(h.get("onFailure") == "block" for h in bash):
            problems.append(".claude/settings.json: no blocking runner_bash_guard.py hook on Bash")
    except (OSError, ValueError) as exc:
        problems.append(f".claude/settings.json: unreadable ({exc})")
    # 5. The guard knows the runner: it blocks a runner write to scripts/.
    payload = json.dumps({"tool_name": "Write", "tool_input": {"file_path": "scripts/x.py", "content": "x"}})
    env = {**os.environ, "MAMA_RUNNER": "1", "MAMA_ROOT": str(root)}
    try:
        proc = subprocess.run([sys.executable, str(root / "scripts" / "guard.py")], input=payload, text=True,
                              capture_output=True, env=env, timeout=60)
        if proc.returncode != 2:
            problems.append(f"scripts/guard.py: lets the runner write scripts/x.py (exit {proc.returncode})")
    except (OSError, subprocess.SubprocessError) as exc:
        problems.append(f"scripts/guard.py: cannot run ({exc})")
    # 6. The Bash hook blocks a command the policy does not allow, e.g. a redirect into scripts/.
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "python3 scripts/find.py > scripts/sync.py"}})
    try:
        proc = subprocess.run([sys.executable, str(root / "scripts" / "runner_bash_guard.py")], input=payload,
                              text=True, capture_output=True, env=env, timeout=60)
        if proc.returncode != 2:
            problems.append(f"scripts/runner_bash_guard.py: lets the runner redirect into scripts/ (exit {proc.returncode})")
    except (OSError, subprocess.SubprocessError) as exc:
        problems.append(f"scripts/runner_bash_guard.py: cannot run ({exc})")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Runner-safe policy for the nightly runner: the claude flags "
                                             "it runs with, and a check that the repo keeps to it.")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="exit 1 and list problems if the runner is not runner-safe")
    g.add_argument("--allowed", action="store_true", help="print the --allowedTools value")
    g.add_argument("--disallowed", action="store_true", help="print the --disallowedTools value")
    args = ap.parse_args(argv)
    import mama_common as mc
    mc.setup_stdout()
    if args.allowed:
        print(",".join(allowed()))
        return 0
    if args.disallowed:
        print(",".join(disallowed()))
        return 0
    problems = check(mc.repo_root())
    if problems:
        print("NOT runner-safe; do not schedule or run the nightly runner:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("runner-safe: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
