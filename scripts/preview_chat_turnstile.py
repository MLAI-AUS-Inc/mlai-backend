"""Loopback-only demo of the Chat widget and send gate, with no DB or mail.

Run this script as a separate process. Only the browser loads Cloudflare's
public test widget. The verifier and code delivery are simulated here.
"""

from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
from threading import Lock
from types import SimpleNamespace
from unittest.mock import patch
import uuid


HOST, PORT = "127.0.0.1", 4766
PARENT = "http://127.0.0.1:4765"
WIDGET = "/api/v1/community-chat/auth/email-code/turnstile/"
REQUEST = "/api/v1/community-chat/auth/email-code/request/"
_submit_lock = Lock()


def _simulate_siteverify(url, *, data, timeout, allow_redirects):
    if url != "https://challenges.cloudflare.com/turnstile/v0/siteverify":
        raise AssertionError("Unexpected outbound request")
    # The published test token repeats and the real dummy response omits the
    # action. Exercise the full production verifier with a stand-in response.
    valid = data.get("response") == "XXXX.DUMMY.TOKEN.XXXX"
    return SimpleNamespace(status_code=200, json=lambda: {
        "success": valid, "action": "chat_email_code", "hostname": HOST,
    })


def _simulate_delivery(**_kwargs):
    from django.utils import timezone

    now = timezone.now()
    return SimpleNamespace(id=uuid.uuid4(), created_at=now, expires_at=now + timedelta(minutes=10))


def _send(token):
    from django.core.cache import cache
    from rest_framework.test import APIRequestFactory
    from community_chat.views import EmailCodeRequestView

    request = APIRequestFactory().post(REQUEST, {
        "email": "member@example.invalid",
        "client_id": "mlai-chat-web",
        "device": {
            "installation_id": "8a502fcf-84b2-44aa-9dfa-c99860de6d87",
            "platform": "web",
            "public_key": "79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
        },
        "turnstile_token": token,
    }, format="json", HTTP_ORIGIN=PARENT)
    with _submit_lock:
        # Only this process's isolated in-memory cache. Let the next demo
        # use the same dummy token without the replay guard or cooldown.
        cache.clear()
        response = EmailCodeRequestView.as_view()(request)
    if response.status_code == 202:
        response.data["simulated"] = True
    return response.render()


class _Preview(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *_args):
        pass  # Never log request targets or submitted tokens.

    def _reply(self, status, body=b"", headers=None):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if not headers:
            self.send_header("Content-Type", "application/json")
        if not headers or "Cache-Control" not in headers:
            self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", PARENT)
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        from django.test import RequestFactory
        from community_chat.turnstile_widget import email_code_widget

        if self.headers.get("Host") != f"{HOST}:{PORT}" or self.path not in ("/health", WIDGET, REQUEST):
            return self._reply(404)
        if self.headers.get("Origin", PARENT if self.command == "GET" else None) != PARENT:
            return self._reply(403)
        if self.command == "OPTIONS":
            return self._reply(204)
        if self.command == "GET" and self.path == "/health":
            return self._reply(200, b'{"status":"ok","simulated":true}')
        if self.command == "GET" and self.path == WIDGET:
            response = email_code_widget(RequestFactory().get(WIDGET, HTTP_HOST=f"{HOST}:{PORT}"))
        elif self.command == "POST" and self.path == REQUEST:
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8192 or self.headers.get_content_type() != "application/json":
                    return self._reply(400)
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    return self._reply(400)
            except (ValueError, RecursionError):
                return self._reply(400)
            response = _send(data.get("turnstile_token"))
        else:
            return self._reply(405)
        self._reply(response.status_code, response.content, response.headers)

    do_GET = do_OPTIONS = do_POST = _handle


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    environment = {
        "PATH": os.defpath, "APP_ENV": "test", "DEBUG": "true",
        "SECRET_KEY": "local-widget-preview-only", "APP_RELEASE": "widget-preview",
        "DJANGO_SETTINGS_MODULE": "mlai.settings", "DATABASE_URL": "sqlite:///:memory:",
        "ALLOWED_HOSTS": HOST, "COMMUNITY_CHAT_ALLOWED_ORIGINS": PARENT,
        "COMMUNITY_CHAT_TURNSTILE_ENABLED": "true", "TURNSTILE_HOSTNAMES": HOST,
        "TURNSTILE_SITE_KEY": "1x00000000000000000000AA", "TURNSTILE_SECRET": "unused-demo-only",
    }
    with (
        patch.dict(os.environ, environment, clear=True),
        patch("dotenv.load_dotenv", return_value=False),
        patch("socket.socket.connect", side_effect=AssertionError("No outbound connections")),
        patch("socket.create_connection", side_effect=AssertionError("No outbound connections")),
        patch("django.db.backends.base.base.BaseDatabaseWrapper.ensure_connection",
              side_effect=AssertionError("No database access")),
    ):
        import django
        from mlai import settings

        settings.DATABASES = {"default": {"ENGINE": "django.db.backends.dummy"}}
        settings.CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
        django.setup()
        with (
            patch("community_chat.turnstile.requests.post", new=_simulate_siteverify),
            patch("community_chat.views.issue_email_code_challenge", new=_simulate_delivery),
            ThreadingHTTPServer((HOST, PORT), _Preview) as server,
        ):
            print(f"Chat preview http://{HOST}:{PORT} (simulated verification and delivery)", flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()
