"""Snapshot schema shared by the publisher (scripts/rep_digest.py) and the bot (ADR-0011, proposed).

Standard library only, no repo imports: the bot runs without a clone. A snapshot is
the ONLY data the bot sees. validate_snapshot() is a strict allowlist: unknown keys,
wrong types, malformed dates or times, or a display name that looks like an email, a
phone number or a slug make the whole snapshot invalid, and the bot then answers "data
unavailable" instead of rendering any of it. Problems are fixed codes, never echoes of
the offending values, so nothing from a bad snapshot reaches a chat or a log.
"""
from __future__ import annotations

import datetime as dt
import re

SCHEMA = 2
MAX_NAMES = 3
MAX_NAME_LEN = 60
LIVE_STATUSES = ("tentative", "confirmed", "rescheduled")
ROLES = ("rep", "manager")
FLAGS = ("appointments_ambiguous",)
COUNT_KEYS = ("due_today", "overdue", "drafts_to_review", "meetings_today", "meetings_tentative", "hot", "at_risk")
NAME_KEYS = ("due_today", "overdue", "drafts_to_review")
TOP_KEYS = {"schema", "rep", "role", "date", "generated_at", "repo_checked", "repo_rev", "counts", "names",
            "next_meeting", "flags"}
NEXT_KEYS = {"time", "status", "company"}
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
HHMM_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
REV_RE = re.compile(r"[0-9a-f]{0,40}")
EMAIL_RE = re.compile(r"[\w.+'-]+@[\w-]+\.[\w.-]+")
PHONE_RE = re.compile(r"\+?\d[\d\s()-]{7,}\d")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")
NAME_RE = re.compile(r"[\w&'’.,()/ +-]+")


def bad_text(s: object) -> str:
    """Code for why a display string is not allowed ('' = allowed)."""
    if not isinstance(s, str) or not s.strip():
        return "empty"
    if len(s) > MAX_NAME_LEN:
        return "too_long"
    if EMAIL_RE.search(s):
        return "email"
    if PHONE_RE.search(s):
        return "phone"
    if SLUG_RE.match(s):
        return "slug"
    if not NAME_RE.fullmatch(s):
        return "characters"
    return ""


def _is_count(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10000


def validate_snapshot(d: object, rep_id: str | None = None) -> list[str]:
    """Problem codes for a snapshot (empty list = valid)."""
    if not isinstance(d, dict):
        return ["not_object"]
    probs = []
    if set(d) != TOP_KEYS:
        probs.append("keys")
    if d.get("schema") != SCHEMA:
        probs.append("schema")
    rep = d.get("rep")
    if not isinstance(rep, str) or not ID_RE.fullmatch(rep):
        probs.append("rep")
    elif rep_id is not None and rep != rep_id:
        probs.append("wrong_rep")
    if d.get("role") not in ROLES:
        probs.append("role")
    try:
        day = dt.date.fromisoformat(str(d.get("date")))
        made = dt.datetime.fromisoformat(str(d.get("generated_at")))
        if made.tzinfo is None or made.date() != day:
            probs.append("generated_at")
    except ValueError:
        probs.append("date")
    if not isinstance(d.get("repo_checked"), str) or not HHMM_RE.fullmatch(d["repo_checked"]):
        probs.append("repo_checked")
    if not isinstance(d.get("repo_rev"), str) or not REV_RE.fullmatch(d["repo_rev"]):
        probs.append("repo_rev")
    counts = d.get("counts")
    if not isinstance(counts, dict) or set(counts) != set(COUNT_KEYS) or not all(map(_is_count, counts.values())):
        probs.append("counts")
    names = d.get("names")
    if not isinstance(names, dict) or not set(names) <= set(NAME_KEYS):
        probs.append("names")
    else:
        for v in names.values():
            if not isinstance(v, list) or len(v) > MAX_NAMES or any(bad_text(x) for x in v):
                probs.append("names")
                break
    nxt = d.get("next_meeting")
    if nxt is not None:
        if not isinstance(nxt, dict) or set(nxt) != NEXT_KEYS or not isinstance(nxt.get("time"), str) \
                or not HHMM_RE.fullmatch(nxt["time"]) or nxt.get("status") not in LIVE_STATUSES \
                or not isinstance(nxt.get("company"), str) or (nxt["company"] and bad_text(nxt["company"])):
            probs.append("next_meeting")
    flags = d.get("flags")
    if not isinstance(flags, list) or not all(f in FLAGS for f in flags):
        probs.append("flags")
    return probs
