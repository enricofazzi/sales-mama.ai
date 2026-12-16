"""The kit's scripts must run on the task's date, not the machine's.

recommend.py decays signals by date, so a run in 2027 would score the same
2026-11-02 task differently. The runner exports MAMA_TODAY = task as_of.

    python tests/test_as_of_clock.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fixture import make_task, run_bench, write_adapter  # noqa: E402

OBSERVER = '''import json, os, sys
from pathlib import Path
box = Path(sys.argv[1])
(box / "answer.json").write_text(json.dumps({"today": os.environ.get("MAMA_TODAY", "")}), encoding="utf-8")
'''


def main() -> int:
    tmp = Path(tempfile.mkdtemp())
    make_task(tmp / "tasks", "respond", "respond-01-x", {"grader": "checks", "checks": []})
    tj = tmp / "tasks" / "dev" / "respond" / "respond-01-x" / "task.json"
    task = json.loads(tj.read_text(encoding="utf-8"))
    tj.write_text(json.dumps({**task, "as_of": "2026-11-02"}), encoding="utf-8")
    keep = tmp / "traces"
    env = {**os.environ, "MAMA_TODAY": "2031-01-01"}  # an ambient clock must not leak in
    run_bench(tmp / "tasks", write_adapter(tmp / "observer.py", OBSERVER), "--keep-traces", str(keep), env=env)
    seen = json.loads((keep / "respond-01-x" / "trial1" / "answer.json").read_text(encoding="utf-8"))
    ok = seen["today"] == "2026-11-02"
    print("as_of clock OK: adapter runs on the task's date" if ok else f"adapter saw MAMA_TODAY={seen['today']!r}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
