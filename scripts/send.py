"""Approve-then-send for Gmail and WhatsApp (ADR-0007, AGENTS.md rules 1 and 14).

Two steps, so a person always sees what goes out before it goes:

    python3 scripts/send.py --preview [--json]
        Read-only. Collects your pending drafts (log/drafts/, channel email or
        whatsapp, not sent yet), reads each Gmail draft LIVE (you may have edited
        it), re-runs every draft_check rule now, and prints a numbered batch.
        Writes log/outbox/<id>.json with a hash of each message.

    python3 scripts/send.py --send <preview-id> --items 1,3 | all [--json]
        Claude Code asks you to approve this exact command (permissions.ask).
        Re-reads each item and refuses it if it changed since the preview, re-runs
        the checks, sends, and logs log/approvals.csv, a `sent` row in
        log/touches.csv, the account's touch history and wiki/log.md.

    python3 scripts/send.py --reconcile [--json]
    python3 scripts/send.py --reconcile --mark <key> --as sent|not_sent
        Settles sends whose outcome is unknown (outbox.py). Email: the Gmail draft
        still exists -> not sent; gone and a message in Sent carries our
        X-Sales-Mama-Key -> sent; otherwise it stays uncertain and the rep decides
        with --mark (WhatsApp is always the rep's call). Never concludes "not sent"
        from an empty search.

At most once (scripts/outbox.py): each send is journaled before the API call; a
send with no clear answer becomes `uncertain`, counts in the quota and is never
retried until --reconcile settles it. One --send at a time per repo (lock).
No send on any channel without a read of `origin` in the last 10 minutes (its
suppression list and the `paused_until` team switch). Test transports
(MAMA_SEND_TRANSPORT=fake, MAMA_FAKEAPI) work only in a sandbox repo: no origin,
or `git config salesmama.sandbox true` AND an origin on this machine's disk. A real
send refuses a pinned clock (MAMA_NOW, MAMA_TODAY). A message already attempted
under another draft file (same account, contact, step, channel) is blocked too.

Hard refusals, whatever the agent says: sending switched off in
knowledge/sending.yaml; the account's market not in markets.yaml `live`
(ADR-0005); the nightly runner (env MAMA_RUNNER); not the account
owner; suppressed email or domain; outside the market's send window or on a
holiday; over the daily quota or the per-run cap; a Gmail draft whose recipient
changed or that gained Cc/Bcc; the connected mailbox is not yours; WhatsApp
without a +E.164 number, recorded consent or (outside the 24 h reply window)
an approved template. A preview expires after 30 minutes.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import channels as ch  # noqa: E402
import draft_check as dc  # noqa: E402
import mama_common as mc  # noqa: E402
import outbox as ob  # noqa: E402

APPROVAL_FIELDS = ("ts", "rep", "preview", "item", "draft", "account", "contact", "channel", "step", "to",
                   "body_sha256", "decision", "detail", "ref")
SEND_CHANNELS = ("email", "whatsapp")
PREVIEW_TTL_MIN = 30
DEFAULT_MAX_PER_RUN = 25


# ----------------------------------------------------------------------------
# Config and gates
# ----------------------------------------------------------------------------
def sending_cfg(root: Path) -> dict:
    data = mc.load_yaml(root / "knowledge" / "sending.yaml", {}) or {}
    return data if isinstance(data, dict) else {}


def global_refusal(root: Path, user: dict | None, cfg: dict) -> str:
    if os.environ.get("MAMA_RUNNER"):
        return "the nightly runner never sends (ADR-0007)"
    if not user:
        return "unknown user: run mama-setup"
    if not cfg.get("enabled"):
        return "sending is switched off (knowledge/sending.yaml `enabled: false`); the manager turns it on"
    if ob.pause_active(mc.norm(cfg.get("paused_until"))):
        return f"the team pause is on until {mc.norm(cfg.get('paused_until'))} (knowledge/sending.yaml `paused_until`)"
    return ""


def transport_refusal(team: dict) -> str:
    """Rules that keep test transports out of team repos and test clocks out of real sends."""
    tt = ch.test_transport()
    if tt and not team.get("sandbox"):
        return (f"test transport ({tt}) in a repo whose origin is a shared server: unset MAMA_SEND_TRANSPORT "
                f"and MAMA_FAKEAPI (test transports work only in a sandbox repo)")
    if not tt:
        pinned = [k for k in ("MAMA_NOW", "MAMA_TODAY") if os.environ.get(k, "").strip()]
        if pinned:
            return f"a real send with a pinned clock ({', '.join(pinned)}): unset it first"
        if not team.get("url"):
            return "no `origin` remote: a real send needs the team repo (suppression list and pause switch)"
    if not team.get("ok"):
        return team.get("error") or "origin could not be read: sending blocked"
    if ob.pause_active(team.get("paused_until", "")):
        return f"the team pause is on until {team['paused_until']} (knowledge/sending.yaml on {team.get('ref')})"
    return ""


def market_now(mcfg: dict) -> dt.datetime:
    pinned = os.environ.get("MAMA_NOW", "").strip()
    if pinned:
        return dt.datetime.strptime(pinned[:16], "%Y-%m-%d %H:%M")
    tz = mc.tzinfo_for(mc.norm(mcfg.get("tz")) or "UTC")
    return dt.datetime.now(tz).replace(tzinfo=None)


def window_open_now(mcfg: dict, override) -> tuple[bool, str]:
    days, start, end = dc.parse_window(mcfg, override)
    holidays = {d for d in (mc.to_date(h) for h in mc.as_list(mcfg.get("holidays"))) if d}
    now = market_now(mcfg)
    if now.date() in holidays:
        return False, f"{now:%a %d %b} is a public holiday"
    if not dc.is_send_day(now.date(), days, holidays):
        return False, f"{now:%a} is not a send day ({', '.join(days)})"
    if not (start <= now.time() < end):
        return False, f"{now:%H:%M} is outside {start:%H:%M}–{end:%H:%M}"
    return True, f"open until {end:%H:%M}"


def sent_today(root: Path, me: str) -> int:
    """Sent today, plus today's sends whose outcome is unknown (they may have gone out)."""
    on = mc.today()
    return sum(1 for t in mc.load_touches(root) if t.get("rep") == me and mc.norm(t.get("status")) == "sent"
               and mc.to_date(t.get("ts")) == on) + ob.pending_today(root, me, on)


# ----------------------------------------------------------------------------
# Drafts
# ----------------------------------------------------------------------------
def pending_drafts(root: Path, me: str) -> list[mc.Page]:
    sent = {(t.get("account"), t.get("contact"), t.get("step"), t.get("channel"))
            for t in mc.load_touches(root) if mc.norm(t.get("status")) == "sent"}
    out = []
    folder = root / "log" / "drafts"
    for p in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        page = mc.read_page(p, root)
        m = page.meta if page else None
        if not m or mc.norm(m.get("rep")) != me or mc.norm(m.get("channel")) not in SEND_CHANNELS:
            continue
        if mc.norm(m.get("sent_ref")):
            continue
        key = (mc.norm(m.get("account")), mc.norm(m.get("contact")), mc.norm(m.get("step")), mc.norm(m.get("channel")))
        if key in sent:
            continue
        out.append(page)
    return out


def live_message(root: Path, page: mc.Page, token: str) -> dict:
    """What would actually go out: the live Gmail draft, or the saved WhatsApp text."""
    m = page.meta
    if mc.norm(m.get("channel")) == "whatsapp":
        return {"to": mc.norm(m.get("to")), "subject": "", "body": page.body, "cc": "", "bcc": "",
                "template": mc.norm(m.get("wa_template")), "params": [str(x) for x in mc.as_list(m.get("wa_params"))],
                "lang": mc.norm(m.get("wa_lang")) or "en", "draft": None}
    ref = mc.norm(m.get("ref"))
    if ref and ref != "pending-mailbox":
        d = ch.gmail_get_draft(root, ref, page.path, token=token)
        return {"to": d["to"], "subject": d["subject"], "body": d["body"], "cc": d.get("cc", ""),
                "bcc": d.get("bcc", ""), "draft": d}
    return {"to": mc.norm(m.get("to")), "subject": mc.norm(m.get("subject")), "body": page.body, "cc": "", "bcc": "",
            "draft": None}


def outbox_hold(root: Path, page: mc.Page) -> str:
    """Why this draft must not go out now: an earlier attempt of this file, or of the same message
    (account, contact, step, channel) saved as another draft file."""
    m = page.meta or {}
    key = ob.key_for(mc.rel_posix(page.path, root))
    return ob.blocking_reason(ob.read(root, key)) or ob.blocking_for(
        root, m.get("account", ""), m.get("contact", ""), m.get("step", ""), m.get("channel", ""), own_key=key)


def msg_hash(msg: dict) -> str:
    return ch.body_hash(msg.get("to", ""), msg.get("subject", ""), msg.get("body", ""), msg.get("template", ""),
                        "|".join(msg.get("params") or []))


def evaluate(root: Path, user: dict, cfg: dict, page: mc.Page, msg: dict, mailbox: str,
             team: dict | None = None) -> list[dict]:
    """All checks for one item; each {check, ok, detail}. `team`: origin's state (send time only)."""
    m = page.meta
    channel = mc.norm(m.get("channel"))
    res, info = dc.run_checks(
        root, account_id=mc.norm(m.get("account")), contact_id=mc.norm(m.get("contact")), step=mc.norm(m.get("step")),
        channel=channel, pattern_id=mc.norm(m.get("pattern")), products=[str(p) for p in mc.as_list(m.get("products"))],
        subject=msg.get("subject", ""), body=msg.get("body", ""), user=user,
        wa_template=mc.norm(m.get("wa_key")) if mc.norm(m.get("wa_template")) else "",
        wa_params=msg.get("params") or [])
    checks = list(res.checks)
    chans = cfg.get("channels") or {}
    checks.append({"check": "channel_on", "ok": bool(chans.get(channel, True)),
                   "detail": f"{channel} {'on' if chans.get(channel, True) else 'off'} in knowledge/sending.yaml"})
    market = mc.norm(info.get("market")).upper()
    live = {mc.norm(m).upper() for m in mc.as_list(
        (mc.load_yaml(root / "knowledge" / "markets.yaml", {}) or {}).get("live"))}
    checks.append({"check": "market_live", "ok": market in live,
                   "detail": f"{market or '(no market)'} {'is' if market in live else 'is not'} in markets.yaml "
                             f"`live` ({', '.join(sorted(live)) or 'none'}; ADR-0005)"})
    mcfg = dc.load_market(root, info.get("market", ""))
    ok, why = window_open_now(mcfg, user.get("send_window_override"))
    checks.append({"check": "window_now", "ok": ok, "detail": why})
    held = outbox_hold(root, page)
    checks.append({"check": "outbox", "ok": not held, "detail": held or "no earlier attempt"})
    sup = (team or {}).get("suppression")
    if sup is not None:  # origin's list: a teammate's new opt-out counts before you pull it
        acc_page = mc.read_page(root / "wiki" / "accounts" / f"{mc.norm(m.get('account'))}.md", root)
        domain = mc.norm((acc_page.meta if acc_page and acc_page.meta else {}).get("domain"))
        hit = sup.match(info.get("email") or "", domain)
        checks.append({"check": "suppression_origin", "ok": not hit,
                       "detail": f"suppressed_{hit[0]}: {hit[1]} (on {team.get('ref')})" if hit
                       else f"clear on {team.get('ref')}"})
    if channel == "email":
        want = (info.get("email") or "").lower()
        got = [a.strip().lower() for a in re.findall(r"[\w.+'-]+@[\w.-]+", msg.get("to", ""))]
        checks.append({"check": "recipient", "ok": got == [want] and not msg.get("cc") and not msg.get("bcc"),
                       "detail": f"to {', '.join(got) or '(none)'}" + (" + Cc/Bcc" if msg.get("cc") or msg.get("bcc") else "")
                       + ("" if got == [want] else f"; the contact is {want}")})
        me_email = mc.norm(user.get("email")).lower()
        checks.append({"check": "mailbox", "ok": bool(mailbox) and mailbox.lower() == me_email,
                       "detail": f"sending from {mailbox or '(not connected)'}; your profile is {me_email}"})
    elif channel == "whatsapp":
        checks.append({"check": "recipient", "ok": msg.get("to") == info.get("wa_number"),
                       "detail": f"to {msg.get('to')}; contact number {info.get('wa_number')}"})
    return checks


# ----------------------------------------------------------------------------
# Logging
# ----------------------------------------------------------------------------
def log_approval(root: Path, row: dict) -> None:
    mc.append_csv(root / "log" / "approvals.csv", {k: row.get(k, "") for k in APPROVAL_FIELDS}, APPROVAL_FIELDS)


def record_sent(root: Path, user: dict, page: mc.Page, ref: str) -> None:
    m = page.meta
    acc, step, channel = mc.norm(m.get("account")), mc.norm(m.get("step")), mc.norm(m.get("channel"))
    mc.append_csv(root / "log" / "touches.csv", {
        "ts": mc.now_stamp(), "rep": user["id"], "account": acc, "contact": mc.norm(m.get("contact")),
        "channel": channel, "step": step, "pattern": mc.norm(m.get("pattern")),
        "products": ";".join(str(p) for p in mc.as_list(m.get("products"))), "status": "sent",
        "reply_class": "", "ref": ref}, mc.TOUCH_FIELDS)
    mc.update_frontmatter(page.path, {"sent_ref": ref, "sent_at": mc.now_stamp()})
    acc_path = root / "wiki" / "accounts" / f"{acc}.md"
    account = mc.read_page(acc_path, root)
    if account and account.meta:
        changes = {"last_touch": mc.today().isoformat(), "updated": mc.today().isoformat()}
        if mc.norm(account.meta.get("stage")) in ("new", "researched"):
            changes["stage"] = "contacted"
        mc.update_frontmatter(acc_path, changes)
        _append_touch_line(acc_path, f"- {mc.today().isoformat()} · {step} · {channel} · "
                                     f"{mc.norm(m.get('pattern')) or '-'} · sent ({ref})")
    mc.append_log("send", user["id"], f"accounts/{acc}", f"{step} {channel} sent after approval ({ref})", root)


def _append_touch_line(path: Path, line: str) -> None:
    text = mc.read_text(path)
    lines = text.splitlines()
    try:
        i = next(k for k, ln in enumerate(lines) if ln.strip().lower() == "## touch history")
    except StopIteration:
        mc.write_text(path, text.rstrip("\n") + "\n## Touch history\n" + line + "\n")
        return
    j = i + 1
    while j < len(lines) and not lines[j].startswith("## "):
        j += 1
    while j > i + 1 and not lines[j - 1].strip():
        j -= 1
    lines.insert(j, line)
    mc.write_text(path, "\n".join(lines) + "\n")


# ----------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------
def _connections(need_email: bool) -> tuple[str, str]:
    """(gmail access token, mailbox address); empty when not needed or not connected."""
    if not need_email:
        return "", ""
    st = ch.gmail_status()
    if ch.fake():
        return "", st.get("email", "")
    if not st["ok"]:
        return "", ""
    token = ch.gmail_access_token()
    return token, ch.gmail_profile(token).get("emailAddress", "")


def preview(root: Path, user: dict, cfg: dict) -> dict:
    me = user["id"]
    drafts = pending_drafts(root, me)
    token, mailbox = _connections(any(mc.norm(p.meta.get("channel")) == "email" for p in drafts))
    items = []
    for n, page in enumerate(drafts, 1):
        m = page.meta
        held = outbox_hold(root, page)
        try:
            if held:  # an earlier attempt may have gone out: do not even read the mailbox draft
                raise ch.ChannelError(held)
            msg = live_message(root, page, token)
            checks = evaluate(root, user, cfg, page, msg, mailbox)
        except ch.ChannelError as exc:
            msg, checks = {"to": mc.norm(m.get("to")), "subject": mc.norm(m.get("subject")), "body": ""}, \
                [{"check": "outbox" if held else "fetch", "ok": False, "detail": str(exc)}]
        items.append({"n": n, "draft": mc.rel_posix(page.path, root), "account": mc.norm(m.get("account")),
                      "contact": mc.norm(m.get("contact")), "channel": mc.norm(m.get("channel")),
                      "step": mc.norm(m.get("step")), "to": msg.get("to", ""), "subject": msg.get("subject", ""),
                      "template": msg.get("template", ""), "body": msg.get("body", ""),
                      "body_sha256": msg_hash(msg), "ok": all(c["ok"] for c in checks),
                      "problems": [f"{c['check']}: {c['detail']}" for c in checks if not c["ok"]]})
    pid = f"{dt.datetime.now():%Y%m%d-%H%M%S}-{me}"
    out = {"id": pid, "rep": me, "created": mc.now_stamp(), "sending_enabled": bool(cfg.get("enabled")),
           "quota_left": _quota_left(root, user), "items": items}
    folder = root / "log" / "outbox"
    folder.mkdir(parents=True, exist_ok=True)
    mc.write_text(folder / f"{pid}.json", json.dumps(out, indent=2, ensure_ascii=False) + "\n")
    out["file"] = mc.rel_posix(folder / f"{pid}.json", root)
    return out


def _quota_left(root: Path, user: dict) -> int | None:
    try:
        return max(int(user.get("daily_quota")) - sent_today(root, user["id"]), 0)
    except (TypeError, ValueError):
        return None


def send(root: Path, user: dict, cfg: dict, pid: str, which: str) -> dict:
    me = user["id"]
    path = root / "log" / "outbox" / f"{pid}.json"
    if not path.is_file():
        return {"ok": False, "error": f"no preview {pid}: run --preview first"}
    prev = json.loads(mc.read_text(path))
    if prev.get("rep") != me:
        return {"ok": False, "error": f"preview {pid} belongs to {prev.get('rep')}"}
    created = dt.datetime.strptime(prev["created"], "%Y-%m-%d %H:%M")
    age = dt.datetime.strptime(mc.now_stamp(), "%Y-%m-%d %H:%M") - created
    if age < -dt.timedelta(minutes=1):
        return {"ok": False, "error": f"preview {pid} is dated in the future ({prev['created']}): run --preview again"}
    if age > dt.timedelta(minutes=PREVIEW_TTL_MIN):
        return {"ok": False, "error": f"preview {pid} is older than {PREVIEW_TTL_MIN} minutes: run --preview again"}
    by_n = {it["n"]: it for it in prev.get("items", [])}
    wanted = sorted(by_n) if which.strip().lower() == "all" else \
        sorted({int(x) for x in re.findall(r"\d+", which)})
    unknown = [n for n in wanted if n not in by_n]
    if unknown or not wanted:
        return {"ok": False, "error": f"items {unknown or which} are not in preview {pid}"}
    cap = int(cfg.get("max_per_run") or DEFAULT_MAX_PER_RUN)
    if len(wanted) > cap:
        return {"ok": False, "error": f"{len(wanted)} items is more than max_per_run {cap} (knowledge/sending.yaml)"}
    left = _quota_left(root, user)
    if left is not None and len(wanted) > left:
        return {"ok": False, "error": f"{len(wanted)} items but only {left} left in today's quota"}

    team = ob.team_state(root)
    refusal = transport_refusal(team)
    if refusal:
        return {"ok": False, "error": refusal}
    need_email = any(by_n[n]["channel"] == "email" for n in wanted)
    try:
        token, mailbox = _connections(need_email)
    except ch.ChannelError as exc:
        return {"ok": False, "error": str(exc)}
    lock = ob.SendLock(root)
    busy = lock.acquire()
    if busy:
        return {"ok": False, "error": busy}
    try:
        results = _send_items(root, user, cfg, pid, wanted, by_n, team, token, mailbox, lock)
    finally:
        lock.release()
    return {"ok": all(r["status"] == "sent" for r in results), "preview": pid, "results": results}


def _send_items(root: Path, user: dict, cfg: dict, pid: str, wanted: list[int], by_n: dict, team: dict,
                token: str, mailbox: str, lock: ob.SendLock) -> list[dict]:
    me = user["id"]
    results = []
    for k, n in enumerate(wanted):
        lock.renew()
        if k:  # a long batch: every item needs a read of origin from the last 10 minutes too
            team = ob.team_state(root)
            stop = transport_refusal(team)
            if stop:
                for n2 in wanted[k:]:
                    results.append({"n": n2, "status": "refused", "detail": [stop]})
                break
        it = by_n[n]
        row = {"ts": mc.now_stamp(), "rep": me, "preview": pid, "item": n, "draft": it["draft"],
               "account": it["account"], "contact": it["contact"], "channel": it["channel"], "step": it["step"],
               "to": it["to"], "body_sha256": it["body_sha256"]}
        page = mc.read_page(root / it["draft"], root)
        key = ob.key_for(it["draft"])
        entry: dict = {}
        try:
            if not page or not page.meta:
                raise ch.ChannelError("draft file missing")
            if mc.norm(page.meta.get("sent_ref")):
                raise ch.ChannelError(f"already sent ({page.meta.get('sent_ref')})")
            held = outbox_hold(root, page)
            if held:
                raise ch.ChannelError(held)
            msg = live_message(root, page, token)
            if msg_hash(msg) != it["body_sha256"]:
                raise ch.ChannelError("changed since the preview: run --preview again and re-approve")
            failed = [f"{c['check']}: {c['detail']}" for c in evaluate(root, user, cfg, page, msg, mailbox, team)
                      if not c["ok"]]
            if failed:
                log_approval(root, {**row, "decision": "refused", "detail": "; ".join(failed)})
                results.append({"n": n, "status": "refused", "detail": failed})
                continue
            draft = msg.get("draft")
            if it["channel"] == "email" and draft is None:
                # No mailbox draft yet: create it, remember its id, and only then send that draft, so a
                # retry after an unclear outcome reuses it instead of creating a second one.
                did = ch.gmail_create_draft(root, sender=mailbox, to=msg["to"], subject=msg["subject"],
                                            body=msg["body"], token=token, draft_file=page.path)
                if not ch.fake():
                    mc.update_frontmatter(page.path, {"ref": did})
                draft = ch.gmail_get_draft(root, did, page.path, token=token)
            entry = ob.write(root, key, {
                "status": "sending", "rep": me, "preview": pid, "item": n, "draft": it["draft"],
                "account": it["account"], "contact": it["contact"], "channel": it["channel"], "step": it["step"],
                "to": msg["to"], "subject": msg.get("subject", ""), "draft_id": (draft or {}).get("id", ""),
                "body_sha256": it["body_sha256"], "started": mc.now_stamp()})
            if it["channel"] == "email":
                ref = "gmail:" + ch.gmail_send_draft(draft, unsubscribe_to=mailbox, token=token, key=key)
            else:
                ref = "wa:" + ch.whatsapp_send(to=msg["to"], template=msg.get("template", ""),
                                               lang=msg.get("lang", "en"), params=msg.get("params"),
                                               text="" if msg.get("template") else msg["body"], root=root)
        except ch.ChannelError as exc:
            if entry and exc.uncertain:
                ob.write(root, key, {**entry, "status": "uncertain", "detail": str(exc)})
                log_approval(root, {**row, "decision": "error", "detail": f"uncertain: {exc}", "ref": f"uncertain:{key}"})
                results.append({"n": n, "status": "uncertain", "key": key,
                                "detail": [f"{exc}: it may have gone out. Never send it again; run "
                                           f"`python scripts/send.py --reconcile`"]})
                continue
            if entry:
                ob.write(root, key, {**entry, "status": "failed", "detail": str(exc)})
            refused = "changed" in str(exc) or "already" in str(exc) or "send state" in str(exc)
            log_approval(root, {**row, "decision": "refused" if refused else "error", "detail": str(exc)})
            results.append({"n": n, "status": "refused" if refused else "error", "detail": [str(exc)]})
            continue
        ob.write(root, key, {**entry, "status": "sent", "ref": ref})
        log_approval(root, {**row, "decision": "sent", "detail": "approved by the rep", "ref": ref})
        record_sent(root, user, page, ref)
        results.append({"n": n, "status": "sent", "ref": ref, "account": it["account"], "channel": it["channel"]})
    return results


def reconcile(root: Path, user: dict, mark: str = "", mark_as: str = "") -> dict:
    """Settle `sending`/`uncertain` journal entries of this rep, under the send lock."""
    lock = ob.SendLock(root)
    busy = lock.acquire()
    if busy:
        return {"ok": False, "error": busy}
    try:
        return _reconcile(root, user, mark, mark_as)
    finally:
        lock.release()


def _reconcile(root: Path, user: dict, mark: str, mark_as: str) -> dict:
    me = user["id"]
    todo = [e for e in ob.entries(root) if e.get("rep") == me and e.get("status") in ("sending", "uncertain", "sent")]
    if mark:
        e = next((x for x in todo if x.get("key") == mark), None)
        if not e or e.get("status") == "sent":
            return {"ok": False, "error": f"no uncertain send {mark} of yours"}
        if mark_as not in ("sent", "not_sent"):
            return {"ok": False, "error": "--as must be sent or not_sent"}
        if mark_as == "not_sent" and e.get("channel") == "email" and not ch.fake():
            # Before trusting "not sent", look in Sent once more: if our key is there, it went out.
            try:
                found = ch.gmail_find_sent(to=e.get("to", ""), after_epoch=_epoch(e), key=e["key"],
                                           token=ch.gmail_access_token())
            except ch.ChannelError as exc:
                return {"ok": False, "error": f"could not check Sent first ({exc}): try again when connected"}
            if found["match"]:
                return {"ok": True, "results": [_settle(root, user, e, "sent", "gmail:" + found["match"],
                                                        "found in Sent with our key (not marked not_sent)")]}
        return {"ok": True, "results": [_settle(root, user, e, mark_as, "", "marked by the rep")]}
    out = []
    token = ""
    for e in todo:
        page = mc.read_page(root / e.get("draft", ""), root)
        if e.get("status") == "sent":
            if page and page.meta and not mc.norm(page.meta.get("sent_ref")):  # crashed before recording
                record_sent(root, user, page, e.get("ref", ""))
                out.append({"key": e["key"], "status": "sent", "detail": "recorded a send the journal already had"})
            continue
        if e.get("channel") != "email" or ch.fake():
            out.append({"key": e["key"], "status": e["status"], "to": e.get("to"), "detail":
                        "cannot be checked automatically: ask the rep, then "
                        f"`python scripts/send.py --reconcile --mark {e['key']} --as sent|not_sent`"})
            continue
        try:
            if not token:
                token = ch.gmail_access_token()
            if e.get("draft_id") and ch.gmail_draft_exists(e["draft_id"], token=token):
                out.append(_settle(root, user, e, "not_sent", "", "the Gmail draft is still in the mailbox"))
                continue
            found = ch.gmail_find_sent(to=e.get("to", ""), after_epoch=_epoch(e), key=e["key"], token=token)
        except ch.ChannelError as exc:
            out.append({"key": e["key"], "status": e["status"], "detail": f"not checked: {exc}"})
            continue
        if found["match"]:
            out.append(_settle(root, user, e, "sent", "gmail:" + found["match"], "found in Sent with our key"))
        else:
            # The draft is gone but Sent shows nothing with our key: search can lag or miss, so never
            # conclude "not sent" here. The rep checks Sent and decides.
            ob.write(root, e["key"], {**e, "status": "uncertain"})
            out.append({"key": e["key"], "status": "uncertain", "to": e.get("to"), "detail":
                        f"the Gmail draft is gone and {found['candidates']} message(s) to {e.get('to')} in Sent "
                        f"carry no key: check Sent, then `--reconcile --mark {e['key']} --as sent|not_sent`"})
    return {"ok": True, "results": out}


def _epoch(e: dict) -> int:
    """Search window start for Sent: the attempt's start minus one day (local clock), as epoch seconds.
    Gmail reads `after:YYYY/MM/DD` as midnight Pacific time, so a date alone can miss a morning send."""
    try:
        start = dt.datetime.strptime(str(e.get("started", ""))[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        start = dt.datetime.now()
    return int((start - dt.timedelta(days=1)).timestamp())


def _settle(root: Path, user: dict, e: dict, status: str, ref: str, why: str) -> dict:
    page = mc.read_page(root / e.get("draft", ""), root)
    ref = ref or (f"{'gmail' if e.get('channel') == 'email' else 'wa'}:reconciled-{e['key']}" if status == "sent" else "")
    if status == "sent":
        ob.write(root, e["key"], {**e, "status": "sent", "ref": ref, "detail": why})
        if page and page.meta and not mc.norm(page.meta.get("sent_ref")):
            record_sent(root, user, page, ref)
    else:
        ob.write(root, e["key"], {**e, "status": "not_sent", "detail": why})
    log_approval(root, {"ts": mc.now_stamp(), "rep": user["id"], "preview": e.get("preview", ""), "item": e.get("item", ""),
                        "draft": e.get("draft", ""), "account": e.get("account", ""), "contact": e.get("contact", ""),
                        "channel": e.get("channel", ""), "step": e.get("step", ""), "to": e.get("to", ""),
                        "body_sha256": e.get("body_sha256", ""), "decision": "sent" if status == "sent" else "refused",
                        "detail": f"reconciled: {status} ({why})", "ref": ref})
    return {"key": e["key"], "status": status, "ref": ref, "detail": why}


def _print_preview(p: dict) -> None:
    print(f"Preview {p['id']} · sending {'on' if p['sending_enabled'] else 'OFF'} · "
          f"quota left today: {p['quota_left'] if p['quota_left'] is not None else '-'}")
    if not p["items"]:
        print("Nothing pending: no unsent email or WhatsApp drafts of yours in log/drafts/.")
    for it in p["items"]:
        head = f"[{it['n']}] {'READY' if it['ok'] else 'BLOCKED'} · {it['channel']} · {it['account']} · {it['step']} · to {it['to']}"
        print("\n" + head)
        if it.get("subject"):
            print(f"    Subject: {it['subject']}")
        if it.get("template"):
            print(f"    Template: {it['template']}")
        for line in (it.get("body") or "").strip().splitlines():
            print(f"    | {line}")
        for prob in it["problems"]:
            print(f"    ! {prob}")
    ready = [str(i["n"]) for i in p["items"] if i["ok"]]
    if ready:
        print(f"\nTo send, approve: python3 scripts/send.py --send {p['id']} --items {','.join(ready)}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Approve-then-send for Gmail and WhatsApp (ADR-0007): preview a "
                                             "batch, then send the items the rep approved.")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--preview", action="store_true", help="read-only: list pending drafts with all checks")
    g.add_argument("--send", metavar="PREVIEW_ID", help="send approved items from that preview")
    g.add_argument("--reconcile", action="store_true", help="settle sends whose outcome is unknown")
    ap.add_argument("--mark", default="", help="with --reconcile: the outbox key (sm-...) the rep checked by hand")
    ap.add_argument("--as", dest="mark_as", default="", choices=("", "sent", "not_sent"),
                    help="with --mark: what the rep found")
    ap.add_argument("--items", default="", help="with --send: item numbers (1,3) or 'all'")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    mc.setup_stdout()
    if mc.yaml is None:
        print(mc.YAML_MISSING)
        return 1
    root = mc.repo_root()
    user = mc.current_user(root)
    cfg = sending_cfg(root)
    if args.preview:
        if not user:
            print("unknown user: run mama-setup")
            return 1
        p = preview(root, user, cfg)
        print(json.dumps(p, indent=2, ensure_ascii=False)) if args.json else _print_preview(p)
        return 0
    if args.reconcile:
        if not user:
            print("unknown user: run mama-setup")
            return 1
        out = reconcile(root, user, args.mark, args.mark_as)
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        elif out.get("error"):
            print(f"Not reconciled: {out['error']}")
        else:
            for r_ in out["results"] or [{"key": "-", "status": "nothing to reconcile", "detail": ""}]:
                print(f"{r_['key']} · {r_['status']}" + (f" · {r_['detail']}" if r_.get("detail") else ""))
        return 0 if out.get("ok") else 1
    refusal = global_refusal(root, user, cfg)
    if refusal:
        out = {"ok": False, "error": refusal}
    elif not args.items:
        out = {"ok": False, "error": "--items is required with --send (e.g. --items 1,3 or --items all)"}
    else:
        out = send(root, user, cfg, args.send, args.items)
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    elif out.get("error"):
        print(f"Not sent: {out['error']}")
    else:
        for r in out["results"]:
            print(f"[{r['n']}] {r['status']}" + (f" · {r['ref']}" if r.get("ref") else "")
                  + (f" · key {r['key']}" if r.get("key") else "")
                  + ("" if r["status"] == "sent" else " · " + "; ".join(r["detail"])))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
