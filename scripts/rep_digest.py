"""Per-rep snapshot for the Telegram companion (ADR-0011, proposed).

The publisher side of the Telegram rep companion. It reads the repo (accounts,
touches, drafts, appointments) and writes one small JSON file per person into a
folder OUTSIDE the repo. The bot (integrations/telegram/bot.py) reads only those
files: it has no clone, no git credential and no access to the wiki.

Who and what: only the people in the manager's pilot roster (knowledge/telegram.yaml
`pilot:`), and only their accounts in a live market (markets.yaml `live`). A snapshot
holds counts, the time and status of the next appointment, and when the repo was
checked. With --names it also holds up to three company names per list, taken ONLY
from knowledge/telegram.yaml `names:` (account id -> display name), which the manager
fills after the DPO agrees; an account missing there is counted but not named, so a
sole proprietor's own name never leaves by accident. Snapshots of people no longer
in the roster are deleted. It never
holds contact names, emails, phone numbers, locations, draft or reply text, or
account slugs: integrations/telegram/schema.py rejects anything else.

    python3 scripts/rep_digest.py --all --out <snapshot folder> --require-clean-upstream
    python3 scripts/rep_digest.py --rep mei --out <dir> --names --json

--require-clean-upstream (the publisher scripts use it) refuses to write when the
checkout has local changes or is not exactly at its upstream, so stale data is
never labelled fresh. Times are Singapore time (the live market). Work a rep has
not synced yet is not in the repo, so it is not in the snapshot; the bot says so.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_books  # noqa: E402
import mama_common as mc  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "integrations" / "telegram"))
import schema  # noqa: E402  (shared with the bot)

validate_snapshot = schema.validate_snapshot
CONFIG_FILE = Path("knowledge") / "telegram.yaml"  # manager-owned: pilot roster + approved names


def _now(tz: dt.tzinfo) -> dt.datetime:
    pinned = os.environ.get("MAMA_NOW", "").strip()
    if pinned:
        return dt.datetime.strptime(pinned[:16], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    return dt.datetime.now(tz)


def _config(root: Path) -> dict:
    data = mc.load_yaml(root / CONFIG_FILE, {}) or {}
    return data if isinstance(data, dict) else {}


def pilot_roster(root: Path) -> list[str]:
    """Rep ids the manager enrolled (knowledge/telegram.yaml `pilot:`); nobody else gets a snapshot."""
    return [str(x) for x in mc.as_list(_config(root).get("pilot")) if schema.ID_RE.fullmatch(str(x))]


def live_markets(root: Path) -> set[str]:
    return {mc.norm(m).upper() for m in mc.as_list(mc.load_markets(root).get("live"))}


def approved_names(root: Path) -> dict[str, str]:
    """account id -> manager-approved display name (knowledge/telegram.yaml `names:`)."""
    raw = _config(root).get("names")
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, str) and not schema.bad_text(v)}


def _names(pages: list[mc.Page], allowed: dict[str, str]) -> list[str]:
    return [allowed[p.id] for p in pages if p.id in allowed][:schema.MAX_NAMES]


def _drafts_to_review(root: Path, rep_id: str, owned: dict[str, mc.Page]) -> list[mc.Page]:
    """Saved email drafts of this rep on accounts they still own, not sent yet: no `sent_ref`, and no `sent`
    touch carrying the draft's mailbox reference (a draft the rep sent by hand, found by mama-replies).
    One per mailbox draft (by `ref`), else one per file."""
    sent_refs = {mc.norm(t.get("ref")) for t in mc.load_touches(root)
                 if mc.norm(t.get("status")) == "sent" and mc.norm(t.get("ref"))}
    out: dict[str, mc.Page] = {}
    folder = root / "log" / "drafts"
    for p in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        page = mc.read_page(p, root)
        m = page.meta if page else None
        if not m or mc.norm(m.get("rep")) != rep_id or mc.norm(m.get("channel")) != "email":
            continue
        ref = mc.norm(m.get("ref"))
        real_ref = ref if ref and ref != "pending-mailbox" else ""
        if mc.norm(m.get("sent_ref")) or mc.norm(m.get("account")) not in owned or \
                (real_ref and ({real_ref, f"gmail:{real_ref}"} & sent_refs)):
            continue
        out.setdefault(real_ref or f"file:{page.rel}", page)
    return list(out.values())


def _parse_start(value: str, tz: dt.tzinfo) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(mc.norm(value))
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=tz)).astimezone(tz)


def _ambiguous_ids(root: Path) -> set[str]:
    """Appointment ids whose history cannot be trusted: rows out of time order (two clones merged with
    merge=union), or two rows with the same timestamp that disagree (status, start or end). load_appointments()
    takes the last row in the file as current, which is only right when the history is in order."""
    seen: dict[str, list[tuple[str, tuple]]] = {}
    for row in mc.appointment_history(root):
        aid = mc.norm(row.get("id"))
        if aid:
            seen.setdefault(aid, []).append((mc.norm(row.get("ts")), (mc.norm(row.get("status")),
                                             mc.norm(row.get("starts")), mc.norm(row.get("ends")))))
    bad = set()
    for aid, hist in seen.items():
        stamps = [ts for ts, _ in hist]
        by_ts: dict[str, set[tuple]] = {}
        for ts, fields in hist:
            by_ts.setdefault(ts, set()).add(fields)
        if stamps != sorted(stamps) or any(len(s) > 1 for s in by_ts.values()):
            bad.add(aid)
    return bad


def _meetings_today(root: Path, rep_id: str, owned: dict[str, mc.Page], now: dt.datetime) -> tuple[list, bool]:
    """([(start, status, account page)], ambiguous) for today's live appointments of this rep on owned accounts."""
    out, ambiguous = [], False
    unclear = _ambiguous_ids(root)
    for aid, row in mc.load_appointments(root).items():
        acc = mc.norm(row.get("account"))
        if mc.norm(row.get("rep")) != rep_id or acc not in owned:
            continue
        if aid in unclear:
            ambiguous = True
            continue
        status = mc.norm(row.get("status"))
        start = _parse_start(row.get("starts", ""), now.tzinfo)
        if status in mc.LIVE_APPOINTMENT and start and start.date() == now.date():
            out.append((start, status, owned[acc]))
    return sorted(out, key=lambda x: x[0]), ambiguous


def repo_state(root: Path) -> tuple[str, str]:
    """(short HEAD, problem). problem is '' when the checkout is clean and exactly at its upstream."""
    code, head, _ = mc.run_git(["rev-parse", "HEAD"], cwd=root, timeout=15)
    if code != 0:
        return "", "not a git checkout"
    head = head.strip()
    code, dirty, _ = mc.run_git(["status", "--porcelain", "--untracked-files=normal"], cwd=root, timeout=30)
    if code != 0 or dirty.strip():
        return head[:12], "the checkout has local changes or untracked files"
    code, up, _ = mc.run_git(["rev-parse", "@{u}"], cwd=root, timeout=15)
    if code != 0:
        return head[:12], "no upstream branch"
    if up.strip() != head:
        return head[:12], "HEAD is not at its upstream (pull failed, or local commits)"
    return head[:12], ""


def build_snapshot(root: Path, rep: dict, now: dt.datetime | None = None, names: bool = False,
                   rev: str = "") -> dict:
    _, tz = mc.market_tz(root, "SG")
    now = now or _now(tz)
    on = now.date()
    rep_id = mc.norm(rep.get("id"))
    live = live_markets(root)
    owned = {p.id: p for p in mc.iter_pages("account", root)
             if mc.norm(p.meta.get("owner")) == rep_id and mc.norm(p.meta.get("market")).upper() in live}
    st = build_books.rep_stats(rep, list(owned.values()), mc.load_touches(root), on)
    due_today = [p for p in st["due"] if mc.to_date(p.meta.get("next_action_due")) == on]
    overdue = [p for p in st["due"] if p not in due_today]
    drafts = _drafts_to_review(root, rep_id, owned)
    draft_accounts = [owned[a] for a in dict.fromkeys(mc.norm(p.meta.get("account")) for p in drafts)]
    meetings, ambiguous = _meetings_today(root, rep_id, owned, now)
    nxt = next((m for m in meetings if m[0] >= now), None)
    allowed = approved_names(root) if names else {}
    return {
        "schema": schema.SCHEMA, "rep": rep_id,
        "role": "manager" if mc.norm(rep.get("role")) == "manager" else "rep",
        "date": on.isoformat(), "generated_at": now.isoformat(timespec="minutes"),
        "repo_checked": now.strftime("%H:%M"), "repo_rev": rev,
        "counts": {"due_today": len(due_today), "overdue": len(overdue), "drafts_to_review": len(drafts),
                   "meetings_today": sum(1 for m in meetings if m[1] != "tentative"),
                   "meetings_tentative": sum(1 for m in meetings if m[1] == "tentative"),
                   "hot": len(st["hot"]), "at_risk": len(st["at_risk"])},
        "names": {"due_today": _names(due_today, allowed), "overdue": _names(overdue, allowed),
                  "drafts_to_review": _names(draft_accounts, allowed)} if names else {},
        "next_meeting": {"time": nxt[0].strftime("%H:%M"), "status": nxt[1],
                         "company": allowed.get(nxt[2].id, "")} if nxt else None,
        "flags": ["appointments_ambiguous"] if ambiguous else [],
    }


def write_snapshot(out_dir: Path, snap: dict) -> Path:
    """Atomic write (unique temp file + os.replace in the same folder), only for a valid snapshot."""
    probs = validate_snapshot(snap, snap.get("rep"))
    if probs:
        raise ValueError("invalid snapshot: " + ", ".join(probs))
    out_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{snap['rep']}.", suffix=".tmp", dir=out_dir)
    try:
        try:
            os.chmod(tmp, 0o640)  # the bot's OS account reads it through a shared group (README)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(snap, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, out_dir / f"{snap['rep']}.json")
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return out_dir / f"{snap['rep']}.json"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Write per-rep snapshots for the Telegram companion (ADR-0011).")
    who = ap.add_mutually_exclusive_group(required=True)
    who.add_argument("--rep", help="rep id (reps/<id>.md)")
    who.add_argument("--all", action="store_true", help="everyone in the pilot roster")
    ap.add_argument("--out", required=True, help="snapshot folder OUTSIDE the repo (the only thing the bot reads)")
    ap.add_argument("--names", action="store_true",
                    help="add company names from knowledge/telegram.yaml `names:` (only after the DPO agrees)")
    ap.add_argument("--require-clean-upstream", action="store_true",
                    help="refuse unless the checkout is clean and exactly at its upstream (publisher runs)")
    ap.add_argument("--json", action="store_true", help="also print the snapshots")
    args = ap.parse_args(argv)
    mc.setup_stdout()
    if mc.yaml is None:
        print(mc.YAML_MISSING)
        return 1
    root = mc.repo_root()
    out = Path(args.out).expanduser().resolve()
    try:
        out.relative_to(root.resolve())
        print(f"--out {out} is inside the repo; snapshots must live outside it")
        return 1
    except ValueError:
        pass
    control = [n for n in ("allow.json", "telegram.json", "state.json", "PAUSED") if (out / n).exists()]
    if control:
        print(f"--out {out} holds bot control files ({', '.join(control)}): use the snapshot-only folder")
        return 1
    rev, problem = repo_state(root)
    if args.require_clean_upstream and problem:
        print(f"not publishing: {problem}. The bot will say data is unavailable until this is fixed.")
        return 1
    roster = pilot_roster(root)
    if not roster:
        print(f"no pilot roster: the manager lists the enrolled people under `pilot:` in {CONFIG_FILE.as_posix()}")
        return 1
    reps = [r for r in mc.load_reps(root) if mc.norm(r.get("role")) != "inactive" and r["id"] in roster]
    if args.rep:
        reps = [r for r in reps if r["id"] == args.rep]
        if not reps:
            print(f"{args.rep} is not an active member of the pilot roster ({CONFIG_FILE.as_posix()})")
            return 1
    bad = [r["id"] for r in reps if not schema.ID_RE.fullmatch(r["id"])]
    if bad:
        print(f"rep ids not usable as snapshot names: {bad}")
        return 1
    rev = rev if schema.REV_RE.fullmatch(rev) else ""
    snaps = []
    for rep in reps:
        snap = build_snapshot(root, rep, names=args.names, rev=rev)
        write_snapshot(out, snap)
        snaps.append(snap)
    keep = {r["id"] for r in mc.load_reps(root) if mc.norm(r.get("role")) != "inactive" and r["id"] in roster}
    for old in out.glob("*.json"):  # left the roster or became inactive: the bot must not see them any more
        if old.stem in keep or not schema.ID_RE.fullmatch(old.stem):
            continue
        try:
            is_snapshot = json.loads(old.read_text(encoding="utf-8")).get("schema") == schema.SCHEMA
        except (OSError, ValueError, AttributeError):
            is_snapshot = False
        if is_snapshot:  # never touch anything else (allow.json, state.json…) if --out is pointed wrongly
            old.unlink(missing_ok=True)
    if args.json:
        print(json.dumps(snaps, indent=2, ensure_ascii=False))
    else:
        print(f"{len(snaps)} snapshot(s) written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
