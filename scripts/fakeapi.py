"""A local stand-in for the Gmail and WhatsApp (Graph) APIs, with failures on demand.

Test tool only. It listens on 127.0.0.1 and keeps everything in memory. Point the
channel clients at it with env MAMA_FAKEAPI=http://127.0.0.1:<port> (channels.py
refuses any other host, and send.py accepts test transports only in a sandbox repo).

    python scripts/fakeapi.py --port 8765 [--scenario ok] [--mailbox mei@example.com]

Scenarios (also settable at runtime with POST /_control {"scenario": ...}):
    ok                    every call succeeds
    accept-then-timeout   a send is ACCEPTED (it lands in Sent / delivered), then the
                          connection is dropped before any reply: the client cannot
                          know it went out (the double-send trap)
    accept-then-500       accepted, then HTTP 500
    reject-429            the send is refused with HTTP 429 (nothing goes out)
    not-json              accepted, then a 200 reply that is not JSON

GET /_state returns what the fake received: {"sent": [...], "drafts": n, "graph_versions": [...]}.
Gmail: /token, /gmail/v1/users/me/{profile, drafts, drafts/<id>, drafts/send, messages,
messages/<id>}. Graph: /<version>/<phone-id> and /<version>/<phone-id>/messages.
"""
from __future__ import annotations

import argparse
import base64
import email
import email.policy
import itertools
import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCENARIOS = ("ok", "accept-then-timeout", "accept-then-500", "reject-429", "not-json")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class State:
    def __init__(self, mailbox: str, scenario: str = "ok"):
        self.lock = threading.Lock()
        self.mailbox = mailbox
        self.scenario = scenario
        self.drafts: dict[str, str] = {}      # id -> raw (base64url)
        self.sent: list[dict] = []            # {"id", "channel", "to", "headers", "raw"|"payload"}
        self.graph_versions: list[str] = []
        self.ids = itertools.count(1)

    def new_id(self, prefix: str) -> str:
        return f"{prefix}{next(self.ids):04d}"


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a) -> None:  # quiet
            pass

        # -- helpers ---------------------------------------------------------
        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            ctype = self.headers.get("Content-Type", "")
            if "x-www-form-urlencoded" in ctype:
                return dict(urllib.parse.parse_qsl(raw.decode()))
            try:
                return json.loads(raw or b"{}")
            except ValueError:
                return {}

        def _reply(self, code: int, data, raw: bytes | None = None) -> None:
            body = raw if raw is not None else json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json" if raw is None else "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _drop(self) -> None:
            """Close the socket with no reply at all."""
            self.close_connection = True
            try:
                self.connection.shutdown(2)
            except OSError:
                pass

        def _after_accept(self, ok_data: dict) -> None:
            sc = state.scenario
            if sc == "accept-then-timeout":
                self._drop()
            elif sc == "accept-then-500":
                self._reply(500, {"error": {"message": "backend error"}})
            elif sc == "not-json":
                self._reply(200, None, raw=b"gateway hiccup (plain text, not JSON)")
            else:
                self._reply(200, ok_data)

        # -- routes ------------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            u = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            path = u.path
            with state.lock:
                if path == "/_state":
                    return self._reply(200, {"sent": [{k: v for k, v in m.items() if k != "raw"} for m in state.sent],
                                             "drafts": len(state.drafts), "graph_versions": state.graph_versions,
                                             "scenario": state.scenario})
                if path == "/gmail/v1/users/me/profile":
                    return self._reply(200, {"emailAddress": state.mailbox})
                m = re.fullmatch(r"/gmail/v1/users/me/drafts/([\w-]+)", path)
                if m:
                    raw = state.drafts.get(m.group(1))
                    if raw is None:
                        return self._reply(404, {"error": {"message": "Requested entity was not found."}})
                    return self._reply(200, {"id": m.group(1), "message": {"raw": raw}})
                if path == "/gmail/v1/users/me/messages":
                    to = (re.search(r"to:(\S+)", q.get("q", "")) or [None, ""])[1].lower()
                    found = [{"id": s["id"]} for s in state.sent if s["channel"] == "gmail" and to in s["to"].lower()]
                    return self._reply(200, {"messages": found} if found else {"resultSizeEstimate": 0})
                m = re.fullmatch(r"/gmail/v1/users/me/messages/([\w-]+)", path)
                if m:
                    msg = next((s for s in state.sent if s["id"] == m.group(1)), None)
                    if not msg:
                        return self._reply(404, {"error": {"message": "not found"}})
                    heads = [{"name": k, "value": v} for k, v in msg["headers"].items()]
                    return self._reply(200, {"id": msg["id"], "payload": {"headers": heads}})
                m = re.fullmatch(r"/(v\d+\.\d+)/([\w-]+)", path)
                if m:
                    state.graph_versions.append(m.group(1))
                    return self._reply(200, {"display_phone_number": "+65 0000 0000", "verified_name": "Fake",
                                             "id": m.group(2)})
            self._reply(404, {"error": {"message": f"no route {path}"}})

        def do_PUT(self) -> None:  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path
            data = self._body()
            with state.lock:
                m = re.fullmatch(r"/gmail/v1/users/me/drafts/([\w-]+)", path)
                if m and m.group(1) in state.drafts:
                    state.drafts[m.group(1)] = (data.get("message") or {}).get("raw", "")
                    return self._reply(200, {"id": m.group(1)})
            self._reply(404, {"error": {"message": "not found"}})

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path
            data = self._body()
            with state.lock:
                if path == "/_control":
                    sc = data.get("scenario", "ok")
                    if sc not in SCENARIOS:
                        return self._reply(400, {"error": {"message": f"unknown scenario {sc}"}})
                    state.scenario = sc
                    return self._reply(200, {"scenario": sc})
                if path == "/token":
                    return self._reply(200, {"access_token": "fake-access-token", "expires_in": 3600})
                if path == "/gmail/v1/users/me/drafts":
                    did = state.new_id("d")
                    state.drafts[did] = (data.get("message") or {}).get("raw", "")
                    return self._reply(200, {"id": did})
                if path == "/gmail/v1/users/me/drafts/send":
                    did = data.get("id", "")
                    if did not in state.drafts:
                        return self._reply(404, {"error": {"message": "Requested entity was not found."}})
                    if state.scenario == "reject-429":
                        return self._reply(429, {"error": {"message": "Too many requests"}})
                    raw = state.drafts.pop(did)
                    msg = email.message_from_bytes(_b64d(raw), policy=email.policy.default)
                    mid = state.new_id("m")
                    state.sent.append({"id": mid, "channel": "gmail", "to": str(msg.get("To", "")),
                                       "headers": {k: str(v) for k, v in msg.items()}, "raw": raw})
                    return self._after_accept({"id": mid, "threadId": mid})
                m = re.fullmatch(r"/(v\d+\.\d+)/([\w-]+)/messages", path)
                if m:
                    state.graph_versions.append(m.group(1))
                    if state.scenario == "reject-429":
                        return self._reply(429, {"error": {"message": "rate limit", "code": 130429}})
                    wamid = state.new_id("wamid.FAKE")
                    state.sent.append({"id": wamid, "channel": "whatsapp", "to": "+" + str(data.get("to", "")),
                                       "headers": {}, "type": data.get("type", "")})
                    return self._after_accept({"messaging_product": "whatsapp", "messages": [{"id": wamid}]})
            self._reply(404, {"error": {"message": f"no route {path}"}})

    return Handler


def start(mailbox: str = "", scenario: str = "ok", port: int = 0) -> tuple[ThreadingHTTPServer, State, str]:
    """Start in a background thread (for tests). Returns (server, state, base_url); call server.shutdown()."""
    state = State(mailbox, scenario)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, state, f"http://127.0.0.1:{server.server_address[1]}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Local fake of the Gmail and Graph APIs for tests (127.0.0.1 only).")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--scenario", default="ok", choices=SCENARIOS)
    ap.add_argument("--mailbox", default="", help="address the fake Gmail profile reports")
    args = ap.parse_args(argv)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(State(args.mailbox, args.scenario)))
    print(f"fakeapi on http://127.0.0.1:{server.server_address[1]} (scenario {args.scenario}); Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
