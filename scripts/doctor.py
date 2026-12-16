"""Check that this machine can run Sales Mama safely (preflight).

Fails (exit 1) on what turns a guard off or crashes a send; warns on the rest:
  - Python 3.10+ and PyYAML (python -m pip install -r requirements.txt)
  - every market time zone in knowledge/markets.yaml loads (Windows needs tzdata
    for zones other than SG, MY, IN and UTC)
  - the hooks' launcher (.claude/hooks/py.sh, run by sh) finds a Python 3.10+
    with PyYAML: otherwise the write guard blocks every write
  - the `python3` command that skills call is a real interpreter, not the
    Microsoft Store stub (which exits 49)
  - the WhatsApp Graph API version (knowledge/sending.yaml `whatsapp.graph_version`,
    default channels.GRAPH_VERSION) is v24.0 or later (warn: Meta retires old versions)

    python3 scripts/doctor.py --preflight
    python3 scripts/doctor.py --preflight --json
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mama_common as mc  # noqa: E402

FIX = "python -m pip install -r requirements.txt"


def _probe(cmd: list[str]) -> tuple[bool, str]:
    """True when `cmd -c ...` is a working Python 3.10+."""
    try:
        p = subprocess.run([*cmd, "-c", "import sys; print(sys.version.split()[0]); "
                                        "sys.exit(0 if sys.version_info >= (3, 10) else 3)"],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, type(exc).__name__
    out = (p.stdout or p.stderr).strip().splitlines()
    return p.returncode == 0, (out[0] if out else f"exit {p.returncode}")[:120]


def checks(root: Path) -> list[dict]:
    res: list[dict] = []

    def add(name: str, ok: bool, detail: str, level: str = "error") -> None:
        res.append({"check": name, "ok": ok, "level": level, "detail": detail})

    add("python >= 3.10", sys.version_info >= (3, 10), sys.version.split()[0])
    add("pyyaml installed", mc.yaml is not None, "ok" if mc.yaml is not None else f"missing: {FIX}")
    add("requirements.txt present", (root / "requirements.txt").is_file(), "repo root", "warn")
    markets = (mc.load_markets(root).get("markets") or {}) if mc.yaml is not None else {}
    for code, cfg in sorted(markets.items()):
        name = mc.norm((cfg or {}).get("tz")) or "UTC"
        try:
            mc.tzinfo_for(name)
            add(f"time zone {code} ({name})", True, "ok")
        except ValueError as exc:
            add(f"time zone {code} ({name})", False, str(exc))
    launcher = root / ".claude" / "hooks" / "py.sh"
    sh = shutil.which("sh") or shutil.which("bash")
    if launcher.is_file():
        if not sh:
            add("hooks launcher", False, "no sh on PATH (Windows: install Git for Windows, whose Git Bash "
                                         "Claude Code uses for hooks); the write guard would block every write")
        else:
            try:
                p = subprocess.run([sh, str(launcher), "-c", "import sys, yaml; print(sys.executable)"],
                                   capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
                ok, detail = p.returncode == 0, (p.stdout or p.stderr).strip().splitlines()
                detail = detail[-1][:160] if detail else f"exit {p.returncode}"
            except (OSError, subprocess.SubprocessError) as exc:
                ok, detail = False, type(exc).__name__
            add("hooks launcher (Python + PyYAML)", ok,
                detail if ok else f"{detail}: the hooks' Python needs PyYAML ({FIX} with that Python)")
    exe = shutil.which("python3")
    if not exe:
        add("python3 command", False, "not on PATH: skills call python3", "warn")
    else:
        ok, detail = _probe([exe])
        stub = "windowsapps" in exe.lower() and not ok
        add("python3 command", ok,
            ("Microsoft Store stub: commands in skills fail (hooks use the launcher). Turn off the python3 "
             "alias in Settings > Apps > Advanced app settings > App execution aliases, or install Python")
            if stub else f"{exe}: {detail}", "warn")
    try:
        import channels as ch
        ver = ch.graph_version(root)
        add("WhatsApp Graph API version", ch.graph_version_ok(ver),
            ver if ch.graph_version_ok(ver) else f"{ver} is older than v24.0: set knowledge/sending.yaml "
                                                  f"whatsapp.graph_version (Meta removes old versions)", "warn")
    except Exception as exc:  # noqa: BLE001
        add("WhatsApp Graph API version", False, str(exc), "warn")
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Preflight: can this machine run Sales Mama safely?")
    ap.add_argument("--preflight", action="store_true", help="run the preflight checks (default)")
    ap.add_argument("--json", action="store_true", help="print the results as JSON")
    args = ap.parse_args(argv)
    mc.setup_stdout()
    res = checks(mc.repo_root())
    failed = [c for c in res if not c["ok"] and c["level"] == "error"]
    if args.json:
        print(json.dumps({"ok": not failed, "checks": res}, indent=2))
    else:
        for c in res:
            mark = "ok  " if c["ok"] else ("FAIL" if c["level"] == "error" else "warn")
            print(f"{mark}  {c['check']}: {c['detail']}")
        print("preflight: " + ("ok" if not failed else f"{len(failed)} problem(s); fix them before sending"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
