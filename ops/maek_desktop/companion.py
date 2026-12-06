#!/usr/bin/python3 -I
"""Owner-operated Maek desktop relay. The SSH command has access to one private Matrix room."""
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import struct
import select
from urllib.parse import urlsplit

STORE = Path.home() / "Library/Application Support/MLAI/Maek Relay"
CHROME_ORIGIN = "chrome-extension://agfdmnnhbdfiojiepkmdjhjbcamfoonf/"


class Conversation:
    """The explicitly paired Chrome extension accepts fixed operations on one tab."""

    def __init__(self, cfg):
        self.url = cfg["url"]
        self.handle = cfg["handle"]
        parsed = urlsplit(self.url)
        if (parsed.scheme != "https" or parsed.netloc != "chatgpt.com" or parsed.query or parsed.fragment
                or not re.fullmatch(r"/dots/[A-Za-z0-9~-]{16,200}", parsed.path)
                or not re.fullmatch(r"@[A-Za-z0-9._-]{1,100}", self.handle)):
            raise ValueError("Invalid paired Dot")

    def command(self, operation, **args):
        request = {"id": secrets.token_hex(12), "operation": operation, "url": self.url,
                   "handle": self.handle, **args}
        payload = json.dumps(request).encode()
        stream = sys.stdout.buffer
        stream.write(struct.pack("=I", len(payload)) + payload)
        stream.flush()
        if not select.select([sys.stdin.buffer], [], [], 15)[0]:
            raise EOFError("Chrome stopped responding")
        header = sys.stdin.buffer.read(4)
        if len(header) != 4:
            raise EOFError("Chrome disconnected")
        size = struct.unpack("=I", header)[0]
        if not 0 < size <= 131072:
            raise EOFError("Invalid companion response")
        response = json.loads(sys.stdin.buffer.read(size))
        if response.get("id") != request["id"] or response.get("ok") is not True:
            raise RuntimeError("Paired tab unavailable")
        return response.get("value")

    def idle(self):
        return self.command("idle") is True

    def send(self, prompt, event_id):
        self.command("draft", prompt=prompt)
        # Recheck the live grant after Chrome prepares the draft and before submission.
        if room({"op": "check", "id": event_id})["fresh"]:
            self.command("submit", prompt=prompt)

    def read(self, marker, prompt):
        return self.command("read", marker=marker, prompt=prompt)


def room(req):
    result = subprocess.run(["/usr/bin/ssh", "-F", str(STORE / "ssh.conf"), "-T", "maek-room"],
                            input=json.dumps(req).encode(), stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=22, check=True)
    return json.loads(result.stdout)


def prompt_for(text, marker):
    return (f"{text}\n\nMLAI reply routing: begin your reply to this message with {marker} "
            "followed by a space and your answer. Use normal ChatGPT tool permissions and approvals.")


class Relay:
    def __init__(self, db, browser):
        self.db = db
        self.browser = browser
        db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, text TEXT NOT NULL, marker TEXT NOT NULL,
                state TEXT NOT NULL, reply TEXT, started REAL, notified INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS cursor(value TEXT);
        """)

    def fetch(self):
        cursor = self.db.execute("SELECT value FROM cursor").fetchone()
        page = room({"op": "poll", "cursor": cursor[0] if cursor else ""})
        with self.db:
            for event in page["events"]:
                self.db.execute("INSERT OR IGNORE INTO jobs(id,text,marker,state) VALUES(?,?,?,'new')",
                                (event["id"], event["text"], "MLAI-" + secrets.token_hex(16)))
            self.db.execute("DELETE FROM cursor")
            self.db.execute("INSERT INTO cursor VALUES(?)", (page["cursor"],))

    def next(self):
        job = self.db.execute("SELECT * FROM jobs WHERE state != 'done' ORDER BY rowid LIMIT 1").fetchone()
        if not job:
            return False
        prompt = prompt_for(job["text"], job["marker"])
        if job["state"] == "new":
            if not room({"op": "check", "id": job["id"]})["fresh"]:
                with self.db:
                    self.db.execute("UPDATE jobs SET state='ready',reply=? WHERE id=?",
                                    ("MLAI could not reach your desktop when you sent this. Send it again to ask Maek.", job["id"]))
                return True
            if not self.browser.idle():
                return True
            # Commit before interacting outside MLAI. On ambiguous delivery, only look for
            # the existing native turn. Never submit a second copy of a tool-bearing request.
            with self.db:
                self.db.execute("UPDATE jobs SET state='sent', started=? WHERE id=?", (time.time(), job["id"]))
            self.browser.send(prompt, job["id"])
        elif job["state"] == "sent":
            expired = time.time() - job["started"] >= 900
            result = {} if expired else self.browser.read(job["marker"], prompt) or {}
            if result.get("approval") and not job["notified"]:
                room({"op":"notice","id":job["id"]})
                with self.db:
                    self.db.execute("UPDATE jobs SET notified=1 WHERE id=?", (job["id"],))
            answer = result.get("text")
            if not answer and not expired:
                return True
            if not answer:
                answer = ("MLAI could not match a reply to this request. Check Maek in ChatGPT "
                          "before retrying. https://chatgpt.com/dots/home")
            if len(answer.encode()) > 16000:
                answer = "Maek’s reply exceeds the MLAI message limit. Open it in ChatGPT: https://chatgpt.com/dots/home"
            with self.db:
                self.db.execute("UPDATE jobs SET state='ready',reply=? WHERE id=?", (answer, job["id"]))
        else:
            receipt = room({"op": "reply", "id": job["id"], "text": job["reply"]})
            if not receipt.get("event_id"):
                raise ValueError("Missing Matrix receipt")
            with self.db:
                self.db.execute("UPDATE jobs SET state='done',text='',reply=NULL WHERE id=?", (job["id"],))
        return True


def main():
    if sys.argv[1:2] != [CHROME_ORIGIN]:
        raise SystemExit("Open the MLAI companion on your Maek tab.")
    os.umask(0o077)
    cfg = json.loads((STORE / "profile.json").read_text())
    with (STORE / "worker.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        browser = Conversation(cfg)
        # Keep only the outcome of the last browser handshake in the existing lock file.
        # The OS lock itself remains the indicator of a currently running worker.
        lock.truncate(0)
        lock.write("waiting_for_browser\n")
        lock.flush()
        try:
            verified = browser.command("pair") is True
        except (EOFError, BrokenPipeError, RuntimeError, ValueError):
            lock.write("browser_handshake_failed\n")
            lock.flush()
            raise
        lock.write("identity_verified\n" if verified else "identity_not_verified\n")
        lock.flush()
        if not verified:
            raise SystemExit("Pair the selected Maek profile first.")
        db = sqlite3.connect(STORE / "queue.sqlite3")
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        relay = Relay(db, browser)
        while True:
            busy = False
            try:
                if select.select([sys.stdin.buffer], [], [], 0)[0]:
                    return  # Disconnect or an unsolicited frame terminates this pairing.
                busy = relay.next()
                if not busy:
                    relay.fetch()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                # Only error classes in the process log; never messages or credentials.
                print(type(exc).__name__, file=sys.stderr, flush=True)
                time.sleep(5)
            time.sleep(2 if busy else 5)


if __name__ == "__main__":
    try:
        main()
    except (EOFError, BrokenPipeError):
        pass
