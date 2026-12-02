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
import urllib.request
from urllib.parse import urlsplit

STORE = Path.home() / "Library/Application Support/MLAI/Maek Relay"
BROWSER = "http://127.0.0.1:10086/command"


class Conversation:
    def __init__(self, cfg):
        self.cfg = cfg
        self.session = "mlai-maek-desktop-production"
        p = urlsplit(cfg["url"])
        if (p.scheme != "https" or p.netloc != "chatgpt.com" or p.query or p.fragment
                or not re.fullmatch(r"/dots/[A-Za-z0-9~-]{16,200}", p.path)):
            raise ValueError("Invalid pinned Dot address")

    def command(self, action, args):
        data = json.dumps({"session": self.session, "action": action, "args": args}).encode()
        req = urllib.request.Request(BROWSER, data=data, headers={"Content-Type": "application/json"})
        result = json.load(urllib.request.urlopen(req, timeout=8))
        if not result.get("ok"):
            raise RuntimeError("Chrome did not accept the operation")
        return result["data"]

    def attach(self):
        matches = [t for t in self.command("list_browser_tabs", {})["tabs"] if t["url"] == self.cfg["url"]]
        if not matches:
            raise RuntimeError("Open the linked Dot in Chrome")
        selected = next((t for t in matches if t["tabId"] == self.cfg["tab"]), None)
        if not selected and len(matches) == 1:
            selected = matches[0]
        if selected is None:
            raise RuntimeError("Select the linked Dot tab")
        self.command("attach_tab", {"tabId": selected["tabId"]})

    def dom(self, script, **args):
        params = json.dumps({"url": self.cfg["url"], "handle": self.cfg["handle"], **args})
        code = """(p=>{
          const profile = [...document.querySelectorAll('[role="dialog"] button')].some(
            b => b.checkVisibility() && b.innerText.trim() === p.handle);
          if(location.href !== p.url || !profile) throw Error('Dot identity unavailable');
          const rows = [...document.querySelectorAll('article.message-row[data-message-id]')];
          const body = r => r.querySelector('.message-text')?.innerText.trim() || '';
          const editor = document.querySelector('[role="textbox"][aria-label="Message"][contenteditable="true"]');
          const send = document.querySelector('button[aria-label="Send"]');
        """ + script + "})(" + params + ")"
        result = self.command("evaluate", {"code": code})
        if result.get("type") in ("error", "undefined") or "value" not in result:
            raise RuntimeError("Unexpected ChatGPT page")
        return result["value"]

    def idle(self):
        self.attach()
        return self.dom("return Boolean(editor?.checkVisibility() && !editor.innerText.trim() && (!send || send.disabled));")

    def send(self, prompt):
        self.dom("""
          if (!editor?.checkVisibility() || editor.innerText.trim() || (send && !send.disabled))
            throw Error('Occupied composer');
          editor.focus();
          if (!document.execCommand('insertText', false, p.prompt)) throw Error('Draft failed');
          return true;
        """, prompt=prompt)
        self.dom("""
          if (!send?.checkVisibility() || send.disabled || editor?.innerText.trim() !== p.prompt)
            throw Error('Draft changed');
          send.click(); return true;
        """, prompt=prompt)

    def read(self, marker, prompt):
        self.attach()
        return self.dom("""
          const owner = rows.filter(r=>r.classList.contains('self') && body(r)===p.prompt);
          if(owner.length!==1) return null;
          const prefix = p.marker+' ';
          const candidates = rows.slice(rows.indexOf(owner[0])+1).filter(
            r=>r.dataset.dotMessage==='true' && !r.classList.contains('self') &&
                (body(r).startsWith(prefix)||body(r).startsWith(p.marker+'\\n')));
          if(!candidates.length){
            const rest=rows.slice(rows.indexOf(owner[0])+1);
            const approval=!rest.some(r=>r.classList.contains('self')) && rest.some(
              r=>r.querySelector('[role="group"][aria-label="Action approval"] button:not(:disabled)'));
            return {approval};
          }
          if(candidates.length!==1) return null;
          const text = body(candidates[0]).slice(p.marker.length).trim();
          return text ? {text} : null;
        """, prompt=prompt, marker=marker)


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
            self.browser.send(prompt)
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
    os.umask(0o077)
    cfg = json.loads((STORE / "profile.json").read_text())
    with (STORE / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect(STORE / "queue.sqlite3")
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        relay = Relay(db, Conversation(cfg))
        while True:
            busy = False
            try:
                busy = relay.next()
                if not busy:
                    relay.fetch()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                # Only error classes in the process log; never messages or credentials.
                print(type(exc).__name__, file=sys.stderr, flush=True)
                time.sleep(5)
            time.sleep(2 if busy else 5)


if __name__ == "__main__":
    main()
