"""MCP-only OAuth integration with real PKCE, CSRF, password hashes and ephemeral fixtures."""
import base64
import hashlib
import json
import re
import secrets
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.test import Client, SimpleTestCase, override_settings
from rest_framework.exceptions import AuthenticationFailed, ValidationError

from scripts.provision_muse_review import encode_passwords, install
from startup_updates.mcp import articles, config, muse_review as review, oauth, private_drafts, socials, tools
from .test_pulse_own_ai import ACCEPT, UNIFIED

BASE = UNIFIED["VALLEY_MCP_PUBLIC_BASE_URL"]
LOGIN = "/mcp/oauth/muse-review"
PERMISSIONS = sorted(private_drafts.DIRECTORY_SCOPES)
CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "muse-test"}}


@override_settings(**UNIFIED, CACHES=CACHE, ALLOWED_HOSTS=["api.example.test"], ROOT_URLCONF="startup_updates.mcp.urls")
class MuseReviewTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.passwords = [secrets.token_urlsafe(32) for _ in review.LOGINS]
        cls.encoded = encode_passwords(cls.passwords)

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.enterContext(override_settings(MLAI_MCP_MUSE_REVIEW_PASSWORDS=self.encoded))
        for target in (tools, articles, socials):
            self.enterContext(patch.object(target, "call_tool", side_effect=AssertionError("Live adapter")))
        self.enterContext(patch.object(socials, "has_access", side_effect=AssertionError("Live Socials")))
        self.enterContext(patch.object(oauth, "get_user_model", side_effect=AssertionError("Real user")))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("Network access")))
        self.browser = Client(enforce_csrf_checks=True, HTTP_HOST="api.example.test")
        self.verifier = secrets.token_urlsafe(48)
        self.query = {"client_id": review.CLIENT_ID, "redirect_uri": review.CALLBACK, "response_type": "code",
                      "state": "opaque", "code_challenge_method": "S256", "resource": config.mlai_url(),
                      "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()}

    def start(self, **params):
        return self.browser.get("/mcp/oauth/authorize", {**self.query, **params}, secure=True, HTTP_ACCEPT="text/html")

    def pending(self, **params):
        response = self.start(**params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        policy = response["Content-Security-Policy"]
        self.assertIn("default-src 'none'", policy)
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertIn("base-uri 'none'", policy)
        self.assertEqual(policy.split("; ")[-1], "form-action 'self' " + review.CALLBACK)
        self.assertContains(response, f'<form action="{LOGIN}" method="post"')
        self.assertContains(response, "TEST ENVIRONMENT")
        self.assertNotContains(response, " checked")
        html = response.content.decode()
        self.assertTrue(set(re.findall(r'name="scope" value="([^"]+)"', html)) <= set(PERMISSIONS))
        return dict(re.findall(r'name="(csrfmiddlewaretoken|request_id)" value="([^"]+)"', html))

    def submit(self, pending, slot=0, origin=BASE, **changes):
        values = {**pending, "username": review.LOGINS[slot], "password": self.passwords[slot],
                  "action": "approve", "scope": PERMISSIONS, **changes}
        return self.browser.post(LOGIN, urlencode(values, doseq=True), secure=True,
                                 HTTP_ORIGIN=origin, content_type="application/x-www-form-urlencoded")

    def code(self, slot=0, scopes=PERMISSIONS):
        response = self.submit(self.pending(), slot=slot, scope=scopes)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertTrue(response["Location"].startswith(review.CALLBACK + "?"))
        params = parse_qs(urlsplit(response["Location"]).query)
        self.assertEqual(params["state"], ["opaque"])
        self.assertEqual(params["iss"], [BASE])
        return {"client_id": self.query["client_id"], "code_verifier": self.verifier,
                "redirect_uri": review.CALLBACK, "grant_type": "authorization_code", "code": params["code"][0]}

    def exchange(self, data, expected=200):
        result = self.browser.post("/mcp/oauth/token", urlencode(data), secure=True,
                                   content_type="application/x-www-form-urlencoded")
        self.assertEqual(result.status_code, expected)
        return result.json()

    def rpc(self, tokens, method, params=None, path="/mcp/mlai", expected=200):
        response = self.browser.post(path, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}),
            content_type="application/json", secure=True, HTTP_ACCEPT=ACCEPT,
            HTTP_AUTHORIZATION="Bearer " + tokens["access_token"])
        self.assertEqual(response.status_code, expected)
        return response.json()

    def names(self, tokens):
        return {item["name"] for item in self.rpc(tokens, "tools/list")["result"]["tools"]}

    def call(self, tokens, name, error=False, **arguments):
        result = self.rpc(tokens, "tools/call", {"name": name, "arguments": arguments})["result"]
        self.assertEqual(result["isError"], error)
        if not error:
            value = result["structuredContent"]
            self.assertTrue(value["simulation"])
            self.assertFalse(value["willPublish"])
            return value

    def test_provisioning_hash_only_and_disabled_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private" / "runtime.env"
            install(self.passwords, path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            data = path.read_text()
            self.assertTrue(data.startswith("MLAI_MCP_MUSE_REVIEW_PASSWORDS="))
            raw = base64.b64decode(data.split("=", 1)[1]).decode()
            self.assertEqual(raw.count("pbkdf2_sha256$"), 2)
            for password in self.passwords:
                self.assertNotIn(password, raw)
            for bad in ([self.passwords[0]] * 2, ["short", "weak"]):
                with self.assertRaises(ValueError):
                    install(bad, path)
                self.assertEqual(path.read_text(), data)
        for bad in ("", "!", "dGVzdA==", None):
            with override_settings(MLAI_MCP_MUSE_REVIEW_PASSWORDS=bad):
                self.assertEqual(self.start().status_code, 400)

    def test_exact_callback_and_mcp_audience_only_without_impact_on_normal_connections(self):
        other = review.CALLBACK + "?not=exact"
        for uri in (other, "https://claude.ai/api/mcp/auth_callback"):
            normal = oauth.register_client({"client_name": "Muse", "redirect_uris": [uri]})
            response = self.start(client_id=normal["client_id"], redirect_uri=uri)
            self.assertTrue(response["Location"].startswith("https://chat.example.test/connections/mcp?"))
            request_id = parse_qs(urlsplit(response["Location"]).query)["mcpAuthorization"][0]
            with self.assertRaises(oauth.OAuthError):
                review.intent_for(request_id)
            self.assertEqual(oauth.intent_for(request_id)["redirect_uri"], uri)
        mixed = oauth.register_client({"redirect_uris": [review.CALLBACK, other]})
        for invalid in ({"client_id": mixed["client_id"]}, {"client_id": "unknown"}, {"redirect_uri": other},
                        {"resource": config.socials_url()}, {"resource": config.mcp_url()},
                        {"scope": "community:read article:generate article:publish"},
                        {"scope": "article:draft:write"}, {"code_challenge_method": "plain"}):
            self.assertEqual(self.start(**invalid).status_code, 400)
        pending = self.pending(scope="community:read article:read")
        with self.assertRaises(ValidationError):
            oauth.intent_for(pending["request_id"])
        self.assertEqual(self.submit(pending).status_code, 400)
        self.assertEqual(self.submit(pending, scope=["article:read"]).status_code, 303)

    def test_positive_consent_csrf_origin_and_password_are_all_required(self):
        pending = self.pending()
        self.assertEqual(self.submit(pending, csrfmiddlewaretoken="bad").status_code, 403)
        self.assertEqual(self.submit(pending, origin="https://other.example.test").status_code, 403)
        for invalid in ({"scope": []}, {"scope": ["article:draft:write"]}, {"scope": ["community:write"]},
                        {"scope": ["article:publish"]}, {"accountId": "live"}, {"request_id": "missing"}):
            self.assertEqual(self.submit(pending, **invalid).status_code, 400)
        response = self.submit(pending, password=self.passwords[1])
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(self.passwords[1].encode(), response.content)
        self.assertEqual(self.submit(pending, username="other@mlai.example").status_code, 401)
        denied = self.submit(pending, action="deny")
        self.assertEqual(denied.status_code, 303)
        self.assertEqual(denied["Referrer-Policy"], "no-referrer")
        self.assertIn("error=access_denied", denied["Location"])
        self.assertEqual(self.submit(pending).status_code, 400)
        self.assertEqual(self.browser.get(LOGIN, secure=True).status_code, 405)

    def test_login_throttles_repeated_attempts(self):
        pending = self.pending()
        for _ in range(5):
            self.assertEqual(self.submit(pending, password="").status_code, 401)
        response = self.submit(pending)
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["Retry-After"]), 0)

    def test_public_dcr_pkce_client_binding_one_use_and_scope_restrictions(self):
        registered = self.browser.post("/mcp/oauth/register", json.dumps(
            {"client_name": "Untrusted display", "redirect_uris": [review.CALLBACK]}),
            content_type="application/json", secure=True).json()
        self.query["client_id"] = registered["client_id"]
        code = self.code(scopes=["article:read"])
        for bad in ({"client_id": review.CLIENT_ID}, {"redirect_uri": review.CALLBACK + "/"},
                    {"code_verifier": "wrong"}, {"code_verifier": "z" * 48}, {"resource": config.mcp_url()},
                    {"client_secret": "unexpected"}):
            self.exchange({**code, **bad}, 400)
        tokens = self.exchange(code)
        self.exchange(code, 400)
        self.assertEqual(self.names(tokens), {"list_startups", "list_articles", "get_article_draft"})
        self.assertEqual(tokens["scope"], "article:read")
        for tool in ("revise_article_draft", "get_social_calendar", "save_narrative_draft",
                     "publish_article", "generate_article", "send_channel_message", "listen_for_mentions"):
            self.call(tokens, tool, error=True)
        self.rpc(tokens, "tools/list", path="/mcp/socials", expected=401)
        self.rpc(tokens, "tools/list", path="/mcp/valley", expected=401)
        with self.assertRaises(AuthenticationFailed):
            oauth.authenticate_token(tokens["access_token"])
        cache.delete(oauth.key("client", registered["client_id"]))
        self.rpc(tokens, "tools/list", expected=401)

    def test_both_accounts_have_ten_tools_and_disjoint_data(self):
        first, second = (self.exchange(self.code(slot)) for slot in (0, 1))
        for tokens in (first, second):
            self.assertEqual(self.names(tokens), private_drafts.DIRECTORY_TOOLS)
            result = self.rpc(tokens, "initialize", {"capabilities": {}, "clientInfo": {}, "protocolVersion": "2025-11-25"})
            self.assertIn("fictional", result["result"]["instructions"])
            self.assertEqual(set(tokens["scope"].split()), set(PERMISSIONS))
        company = self.call(first, "list_startups")["startups"][0]["id"]
        self.assertNotEqual(company, self.call(second, "list_startups")["startups"][0]["id"])
        self.call(second, "get_startup_account", companyId=company, error=True)
        article = self.call(first, "list_articles", companyId=company)["drafts"][0]["runId"]
        self.call(second, "get_article_draft", companyId=company, runId=article, error=True)
        at = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        day = at.astimezone(ZoneInfo("Australia/Melbourne")).date()
        window = {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()}
        calendar = self.call(first, "get_social_calendar", **window)
        account, = calendar["accounts"]
        self.assertFalse(account["can_publish"])
        post = {"confirmed": True, "content": "Fictional workshop tomorrow", "requestId": str(uuid4()),
                "accountId": account["id"], "scheduledFor": at.isoformat()}
        for invalid in ({"accountId": "real"}, {"confirmed": False}, {"content": "https://example.test"},
                        {"imageUrl": "https://example.test/image"}):
            self.call(first, "schedule_social_post", error=True, **{**post, **invalid})
        receipt = self.call(first, "schedule_social_post", **post)
        self.assertEqual(receipt["post"]["status"], "simulated")
        self.assertEqual(self.call(first, "get_social_calendar", **window)["posts"], [receipt["post"]])
        self.assertFalse(self.call(second, "get_social_calendar", **window)["posts"])

    def test_public_tool_schemas_and_full_test_workflow_through_http(self):
        tokens = self.exchange(self.code())
        company = self.call(tokens, "list_startups")["startups"][0]["id"]
        self.assertEqual(self.call(tokens, "get_startup_account", companyId=company)["connections"], [])
        month = datetime.now(ZoneInfo("Australia/Melbourne")).strftime("%Y-%m")
        self.call(tokens, "get_monthly_update_brief", companyId=company, month=month)
        saved = self.call(tokens, "save_narrative_draft", companyId=company, month=month,
                          requestId=str(uuid4()), narrative={"summary": "A fictional test update."})
        status = self.call(tokens, "get_draft_status", companyId=company, updateId=saved["updateId"])
        self.assertEqual(status["revisionId"], saved["revisionId"])
        run = self.call(tokens, "list_articles", companyId=company)["drafts"][0]["runId"]
        draft = self.call(tokens, "get_article_draft", companyId=company, runId=run)
        original = draft["fields"][0]
        edit = {"fieldId": original["id"], "originalValue": original["value"], "value": "A fictional morning."}
        self.call(tokens, "revise_article_draft", companyId=company, runId=run, expectedRevision=draft["revision"],
                  idempotencyKey=str(uuid4()), textEdits=[edit])
        current = self.call(tokens, "get_article_draft", companyId=company, runId=run)
        self.assertEqual(current["fields"][0]["value"], edit["value"])
        self.assertNotIn("reviewUrl", current)
        fresh = self.exchange(self.code())
        self.call(fresh, "get_article_draft", companyId=company, runId=run, error=True)

    def test_password_rotation_and_expired_intents_fail_closed(self):
        pending = self.pending()
        key = oauth.key("muse-intent", pending["request_id"])
        cache.set(key, {**cache.get(key), "expiresAt": 0}, timeout=60)
        self.assertEqual(self.submit(pending).status_code, 400)
        tokens = self.exchange(self.code())
        secondary = self.exchange(self.code(slot=1))
        first, second = review._hashes()
        rotated = base64.b64encode(f"{second}:{first}".encode()).decode()
        with override_settings(MLAI_MCP_MUSE_REVIEW_PASSWORDS=rotated):
            self.rpc(tokens, "tools/list", expected=401)
            self.rpc(secondary, "tools/list", expected=401)
            self.assertEqual(self.submit(self.pending()).status_code, 401)

    def test_refresh_rotation_revocation_and_absolute_expiry(self):
        tokens = self.exchange(self.code(scopes=["socials:schedule"]))
        request = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": review.CLIENT_ID}
        refreshed = self.exchange({**request, "scope": " ".join(PERMISSIONS)})
        self.assertEqual(self.names(refreshed), {"get_social_calendar", "schedule_social_post"})
        self.exchange(request, 400)
        self.rpc(refreshed, "tools/list", expected=401)
        tokens = self.exchange(self.code())
        with override_settings(MLAI_MCP_MUSE_REVIEW_PASSWORDS=""):
            self.rpc(tokens, "tools/list", expected=401)
        expired = self.exchange(self.code(slot=1))
        grant_id = cache.get(oauth.key("muse-access", expired["access_token"]))
        key = oauth.key("muse-grant", grant_id)
        cache.set(key, {**cache.get(key), "expiresAt": 0}, timeout=60)
        self.rpc(expired, "tools/list", expected=401)
        self.exchange({**request, "refresh_token": expired["refresh_token"]}, 400)
        for client in ("wrong", review.CLIENT_ID):
            self.browser.post("/mcp/oauth/revoke", urlencode({"token": tokens["access_token"], "client_id": client}),
                              secure=True, content_type="application/x-www-form-urlencoded")
            if client == "wrong":
                self.assertEqual(self.names(tokens), private_drafts.DIRECTORY_TOOLS)
        self.rpc(tokens, "tools/list", expected=401)
        self.exchange({**request, "refresh_token": tokens["refresh_token"]}, 400)
