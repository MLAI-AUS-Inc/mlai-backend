"""Exercise the Dot Matrix adapter against a disposable loopback Synapse service."""

import base64
import datetime as dt
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from django import conf
from rest_framework.exceptions import PermissionDenied, ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_runtime import dot_assets, dot_matrix as matrix


def write_server_files(directory, port):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "MLAI test homeserver")])
    now = dt.datetime.now(dt.timezone.utc)
    certificate = (
        x509.CertificateBuilder().issuer_name(name).subject_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1)).not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
        .sign(key, hashes.SHA256())
    )
    (directory / "cert.pem").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    (directory / "key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    config = {
        "server_name": "mlai-qa.test", "report_stats": False,
        "public_baseurl": f"https://127.0.0.1:{port}/",
        "listeners": [{"port": port, "tls": True, "type": "http", "bind_addresses": ["127.0.0.1"],
                       "resources": [{"names": ["client", "media"], "compress": False}]}],
        "tls_certificate_path": str(directory / "cert.pem"),
        "tls_private_key_path": str(directory / "key.pem"),
        "signing_key_path": str(directory / "signing.key"),
        "database": {"name": "sqlite3", "args": {"database": str(directory / "synapse.db")}},
        "media_store_path": str(directory / "media"), "macaroon_secret_key": secrets.token_hex(32),
        "enable_registration": True, "enable_registration_without_verification": True,
        # Every case creates a fresh room for the same synthetic users in rapid succession.
        "rc_joins": {"local": {"per_second": 5, "burst_count": 30}},
        "rc_message": {"per_second": 10, "burst_count": 60},
        "rc_room_creation": {"per_second": 5, "burst_count": 30},
        "rc_invites": {"per_user": {"per_second": 5, "burst_count": 30}},
        "federation_domain_whitelist": [], "trusted_key_servers": [],
    }
    (directory / "server.yaml").write_text(json.dumps(config))


def stop_server(server):
    if server.poll() is None:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


class DotMatrixOnSynapse(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        executable = shutil.which(os.environ.get("SYNAPSE_HOMESERVER") or "synapse_homeserver")
        if not executable:
            raise RuntimeError("Install Synapse or set SYNAPSE_HOMESERVER to its executable.")
        directory = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        write_server_files(directory, port)
        cls.origin = f"https://127.0.0.1:{port}"
        conf.settings.configure(AGENT_RUNTIME_DOT_MATRIX_CA_FILE=str(directory / "cert.pem"),
                                USE_I18N=False, SECRET_KEY=secrets.token_hex(32), REST_FRAMEWORK={})
        cls.enterClassContext(patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}))
        cls.http = cls.enterClassContext(requests.Session())
        cls.http.trust_env = False
        cls.http.verify = str(directory / "cert.pem")
        log = cls.enterClassContext((directory / "server.log").open("w"))
        server = subprocess.Popen([str(Path(executable).resolve()), "-c", "server.yaml"], cwd=directory,
                                  stdout=log, stderr=subprocess.STDOUT)
        cls.addClassCleanup(stop_server, server)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if server.poll() is not None:
                tail = (directory / "server.log").read_text(errors="replace").splitlines()[-8:]
                raise RuntimeError("Synapse exited during startup\n" + "\n".join(tail))
            try:
                if cls.http.get(cls.origin + "/_matrix/client/versions", timeout=1).ok:
                    break
            except requests.RequestException:
                pass
            time.sleep(0.2)
        else:
            raise RuntimeError("Timed out starting local Synapse")
        cls.owner, cls.dot, cls.guest = [cls.call("POST", "register", payload={
            "username": user, "password": secrets.token_urlsafe(), "auth": {"type": "m.login.dummy"},
        }) for user in ("owner", "synthetic-dot", "guest")]

    @classmethod
    def call(cls, method, path, account=None, payload=None):
        headers = {"Authorization": "Bearer " + account["access_token"]} if account else {}
        response = cls.http.request(method, cls.origin + "/_matrix/client/v3/" + path,
                                    headers=headers, json=payload, timeout=20, allow_redirects=False)
        response.raise_for_status()
        return response.json()

    def setUp(self):
        since = int(time.time() * 1000)
        room = self.call("POST", "createRoom", self.owner, {
            "preset": "private_chat", "visibility": "private", "is_direct": True, "invite": [self.dot["user_id"]],
        })["room_id"]
        self.room_path = "rooms/" + quote(room, safe="") + "/"
        self.call("POST", self.room_path + "join", self.dot, {})
        self.binding = matrix.Binding(self.origin, str(uuid4()), room, self.owner["user_id"],
                                      self.dot["user_id"], since, self.owner["access_token"])
        self.binding.verify_room()

    def dot_event(self, kind, content):
        return self.call("PUT", self.room_path + f"send/{kind}/{uuid4().hex}", self.dot, content)["event_id"]

    def test_private_message_and_retry(self):
        txn = uuid4().hex
        receipt = matrix.send_text(self.binding, "QA owner DM", txn)
        self.assertEqual(matrix.send_text(self.binding, "QA owner DM", txn), receipt)
        reply = self.dot_event("m.room.message", {"msgtype": "m.text", "body": "QA native reply"})
        timeline = matrix.recent_messages(self.binding)["messages"]
        self.assertEqual([(event["id"], event["sender"], event["text"]) for event in timeline],
                         [(receipt["event_id"], "owner", "QA owner DM"), (reply, "dot", "QA native reply")])

    def test_only_correlated_reply_can_go_back_to_shared_room(self):
        request = matrix.send_text(self.binding, "QA shared mention", uuid4().hex)["event_id"]
        self.dot_event("m.room.message", {"msgtype": "m.text", "body": "QA unrelated private text"})
        self.assertIsNone(matrix.reply_to_shared_request(self.binding, request))
        self.dot_event("m.room.message", {
            "msgtype": "m.text", "body": "QA shared answer", "m.relates_to": {"m.in_reply_to": {"event_id": request}},
        })
        self.assertEqual(matrix.reply_to_shared_request(self.binding, request), "QA shared answer")

    def test_choice_retry_and_remote_closure(self):
        prompt = {"au.mlai.dot.presentation": {"version": 1, "kind": "question"}, matrix.POLL_START: {
            "max_selections": 1, "question": {matrix.TEXT: "Which synthetic file?"},
            "answers": [{"id": "once", matrix.TEXT: "First file"}, {"id": "deny", matrix.TEXT: "Second file"}],
        }}
        poll = self.dot_event(matrix.POLL_START, prompt)
        first = matrix.vote(self.binding, poll, "deny")
        self.assertEqual(matrix.vote(self.binding, poll, "deny"), first)
        self.assertTrue(next(row for row in matrix.recent_messages(self.binding)["messages"] if row["id"] == poll)["closed"])
        with self.assertRaises(ValidationError):
            matrix.vote(self.binding, poll, "once")
        remote = self.dot_event(matrix.POLL_START, prompt)
        self.dot_event(matrix.POLL_END, {
            "m.relates_to": {"rel_type": "m.reference", "event_id": remote}, matrix.POLL_END: {},
        })
        with self.assertRaises(ValidationError):
            matrix.vote(self.binding, remote, "once")

    def test_negotiated_poll_receipt_and_unknown_approval_handoff(self):
        choices = {"max_selections": 1, "question": {matrix.TEXT: "Which colour?"},
                   "answers": [{"id": "blue", matrix.TEXT: "Blue"}, {"id": "gold", matrix.TEXT: "Gold"}]}
        original = self.dot_event(matrix.POLL_START, {matrix.POLL_START: choices,
                   "au.mlai.dot.presentation": {"version": 1, "kind": "question"}})
        legacy = self.dot_event(matrix.POLL_START, {matrix.POLL_START: choices})
        def rows():
            return {row["id"]: row for row in matrix.recent_messages(self.binding, rich=True)["messages"]}
        before = rows()
        self.assertEqual(before[original]["poll_state"], "open")
        self.assertEqual(before[legacy]["poll_state"], "unavailable")
        with self.assertRaises(ValidationError):
            matrix.vote(self.binding, legacy, "blue")
        matrix.vote(self.binding, original, "gold")
        self.assertEqual((rows()[original]["selected_choice"], rows()[original]["poll_state"]), ("gold", "submitted"))
        self.dot_event(matrix.POLL_END, {"m.relates_to": {"rel_type": "m.reference", "event_id": original},
                                        matrix.POLL_END: {}})
        self.assertEqual(rows()[original]["poll_state"], "closed")

    def test_room_attachment_read_and_range(self):
        data = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a6JsAAAAASUVORK5CYII=")
        uploaded = self.http.post(self.origin + "/_matrix/media/v3/upload", params={"filename": "pixel.png"}, data=data,
                                  headers={"Authorization": "Bearer " + self.dot["access_token"], "Content-Type": "image/png"}, timeout=5)
        uploaded.raise_for_status()
        event_id = self.dot_event("m.room.message", {"msgtype": "m.image", "body": "pixel.png", "url": uploaded.json()["content_uri"],
                                  "info": {"size": len(data), "mimetype": "image/png"}})
        row = next(r for r in matrix.recent_messages(self.binding, rich=True)["messages"] if r["id"] == event_id)
        self.assertEqual(row["asset"]["media_type"], "image")
        response = dot_assets.serve(self.binding, event_id, "bytes=0-7")
        self.assertEqual((response.status_code, response["Content-Type"], response.content), (206, "image/png", data[:8]))

    def test_native_task_edit_updates_the_original_row(self):
        initial = {"msgtype": "m.notice", "body": "Research", "au.mlai.dot.presentation": {
            "version": 1, "kind": "task", "title": "Research", "status": "thinking"}}
        root = self.dot_event("m.room.message", initial)
        completed = {**initial, "body": "Research complete", "au.mlai.dot.presentation": {
            **initial["au.mlai.dot.presentation"], "status": "completed"}}
        self.dot_event("m.room.message", {"msgtype": "m.notice", "body": "* Research complete",
                      "m.new_content": completed, "m.relates_to": {"rel_type": "m.replace", "event_id": root}})
        rows = matrix.recent_messages(self.binding, rich=True)["messages"]
        self.assertEqual([(r["id"], r["task"]["status"]) for r in rows], [(root, "completed")])

    def test_guest_cannot_read_and_pending_invite_blocks_binding(self):
        event = matrix.send_text(self.binding, "QA private", uuid4().hex)["event_id"]
        with self.assertRaises(requests.HTTPError) as denied:
            self.call("GET", self.room_path + "event/" + quote(event, safe=""), self.guest)
        self.assertIn(denied.exception.response.status_code, (403, 404))
        self.call("POST", self.room_path + "invite", self.owner, {"user_id": self.guest["user_id"]})
        with self.assertRaises(PermissionDenied):
            self.binding.verify_room()


if __name__ == "__main__":
    unittest.main(verbosity=2)
