"""At-most-once send journal, send lock and the team-state check for send.py (ADR-0007).

"Better not to send than to send twice." Every send is written to a local journal BEFORE
the API call, so a crash, a timeout or a dropped connection can never lead to a second
send of the same draft:

    log/outbox/journal/<key>.json   one file per draft; key = sm-<16 hex> of the draft path
        status: sending   -> written just before the API call
                sent      -> the service returned a message id
                failed    -> the service clearly refused (4xx): nothing went out, may be retried
                uncertain -> no clear answer (timeout, dropped connection, 5xx): may have gone out
                not_sent  -> --reconcile (or the rep) established that nothing went out
    log/outbox/send.lock            one `send.py --send` at a time per repo

`sending` and `uncertain` block the draft until `send.py --reconcile` settles it. They also
count in the daily quota. log/outbox/ is git-ignored: previews and the journal hold message
text and stay on the rep's machine (only hashes and ids reach git, via approvals.csv).

Team state (one rule for every channel): no send without a successful read of `origin` in the
last 10 minutes. The read fetches origin and takes its `wiki/suppression.csv` (merged with the
local list) and `knowledge/sending.yaml` `paused_until` (the team pause switch). Offline and no
recent read -> refuse. A repo without `origin` is a sandbox: only test transports may send there.

Import only.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import time
from pathlib import Path

import mama_common as mc

FRESH_SECONDS = 600
LOCK_STALE_SECONDS = 900
BLOCKING = ("sending", "uncertain", "sent")


# ----------------------------------------------------------------------------
# Journal
# ----------------------------------------------------------------------------
def outbox_dir(root: Path) -> Path:
    return root / "log" / "outbox"


def key_for(draft_rel: str) -> str:
    return "sm-" + hashlib.sha256(draft_rel.replace("\\", "/").encode("utf-8")).hexdigest()[:16]


def _path(root: Path, key: str) -> Path:
    return outbox_dir(root) / "journal" / f"{key}.json"


def read(root: Path, key: str) -> dict | None:
    p = _path(root, key)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # Unreadable journal: assume the worst (it may have been sent).
        return {"key": key, "status": "uncertain", "detail": "journal file unreadable"}
    return data if isinstance(data, dict) else {"key": key, "status": "uncertain", "detail": "journal malformed"}


def write(root: Path, key: str, entry: dict) -> dict:
    """Write the entry durably (temp file, fsync, atomic replace) and return it."""
    p = _path(root, key)
    p.parent.mkdir(parents=True, exist_ok=True)
    entry = {**entry, "key": key, "updated": dt.datetime.now().isoformat(timespec="seconds")}
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(entry, fh, indent=2, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
    return entry


def entries(root: Path) -> list[dict]:
    folder = outbox_dir(root) / "journal"
    out = []
    for p in sorted(folder.glob("sm-*.json")) if folder.is_dir() else []:
        e = read(root, p.stem)
        if e:
            out.append(e)
    return out


def blocking_reason(entry: dict | None) -> str:
    if not entry:
        return ""
    st = entry.get("status")
    if st == "sent":
        return f"already sent ({entry.get('ref', '?')})"
    if st in ("sending", "uncertain"):
        return (f"send state {st}: it may have gone out. Run `python scripts/send.py --reconcile`; "
                f"never send it again before that")
    return ""


def pending_today(root: Path, rep: str, on: dt.date) -> int:
    """Uncertain or in-flight sends of this rep today: they count in the quota (they may have gone out)."""
    n = 0
    for e in entries(root):
        if e.get("rep") == rep and e.get("status") in ("sending", "uncertain"):
            if mc.to_date(str(e.get("started", ""))[:10]) == on:
                n += 1
    return n


# ----------------------------------------------------------------------------
# Lock
# ----------------------------------------------------------------------------
class SendLock:
    """One `send.py --send` at a time in this repo. A lock older than 15 minutes is taken over
    (its process died; the journal still protects every item it touched)."""

    def __init__(self, root: Path):
        self.path = outbox_dir(root) / "send.lock"
        self.held = False

    def acquire(self) -> str:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except OSError:
                    continue
                if age < LOCK_STALE_SECONDS:
                    return "another send is running in this repo: wait for it to finish"
                try:
                    self.path.unlink()
                except OSError:
                    return "another send is running in this repo: wait for it to finish"
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()} {dt.datetime.now().isoformat(timespec='seconds')}\n")
            self.held = True
            return ""
        return "could not take the send lock"

    def release(self) -> None:
        if self.held:
            try:
                self.path.unlink()
            except OSError:
                pass
            self.held = False


# ----------------------------------------------------------------------------
# Team state from origin (suppression + pause switch)
# ----------------------------------------------------------------------------
def origin_url(root: Path) -> str:
    code, out, _ = mc.run_git(["remote", "get-url", "origin"], cwd=root, timeout=15)
    return out.strip() if code == 0 else ""


def is_local_url(url: str) -> bool:
    """An origin on this machine's disk (a test or demo remote), not a shared team server."""
    if not url:
        return False
    if url.startswith("file://"):
        return True
    if "://" in url or (":" in url.split("/")[0] and not (len(url) > 1 and url[1] == ":")):
        return False  # https://, ssh://, git@host:path
    return True


def _origin_ref(root: Path) -> str:
    up = mc.git_upstream(root)
    if up.startswith("origin/"):
        return up
    code, out, _ = mc.run_git(["symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"], cwd=root, timeout=15)
    if code == 0 and out.strip():
        return out.strip()
    return "origin/main"


def _stamp_path(root: Path) -> Path:
    return outbox_dir(root) / "origin-read.json"


def team_state(root: Path) -> dict:
    """{"ok", "error", "sandbox", "url", "ref", "suppression": mc.Suppression | None, "paused_until": str,
    "read_at"}. Fetches origin unless it was read in the last 10 minutes."""
    url = origin_url(root)
    if not url:
        return {"ok": True, "error": "", "sandbox": True, "url": "", "ref": "", "suppression": None,
                "paused_until": "", "read_at": ""}
    st = {"ok": False, "error": "", "sandbox": is_local_url(url), "url": url, "ref": _origin_ref(root),
          "suppression": None, "paused_until": "", "read_at": ""}
    stamp = _stamp_path(root)
    fresh = False
    try:
        data = json.loads(stamp.read_text(encoding="utf-8"))
        fresh = 0 <= time.time() - float(data.get("epoch", 0)) < FRESH_SECONDS and data.get("ref") == st["ref"]
        st["read_at"] = data.get("at", "")
    except (OSError, ValueError, TypeError):
        pass
    if not fresh:
        code, _, err = mc.run_git(["fetch", "--quiet", "origin"], cwd=root, timeout=45)
        if code != 0:
            last = (err.strip().splitlines() or [f"exit {code}"])[-1]
            st["error"] = (f"offline: sending blocked. origin was not read in the last {FRESH_SECONDS // 60} minutes "
                           f"and `git fetch origin` failed ({last}). Try again when you are connected.")
            return st
    code, sup_text, err = mc.run_git(["show", f"{st['ref']}:{mc.SUPPRESSION_FILE}"], cwd=root, timeout=30)
    if code != 0:
        st["error"] = f"cannot read {mc.SUPPRESSION_FILE} on {st['ref']}: sending blocked"
        return st
    sup = mc.parse_suppression(sup_text, label=f"{st['ref']}:{mc.SUPPRESSION_FILE}")
    if sup.error:
        st["error"] = f"suppression_state_unavailable: {sup.error}"
        return st
    st["suppression"] = sup
    code, cfg_text, _ = mc.run_git(["show", f"{st['ref']}:knowledge/sending.yaml"], cwd=root, timeout=30)
    cfg = {}
    if code == 0 and mc.yaml is not None:
        try:
            cfg = mc.yaml.safe_load(cfg_text) or {}
        except Exception:  # noqa: BLE001
            st["error"] = f"knowledge/sending.yaml on {st['ref']} is not valid YAML: sending blocked"
            return st
    st["paused_until"] = mc.norm((cfg if isinstance(cfg, dict) else {}).get("paused_until"))
    if not fresh:
        now = dt.datetime.now()
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(json.dumps({"epoch": time.time(), "at": now.isoformat(timespec="seconds"),
                                     "ref": st["ref"]}), encoding="utf-8")
        st["read_at"] = now.isoformat(timespec="seconds")
    st["ok"] = True
    return st


def pause_active(value: str, now: dt.datetime | None = None) -> bool:
    """`paused_until: 2026-12-31` pauses through that whole day; `2026-12-31 14:00` until that minute.
    A value that is not a date pauses too (fail closed)."""
    v = mc.norm(value)
    if not v:
        return False
    now = now or dt.datetime.now()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            until = dt.datetime.strptime(v[:16] if "%H" in fmt else v[:10], fmt)
        except ValueError:
            continue
        if fmt == "%Y-%m-%d":
            until += dt.timedelta(days=1)
        return now < until
    return True
