"""Forced SSH command for a single private Matrix room. Reads one JSON line per call."""
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class Room:
    def __init__(self, config):
        self.cfg = config
        self.base = "http://127.0.0.1:18008/_matrix/client/v3/"
        self.path = "rooms/" + urllib.parse.quote(config["room"], safe="") + "/"

    def call(self, path, body=None):
        req = urllib.request.Request(self.base + path, headers={
            "Authorization": "Bearer " + self.cfg["token"], "Content-Type": "application/json"},
            data=None if body is None else json.dumps(body).encode(),
            method="GET" if body is None else "PUT")
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = resp.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("Matrix response too large")
        return json.loads(data)

    def verify(self):
        if self.call("account/whoami")["user_id"] != self.cfg["sender"]:
            raise ValueError("Sender changed")
        entries = self.call(self.path + "members")["chunk"]
        audience = {e["state_key"]: e["content"]["membership"] for e in entries
                    if e["content"]["membership"] in ("invite", "join", "knock")}
        if audience != {self.cfg["owner"]: "join", self.cfg["sender"]: "join"}:
            raise ValueError("Room membership changed")
        for state, key, value in (("create", "m.federate", False), ("join_rules", "join_rule", "invite"),
                                  ("history_visibility", "history_visibility", "joined")):
            if self.call(self.path + "state/m.room." + state).get(key) != value:
                raise ValueError("Room privacy changed")
        try:
            self.call(self.path + "state/m.room.encryption")
        except urllib.error.HTTPError as e:
            if e.code == 404 and json.load(e).get("errcode") == "M_NOT_FOUND":
                return
            raise
        raise ValueError("Cannot read an encrypted room")

    def owner_text(self, event):
        content = event.get("content", {})
        text = content.get("body")
        if (event.get("sender") == self.cfg["owner"] and event.get("room_id", self.cfg["room"]) == self.cfg["room"]
                and event.get("origin_server_ts", 0) >= self.cfg["since_ms"]
                and event.get("type") == "m.room.message" and content.get("msgtype") == "m.text"
                and isinstance(text, str) and text.strip() and len(text.encode()) <= 12000):
            return text

    def permit(self):
        path = "https://api.mlai.au/api/v1/agent-runtime/internal/dot-desktop/" + self.cfg["installation"] + "/permit/"
        req = urllib.request.Request(path, headers={"Authorization": "Bearer " + self.cfg["permit_key"]})
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None
        with urllib.request.build_opener(NoRedirect).open(req, timeout=6) as resp:
            if resp.status != 204:
                raise ValueError("MLAI has not authorized this connection")

    def dispatch(self, req):
        self.verify()
        if req.get("op") == "poll":
            args = {"dir": "f", "limit": 15, "filter": json.dumps({"types": ["m.room.message"]})}
            if req.get("cursor"):
                args["from"] = str(req["cursor"])[:1024]
            page = self.call(self.path + "messages?" + urllib.parse.urlencode(args))
            events = [{"id": e["event_id"], "text": text} for e in page["chunk"] if (text := self.owner_text(e))]
            if events:
                self.permit()
            return {"events": events, "cursor": page.get("end") or req.get("cursor", "")}
        if req.get("op") not in ("reply","notice","check"):
            raise ValueError("Unknown request")
        self.permit()
        event_id, text = req.get("id"), req.get("text")
        if not isinstance(event_id, str) or not re.fullmatch(r"\$[^\s\x00-\x1f]{1,254}", event_id):
            raise ValueError("Invalid message ID")
        event = self.call(self.path + "event/" + urllib.parse.quote(event_id, safe=""))
        if req["op"] == "check":
            age_ms = time.time() * 1000 - event.get("origin_server_ts", 0)
            return {"fresh": bool(self.owner_text(event)) and -5000 <= age_ms <= 120000}
        notice = req["op"] == "notice"
        if notice:
            text = "Maek needs your approval in ChatGPT. https://chatgpt.com/dots/home"
        if not self.owner_text(event) or not isinstance(text, str) or not text.strip() or len(text.encode()) > 16000:
            raise ValueError("Invalid reply")
        txn = hashlib.sha256((req["op"] + event_id).encode()).hexdigest()
        content = {"msgtype": "m.notice" if notice else "m.text", "body": text}
        if not notice:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": event_id}}
        return self.call(self.path + "send/m.room.message/maek-" + txn, content)


if __name__ == "__main__":
    try:
        cfg = json.loads(Path("/etc/mlai-maek-desktop/room.json").read_text())
        line = sys.stdin.buffer.readline(100001)
        if len(line) > 100000:
            raise ValueError("Request too large")
        print(json.dumps(Room(cfg).dispatch(json.loads(line))))
    except Exception as exc:
        print("Matrix operation failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
