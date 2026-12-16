"""Terminal demo of the Telegram rep companion (ADR-0011): no phone, no token, no network.

It shows what a paired rep would receive at 09:00 Singapore time on a given day: the
answer to /day and the morning digest. Everything runs through the real code path:
scripts/rep_digest.py builds the snapshot, and integrations/telegram/bot.py's Bot.step
polls, checks the pairing, renders and sends. Only the transport is replaced, by an
in-memory one that holds one queued /day message and prints what the bot sends.

    python integrations/telegram/demo.py                      # rep mei, 2026-11-03
    python integrations/telegram/demo.py --rep arun --date 2026-11-04

Data: a throwaway copy of the repo's knowledge/ plus examples/demo/ (fictional accounts),
with the same small Telegram fixture the self-test uses (appointments, saved drafts,
knowledge/telegram.yaml). The copy and the bot's config live in a temp folder that is
deleted at the end: the repo, ~/.config/sales-mama and any real bot state are never touched.
While it runs, every network connection is refused, so nothing can reach api.telegram.org.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent / "scripts"))
import bot as tgbot  # noqa: E402
import mama_common as mc  # noqa: E402

DEFAULT_DATE = "2026-11-03"  # a Tuesday: the date of the fixture below and of the self-test
DEMO_TIME = "09:00"          # inside the 08:30-11:00 SGT digest window
DEMO_CHAT = 1001             # fictional Telegram user id of the paired rep

# The Telegram fixture of scripts/selftest.py (_tg_fixtures), kept identical so the counts match.
APPOINTMENTS = [  # ts,id,rep,account,contact,kind,title,starts,ends,tz,location,status,source,ref,by
    "2026-11-01 10:00,apt-1,mei,harbourlight-foods,,meeting,Pilot,2026-11-03T14:00:00+08:00,"
    "2026-11-03T14:30:00+08:00,Asia/Singapore,Tampines,confirmed,rep,,mei",
    "2026-11-01 10:00,apt-2,mei,nimbus-clinics,,call,Intro,2026-11-03T11:00:00+08:00,"
    "2026-11-03T11:30:00+08:00,Asia/Singapore,,tentative,rep,,mei",
    "2026-11-01 10:00,apt-3,mei,lumen-logistics,,call,Not hers,2026-11-03T12:00:00+08:00,"
    "2026-11-03T12:30:00+08:00,Asia/Singapore,,confirmed,rep,,mei",
    "2026-11-01 10:00,apt-4,mei,harbourlight-foods,,call,Old,2026-11-03T16:00:00+08:00,"
    "2026-11-03T16:30:00+08:00,Asia/Singapore,,confirmed,rep,,mei",
    "2026-11-02 10:00,apt-4,mei,harbourlight-foods,,call,Old,2026-11-03T16:00:00+08:00,"
    "2026-11-03T16:30:00+08:00,Asia/Singapore,,cancelled,rep,,mei",
]
DRAFTS = {
    "tg-1": "rep: mei\naccount: harbourlight-foods\ncontact: rachel-goh-harbourlight-foods\nstep: fu2\nchannel: email\n",
    "tg-2": "rep: mei\naccount: nimbus-clinics\nstep: first\nchannel: email\nsent_ref: gmail:x\n",
    "tg-3": "rep: mei\naccount: lumen-logistics\nstep: first\nchannel: email\n",
    "tg-4": "rep: mei\naccount: harbourlight-foods\ncontact: rachel-goh-harbourlight-foods\nstep: reply\nchannel: email\n",
    "tg-5": "rep: mei\naccount: harbourlight-foods\nstep: fu3\nchannel: whatsapp\n",
    "tg-6": "rep: mei\naccount: harbourlight-foods\nstep: fu3\nchannel: email\nref: r-sent-by-hand\n",
}
SENT_BY_HAND = ("2026-11-02 09:00,mei,harbourlight-foods,rachel-goh-harbourlight-foods,email,"
                "fu3,,,sent,,gmail:r-sent-by-hand\n")
TELEGRAM_YAML = "pilot: [mei, arun, grace]\nnames:\n  harbourlight-foods: Harbourlight Foods\n"


@contextlib.contextmanager
def no_network():
    """Refuse every outgoing connection while the demo runs (belt and braces: the transport is in memory)."""
    def refuse(*_a, **_k):
        raise OSError("demo: network access is disabled")
    saved = socket.socket.connect, socket.socket.connect_ex, socket.create_connection, socket.getaddrinfo
    socket.socket.connect = socket.socket.connect_ex = refuse  # type: ignore[method-assign]
    socket.create_connection = socket.getaddrinfo = refuse  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.socket.connect, socket.socket.connect_ex, socket.create_connection, socket.getaddrinfo = saved


class MemoryTransport:
    """The two calls Bot uses (get_updates, send_message), kept in memory. Sent messages are collected."""

    def __init__(self, updates: list[dict]):
        self.updates, self.sent = updates, []

    def get_updates(self, offset: int, timeout: int = 0) -> list[dict]:
        return [u for u in self.updates if u["update_id"] >= offset]

    def send_message(self, chat_id: int, text: str) -> int:
        self.sent.append((chat_id, text))
        return len(self.sent)


def build_sandbox(src: Path, data: Path) -> None:
    """knowledge/ of the repo + examples/demo/ + the Telegram fixture, in a temp folder."""
    shutil.copytree(src / "knowledge", data / "knowledge")
    demo = src / "examples" / "demo"
    for top in ("knowledge", "wiki", "reps", "log"):
        if (demo / top).is_dir():
            shutil.copytree(demo / top, data / top, dirs_exist_ok=True)
    touches = data / "log" / "touches.csv"
    head = "" if touches.is_file() else ",".join(mc.TOUCH_FIELDS) + "\n"
    mc.write_text(touches, head + (mc.read_text(touches) if touches.is_file() else "") + SENT_BY_HAND)
    mc.write_text(data / "log" / "appointments.csv", ",".join(mc.APPOINTMENT_FIELDS) + "\n"
                  + "\n".join(APPOINTMENTS) + "\n")
    for name, meta in DRAFTS.items():
        mc.write_text(data / "log" / "drafts" / f"2026-11-03-{name}.md",
                      f"---\ntype: draft\n{meta}---\nHi Rachel, call me on +65 9123 4567\n")
    mc.write_text(data / "knowledge" / "telegram.yaml", TELEGRAM_YAML)


def parse_date(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD") from None


def run(rep_id: str, day: dt.date) -> int:
    src = mc.repo_root()
    now_text = f"{day.isoformat()} {DEMO_TIME}"
    saved_env = {k: os.environ.get(k) for k in ("MAMA_ROOT", "MAMA_NOW", "MAMA_CONFIG_DIR", "MAMA_TELEGRAM_SNAPSHOTS")}
    with tempfile.TemporaryDirectory(prefix="mama-tg-demo-") as tmp, no_network():
        data, cfg = Path(tmp) / "repo", Path(tmp) / "config"
        build_sandbox(src, data)
        os.environ.update({"MAMA_ROOT": str(data), "MAMA_NOW": now_text, "MAMA_CONFIG_DIR": str(cfg)})
        os.environ.pop("MAMA_TELEGRAM_SNAPSHOTS", None)
        try:
            import rep_digest
            roster = rep_digest.pilot_roster(data)
            reps = {r["id"]: r for r in mc.load_reps(data) if r["id"] in roster and mc.norm(r.get("role")) != "inactive"}
            if rep_id not in reps:
                print(f"{rep_id} is not in the demo pilot roster: choose one of {', '.join(sorted(reps))}")
                return 1
            now = tgbot.now_sgt()
            snap = rep_digest.build_snapshot(data, reps[rep_id], now=now, names=True, rev="")
            rep_digest.write_snapshot(tgbot.snapshots_dir(cfg), snap)
            role = "manager" if mc.norm(reps[rep_id].get("role")) == "manager" else "rep"
            tgbot.write_json(cfg / "telegram" / "allow.json", {"users": {str(DEMO_CHAT): {"rep": rep_id, "role": role}}})

            day_msg = {"update_id": 1, "message": {
                "message_id": 1, "date": int(now.timestamp()), "text": "/day",
                "from": {"id": DEMO_CHAT, "is_bot": False, "first_name": rep_id},
                "chat": {"id": DEMO_CHAT, "type": "private"}}}
            transport = MemoryTransport([day_msg])
            bot = tgbot.Bot(cfg, transport, pace=0)  # type: ignore[arg-type]
            bot.step(poll_timeout=0)
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    print(f"Sales Mama Telegram demo - rep {rep_id}, {now:%a %d %b %Y} {DEMO_TIME} SGT "
          "(fictional data, in-memory transport, no network)")
    print("snapshot counts: " + json.dumps(snap["counts"]))
    print()
    print(f"[{rep_id} -> bot] /day")
    for chat, text in transport.sent:
        kind = "digest" if text.startswith("Good morning") else "reply"
        print(f"[bot -> {rep_id}, {kind}]")
        print(text)
        print()
    if not any(t.startswith("Good morning") for _, t in transport.sent):
        why = "weekend" if now.weekday() >= 5 else "outside the 08:30-11:00 window"
        print(f"(no digest today: {why}, as the real bot would do)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Show what a paired rep receives on Telegram (/day and the "
                                             "morning digest), offline, on fictional data.")
    ap.add_argument("--rep", default="mei", help="rep id in the demo pilot roster (default mei)")
    ap.add_argument("--date", type=parse_date, default=parse_date(DEFAULT_DATE),
                    help=f"day to show, YYYY-MM-DD, at {DEMO_TIME} SGT (default {DEFAULT_DATE}, the fixture's day)")
    args = ap.parse_args(argv)
    mc.setup_stdout()
    if mc.yaml is None:
        print(mc.YAML_MISSING)
        return 1
    return run(args.rep, args.date)


if __name__ == "__main__":
    sys.exit(main())
