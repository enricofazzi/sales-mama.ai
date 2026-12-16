"""Sales Mama Telegram rep companion (ADR-0011, proposed). Read-only, deterministic, no LLM.

One process, one poller. It answers a paired rep's /day and /help in a PRIVATE chat
and sends one counts-only digest on Singapore weekday mornings. It reads only:

    <config>/telegram.json             bot token (written by `connect.py telegram init`)
    <config>/telegram/allow.json       paired Telegram user ids -> rep (manager, in person)
    <config>/telegram/PAUSED           kill switch: present = no replies, no digests
    <snapshots>/<rep>.json             per-rep snapshots from scripts/rep_digest.py (the publisher)
    <config>/telegram/state.json       its own update offset and digest keys

It has no repo clone, no git credential, no shell, no customer-send credential and no
model, and it never writes to the repo. Customer messages, approvals and sends stay in
Sales Mama on the rep's computer (ADR-0007): every answer sends the rep there.

Before EVERY send (and before a retry) it re-reads the allowlist and the kill switch:
the chat must still be bound to the same rep the answer was built for, and nothing but
the manager's own pause/resume confirmation goes out while paused.

    python integrations/telegram/bot.py            # run (Task Scheduler / systemd keeps it alive)
    python integrations/telegram/bot.py --once     # one poll + digest check, then exit (tests)

<config> is $MAMA_CONFIG_DIR, else $XDG_CONFIG_HOME/sales-mama, else ~/.config/sales-mama.
<snapshots> is $MAMA_TELEGRAM_SNAPSHOTS, else <config>/telegram/snapshots. With separate OS
accounts, point both the publisher and the bot at one snapshot-only folder (README).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import schema  # noqa: E402
from transport import TelegramError, Transport  # noqa: E402

SGT = dt.timezone(dt.timedelta(hours=8), "SGT")
STALE_MIN = 15
MAX_RETRY_AFTER = 30  # seconds; a longer flood wait means the answer would arrive too late: drop it
DIGEST_FROM, DIGEST_UNTIL = dt.time(8, 30), dt.time(11, 0)
STRANGER_REPLY_EVERY = dt.timedelta(minutes=10)

HELP = ("Sales Mama companion (read-only)\n"
        "/day - what needs your attention today\n"
        "/help - this message\n\n"
        "It never messages customers and cannot approve or send anything. "
        "Do not paste or forward customer messages here.")
NOT_ACCEPTED = ("I only read /day and /help. Forwarded messages, photos and files are not accepted: "
                "please do not send customer content here.")
HANDOFF = "To act: open Sales Mama on your computer and run /mama-day."
PAUSED_TEXT = ("Paused: no replies or digests. A pause set from this phone ends with /resume; a pause set on "
               "the manager's computer ends only with `connect.py telegram resume` there.")


# ----------------------------------------------------------------------------
# Files
# ----------------------------------------------------------------------------
def config_dir() -> Path:
    env = os.environ.get("MAMA_CONFIG_DIR")
    if env:
        return Path(env).expanduser()
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "sales-mama"


def snapshots_dir(cfg: Path | None = None) -> Path:
    env = os.environ.get("MAMA_TELEGRAM_SNAPSHOTS")
    return Path(env).expanduser() if env else (cfg or config_dir()) / "telegram" / "snapshots"


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data, mode: int = 0o600) -> None:
    """Atomic write. mode 0o600 for the bot's own state; 0o640/0o660 for files shared with the bot's
    OS account through a common group (README: separate accounts). No effect on Windows (folder ACLs)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    try:
        os.chmod(tmp, mode)  # the umask may have narrowed it
    except OSError:
        pass
    os.replace(tmp, path)


def pause_flag(cfg: Path) -> Path:
    return cfg / "telegram" / "PAUSED"


def set_paused(cfg: Path, paused: bool, by: str = "local", at: int | None = None) -> None:
    """Kill switch. `by` is local (the manager's CLI: only the CLI can lift it) or telegram (the
    manager's /pause: their /resume sent AFTER it can lift it). A phone /pause never replaces a local
    or unreadable pause: otherwise a lost phone could turn the manager's lock into one it can lift."""
    flag = pause_flag(cfg)
    if paused:
        current = pause_info(cfg)
        if by == "telegram" and current is not None and current["by"] != "telegram":
            return
        write_json(flag, {"by": by, "at": int(at if at is not None else time.time())}, mode=0o660)
    else:
        flag.unlink(missing_ok=True)


def pause_info(cfg: Path) -> dict | None:
    flag = pause_flag(cfg)
    if not flag.exists():
        return None
    info = read_json(flag, None)
    return info if isinstance(info, dict) and info.get("by") in ("local", "telegram") else {"by": "local", "at": 0}


def now_sgt() -> dt.datetime:
    pinned = os.environ.get("MAMA_NOW", "").strip()
    if pinned:
        return dt.datetime.strptime(pinned[:16], "%Y-%m-%d %H:%M").replace(tzinfo=SGT)
    return dt.datetime.now(SGT)


# ----------------------------------------------------------------------------
# Rendering (the only code that builds message text; it reads validated snapshots only)
# ----------------------------------------------------------------------------
def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def snapshot_problem(snap, rep: str, now: dt.datetime) -> str:
    """'' (usable) or a fixed code: invalid | stale. Never the offending content."""
    if schema.validate_snapshot(snap, rep):
        return "invalid"
    made = dt.datetime.fromisoformat(snap["generated_at"])
    if snap["date"] != now.date().isoformat() or now - made > dt.timedelta(minutes=STALE_MIN) \
            or made > now + dt.timedelta(minutes=2):
        return "stale"
    return ""


def snapshot_expiry(snap: dict) -> dt.datetime:
    """After this moment the data is too old to deliver, even if it was fresh when the answer was built."""
    return dt.datetime.fromisoformat(snap["generated_at"]) + dt.timedelta(minutes=STALE_MIN)


def unavailable(snap, why: str) -> str:
    last = f" (last checked {snap['repo_checked']} SGT)" if why == "stale" else ""
    return f"Sales Mama data is temporarily unavailable{last}. Open Sales Mama on your computer."


def _with_names(label: str, n: int, names: list[str]) -> str:
    return f"- {label}: {n}" + (f" ({', '.join(names)}{', ...' if n > len(names) else ''})" if names and n else "")


def render_day(snap: dict, now: dt.datetime) -> str:
    c, names = snap["counts"], snap.get("names") or {}
    lines = [f"Your day - {now:%a %d %b} - repo checked {snap['repo_checked']} SGT",
             _with_names("Due today", c["due_today"], names.get("due_today", [])),
             _with_names("Overdue", c["overdue"], names.get("overdue", [])),
             _with_names("Drafts to review", c["drafts_to_review"], names.get("drafts_to_review", []))]
    meet = f"- Meetings today: {c['meetings_today']}"
    if c["meetings_tentative"]:
        meet += f" (+{c['meetings_tentative']} tentative)"
    nxt = snap.get("next_meeting")
    if nxt:
        meet += f"; next {nxt['time']}" + (f" {nxt['company']}" if nxt.get("company") else "") + f" ({nxt['status']})"
    lines.append(meet)
    if "appointments_ambiguous" in snap["flags"]:
        lines.append("- Some calendar history needs a check in Sales Mama; those meetings are not counted.")
    lines += [f"- Hot accounts: {c['hot']}; at risk: {c['at_risk']}", "",
              "Work you have not synced yet is not included.", HANDOFF]
    return "\n".join(lines)


def render_digest(snap: dict) -> str:
    c = snap["counts"]  # counts only: no company names in an unrequested message
    meet = _plural(c["meetings_today"], "meeting", "meetings")
    if c["meetings_tentative"]:
        meet += f" (+{c['meetings_tentative']} tentative)"
    return (f"Good morning. Today: {c['due_today']} due, {c['overdue']} overdue, "
            f"{_plural(c['drafts_to_review'], 'draft', 'drafts')} to review, {meet}. Send /day for details.")


# ----------------------------------------------------------------------------
# Bot
# ----------------------------------------------------------------------------
class Bot:
    """Outgoing items are dicts {chat, text, rep, kind}; kind is stranger | reply | control | digest."""

    def __init__(self, cfg: Path, transport: Transport, pace: float = 1.0):
        self.cfg, self.tg = cfg, cfg / "telegram"
        self.snaps = snapshots_dir(cfg)
        self.transport, self.pace = transport, pace
        self.state = read_json(self.tg / "state.json", {}) or {}
        self.state.setdefault("offset", 0)
        self.state.setdefault("digests", {})
        self.state.pop("paused", None)  # the kill switch lives in its own file, never in this state
        self._last_sent: dict[int, float] = {}
        self._stranger_seen: dict[int, dt.datetime] = {}

    # -- inputs re-read on every use, so a revocation or pause applies at once --
    def users(self) -> dict[int, dict]:
        raw = (read_json(self.tg / "allow.json", {}) or {}).get("users") or {}
        out = {}
        for uid, entry in raw.items():
            if str(uid).isdigit() and isinstance(entry, dict) and schema.ID_RE.fullmatch(str(entry.get("rep", ""))):
                out[int(uid)] = {"rep": str(entry["rep"]), "role": "manager" if entry.get("role") == "manager"
                                 else "rep"}
        return out

    def paused(self) -> bool:
        return pause_flag(self.cfg).exists()

    def snapshot(self, rep: str):
        if not schema.ID_RE.fullmatch(rep):
            return None
        return read_json(self.snaps / f"{rep}.json", None)

    def save(self) -> None:
        cutoff = (now_sgt().date() - dt.timedelta(days=14)).isoformat()
        self.state["digests"] = {k: v for k, v in self.state["digests"].items() if k.split(":")[-1] >= cutoff}
        write_json(self.tg / "state.json", self.state)

    def log(self, event: str, rep: str = "", code: str = "") -> None:
        """Operational log: fixed event and status codes plus a rep id. Never message text or tokens."""
        self.tg.mkdir(parents=True, exist_ok=True)
        with open(self.tg / "bot.log", "a", encoding="utf-8") as fh:
            fh.write(f"{now_sgt():%Y-%m-%d %H:%M:%S} {event} {rep} {code}".rstrip() + "\n")

    # -- updates -------------------------------------------------------------
    def handle_update(self, u: dict, now: dt.datetime) -> list[dict]:
        msg = u.get("message")
        if not isinstance(msg, dict):
            return []
        chat, frm = msg.get("chat") or {}, msg.get("from") or {}
        if chat.get("type") != "private" or not frm or frm.get("is_bot") or frm.get("id") != chat.get("id") \
                or not isinstance(frm.get("id"), int):
            return []  # groups, channels, bots and anything odd: silent
        uid = frm["id"]
        text = msg.get("text") if isinstance(msg.get("text"), str) else None
        forwarded = any(k in msg for k in ("forward_origin", "forward_from", "forward_from_chat", "forward_date"))
        cmd = text.strip().split()[0].split("@")[0].lower() if text and text.strip() else ""
        user = self.users().get(uid)
        if user is None:
            last = self._stranger_seen.get(uid)
            if cmd == "/start" and not forwarded and (last is None or now - last >= STRANGER_REPLY_EVERY):
                self._stranger_seen[uid] = now
                self.log("stranger_start")
                return [{"chat": uid, "rep": None, "kind": "stranger",
                         "text": f"Your Telegram ID is {uid}. Give it to your Sales Mama manager to be paired. "
                                 "Nothing else is stored."}]
            return []
        rep, manager = user["rep"], user["role"] == "manager"

        def out(text_: str, kind: str = "reply", expires: dt.datetime | None = None) -> list[dict]:
            return [{"chat": uid, "rep": rep, "kind": kind, "text": text_, "expires": expires}]

        if forwarded or text is None:  # before any command: a forwarded "/resume" is not the manager typing it
            self.log("rejected_content", rep)
            return [] if self.paused() else out(NOT_ACCEPTED)
        if manager and cmd == "/pause":
            sent_at = msg.get("date") if isinstance(msg.get("date"), int) and msg.get("date") > 0 else None
            set_paused(self.cfg, True, by="telegram", at=sent_at)
            self.log("pause", rep)
            return out(PAUSED_TEXT, "control")
        if manager and cmd == "/resume":
            info = pause_info(self.cfg)
            sent_at = msg.get("date") if isinstance(msg.get("date"), int) else 0
            if info and (info["by"] != "telegram" or sent_at < int(info.get("at") or 0)):
                self.log("resume_refused", rep, info["by"])
                return out("Paused on the manager's computer (or after this message): resume there with "
                           "`connect.py telegram resume`.", "control")
            set_paused(self.cfg, False)
            self.log("resume", rep)
            return out("Resumed.", "control")
        if self.paused():
            return out(PAUSED_TEXT, "control") if manager else []
        if cmd == "/day":
            snap = self.snapshot(rep)
            why = snapshot_problem(snap, rep, now)
            self.log("day", rep, why or "ok")
            if why:
                return out(unavailable(snap, why))
            return out(render_day(snap, now), expires=snapshot_expiry(snap))
        if cmd == "/start":
            return out(f"You are paired as {rep}. Send /day.")
        return out(HELP + ("\n/pause, /resume - manager kill switch" if manager else ""))

    # -- digests -------------------------------------------------------------
    def due_digests(self, now: dt.datetime) -> list[dict]:
        if self.paused() or now.weekday() >= 5 or not (DIGEST_FROM <= now.time() < DIGEST_UNTIL):
            return []
        items = []
        for uid, user in sorted(self.users().items()):
            key = f"{user['rep']}:{uid}:{now.date().isoformat()}"
            if key in self.state["digests"]:
                continue
            snap = self.snapshot(user["rep"])
            if snapshot_problem(snap, user["rep"], now):
                continue  # try again on the next loop while the window is open; never send stale counts
            items.append({"chat": uid, "rep": user["rep"], "kind": "digest", "text": render_digest(snap),
                          "key": key, "expires": snapshot_expiry(snap)})
        return items

    # -- delivery ------------------------------------------------------------
    def _may_send(self, item: dict) -> bool:
        if item["kind"] == "stranger":
            return item["chat"] not in self.users() and not self.paused()
        bound = self.users().get(item["chat"])
        if not bound or bound["rep"] != item["rep"]:
            return False  # revoked, or the ID now belongs to someone else: never deliver the old answer
        if item.get("expires") and now_sgt() > item["expires"]:
            return False  # the data aged past the freshness limit while waiting (e.g. a 429)
        if self.paused():
            return item["kind"] == "control" and bound["role"] == "manager"
        return True

    def _send(self, item: dict) -> str:
        """'sent' | 'blocked' | 'uncertain' | 'failed'. One retry after a short 429; never resend an
        uncertain send. The binding and the kill switch are re-checked before the send and the retry."""
        wait = self.pace - (time.monotonic() - self._last_sent.get(item["chat"], -1e9))
        if wait > 0:
            time.sleep(wait)
        for attempt in (1, 2):
            if not self._may_send(item):
                return "blocked"
            try:
                self.transport.send_message(item["chat"], item["text"])
                self._last_sent[item["chat"]] = time.monotonic()
                return "sent"
            except TelegramError as exc:
                if exc.uncertain:
                    self.log("send_uncertain", item["rep"] or "", item["kind"])
                    return "uncertain"
                if exc.retry_after and attempt == 1 and exc.retry_after <= MAX_RETRY_AFTER:
                    time.sleep(exc.retry_after)
                    continue
                self.log("send_failed", item["rep"] or "", "rate_limited" if exc.retry_after else "error")
                return "failed"
        return "failed"

    def step(self, poll_timeout: int = 25) -> bool:
        """One poll + deliveries + digests. Returns False when polling failed (the caller backs off).
        Raises TelegramError for a permanent failure (bad or revoked token): the process should stop."""
        try:
            updates = self.transport.get_updates(int(self.state["offset"]), timeout=poll_timeout)
            polled = True
        except TelegramError as exc:
            if exc.status in (401, 404):
                self.log("poll_error", "", "token_rejected")
                raise
            self.log("poll_error", "", "transient")
            updates, polled = [], False
        now = now_sgt()  # after the long poll: freshness is judged at answer time
        replies = []
        for u in sorted(updates, key=lambda x: int(x.get("update_id", 0))):
            self.state["offset"] = max(int(self.state["offset"]), int(u.get("update_id", 0)) + 1)
            replies += self.handle_update(u, now)
        self.save()  # acknowledge first: a crash may lose a reply, never duplicate one
        for item in replies:
            self._send(item)
        for item in self.due_digests(now_sgt()):
            self.state["digests"][item["key"]] = "sending"
            self.save()
            self.state["digests"][item["key"]] = self._send(item)
            self.log("digest", item["rep"], self.state["digests"][item["key"]])
        self.save()
        return polled


# ----------------------------------------------------------------------------
# One poller per token: an OS-held lock, released by the OS if the process dies
# ----------------------------------------------------------------------------
class PollerLock:
    def __init__(self, path: Path):
        self.path, self.fh = path, None

    def __enter__(self) -> "PollerLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            raise RuntimeError(f"another bot is polling with this token ({self.path}): one poller only") from None
        return self

    def __exit__(self, *exc) -> None:
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self.fh.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sales Mama Telegram rep companion (read-only, ADR-0011).")
    ap.add_argument("--once", action="store_true", help="one poll and digest check, then exit")
    args = ap.parse_args(argv)
    cfg = config_dir()
    token = str((read_json(cfg / "telegram.json", {}) or {}).get("token") or "")
    try:
        transport = Transport(token)
    except TelegramError as exc:
        print(f"Telegram bot not started: {exc}")
        return 1
    bot = Bot(cfg, transport, pace=float(os.environ.get("MAMA_TELEGRAM_PACE", "1.0")))
    try:
        with PollerLock(cfg / "telegram" / "bot.lock"):
            bot.log("start", "", f"pid{os.getpid()}")
            failures = 0
            while True:
                ok = bot.step(poll_timeout=0 if args.once else 25)
                if args.once:
                    return 0
                failures = 0 if ok else failures + 1
                if failures:
                    time.sleep(min(2 ** failures, 60))  # network down: back off, do not spin or flood the log
    except TelegramError:
        print("Telegram rejected the bot token (revoked or wrong): run `connect.py telegram init`, then restart.")
        return 2
    except RuntimeError as exc:
        print(exc)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
