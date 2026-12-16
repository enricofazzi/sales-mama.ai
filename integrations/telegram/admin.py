"""Manager-side setup for the Telegram companion (ADR-0011, proposed). Used by `connect.py telegram`.

Pairing is done in person: the rep sends /start to the company bot on their phone,
the bot answers with their numeric Telegram ID, and the manager, looking at that
phone, runs `connect.py telegram allow <rep> <id>`. Nothing is paired from a chat
message, a username or a forwarded code. One ID per person and one person per ID:
re-using an ID needs a revoke first. Revoke and pause take effect on the bot's next
send. All files live outside the repo, in the manager's config folder; on a shared
host, restrict that folder to the manager's and the bot's OS accounts.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot as tgbot  # noqa: E402
import schema  # noqa: E402
from transport import TOKEN_RE, TelegramError, Transport, fake  # noqa: E402


def init(token: str) -> str:
    """Check the token with getMe, then save it (mode 600). Returns the bot's @username."""
    token = token.strip()
    if not fake() and not TOKEN_RE.fullmatch(token):
        raise TelegramError("that does not look like a bot token from @BotFather (123456789:AA...)")
    me = Transport(token).get_me()
    tgbot.write_json(tgbot.config_dir() / "telegram.json", {"token": token, "bot": me.get("username", "")},
                     mode=0o640)  # readable by the bot's group on a shared host (README)
    return str(me.get("username", ""))


def _allow_path() -> Path:
    return tgbot.config_dir() / "telegram" / "allow.json"


def _load() -> dict:
    data = tgbot.read_json(_allow_path(), {}) or {}
    data.setdefault("users", {})
    return data


def allow(rep: str, user_id: str, role: str = "rep") -> None:
    if not str(user_id).isdigit():
        raise ValueError("the Telegram ID is the number the bot showed on the rep's phone")
    if not schema.ID_RE.fullmatch(rep):
        raise ValueError(f"rep id {rep!r} is not a plain id")
    uid = str(int(user_id))
    data = _load()
    holder = (data["users"].get(uid) or {}).get("rep")
    if holder and holder != rep:
        raise ValueError(f"Telegram ID {uid} is paired with {holder}: run `revoke {holder}` first")
    data["users"] = {k: v for k, v in data["users"].items() if v.get("rep") != rep}  # one phone per person
    data["users"][uid] = {"rep": rep, "role": "manager" if role == "manager" else "rep",
                          "added": dt.date.today().isoformat()}
    tgbot.write_json(_allow_path(), data, mode=0o640)


def revoke(rep: str) -> int:
    data = _load()
    before = len(data["users"])
    data["users"] = {k: v for k, v in data["users"].items() if v.get("rep") != rep}
    tgbot.write_json(_allow_path(), data, mode=0o640)
    return before - len(data["users"])


def set_paused(paused: bool) -> None:
    tgbot.set_paused(tgbot.config_dir(), paused)


def _bot_running(cfg: Path) -> bool:
    try:
        with tgbot.PollerLock(cfg / "telegram" / "bot.lock"):
            return False
    except RuntimeError:
        return True


def status() -> dict:
    cfg = tgbot.config_dir()
    tok = tgbot.read_json(cfg / "telegram.json", {}) or {}
    snaps = {}
    folder = tgbot.snapshots_dir(cfg)
    for p in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        s = tgbot.read_json(p, {}) or {}
        snaps[p.stem] = s.get("generated_at", "?") if isinstance(s, dict) else "?"
    return {"token": bool(tok.get("token")), "bot": tok.get("bot", ""), "paused": tgbot.pause_flag(cfg).exists(),
            "paired": sorted({(v.get("rep"), v.get("role")) for v in _load()["users"].values()}),
            "snapshots": snaps, "running": _bot_running(cfg), "config": str(cfg / "telegram"),
            "snapshot_dir": str(folder)}


def token_from_prompt() -> str:
    import getpass
    return os.environ.get("TELEGRAM_BOT_TOKEN") or getpass.getpass("Bot token from @BotFather (hidden): ")
