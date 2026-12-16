"""Suppress an email or a whole domain at once (AGENTS.md rule 2, guardrails opt-outs).

Appends `value,type,reason,added_by,added_on` to wiki/suppression.csv (once:
re-running is a no-op), sets every matching contact to `status: do_not_contact`,
and sets the account to `stage: do_not_contact` when it has no active contact
left. Anyone may suppress any contact: an opt-out is never blocked by ownership.
With an `origin` remote it then commits only those files and pushes at once
(`--no-share` skips this): send.py reads origin's list before every send, so a
teammate's next send already sees the opt-out.

    python3 scripts/suppress.py --email jane@acme.example --reason unsubscribe
    python3 scripts/suppress.py --domain acme.example --reason unsubscribe   # whole company, only on request

A possible opt-out (classify_reply.py `unsubscribe_suspected`) is held, not suppressed:

    python3 scripts/suppress.py --suspect --email jane@acme.example     # block now: status unsubscribe_suspected
    python3 scripts/suppress.py --pending                               # what waits for the rep
    python3 scripts/suppress.py --email jane@acme.example               # rep confirms: suppress as above
    python3 scripts/suppress.py --clear-suspect --email jane@acme.example   # rep says it was not an opt-out

`--suspect` writes nothing to wiki/suppression.csv: it sets every matching contact page (by
email, or `--contact <id>`) to `status: unsubscribe_suspected`, which draft_check.py (and so
send.py, which re-runs it) refuses like any non-active status. With no matching contact page it
exits 1: there is nothing to hold, so the rep must decide now.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mama_common as mc  # noqa: E402

FIELDS = ("value", "type", "reason", "added_by", "added_on")
REASONS = ("unsubscribe", "complaint", "bounce", "manager", "legal")
SUSPECTED = "unsubscribe_suspected"


def _contacts(root: Path, email: str, contact: str) -> list:
    email = email.strip().lower()
    return [p for p in mc.iter_pages("contact", root)
            if (contact and p.id == contact) or (email and mc.norm(p.meta.get("email")).lower() == email)]


def suspect(root: Path, email: str, contact: str, by: str) -> dict:
    """Hold a possible opt-out: matching active contacts -> status unsubscribe_suspected. No CSV row."""
    on = mc.today().isoformat()
    pages = _contacts(root, email, contact)
    held, already = [], []
    for page in pages:
        st = mc.norm(page.meta.get("status")) or "active"
        if st == "active":
            mc.update_frontmatter(page.path, {"status": SUSPECTED, "updated": on})
            held.append(page.id)
        else:
            already.append(f"{page.id} ({st})")
    if held:
        mc.append_log("reply", by, ", ".join(f"wiki/contacts/{c}.md" for c in held),
                      "possible opt-out held: status unsubscribe_suspected until the rep confirms or clears it", root)
    return {"suspected": held, "unchanged": already, "matched": len(pages)}


def clear_suspect(root: Path, email: str, contact: str, by: str) -> dict:
    """The rep read the reply and it is not an opt-out: unsubscribe_suspected -> active."""
    on = mc.today().isoformat()
    cleared = []
    for page in _contacts(root, email, contact):
        if mc.norm(page.meta.get("status")) == SUSPECTED:
            mc.update_frontmatter(page.path, {"status": "active", "updated": on})
            cleared.append(page.id)
    if cleared:
        mc.append_log("reply", by, ", ".join(f"wiki/contacts/{c}.md" for c in cleared),
                      "possible opt-out cleared by the rep: status active", root)
    return {"cleared": cleared}


def pending(root: Path) -> list[dict]:
    return [{"contact": p.id, "email": mc.norm(p.meta.get("email")), "account": mc.link_id(p.meta.get("account")),
             "since": mc.norm(p.meta.get("updated"))}
            for p in mc.iter_pages("contact", root) if mc.norm(p.meta.get("status")) == SUSPECTED]


def suppress(root: Path, value: str, kind: str, reason: str, by: str) -> dict:
    value = value.strip().lower().lstrip("@") if kind == "domain" else value.strip().lower()
    path = root / "wiki" / "suppression.csv"
    rows = mc.read_csv(path)
    exists = any(mc.norm(r.get("value")).lower() == value and (mc.norm(r.get("type")) or kind) == kind for r in rows)
    on = mc.today().isoformat()
    if not exists:
        mc.append_csv(path, {"value": value, "type": kind, "reason": reason, "added_by": by, "added_on": on}, FIELDS)

    def matches(email: str) -> bool:
        email = email.lower()
        return email == value if kind == "email" else email.endswith("@" + value) or email.endswith("." + value)

    contacts, accounts = [], set()
    for page in mc.iter_pages("contact", root):
        email = mc.norm(page.meta.get("email"))
        if email and matches(email):
            if mc.norm(page.meta.get("status")) != "do_not_contact":
                mc.update_frontmatter(page.path, {"status": "do_not_contact", "updated": on})
            contacts.append(page.id)
            accounts.add(mc.link_id(page.meta.get("account")))
    if kind == "domain":
        for page in mc.iter_pages("account", root):
            if mc.norm(page.meta.get("domain")).lower() == value:
                accounts.add(page.id)

    stopped = []
    for acc in sorted(a for a in accounts if a):
        p = root / "wiki" / "accounts" / f"{acc}.md"
        page = mc.read_page(p, root) if p.is_file() else None
        if not page or not page.meta:
            continue
        active = [c for c in mc.iter_pages("contact", root)
                  if mc.link_id(c.meta.get("account")) == acc and (mc.norm(c.meta.get("status")) or "active") in ("active", SUSPECTED)
                  and mc.norm(c.meta.get("email"))]
        if (kind == "domain" or not active) and mc.norm(page.meta.get("stage")) != "do_not_contact":
            mc.update_frontmatter(p, {"stage": "do_not_contact", "updated": on})
            stopped.append(acc)
    if not exists:
        mc.append_log("reply", by, "wiki/suppression.csv",
                      f"suppressed {kind} {value} ({reason}); contacts {len(contacts)}, accounts stopped {len(stopped)}",
                      root)
    return {"value": value, "type": kind, "added": not exists, "contacts": contacts, "accounts_stopped": stopped}


def share_now(root: Path, res: dict, by: str) -> str:
    """Commit only the suppression change and push it at once, so teammates' send.py sees it on origin
    (send.py reads origin's list before every send). Returns 'pushed', 'local' or a warning."""
    if "origin" not in mc.git_remotes(root):
        return "local (no origin)"
    paths = ["wiki/suppression.csv", "wiki/log.md"] + [f"wiki/contacts/{c}.md" for c in res["contacts"]] + \
        [f"wiki/accounts/{a}.md" for a in res["accounts_stopped"]]
    paths = [p for p in paths if (root / p).is_file()]
    mc.run_git(["add", "--", *paths], cwd=root, timeout=30)
    code, _, err = mc.run_git(["commit", "-q", "-m", f"mama({by}): suppress {res['type']} {res['value']}", "--", *paths],
                              cwd=root, timeout=60)
    if code != 0 and "nothing" not in err.lower():
        return f"not shared: commit failed ({(err.strip().splitlines() or ['?'])[-1]}); run `python3 scripts/sync.py`"
    for _ in range(2):
        code, _, err = mc.run_git(["push", "-q", "origin", "HEAD"], cwd=root, timeout=120)
        if code == 0:
            return "pushed"
        pcode, _, perr = mc.run_git(["pull", "--rebase", "--autostash", "-q", "origin"], cwd=root, timeout=120)
        if pcode != 0:
            if mc.rebase_in_progress(root):
                mc.run_git(["rebase", "--abort"], cwd=root, timeout=60)
            err = perr
            break
    return (f"not shared yet: push failed ({(err.strip().splitlines() or ['?'])[-1]}). It is in your local list; "
            f"run `python3 scripts/sync.py` as soon as you can")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Add an email or domain to wiki/suppression.csv and stop its contacts.")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--email")
    g.add_argument("--domain")
    g.add_argument("--contact", help="contact id (only with --suspect / --clear-suspect)")
    g.add_argument("--pending", action="store_true", help="list contacts held as unsubscribe_suspected")
    ap.add_argument("--reason", default="unsubscribe", choices=REASONS)
    m = ap.add_mutually_exclusive_group()
    m.add_argument("--suspect", action="store_true",
                   help="possible opt-out: block the contact now (status unsubscribe_suspected), no suppression row")
    m.add_argument("--clear-suspect", action="store_true",
                   help="the rep says the held reply was not an opt-out: status back to active")
    ap.add_argument("--no-share", action="store_true", help="do not commit and push the change now")
    args = ap.parse_args(argv)
    mc.setup_stdout()
    if mc.yaml is None:
        print(mc.YAML_MISSING)
        return 1
    root = mc.repo_root()
    user = mc.current_user(root)
    by = mc.norm((user or {}).get("id")) or "unknown"
    if args.pending:
        print(json.dumps(pending(root), indent=2))
        return 0
    if args.suspect or args.clear_suspect:
        if args.domain:
            print("--suspect / --clear-suspect take --email or --contact, not --domain")
            return 1
        if args.suspect:
            res = suspect(root, args.email or "", args.contact or "", by)
            print(json.dumps(res, indent=2))
            if not res["matched"]:
                print("no contact page matches: nothing to hold. Ask the rep now: confirm (suppress.py --email) "
                      "or treat the reply as not an opt-out")
                return 1
            return 0
        print(json.dumps(clear_suspect(root, args.email or "", args.contact or "", by), indent=2))
        return 0
    if args.contact:
        print("--contact works only with --suspect or --clear-suspect; to suppress, give --email")
        return 1
    if args.email and "@" not in args.email:
        print("--email needs a full address; use --domain for a whole company")
        return 1
    res = suppress(root, args.email or args.domain, "email" if args.email else "domain", args.reason, by)
    if res["added"] and not args.no_share:
        res["shared"] = share_now(root, res, by)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
