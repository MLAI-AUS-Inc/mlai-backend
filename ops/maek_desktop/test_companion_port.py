import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from ops.maek_desktop.companion import CHROME_ORIGIN, Conversation


class NativeHostTests(unittest.TestCase):
    def test_expiry_between_draft_and_submit_preserves_the_unsent_draft(self):
        browser = Conversation({"url": "https://chatgpt.com/dots/1234567890123456", "handle": "@pilot"})
        browser.command = Mock()
        with patch("ops.maek_desktop.companion.room", return_value={"fresh": False}):
            browser.send("test", "$request")
        browser.command.assert_called_once_with("draft", prompt="test")

    def test_chrome_must_confirm_the_enrolled_dot_before_the_worker_can_start(self):
        with tempfile.TemporaryDirectory() as home:
            directory = Path(home) / "Library/Application Support/MLAI/Maek Relay"
            directory.mkdir(parents=True)
            url = "https://chatgpt.com/dots/1234567890123456"
            (directory / "profile.json").write_text(json.dumps({"url": url, "handle": "@pilot"}))
            args = [sys.executable, "-I", str(Path(__file__).with_name("companion.py"))]
            env = dict(os.environ, HOME=home)
            rejected = subprocess.run(args + ["chrome-extension://wrong/"], capture_output=True, env=env)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertEqual(rejected.stdout, b"")
            with subprocess.Popen(args + [CHROME_ORIGIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env=env) as host:
                size = struct.unpack("=I", host.stdout.read(4))[0]
                request = json.loads(host.stdout.read(size))
                self.assertEqual((request["operation"], request["url"], request["handle"]),
                                 ("pair", url, "@pilot"))
                response = json.dumps({"id": request["id"], "ok": True, "value": False}).encode()
                stdout, _ = host.communicate(struct.pack("=I", len(response)) + response, timeout=5)
                self.assertNotEqual(host.returncode, 0)
                self.assertEqual(stdout, b"")
            self.assertFalse((directory / "queue.sqlite3").exists())
            self.assertEqual((directory / "worker.lock").read_text().splitlines(),
                             ["waiting_for_browser", "identity_not_verified"])
