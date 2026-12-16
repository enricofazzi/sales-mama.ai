"""Telegram Bot API transport for the rep companion (ADR-0011, proposed). Standard library only.

Two calls only: getUpdates (long polling, no public URL) and sendMessage. The token
is part of every Bot API URL, so it is never logged: errors carry the method name and
Telegram's description, with the token masked.

With env MAMA_TELEGRAM_TRANSPORT=fake nothing leaves the machine:
  - updates are read from the JSON list in $MAMA_FAKE_TELEGRAM_UPDATES;
  - every sendMessage is appended as one JSON line to $MAMA_FAKE_TELEGRAM_LOG;
  - $MAMA_FAKE_TELEGRAM_429=N makes the first N sends answer 429 with retry_after
    $MAMA_FAKE_TELEGRAM_RETRY_AFTER (default 1);
  - $MAMA_FAKE_TELEGRAM_TIMEOUT=N makes the first N sends time out (outcome uncertain).
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.telegram.org"
# Same token shape as scripts/guard.py SECRET_RE (keep them identical): <bot id>:<35 chars>.
TOKEN_RE = re.compile(r"(?<![\w])\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")
TIMEOUT = 40


class TelegramError(Exception):
    """A Bot API call failed. `retry_after` is set on 429; `uncertain` when the send may have gone out."""

    def __init__(self, msg: str, retry_after: int = 0, uncertain: bool = False, status: int = 0):
        super().__init__(TOKEN_RE.sub("<token>", msg))
        self.retry_after = retry_after
        self.uncertain = uncertain
        self.status = status  # HTTP status: 401/404 = token rejected, stop instead of retrying


def fake() -> bool:
    return os.environ.get("MAMA_TELEGRAM_TRANSPORT", "").strip().lower() == "fake"


class Transport:
    def __init__(self, token: str):
        if not fake() and not TOKEN_RE.fullmatch(token or ""):
            raise TelegramError("no valid bot token: run `python3 scripts/connect.py telegram init`")
        self._token = token
        self._fake_429 = int(os.environ.get("MAMA_FAKE_TELEGRAM_429", "0") or 0)
        self._fake_retry = int(os.environ.get("MAMA_FAKE_TELEGRAM_RETRY_AFTER", "1") or 1)
        self._fake_timeout = int(os.environ.get("MAMA_FAKE_TELEGRAM_TIMEOUT", "0") or 0)

    # -- HTTP ---------------------------------------------------------------
    def _call(self, method: str, payload: dict, timeout: int = TIMEOUT) -> object:
        req = urllib.request.Request(f"{API}/bot{self._token}/{method}", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                data = json.loads(exc.read().decode("utf-8") or "{}")
            except ValueError:
                data = {}
            retry = int((data.get("parameters") or {}).get("retry_after") or 0)
            raise TelegramError(f"{method}: HTTP {exc.code} {data.get('description', '')}", retry_after=retry,
                                status=exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # A send that timed out may still have been delivered: never resend it automatically.
            raise TelegramError(f"{method}: network error {getattr(exc, 'reason', exc)}",
                                uncertain=method == "sendMessage") from None
        if not data.get("ok"):
            raise TelegramError(f"{method}: {data.get('description', 'not ok')}")
        return data.get("result")

    # -- API ----------------------------------------------------------------
    def get_me(self) -> dict:
        if fake():
            return {"id": 1, "is_bot": True, "username": "sales_mama_fake_bot"}
        return self._call("getMe", {}, timeout=15)  # type: ignore[return-value]

    def get_updates(self, offset: int, timeout: int = 25) -> list[dict]:
        if fake():
            if os.environ.get("MAMA_FAKE_TELEGRAM_POLL") == "unauthorized":
                raise TelegramError("getUpdates: HTTP 401 Unauthorized", status=401)
            path = os.environ.get("MAMA_FAKE_TELEGRAM_UPDATES", "")
            items = json.loads(Path(path).read_text(encoding="utf-8")) if path and Path(path).is_file() else []
            return [u for u in items if int(u.get("update_id", 0)) >= offset]
        allowed = ["message"]  # edits, channel posts, inline queries, callbacks are never delivered
        return self._call("getUpdates", {"offset": offset, "timeout": timeout, "allowed_updates": allowed},
                          timeout=timeout + 10) or []  # type: ignore[return-value]

    def send_message(self, chat_id: int, text: str) -> int:
        """Plain text only (no parse_mode: nothing in the text is interpreted). Returns the message id."""
        if fake():
            if self._fake_timeout > 0:
                self._fake_timeout -= 1
                raise TelegramError("sendMessage: network error timed out", uncertain=True)
            if self._fake_429 > 0:
                self._fake_429 -= 1
                raise TelegramError("sendMessage: HTTP 429 Too Many Requests", retry_after=self._fake_retry)
            path = os.environ.get("MAMA_FAKE_TELEGRAM_LOG", "")
            if path:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"chat_id": chat_id, "text": text}, ensure_ascii=False) + "\n")
            return 1
        res = self._call("sendMessage", {"chat_id": chat_id, "text": text,
                                         "link_preview_options": {"is_disabled": True}})
        return int((res or {}).get("message_id", 0))  # type: ignore[union-attr]
