"""Exercise Socials from authenticated consent through MCP and an offline provider."""
import base64
import hashlib
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import requests
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import admin_access, socials
from community_chat.startups import agent_connections
from community_chat.throttles import CommunityChatScopedThrottle
from roo import permissions
from scripts.verify_openai_discovery import verify
from startup_updates.mcp import config, oauth, private_drafts, registry, review_calendar, views
from .test_pulse_own_ai import ACCEPT, UNIFIED, account
from .test_socials_unit import ACCOUNTS, EDITOR, JPEG, RESHARE, SAM, VIDEO, VIEWER, MockProvider, instant
from .test_startup_mcp import COMPANY_ID, grant

ROWS = ACCOUNTS + [
    dict(ACCOUNTS[1], id="fb", platform="facebook", platform_user_id="123:page:13"),
    dict(ACCOUNTS[1], id="tt", platform="tiktok"),
    dict(ACCOUNTS[1], id="x", platform="twitter"),
    dict(ACCOUNTS[2], id="private-x", platform="twitter"),
    dict(ACCOUNTS[2], id="member", platform="linkedin"),
]
SCOPE = "socials:schedule"
READ, WRITE = "get_social_calendar", "schedule_social_post"
UPLOAD, PREVIEW, CAMPAIGN = "upload_social_media", "preview_social_campaign", "schedule_social_campaign"
LIVE = [READ, WRITE, UPLOAD, PREVIEW, CAMPAIGN]


@override_settings(**UNIFIED, SOCIALS_ENABLED=True, SOCIALS_ACCOUNTS=json.dumps(ROWS),
                   SOCIALS_ZERNIO_KEYS='{"team":"fake-team","personal":"fake-personal"}')
class SocialsMcpTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("community_chat.socials_personal._check_reserved"))  # No persisted owners here.
        cache.clear()
        self.user, self.session = account()
        self.user.community_chat_profile_id = SAM
        self.session.installation_id = uuid4()
        self.session.public_key = "device"
        self.provider = MockProvider()
        self.enterContext(patch("community_chat.tests.test_socials_unit.ACCOUNTS", ROWS))
        self.http = self.enterContext(patch.object(requests.adapters.HTTPAdapter, "send", side_effect=self.provider.send))
        self.verified = self.enterContext(patch.object(admin_access, "has_verified_installation", return_value=True))
        self.admin = self.enterContext(patch.object(admin_access, "is_mlai_admin_user", return_value=True))
        self.enterContext(patch.object(agent_connections, "has_community_access", return_value=True))
        companies = self.enterContext(patch.object(agent_connections, "companies_for_user"))
        companies.return_value.filter.return_value.order_by.return_value = []
        self.enterContext(patch.object(agent_connections, "unavailable_companies", return_value=[]))
        users = self.enterContext(patch.object(oauth, "get_user_model"))
        users.return_value.objects.filter.return_value.first.return_value = self.user
        sessions = self.enterContext(patch.object(oauth.CommunityChatAccountSession, "objects"))
        sessions.select_related.return_value.filter.return_value.first.return_value = self.session
        self.enterContext(patch.object(oauth, "require_community_access"))
        self.enterContext(patch.object(oauth, "_validate_device_owner"))
        client = oauth.register_client({"client_name": "Claude", "redirect_uris": ["https://example.test/finish"]})
        self.verifier = "z" * 64
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        self.query = {"client_id": client["client_id"], "redirect_uri": client["redirect_uris"][0],
                      "state": "opaque", "response_type": "code", "resource": config.mlai_url(),
                      "scope": SCOPE, "code_challenge_method": "S256", "code_challenge": challenge}
        self.request_id = oauth.create_intent(self.query)["requestId"]
        self.factory = APIRequestFactory()
        self.body = {"accountId": "li", "content": "A talk with a twist", "confirmed": True,
                     "scheduledFor": instant(), "requestId": str(uuid4())}
        today = datetime.now(socials.MELBOURNE).date()
        self.window = {"start": today.isoformat(), "end": (today + timedelta(days=7)).isoformat()}

    def consent(self, ids=None):
        body = {"requestId": self.request_id, "approve": True, "scopes": [SCOPE], "socialAccountIds": ids}
        request = self.factory.get("/") if ids is None else self.factory.post("/", body, format="json")
        force_authenticate(request, user=self.user, token=self.session)
        return agent_connections.AgentAuthorizationView.as_view()(request, request_id=self.request_id)

    def connect(self, *indices):
        screen = self.consent().data
        self.assertTrue(screen["eligibility"]["ok"])
        self.assertEqual(screen["scopes"], [SCOPE])
        accounts = screen["socialAccounts"]
        self.assertNotIn("fake-team", str(accounts))
        receipt = self.consent([accounts[i]["id"] for i in indices])
        self.assertEqual(receipt.status_code, 200, receipt.data)
        code = parse_qs(urlsplit(receipt.data["redirectUrl"]).query)["code"][0]
        tokens = oauth.token_exchange({**self.query, "grant_type": "authorization_code",
                                       "code": code, "code_verifier": self.verifier})
        self.assertEqual(tokens["scope"], SCOPE)
        self.access = tokens["access_token"]
        return tokens

    def rpc(self, name=None, args=None, status=200, *, path=None):
        data = {"id": 1, "jsonrpc": "2.0", "method": "tools/call" if name else "tools/list",
                "params": {"name": name, "arguments": args} if name else {}}
        path = path or urlsplit(self.query["resource"]).path
        request = self.factory.post(path, data, format="json", HTTP_ACCEPT=ACCEPT,
                                    HTTP_AUTHORIZATION=f"Bearer {self.access}")
        response = resolve(path).func.cls.as_view(throttle_classes=())(request)
        self.assertEqual(response.status_code, status, response.content)
        for secret in (VIDEO, JPEG, "fake-team", "fake-personal", "externalId", "revision", "api_key"):
            self.assertNotIn(secret, response.content.decode())
        return json.loads(response.content).get("result")

    def call(self, name, args):
        result = self.rpc(name, args)
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    def open_socials(self, client_name="ChatGPT", callback="https://chatgpt.com/connector/oauth/test", scope=SCOPE, *, directory=False):
        client = oauth.register_client({"client_name": client_name, "redirect_uris": [callback]})
        self.query.update(client_id=client["client_id"], redirect_uri=callback,
                          resource=config.mlai_url() if directory else config.socials_url())
        if scope is None:
            self.query.pop("scope", None)
        else:
            self.query["scope"] = scope
        start = views.AuthorizeView.as_view()(self.factory.get("/mcp/oauth/authorize", self.query))
        self.assertEqual(start.status_code, 302, start.content)
        redirect = urlsplit(start["Location"])
        self.assertEqual(redirect.path, "/connections/mcp")
        self.request_id = parse_qs(redirect.query)["mcpAuthorization"][0]
        return self.consent().data

    def isolate_reviewer(self):
        self.user.is_staff = self.user.is_superuser = False
        self.admin.return_value = False
        self.enterContext(override_settings(MLAI_MCP_REVIEW_PROFILE_SHA256=hashlib.sha256(SAM.encode()).hexdigest()))
        for route in ("destinations_for", "calendar", "write", "reuse_media", "ZernioClient"):
            self.enterContext(patch.object(socials, route, side_effect=AssertionError(f"Reached live {route}")))

    def test_reviewer_full_directory_scan_and_simulated_round_trip(self):
        self.isolate_reviewer()
        company = SimpleNamespace(pk=COMPANY_ID,
            profile=SimpleNamespace(user_id=self.user.pk, role="founder", ROLE_FOUNDER="founder"))
        self.enterContext(patch.object(oauth, "company_for", return_value=company))
        screen = self.open_socials(scope=None, directory=True)
        self.assertIs(screen["reviewCalendar"], True)
        self.assertEqual(set(screen["scopes"]), private_drafts.DIRECTORY_SCOPES)
        self.assertIn("test calendar", screen["capabilities"][-1]["title"])
        choice, = screen["socialAccounts"]
        self.assertIs(choice["simulation"], True)
        self.assertIn("never publishes", choice["name"])
        self.assertNotIn(SAM, choice["id"])
        self.assertEqual(self.consent(["li"]).status_code, 400)
        self.assertEqual(self.consent([choice["id"], "li"]).status_code, 400)
        url = oauth.approve_intent(self.request_id, user=self.user, session=self.session,
            approve=True, company_id=COMPANY_ID, scopes=screen["scopes"], social_account_ids=[choice["id"]])
        code = parse_qs(urlsplit(url).query)["code"][0]
        tokens = oauth.token_exchange(dict(self.query, grant_type="authorization_code", code=code,
                                          code_verifier=self.verifier))
        self.access = tokens["access_token"]
        principal = oauth.authenticate_token(self.access)
        self.assertIs(principal.grant["reviewCalendar"], True)
        verify(json.dumps({"tools": registry.catalogue(principal)}).encode(), "combined")
        result = self.call(READ, self.window)
        self.assertIs(result["simulation"], True)
        self.assertIs(result["willPublish"], False)
        account, = result["accounts"]
        self.assertFalse(account["can_publish"])
        self.assertEqual(account["id"], review_calendar.ACCOUNT_ID)
        body = dict(self.body, accountId=account["id"])
        for invalid in (self.body, dict(body, accountId="private"), dict(body, confirmed=False),
                        dict(body, mediaRef="reference"), dict(body, videoUrl=VIDEO)):
            self.assertTrue(self.rpc(WRITE, invalid)["isError"])
        receipt = self.call(WRITE, body)
        self.assertIs(receipt["willPublish"], False)
        self.assertEqual(receipt["post"]["status"], "simulated")
        self.assertEqual(self.call(WRITE, body), receipt)
        self.access = oauth.token_exchange(dict(self.query, grant_type="refresh_token",
                                                refresh_token=tokens["refresh_token"]))["access_token"]
        self.assertEqual(self.call(READ, self.window)["posts"], [receipt["post"]])
        self.open_socials(directory=True)
        self.connect(0)
        self.assertEqual(self.call(READ, self.window)["posts"], [])
        self.http.assert_not_called()

    def test_claude_review_scan_is_restricted_and_isolated_from_openai(self):
        self.isolate_reviewer()
        company = SimpleNamespace(pk=COMPANY_ID,
            profile=SimpleNamespace(user_id=self.user.pk, role="founder", ROLE_FOUNDER="founder"))
        self.enterContext(patch.object(oauth, "company_for", return_value=company))
        openai = self.open_socials(directory=True)["socialAccounts"][0]["id"]
        token = self.connect(0)["access_token"]
        post = dict(self.body, accountId=review_calendar.ACCOUNT_ID)
        first = self.call(WRITE, post)

        screen = self.open_socials("MLAI", "https://claude.ai/api/mcp/auth_callback", scope=None, directory=True)
        self.assertTrue(screen["privateDraftsOnly"])
        self.assertTrue(screen["reviewCalendar"])
        self.assertEqual(set(screen["scopes"]), private_drafts.DIRECTORY_SCOPES)
        choice, = screen["socialAccounts"]
        self.assertTrue(choice["simulation"])
        self.assertNotEqual(choice["id"], openai)
        self.assertEqual(self.consent([openai]).status_code, 400)
        self.assertEqual(self.consent(["li"]).status_code, 400)
        for extra in ("article:generate", "article:publish", "community:read", "agent:thread:read"):
            with self.assertRaises(ValidationError):
                oauth.approve_intent(self.request_id, user=self.user, session=self.session, approve=True,
                    company_id=COMPANY_ID, scopes=screen["scopes"] + [extra], social_account_ids=[choice["id"]])
        url = oauth.approve_intent(self.request_id, user=self.user, session=self.session, approve=True,
            company_id=COMPANY_ID, scopes=screen["scopes"], social_account_ids=[choice["id"]])
        code = parse_qs(urlsplit(url).query)["code"][0]
        tokens = oauth.token_exchange(dict(self.query, grant_type="authorization_code", code=code,
                                           code_verifier=self.verifier))
        self.access = tokens["access_token"]
        principal = oauth.authenticate_token(self.access)
        verify(json.dumps({"tools": registry.catalogue(principal)}).encode(), "combined")
        self.assertEqual(self.call(READ, self.window)["posts"], [])
        for invalid in (self.body, dict(post, accountId="private"), dict(post, confirmed=False),
                        dict(post, mediaRef="reference"), dict(post, videoUrl=VIDEO)):
            self.assertTrue(self.rpc(WRITE, invalid)["isError"])
        second = self.call(WRITE, post)
        self.assertFalse(second["willPublish"])
        self.assertNotEqual(first["post"]["id"], second["post"]["id"])
        self.access = oauth.token_exchange(dict(self.query, grant_type="refresh_token",
            refresh_token=tokens["refresh_token"]))["access_token"]
        self.assertEqual(self.call(WRITE, post), second)
        self.assertEqual(self.call(READ, self.window)["posts"], [second["post"]])
        self.access = token
        self.assertEqual(self.call(READ, self.window)["posts"], [first["post"]])
        self.http.assert_not_called()

    def test_claude_review_requires_exact_origin_and_fresh_verified_choice(self):
        self.isolate_reviewer()
        callback = "https://claude.ai/api/mcp/auth_callback"
        for other in ("https://claude.ai.example.test/finish", "https://mcp.claude.ai/finish",
                      "https://claude.ai:8443/finish", "http://localhost:9100/finish",
                      "https://example.test/finish", "https://claude.ai/other", callback + "?next=1"):
            screen = self.open_socials("Claude", other, directory=True)
            self.assertNotIn("reviewCalendar", screen)
            self.assertNotIn("socialAccounts", screen)
        self.assertNotIn("socialAccounts", self.open_socials("Claude", callback))
        narrow = self.open_socials("Claude", callback, scope="article:read", directory=True)
        self.assertNotIn("socialAccounts", narrow)
        self.assertEqual(narrow["scopes"], ["article:read"])
        self.assertEqual(self.consent(["li"]).status_code, 400)
        screen = self.open_socials("Claude", callback, directory=True)
        choice = screen["socialAccounts"][0]["id"]
        second = self.open_socials("Claude", callback, directory=True)
        self.assertNotEqual(second["socialAccounts"][0]["id"], choice)
        self.assertEqual(self.consent([choice]).status_code, 400)
        self.verified.return_value = False
        self.assertNotIn("socialAccounts", self.consent().data)
        self.assertEqual(self.consent([second["socialAccounts"][0]["id"]]).status_code, 400)
        self.verified.return_value = True
        self.connect(0)
        self.assertEqual({t["name"] for t in self.rpc()["tools"]}, {READ, WRITE})
        self.admin.return_value = True
        self.assertEqual(self.rpc()["tools"], [])
        self.assertTrue(self.rpc(WRITE, self.body)["isError"])
        self.admin.return_value = False
        with self.settings(MLAI_MCP_REVIEW_PROFILE_SHA256=""):
            self.assertEqual(self.rpc()["tools"], [])
            self.assertTrue(self.rpc(READ, self.window)["isError"])
        self.http.assert_not_called()

    def test_grok_cursor_review_choices_require_exact_official_https_callbacks(self):
        self.isolate_reviewer()
        callbacks = ("https://www.cursor.com/agents/mcp/oauth/callback",
                     "https://www.cursor.com/bot/mcp/oauth/callback",
                     "https://grok.com/connectors-oauth-exchange-code/")
        for other in ("https://www.cursor.com/login", "https://grok.com/other",
                      "http://127.0.0.1:8787/callback", "cursor://anysphere.cursor-mcp/oauth/callback"):
            self.assertNotIn("socialAccounts", self.open_socials("Cursor", other, directory=True))
        selections = set()
        for callback in callbacks:
            with self.subTest(callback=callback):
                screen = self.open_socials("Connector", callback, directory=True)
                self.assertTrue(screen["reviewCalendar"])
                self.assertEqual(screen["scopes"], [SCOPE])
                selection = screen["socialAccounts"][0]["id"]
                self.assertNotIn(selection, selections)
                for previous in selections:
                    self.assertEqual(self.consent([previous]).status_code, 400)
                selections.add(selection)
                self.connect(0)
                self.assertEqual(self.call(READ, self.window)["posts"], [])
                receipt = self.call(WRITE, dict(self.body, accountId=review_calendar.ACCOUNT_ID))
                self.assertFalse(receipt["willPublish"])
                principal = oauth.authenticate_token(self.access)
                for changed in ({"client_id": "different"}, {"reviewCallback": None},
                                {"redirectOrigin": "https://chatgpt.com"},
                                {"reviewCallback": "https://www.cursor.com/not-approved"}):
                    altered = oauth.Principal(self.user, {**principal.grant, **changed}, self.session)
                    self.assertEqual(registry.catalogue(altered), [])
                    with self.assertRaises(PermissionDenied):
                        registry.call(altered, WRITE, self.body)
        self.http.assert_not_called()

    def test_claude_ordinary_publishers_keep_general_consent_and_owner_checks(self):
        with self.settings(MLAI_MCP_REVIEW_PROFILE_SHA256=hashlib.sha256(VIEWER.encode()).hexdigest()):
            callback = "https://claude.ai/api/mcp/auth_callback"
            screen = self.open_socials("Claude", callback, scope=f"{SCOPE} article:generate", directory=True)
            self.assertFalse(screen["privateDraftsOnly"])
            self.assertNotIn("reviewCalendar", screen)
            self.assertIn("article:generate", screen["scopes"])
            self.assertTrue(any(a["name"].startswith("Personal") for a in screen["socialAccounts"]))
            self.user.community_chat_profile_id = EDITOR
            self.assertEqual(self.consent([screen["socialAccounts"][2]["id"]]).status_code, 400)
            screen = self.open_socials("Claude", callback, directory=True)
            self.assertTrue(all(a["name"].startswith("MLAI · ") for a in screen["socialAccounts"]))
            self.connect(0)
            self.assertTrue(self.rpc(WRITE, dict(self.body, accountId="private"))["isError"])
            self.assertEqual(self.call(WRITE, self.body)["post"]["status"], "scheduled")
            self.assertEqual(len(self.provider.writes), 1)

    def test_review_revocation_stops_reads_writes_and_refresh_for_one_grant(self):
        self.isolate_reviewer()
        self.open_socials(directory=True)
        first = self.connect(0)
        query = dict(self.query)
        args = dict(self.body, accountId=review_calendar.ACCOUNT_ID)
        simulated = self.call(WRITE, args)
        self.assertFalse(simulated["willPublish"])
        self.assertEqual(self.call(READ, self.window)["posts"], [simulated["post"]])
        original = oauth.authenticate_token(self.access).grant["id"]
        self.open_socials(directory=True)
        second = self.connect(0)
        self.assertEqual(self.call(READ, self.window)["posts"], [])
        oauth.revoke_grant(original)
        self.access = first["access_token"]
        self.rpc(READ, self.window, status=401)
        self.rpc(WRITE, args, status=401)
        with self.assertRaises(AuthenticationFailed):
            oauth.token_exchange(dict(query, grant_type="refresh_token", refresh_token=first["refresh_token"]))
        self.access = second["access_token"]
        self.assertEqual(self.call(READ, self.window)["posts"], [])
        self.http.assert_not_called()

    def test_only_pinned_profile_on_verified_directory_connection_sees_simulation(self):
        self.isolate_reviewer()
        for screen in (self.consent().data, self.open_socials(), self.open_socials(
                callback="https://example.test/finish", directory=True)):
            self.assertNotIn("reviewCalendar", screen)
            self.assertNotIn("socialAccounts", screen)
        screen = self.open_socials(directory=True)
        key = screen["socialAccounts"][0]["id"]
        self.user.community_chat_profile_id = EDITOR
        self.assertNotIn("socialAccounts", self.consent().data)
        self.assertEqual(self.consent([key]).status_code, 400)
        self.user.community_chat_profile_id = SAM
        self.verified.return_value = False
        self.assertEqual(self.consent([key]).status_code, 400)
        self.verified.return_value = True
        self.session.pk = "another session"
        self.assertEqual(self.consent([key]).status_code, 400)
        self.connect(0)
        self.verified.return_value = False
        self.assertEqual(self.rpc()["tools"], [])
        self.assertTrue(self.rpc(READ, self.window)["isError"])
        self.verified.return_value = True
        self.admin.return_value = True
        self.assertNotIn("socialAccounts", self.open_socials(directory=True))
        self.assertTrue(self.rpc(WRITE, self.body)["isError"])
        self.admin.return_value = False
        for changed in ({"SOCIALS_ENABLED": False}, {"MLAI_MCP_REVIEW_PROFILE_SHA256": ""}):
            with self.settings(**changed):
                self.assertEqual(self.rpc()["tools"], [])
                self.assertTrue(self.rpc(WRITE, self.body)["isError"])
        self.http.assert_not_called()

    def test_review_and_publisher_grants_never_interchange(self):
        self.open_socials(directory=True)
        self.connect(0)
        live = oauth.authenticate_token(self.access)
        choices = live.grant["social_accounts"]
        self.isolate_reviewer()
        self.admin.return_value = True
        self.assertEqual(self.rpc()["tools"], [])
        self.assertTrue(self.rpc(WRITE, self.body)["isError"])
        self.admin.return_value = False
        self.open_socials(directory=True)
        self.connect(0)
        review = oauth.authenticate_token(self.access)
        for change in ({"reviewCalendar": False}, {"social_accounts": choices}, {"redirectOrigin": "https://example.test"},
                       {"directorySocials": False}, {"resource": config.socials_url()}, {"id": ""}):
            principal = oauth.Principal(self.user, {**review.grant, **change}, self.session)
            self.assertEqual(registry.catalogue(principal), [])
            with self.assertRaises(PermissionDenied):
                registry.call(principal, WRITE, self.body)
        self.http.assert_not_called()

    def test_directory_socials_only_selected_accounts_and_approved_posts(self):
        for days, name, callback in ((2, "MLAI", "https://chatgpt.com/connector/oauth/test"),
                                     (4, "Codex CLI", "http://127.0.0.1:1455/callback")):
            with self.subTest(name=name):
                with patch.object(agent_connections, "companies_for_user") as companies:
                    screen = self.open_socials(name, callback, directory=True)
                    companies.assert_not_called()
                self.assertTrue(screen["privateDraftsOnly"])
                self.assertEqual(screen["resource"], config.mlai_url())
                self.assertEqual([c["id"] for c in screen["capabilities"]], ["socials"])
                self.assertEqual(len(screen["socialAccounts"]), len(ROWS))
                self.assertEqual({a["owner"] for a in screen["socialAccounts"]}, {"mlai", "personal"})
                for account in screen["socialAccounts"]:
                    self.assertIs(account.get("isOwn"), True if account["owner"] == "personal" else None)
                self.assertNotIn(SAM, json.dumps(screen))
                choice = screen["socialAccounts"][0]["id"]
                for ids in ([], ["private"], [choice, "forged"], ["li"], [choice, choice]):
                    self.assertEqual(self.consent(ids).status_code, 400)
                with self.assertRaises(ValidationError):
                    oauth.approve_intent(self.request_id, user=self.user, session=self.session, approve=True,
                                         company_id=str(uuid4()), scopes=[SCOPE], social_account_ids=[choice])
                tokens = self.connect(0)
                verify(json.dumps(self.rpc()).encode(), "live-socials")
                self.rpc(status=401, path="/mcp/socials")
                for args in ({"confirmed": False}, {"accountId": "ig"}, {"accountId": "private"}):
                    self.assertTrue(self.rpc(WRITE, {**self.body, **args})["isError"])
                for blocked in ("list_startups", "generate_article", "list_channels", "get_agent_account"):
                    self.assertTrue(self.rpc(blocked, {})["isError"])
                self.http.assert_not_called()
                payload = dict(self.body, videoUrl=VIDEO, requestId=str(uuid4()), scheduledFor=instant(days))
                first = self.call(WRITE, payload)
                self.assertTrue(first["confirmed"])
                self.assertEqual(first["account"]["owner"], "mlai")
                self.assertEqual(first["post"]["media_type"], "video")
                self.assertEqual(self.call(WRITE, payload), first)
                queue = self.call(READ, self.window)
                self.assertEqual([a["id"] for a in queue["accounts"]], ["li"])
                self.assertIn(first["post"], queue["posts"])
                self.assertEqual(len(queue["posts"]), len(self.provider.writes))
                refreshed = oauth.token_exchange(dict(self.query, grant_type="refresh_token",
                    refresh_token=tokens["refresh_token"], scope=SCOPE + " article:publish"))
                self.assertEqual(refreshed["scope"], SCOPE)
                self.access = refreshed["access_token"]
                self.assertEqual([t["name"] for t in self.rpc()["tools"]], LIVE)
                self.http.reset_mock()

    def test_directory_personal_only_owner_can_read_schedule_or_reuse_media(self):
        first = self.open_socials(directory=True)
        own = first["socialAccounts"][2]
        self.assertEqual(own["owner"], "personal")
        self.assertIs(own["isOwn"], True)
        self.connect(2)
        private = dict(self.body, accountId="private", imageUrl=JPEG, content="Owner post")
        booking = self.call(WRITE, private)
        self.assertEqual(booking["account"]["owner"], "personal")
        calendar = self.call(READ, self.window)
        self.assertEqual([a["id"] for a in calendar["accounts"]], ["private"])
        self.assertEqual(calendar["posts"], [booking["post"]])
        self.assertTrue(self.rpc(WRITE, self.body)["isError"])
        self.http.reset_mock()

        # A second authorised committee member has shared access but no right
        # to the first publisher's personal consent, identity, posts or media.
        self.user.community_chat_profile_id = EDITOR
        self.assertEqual(self.rpc()["tools"], [])
        self.assertTrue(self.rpc(READ, self.window)["isError"])
        second = self.open_socials(directory=True)
        self.assertNotIn("@sam", json.dumps(second))
        self.assertEqual({c["owner"] for c in second["socialAccounts"]}, {"mlai"})
        self.assertEqual(self.consent([own["id"]]).status_code, 400)
        self.connect(0)
        self.assertTrue(self.rpc(WRITE, private)["isError"])
        self.assertTrue(self.rpc(WRITE, dict(self.body, mediaRef=booking["post"]["mediaRef"]))["isError"])
        self.http.assert_not_called()
        self.assertEqual(self.call(READ, self.window)["posts"], [])
        self.assertEqual(len(self.provider.writes), 1)

    def test_directory_rechecks_appointment_after_provider_preflight(self):
        self.user.is_superuser = True
        self.admin.side_effect = permissions.is_mlai_admin_user
        with patch.object(permissions.PointsAdmin.objects, "filter") as appointments:
            roster = appointments.return_value.exists
            roster.return_value = True
            self.open_socials(directory=True)
            self.connect(0)

            def withdraw(request, **kwargs):
                roster.return_value = False
                return self.provider.send(request, **kwargs)

            self.http.side_effect = withdraw
            self.assertTrue(self.rpc(WRITE, self.body)["isError"])
            self.assertTrue(self.http.called)
            self.assertEqual(self.provider.writes, [])
            roster.return_value = True
            self.assertTrue(self.rpc(READ, self.window)["isError"])

    def test_directory_mixed_grant_keeps_drafts_when_committee_access_ends(self):
        company = SimpleNamespace(pk=COMPANY_ID,
            profile=SimpleNamespace(user_id=self.user.pk, role="founder", ROLE_FOUNDER="founder"))
        with patch.object(oauth, "company_for", return_value=company):
            screen = self.open_socials(scope=None, directory=True)
            self.assertEqual(set(screen["scopes"]), private_drafts.DIRECTORY_SCOPES)
            choice = screen["socialAccounts"][0]["id"]
            self.assertEqual([c["id"] for c in screen["capabilities"]],
                             ["pulse", "pulse-edit", "articles-read", "articles-edit", "socials"])

            def approve(scopes, ids):
                return oauth.approve_intent(self.request_id, user=self.user, session=self.session,
                    approve=True, company_id=COMPANY_ID, scopes=scopes, social_account_ids=ids)

            for scopes, ids in (([SCOPE, "article:draft:write"], [choice]),
                                ([SCOPE, "article:read"], []), (["startup:brief:read"], [choice])):
                with self.assertRaises(ValidationError):
                    approve(scopes, ids)
            url = approve(screen["scopes"], [choice])
            code = parse_qs(urlsplit(url).query)["code"][0]
            tokens = oauth.token_exchange(dict(self.query, grant_type="authorization_code", code=code,
                                               code_verifier=self.verifier))
            self.access = tokens["access_token"]
            # The general test helper disallows even the word "revision", which
            # is required in the private draft tool definitions.
            principal = oauth.authenticate_token(self.access)
            verify(json.dumps({"tools": registry.catalogue(principal)}).encode(), "live-combined")
            self.assertTrue(self.rpc("prepare_article_publication", {})["isError"])
            self.admin.return_value = False
            verify(json.dumps({"tools": registry.catalogue(principal)}).encode())
            self.assertTrue(self.rpc(WRITE, self.body)["isError"])
            self.assertTrue(self.rpc(READ, self.window)["isError"])
        self.http.assert_not_called()

    def test_directory_publisher_can_decline_socials_and_refresh_cannot_add_it(self):
        read = "startup:brief:read"
        device = self.enterContext(patch.object(oauth.CommunityChatDevice, "objects"))
        device.filter.return_value.exists.return_value = False
        with patch.object(oauth, "company_for", return_value=SimpleNamespace(pk=COMPANY_ID)):
            for scope in (read, f"{read} {SCOPE}"):
                with self.subTest(scope=scope):
                    screen = self.open_socials(scope=scope, directory=True)
                    self.assertEqual("socialAccounts" in screen, SCOPE in scope.split())
                    url = oauth.approve_intent(self.request_id, user=self.user, session=self.session,
                        approve=True, company_id=COMPANY_ID, scopes=[read])
                    code = parse_qs(urlsplit(url).query)["code"][0]
                    tokens = oauth.token_exchange(dict(self.query, grant_type="authorization_code",
                        code=code, code_verifier=self.verifier))
                    refreshed = oauth.token_exchange(dict(self.query, grant_type="refresh_token",
                        refresh_token=tokens["refresh_token"], scope=f"{read} {SCOPE}"))
                    for result in (tokens, refreshed):
                        self.assertEqual(result["scope"], read)
                        self.access = result["access_token"]
                        principal = oauth.authenticate_token(self.access)
                        self.assertNotIn("directorySocials", principal.grant)
                        self.assertNotIn("social_accounts", principal.grant)
                        names = {t["name"] for t in registry.catalogue(principal)}
                        self.assertIn("get_startup_account", names)
                        self.assertFalse(names & set(LIVE))
                        for name, args in ((READ, self.window), (WRITE, self.body)):
                            denied = self.rpc(name, args)
                            self.assertTrue(denied["isError"])
                            self.assertNotIn("mcp/www_authenticate", denied.get("_meta", {}))
        self.http.assert_not_called()

    def test_directory_requires_live_appointment_and_verified_installation(self):
        self.admin.side_effect = permissions.is_mlai_admin_user
        with patch.object(permissions.PointsAdmin.objects, "filter") as appointments:
            role = appointments.return_value.order_by.return_value.values_list.return_value.first
            role.return_value = "committee"
            screen = self.open_socials(directory=True)
            choice = screen["socialAccounts"][0]["id"]
            role.return_value = None
            self.user.is_staff = True
            for superuser in (False, True):
                self.user.is_superuser = superuser
                appointments.return_value.exists.return_value = False
                self.assertNotIn("socialAccounts", self.consent().data)
                self.assertEqual(self.consent([choice]).status_code, 400)
            appointments.return_value.exists.return_value = True
            self.assertIn("socialAccounts", self.consent().data)
            self.user.is_superuser = False
            role.return_value = "admin"
            self.verified.return_value = False
            self.assertEqual(self.consent([choice]).status_code, 400)
            self.verified.return_value = True
            self.connect(0)
            appointments.assert_called_with(user=self.user, is_active=True, role__in=("admin", "committee"))
            for current_role, verified in ((None, True), ("admin", False)):
                role.return_value = current_role
                self.verified.return_value = verified
                self.assertEqual(self.rpc()["tools"], [])
                self.assertTrue(self.rpc(READ, self.window)["isError"])
                self.assertTrue(self.rpc(WRITE, self.body)["isError"])
            self.session.revoked_at = datetime.now(socials.MELBOURNE)
            self.rpc(WRITE, self.body, status=401)
        self.http.assert_not_called()

    def test_superuser_needs_an_appointment_on_general_and_dedicated_mcp_too(self):
        self.user.is_superuser = True
        self.admin.side_effect = permissions.is_mlai_admin_user
        with patch.object(permissions.PointsAdmin.objects, "filter") as appointments:
            for dedicated in (False, True):
                with self.subTest(dedicated=dedicated):
                    if dedicated:
                        self.open_socials()
                    roster = appointments.return_value.exists
                    roster.return_value = True
                    accounts = self.consent().data["socialAccounts"]
                    personal = next(i for i, account in enumerate(accounts) if account["name"].startswith("Personal"))
                    ids = [accounts[i]["id"] for i in (0, personal)]
                    roster.return_value = False
                    self.assertNotIn("socialAccounts", self.consent().data)
                    self.assertEqual(self.consent(ids).status_code, 400)
                    roster.return_value = True
                    self.connect(0, personal)
                    self.assertEqual(len(self.rpc()["tools"]), len(LIVE))
                    roster.return_value = False
                    self.assertEqual(self.rpc()["tools"], [])
                    self.assertTrue(self.rpc(READ, self.window)["isError"])
                    self.assertTrue(self.rpc(WRITE, self.body)["isError"])
                    self.assertTrue(self.rpc(WRITE, dict(self.body, accountId="private"))["isError"])
        self.http.assert_not_called()

    def test_directory_youtube_booking_requires_confirmation_and_checks_the_calendar(self):
        rows = [dict(ACCOUNTS[1], id="yt", platform="youtube")]
        with patch("community_chat.tests.test_socials_unit.ACCOUNTS", rows), self.settings(SOCIALS_ACCOUNTS=json.dumps(rows)):
            self.open_socials(directory=True)
            self.connect(0)
            payload = dict(self.body, accountId="yt", videoUrl=VIDEO, youtubeTitle="From cans to cat food")
            for missing in ("confirmed", "youtubeTitle", "videoUrl"):
                self.assertTrue(self.rpc(WRITE, {k: v for k, v in payload.items() if k != missing})["isError"])
            self.assertEqual(len(self.provider.writes), 0)
            receipt = self.call(WRITE, payload)
            self.assertTrue(receipt["confirmed"])
            self.assertEqual(receipt["post"]["youtube_title"], payload["youtubeTitle"])
            self.assertEqual(receipt["post"]["media_type"], "video")
            self.assertEqual(self.call(READ, self.window)["posts"], [receipt["post"]])
            self.assertEqual(len(self.provider.writes), 1)

    def test_directory_old_grants_cannot_gain_socials_and_stale_selections_stay_private(self):
        self.open_socials(directory=True)
        intent_key = oauth.key("intent", self.request_id)
        intent = cache.get(intent_key)
        intent.pop("directorySocials")
        cache.set(intent_key, intent)
        with self.assertRaises(ValidationError):
            oauth.intent_for(self.request_id)
        self.open_socials(directory=True)
        self.connect(0)
        principal = oauth.authenticate_token(self.access)
        key = oauth.key("grant", principal.grant["id"])
        data = cache.get(key)
        # A selection made by another publisher cannot be copied into a grant.
        other = SimpleNamespace(community_chat_profile_id=EDITOR)
        data["social_accounts"].append(socials.destinations_for(self.user)["private"].selection_id(other))
        cache.set(key, data)
        queue = self.call(READ, self.window)
        self.assertEqual([a["id"] for a in queue["accounts"]], ["li"])
        self.http.reset_mock()
        self.assertTrue(self.rpc(WRITE, dict(self.body, accountId="private"))["isError"])
        data.pop("directorySocials")
        cache.set(key, data)
        with self.assertRaises(AuthenticationFailed):
            oauth.valid_grant(data["id"])
        self.rpc(WRITE, self.body, status=401)
        self.http.assert_not_called()

    def test_socials_challenge_and_metadata_are_bound_to_own_resource(self):
        url = "/mcp/socials"
        metadata = "/.well-known/oauth-protected-resource" + url
        for req in (self.factory.get(url), self.factory.post(url, {}, format="json")):
            reply = resolve(url).func(req)
            self.assertEqual(reply.status_code, 401)
            self.assertIn(f'resource_metadata="{config.public_base()}{metadata}"', reply["WWW-Authenticate"])
            self.assertIn(f'scope="{SCOPE}"', reply["WWW-Authenticate"])
        info = json.loads(resolve(metadata).func(self.factory.get(metadata)).content)
        self.assertEqual(info["resource"], config.public_base() + url)
        self.assertEqual(info["scopes_supported"], [SCOPE])
        self.assertEqual(info["authorization_servers"], [config.public_base()])
        with self.settings(MLAI_MCP_ENABLED=False, VALLEY_MCP_ENABLED=True):
            self.assertEqual(resolve(url).func(self.factory.get(url)).status_code, 503)
            self.assertEqual(resolve(metadata).func(self.factory.get(metadata)).status_code, 503)
            with self.assertRaises(oauth.OAuthError):
                oauth.create_intent(dict(self.query, resource=config.socials_url()))

    def test_openai_socials_uses_separate_consent_and_only_social_tools(self):
        self.user.community_chat_profile_id = EDITOR
        for name, callback, scope in (
            ("ChatGPT", "https://chatgpt.com/connector/oauth/test", SCOPE + " offline_access article:publish"),
            ("Codex CLI", "http://127.0.0.1:1455/callback", None),
            ("Agent", "https://platform.openai.com/connector/callback", SCOPE),
        ):
            with self.subTest(name=name):
                with patch.object(agent_connections, "companies_for_user") as companies:
                    screen = self.open_socials(name, callback, scope)
                    companies.assert_not_called()
                self.assertEqual(screen["resource"], config.socials_url())
                self.assertFalse(screen["privateDraftsOnly"])
                self.assertEqual(screen["companies"], [])
                self.assertEqual([row["id"] for row in screen["capabilities"]], ["socials"])
                self.assertEqual(len(screen["socialAccounts"]), 5)
                # The directory profile offers Socials separately from the four private draft scopes.
                for resource in (config.mlai_url(), None):
                    original = oauth.create_intent(dict(self.query, resource=resource, scope=""))
                    self.assertTrue(original["privateDraftsOnly"])
                    self.assertEqual(set(original["scopes"]), private_drafts.DIRECTORY_SCOPES)
                self.connect(0)
                tools = self.rpc()["tools"]
                self.assertEqual([t["name"] for t in tools], LIVE)
                for item in tools:
                    self.assertEqual(item["_meta"]["securitySchemes"], [{"type": "oauth2", "scopes": [SCOPE]}])
                    self.assertEqual(item["annotations"]["destructiveHint"], item["name"] in (WRITE, UPLOAD, CAMPAIGN))
                params = {"protocolVersion": "2025-11-25", "clientInfo": {"name": name}, "capabilities": {}}
                request = self.factory.post("/mcp/socials", {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": params}, format="json", HTTP_ACCEPT=ACCEPT, HTTP_AUTHORIZATION=f"Bearer {self.access}")
                info = json.loads(views.SocialsMcpView.as_view()(request).content)["result"]
                self.assertEqual(info["serverInfo"]["name"], "MLAI Socials")
                self.assertNotIn("Pulse", info["instructions"])
                for blocked in ("list_startups", "save_narrative_draft", "generate_article", "list_channels"):
                    self.assertTrue(self.rpc(blocked, {})["isError"])
                self.assertTrue(self.rpc(WRITE, dict(self.body, accountId="private"))["isError"])
                self.assertTrue(self.rpc(WRITE, dict(self.body, confirmed=False))["isError"])
                receipt = self.call(WRITE, dict(self.body, requestId=str(uuid4()), videoUrl=VIDEO,
                                                scheduledFor=instant(2 + len(self.provider.writes))))
                self.assertTrue(receipt["confirmed"])
                self.assertEqual(receipt["account"]["id"], "li")
                posts = self.call(READ, self.window)["posts"]
                self.assertIn(receipt["post"]["id"], [p["id"] for p in posts])

    def test_socials_code_cannot_be_redeemed_for_the_directory_or_valley(self):
        screen = self.open_socials()
        for target, scope in ((config.mcp_url(), SCOPE), (config.socials_url(), "article:publish")):
            with self.assertRaises(oauth.OAuthError) as err:
                oauth.create_intent(dict(self.query, resource=target, scope=scope))
            self.assertEqual(err.exception.error, "invalid_scope")
        receipt = self.consent([screen["socialAccounts"][0]["id"]])
        code = parse_qs(urlsplit(receipt.data["redirectUrl"]).query)["code"][0]
        exchange = {"client_id": self.query["client_id"], "grant_type": "authorization_code", "code": code,
                    "redirect_uri": self.query["redirect_uri"], "code_verifier": self.verifier}
        for target in (config.mlai_url(), config.mcp_url()):
            with self.assertRaises(oauth.OAuthError) as err:
                oauth.token_exchange(dict(exchange, resource=target))
            self.assertEqual(err.exception.error, "invalid_grant")
        self.access = oauth.token_exchange(exchange)["access_token"]
        self.assertEqual([tool["name"] for tool in self.rpc()["tools"]], LIVE)
        self.http.assert_not_called()

    def test_calendar_requires_new_grant_and_rejects_cross_audience_tokens(self):
        self.connect(0)
        self.rpc(status=401, path="/mcp/socials")
        screen = self.open_socials()
        choice = screen["socialAccounts"][0]["id"]
        for scopes in (None, [], ["community:write"], [SCOPE, "article:publish"]):
            with self.assertRaises(ValidationError):
                oauth.approve_intent(self.request_id, user=self.user, session=self.session, approve=True,
                    company_id=None, scopes=scopes, social_account_ids=[choice])
        with self.assertRaises(ValidationError):
            oauth.approve_intent(self.request_id, user=self.user, session=self.session, approve=True,
                company_id=str(uuid4()), scopes=[SCOPE], social_account_ids=[choice])
        tokens = self.connect(0)
        refresh = {"client_id": self.query["client_id"], "refresh_token": tokens["refresh_token"],
                   "grant_type": "refresh_token", "scope": SCOPE + " startup:brief:read"}
        for resource in (config.mlai_url(), config.mcp_url()):
            self.rpc(status=401, path=urlsplit(resource).path)
            with self.assertRaises(oauth.OAuthError):
                oauth.token_exchange(dict(refresh, resource=resource))
        rotated = oauth.token_exchange(dict(refresh, resource=config.socials_url()))
        self.assertEqual(rotated["scope"], SCOPE)
        self.access = rotated["access_token"]
        self.assertEqual(len(self.rpc()["tools"]), len(LIVE))
        self.admin.return_value = False
        self.assertEqual(self.rpc()["tools"], [])
        self.assertTrue(self.rpc(WRITE, self.body)["isError"])
        self.admin.return_value = True
        self.verified.return_value = False
        self.assertFalse(self.rpc()["tools"])
        self.assertTrue(self.rpc(READ, self.window)["isError"])
        self.verified.return_value = True
        oauth.revoke_grant(oauth.authenticate_token(self.access).grant["id"])
        self.rpc(status=401)
        self.http.assert_not_called()

    def test_openai_socials_unavailable_for_nonpublishers_and_unverified_devices(self):
        self.user.community_chat_profile_id = VIEWER
        for reason in ("nonadmin", "unverified"):
            self.admin.return_value = reason != "nonadmin"
            self.verified.return_value = reason != "unverified"
            screen = self.open_socials()
            self.assertEqual(screen["eligibility"]["code"], "socials_unavailable")
            self.assertNotIn("socialAccounts", screen)
            self.assertEqual(self.consent(["li"]).status_code, 400)
        self.http.assert_not_called()

    def test_incomplete_device_binding_hides_socials_even_when_enabled(self):
        for field in ("public_key", "installation_id"):
            with self.subTest(field=field):
                value = vars(self.session).pop(field)
                try:
                    screen = self.open_socials()
                    self.assertEqual(screen["eligibility"]["code"], "socials_unavailable")
                    self.assertNotIn("socialAccounts", screen)
                finally:
                    setattr(self.session, field, value)
        self.verified.assert_not_called()
        self.http.assert_not_called()

    def test_consent_requires_live_role_verified_device_and_publishable_choices(self):
        self.user.community_chat_profile_id = EDITOR
        screen = self.consent().data
        self.assertEqual(screen["socialAccounts"][0]["name"], "MLAI · LinkedIn · MLAI Page")
        self.assertEqual(len(screen["socialAccounts"]), 5)
        self.assertTrue(all(a["name"].startswith("MLAI · ") for a in screen["socialAccounts"]))
        self.verified.assert_called_with(self.user, "device", self.session.installation_id)
        choice = screen["socialAccounts"][0]["id"]
        for invalid in ([], choice, [choice, choice], ["li"], ["*"], [None]):
            self.assertEqual(self.consent(invalid).status_code, 400)
        for gate in (self.verified, self.admin):
            gate.return_value = False
            self.assertNotIn("socialAccounts", self.consent().data)
            self.assertEqual(self.consent([choice]).status_code, 400)
            gate.return_value = True
        self.user.community_chat_profile_id = VIEWER
        # Another current member sees the same shared identities but cannot
        # reuse a selection signed for the previous user.
        self.assertEqual(len(self.consent().data["socialAccounts"]), 5)
        self.assertEqual(self.consent([choice]).status_code, 400)
        self.http.assert_not_called()

    def test_new_committee_role_confers_shared_access_until_removed(self):
        self.admin.side_effect = permissions.is_mlai_admin_user
        self.user.community_chat_profile_id = str(uuid4())
        with patch.object(permissions.PointsAdmin.objects, "filter") as appointments:
            role = appointments.return_value.order_by.return_value.values_list.return_value.first
            role.return_value = "committee"
            self.connect(0)
            self.assertEqual(self.call(WRITE, self.body)["account"]["owner"], "mlai")
            appointments.assert_called_with(user=self.user, is_active=True, role__in=("admin", "committee"))
            role.return_value = None
            self.assertTrue(self.rpc(WRITE, self.body)["isError"])
            self.assertEqual(len(self.provider.writes), 1)

    def test_consent_can_include_more_than_eight_destinations(self):
        rows = ROWS + [dict(ACCOUNTS[1], id="yt", platform="youtube")]
        with self.settings(SOCIALS_ACCOUNTS=json.dumps(rows)):
            self.connect(*range(len(rows)))
            self.assertEqual({tool["name"] for tool in self.rpc()["tools"]}, set(LIVE))

    def morning(self):
        # Use a future local morning, away from the moving ten-minute cut-off
        # and still ahead of the HTTP adapter's independent real clock.
        now = datetime.fromisoformat(instant(2)).astimezone(socials.MELBOURNE)
        now = now.replace(hour=7, minute=0, second=0)
        clock = self.enterContext(patch.object(socials, "datetime", wraps=datetime))
        clock.now.side_effect = lambda tz: now.astimezone(tz)
        self.window["start"] = now.date().isoformat()

    def test_single_post_requires_an_approved_instant_and_explicit_emergency_for_extra_post(self):
        self.morning()
        self.open_socials(directory=True)
        self.connect(0)
        tools = {tool["name"]: tool["inputSchema"]["properties"] for tool in self.rpc()["tools"]}
        self.assertEqual(tools[WRITE]["scheduledFor"]["format"], "date-time")
        self.assertEqual(tools[WRITE]["emergency"]["type"], "boolean")
        self.assertIn("next_available", str(tools[PREVIEW]["posts"]["items"]["properties"]["scheduledFor"]))
        account, = self.call(READ, self.window)["accounts"]
        slot = account["next_available_slot"]
        self.assertIsNotNone(slot)
        self.assertTrue(self.rpc(WRITE, dict(self.body, scheduledFor="next_available"))["isError"])
        self.assertFalse(self.provider.writes)
        first = self.call(WRITE, dict(self.body, scheduledFor=slot))
        self.assertEqual(first["post"]["melbourne_time"], slot)
        self.assertFalse(first["post"].get("emergency"))
        later = (datetime.fromisoformat(slot) + timedelta(minutes=20)).isoformat()
        extra = dict(self.body, requestId=str(uuid4()), scheduledFor=later, content="Emergency in the caption")
        busy = self.rpc(WRITE, extra)
        self.assertEqual(busy["structuredContent"]["error"], "day_occupied")
        for invalid in (False, 1, "true", None):
            self.assertTrue(self.rpc(WRITE, dict(extra, emergency=invalid))["isError"])
        self.assertEqual(len(self.provider.writes), 1)
        approved = dict(extra, emergency=True)
        second = self.call(WRITE, approved)
        self.assertIs(second["post"]["emergency"], True)
        self.assertEqual(second, self.call(WRITE, approved))
        queue = self.call(READ, self.window)
        self.assertEqual(queue["posts"], [first["post"], second["post"]])
        self.assertGreater(queue["accounts"][0]["next_available_slot"][:10], slot[:10])
        self.assertEqual(len(self.provider.writes), 2)

    def test_campaign_resolves_next_slots_per_account_and_never_moves_an_approved_time(self):
        self.morning()
        self.open_socials()
        self.connect(0, 3)

        def slots():
            return {a["id"]: a["next_available_slot"] for a in self.call(READ, self.window)["accounts"]}

        before = slots()
        start = datetime.fromisoformat(before["li"])
        for i in range(2):
            at = (start + timedelta(days=i, minutes=30)).astimezone(socials.MELBOURNE)
            self.call(WRITE, dict(self.body, requestId=str(uuid4()), scheduledFor=at.isoformat()))
        expected = slots()
        self.assertEqual(datetime.fromisoformat(expected["li"]).date(), start.date() + timedelta(days=2))
        self.assertEqual(expected["fb"], before["fb"])
        rows = [{"accountId": key, "scheduledFor": "next_available", "content": "New launch"} for key in ("li", "fb")]
        plan = {"campaignId": str(uuid4()), "posts": rows}
        preview = self.call(PREVIEW, plan)
        self.assertEqual({r["accountId"]: r["melbourneTime"] for r in preview["posts"]}, expected)
        for row in preview["posts"]:
            self.assertIs(row["emergency"], False)
            self.assertEqual(socials._instant(row["scheduledFor"]), socials._instant(row["melbourneTime"]))
        self.assertEqual(len(self.provider.writes), 2)
        self.call(WRITE, dict(self.body, scheduledFor=expected["li"], content="Other publisher"))
        approval = {"confirmed": True, "previewId": preview["previewId"]}
        self.assertTrue(self.rpc(CAMPAIGN, dict(approval, emergency=True))["isError"])
        receipt = self.call(CAMPAIGN, approval)
        self.assertFalse(receipt["confirmed"])
        blocked, scheduled = receipt["outcomes"]
        self.assertEqual(blocked["error"], "day_occupied")
        self.assertEqual(scheduled["post"]["melbourne_time"], expected["fb"])
        self.assertEqual(self.call(CAMPAIGN, approval), receipt)
        self.assertEqual(len(self.provider.writes), 4)

    def test_campaign_never_assumes_an_unavailable_calendar_is_empty(self):
        self.open_socials()
        self.connect(0)
        self.provider.outage = "li"
        account, = self.call(READ, self.window)["accounts"]
        self.assertFalse(account["available"])
        self.assertIsNone(account.get("next_available_slot"))
        for when in ("next_available", instant()):
            row = {"accountId": "li", "scheduledFor": when, "content": "Announcements"}
            preview = self.rpc(PREVIEW, {"campaignId": str(uuid4()), "posts": [row]})
            self.assertEqual(preview["structuredContent"]["error"], "unavailable")
        self.assertFalse(self.provider.writes)

    def test_campaign_emergency_is_previewed_and_approval_cannot_change_it(self):
        self.open_socials()
        self.connect(0)
        self.call(WRITE, self.body)
        row = {"accountId": "li", "scheduledFor": instant(), "content": "Earlier close"}
        plan = {"campaignId": str(uuid4()), "posts": [row]}
        rejected = self.rpc(PREVIEW, plan)
        self.assertEqual(rejected["structuredContent"]["error"], "day_occupied")
        for bad in (dict(row, emergency=True, scheduledFor="next_available"), dict(row, emergency=1),
                    dict(row, emergency="true"), dict(row, emergency=None)):
            self.assertTrue(self.rpc(PREVIEW, dict(plan, posts=[bad]))["isError"])
        row["emergency"] = True
        preview = self.call(PREVIEW, plan)
        self.assertIs(preview["posts"][0]["emergency"], True)
        self.assertIn("emergency", preview["approval"])
        self.assertEqual(len(self.provider.writes), 1)
        approval = {"confirmed": True, "previewId": preview["previewId"]}
        self.assertTrue(self.rpc(CAMPAIGN, dict(approval, emergency=False))["isError"])
        outcome, = self.call(CAMPAIGN, approval)["outcomes"]
        self.assertIs(outcome["post"]["emergency"], True)
        self.assertEqual(len(self.provider.writes), 2)

    def test_campaign_repreview_recognises_its_own_approved_job(self):
        self.open_socials()
        self.connect(0)
        row = {"accountId": "li", "scheduledFor": instant(), "content": "Community update"}
        plan = {"campaignId": str(uuid4()), "posts": [row]}

        def schedule():
            preview = self.call(PREVIEW, plan)
            return self.call(CAMPAIGN, {"confirmed": True, "previewId": preview["previewId"]})

        first = schedule()
        self.assertTrue(first["confirmed"])
        self.assertEqual(schedule(), first)
        self.assertEqual(len(self.provider.writes), 1)

    def test_calendar_pages_and_source_account_restriction(self):
        self.connect(0)
        for index in range(51):
            key = str(uuid4())
            self.call(WRITE, dict(self.body, requestId=key, content=f"Event {index}", emergency=index > 0))
        page = self.call(READ, self.window)
        self.assertEqual(len(page["posts"]), 50)
        self.assertEqual(page["nextOffset"], 50)
        last = self.call(READ, dict(self.window, offset=page["nextOffset"]))
        self.assertIsNone(last["nextOffset"])
        self.assertEqual(len({p["id"] for p in page["posts"] + last["posts"]}), 51)
        self.assertTrue(self.rpc(READ, dict(self.window, offset=False))["isError"])
        # A valid reference issued to the same person via another connection
        # must not let this connection read that private account.
        private = socials.write(self.user, {"account_id": "private", "image_url": JPEG, "content": "Personal",
                                          "request_id": str(uuid4()), "scheduled_for": instant()})
        self.http.reset_mock()
        ref = socials.media_reference(private["post"])
        self.assertTrue(self.rpc(WRITE, dict(self.body, mediaRef=ref))["isError"])
        self.assertTrue(self.rpc(WRITE, dict(self.body, mediaRef=ref + "x"))["isError"])
        self.http.assert_not_called()

    def test_youtube_title_and_external_post_media_isolation(self):
        rows = [dict(ACCOUNTS[1], id="yt", platform="youtube", readonly_post_ids=["job-1"])]
        with patch("community_chat.tests.test_socials_unit.ACCOUNTS", rows), self.settings(SOCIALS_ACCOUNTS=json.dumps(rows)):
            self.connect(0)
            body = dict(self.body, accountId="yt", videoUrl=VIDEO)
            self.assertTrue(self.rpc(WRITE, body)["isError"])
            saved = self.call(WRITE, dict(body, youtubeTitle="My video"))["post"]
            self.assertEqual(saved["youtube_title"], "My video")
            self.assertIn("mediaRef", saved)
            self.provider.posts[saved["id"]]["externalId"] = "external"
            imported, = self.call(READ, self.window)["posts"]
            self.assertEqual(imported["youtube_title"], "My video")
            self.assertNotIn("mediaRef", imported)
            reuse = dict(self.body, accountId="yt", youtubeTitle="Copy", mediaRef=saved["mediaRef"])
            self.assertTrue(self.rpc(WRITE, reuse)["isError"])
            self.assertEqual(len(self.provider.writes), 1)

    def test_live_session_and_selected_identity_rechecked_on_discovery_and_calls(self):
        self.connect(0)
        definitions = self.rpc()["tools"]
        self.assertEqual({d["name"] for d in definitions}, set(LIVE))
        for item in definitions:
            self.assertEqual(item["securitySchemes"], [{"type": "oauth2", "scopes": [SCOPE]}])
            self.assertEqual(item["annotations"]["readOnlyHint"], item["name"] in (READ, PREVIEW))
            self.assertTrue(item["annotations"]["openWorldHint"])
        self.assertTrue(self.rpc(WRITE, dict(self.body, accountId="ig"))["isError"])
        for gate in (self.verified, self.admin):
            gate.return_value = False
            self.assertEqual(self.rpc()["tools"], [])
            self.assertTrue(self.rpc(WRITE, self.body)["isError"])
            gate.return_value = True
        for replacement in (dict(ROWS[0], platform_user_id="new"), dict(ROWS[0], label="Different Page")):
            with self.settings(SOCIALS_ACCOUNTS=json.dumps([replacement])):
                self.assertEqual(self.rpc()["tools"], [])
                self.assertTrue(self.rpc(READ, self.window)["isError"])
        with self.settings(SOCIALS_ENABLED=False):
            self.assertTrue(self.rpc(WRITE, self.body)["isError"])
        self.session.revoked_at = datetime.now(socials.MELBOURNE)
        self.rpc(WRITE, self.body, status=401)
        self.http.assert_not_called()

    def test_other_grants_cannot_use_or_gain_socials(self):
        for extras in ({"resource": config.mcp_url()}, {"privateDraftsOnly": True}, {"scopes": ["article:read"]}):
            data = grant(**{"resource": config.mlai_url(), "scopes": [SCOPE], "social_accounts": ["forged"], **extras})
            principal = oauth.Principal(self.user, data, self.session)
            self.assertFalse({t["name"] for t in registry.catalogue(principal)} & set(LIVE))
            with self.assertRaises((PermissionDenied, ValidationError)):
                registry.call(principal, WRITE, self.body)
        tokens = self.connect(0)
        refreshed = oauth.token_exchange({**self.query, "grant_type": "refresh_token", "scope": SCOPE + " article:publish",
                                         "refresh_token": tokens["refresh_token"]})
        self.access = refreshed["access_token"]
        self.assertEqual(refreshed["scope"], SCOPE)
        self.assertTrue(self.rpc(WRITE, dict(self.body, accountId="private"))["isError"])
        self.http.assert_not_called()

    def test_schedules_and_reads_only_selected_jobs_with_retry_and_media_reuse(self):
        self.connect(0, 1)
        self.provider.lose_reply = True
        payload = dict(self.body, videoUrl=VIDEO)
        first = self.call(WRITE, payload)
        self.assertTrue(first["confirmed"])
        self.assertEqual(first["post"]["status"], "scheduled")
        self.assertEqual(first["post"]["scheduled_for"], instant())
        self.assertEqual(self.call(WRITE, payload), first)
        self.assertTrue(self.rpc(WRITE, dict(payload, content="different"))["isError"])
        self.assertEqual(len(self.provider.writes), 1)
        self.provider.lose_reply = False
        result = self.call(READ, self.window)
        self.assertEqual([row["id"] for row in result["accounts"]], ["li", "ig"])
        self.assertEqual(result["posts"], [first["post"]])
        invite = dict(self.body, accountId="ig", requestId=str(uuid4()), mediaRef=first["post"]["mediaRef"],
                      collaborators=["@guest"])
        self.assertEqual(self.call(WRITE, invite)["post"]["collaborators"], ["guest"])
        self.assertEqual(self.provider.writes[-1][2]["mediaItems"], [{"type": "video", "url": VIDEO}])
        self.provider.posts[first["post"]["id"]]["content"] = "changed"
        self.assertTrue(self.rpc(WRITE, dict(invite, requestId=str(uuid4())))["isError"])
        self.assertTrue(self.rpc(WRITE, dict(invite, mediaRef="private.job-1.forged"))["isError"])
        self.assertEqual(len(self.provider.writes), 2)

    def test_tiktok_requires_separate_approval_and_live_limits(self):
        self.connect(4)
        account_row, = self.call(READ, self.window)["accounts"]
        self.assertEqual(account_row["video_audiences"], ["PUBLIC_TO_EVERYONE"])
        clip = dict(self.body, accountId="tt", videoUrl=VIDEO, ownBrand=True, durationSeconds=39.8,
                    audience="PUBLIC_TO_EVERYONE", tiktokConsent=True)
        for changed in ({"tiktokConsent": 1}, {"ownBrand": None}, {"audience": "invalid"}, {"durationSeconds": 100}):
            self.assertTrue(self.rpc(WRITE, {**clip, **changed})["isError"])
        self.assertFalse(self.provider.writes)
        self.assertEqual(self.call(WRITE, clip)["post"]["media_type"], "video")
        options = self.provider.writes[0][2]["platforms"][0]["platformOptions"]
        self.assertEqual(options["commercialContentType"], "brand_organic")
        self.assertFalse(options["allowComment"] or options["allowStitch"] or options["allowDuet"])

    def test_approval_time_input_and_provider_failures(self):
        self.connect(0)
        for changed in ({"confirmed": 1}, {"confirmed": False}, {"publishNow": True},
                        {"scheduledFor": instant(0)}, {"scheduledFor": instant()[:-1]},
                        {"videoUrl": VIDEO + "?secret=private"}, {"video_url": VIDEO},
                        {"videoUrl": VIDEO, "imageUrl": JPEG}, {"accountId": ["li"]}):
            self.assertTrue(self.rpc(WRITE, {**self.body, **changed})["isError"])
        with patch.object(CommunityChatScopedThrottle, "allow_request", return_value=False), \
                patch.object(CommunityChatScopedThrottle, "wait", return_value=60):
            self.assertEqual(self.rpc(WRITE, self.body)["structuredContent"]["status"], 429)
        self.assertFalse(self.provider.writes)
        self.provider.drop_media = True
        error = self.rpc(WRITE, dict(self.body, videoUrl=VIDEO))
        self.assertTrue(error["isError"])
        self.assertEqual(error["structuredContent"]["error"], "unverified")
        self.provider.outage = "li"
        self.assertFalse(self.call(READ, self.window)["accounts"][0]["available"])

    def test_distinct_owners_facebook_page_and_linkedin_reshare(self):
        self.connect(0, 3, 5, 6)
        for destination, fields in (("li", {"reshareUrl": RESHARE}), ("fb", {"imageUrl": JPEG}),
                                    ("x", {"content": "@guest"}), ("private-x", {"content": "Personal"})):
            post = self.call(WRITE, dict(self.body, accountId=destination, requestId=str(uuid4()), **fields))["post"]
            self.assertEqual(post["account_id"], destination)
        result = self.call(READ, self.window)
        self.assertEqual([a["owner"] for a in result["accounts"]], ["mlai", "mlai", "mlai", "personal"])
        self.assertEqual(len(result["posts"]), 4)
        self.assertEqual(self.provider.writes[1][2]["platforms"][0]["platformOptions"], {"pageId": "13"})

    def file_provider(self):
        from io import BytesIO
        from contextlib import contextmanager
        from community_chat.socials_uploads import _STORAGE
        from community_chat.tests_socials_zernio import response
        from .test_socials_media_bytes import picture, movie

        self.uploads, self.tickets = [], {}
        self.blobs = {"/photo": (picture(), "image/png"), "/video": (movie(), "video/mp4")}
        self.file = {"file_id": "file-photo", "download_url": "https://files.oaiusercontent.com/photo?sig=secret-file"}
        self.clip = {"file_id": "file-video", "download_url": "https://files.oaiusercontent.com/video?sig=secret-file",
                     "mime_type": "video/mp4", "file_name": "original.mp4"}

        @contextmanager
        def get(value):
            raw, mime = self.blobs[urlsplit(value).path]
            with BytesIO(raw) as stream:
                stream.status = 200
                stream.getheader = {"Content-Type": mime, "Content-Length": str(len(raw))}.get
                yield stream

        self.enterContext(patch("startup_updates.mcp.social_files._get", get))

        def send(request, **kwargs):
            path = urlsplit(request.url).path
            if path.endswith("/profile-lookups"):
                self.assertEqual(parse_qs(urlsplit(request.url).query)["url"], ["https://www.linkedin.com/in/guest"])
                return response({"platform": "linkedin", "urn": "urn:li:person:42", "displayName": "Guest",
                                 "type": "person", "mentionFormat": "@[Guest](urn:li:person:42)"})
            if path == "/v2/media/uploads":
                self.assertIn("Idempotency-Key", request.headers)
                n = str(len(self.tickets))
                asset = f"/temp/{n}_" + json.loads(request.body)["filename"]
                self.tickets[n] = {"id": n, "url": "https://media.zernio.com" + asset,
                                   "uploadUrl": _STORAGE + asset + "?signature=secret-put"}
                return response(self.tickets[n])
            if request.method == "PUT":
                self.assertTrue(request.url.startswith(_STORAGE + "/temp/"))
                self.assertNotIn("Authorization", request.headers)
                self.uploads.append((request.headers["Content-Type"], request.body.read()))
                return response(b"")
            if path.endswith("/complete"):
                n = path.split("/")[-2]
                return response({"id": n, "url": self.tickets[n]["url"], "status": "completed"})
            return self.provider.send(request, **kwargs)

        self.http.side_effect = send

    def test_campaign_chatgpt_file_preview_approval_and_queue_readback(self):
        self.open_socials()
        self.connect(0, 1, 2)
        self.file_provider()
        verify(json.dumps(self.rpc()).encode(), "live-socials")
        tags = [{"username": "guest", "x": 0.4, "y": 0.2}]
        plan = {"campaignId": str(uuid4()), "files": [self.file], "posts": [
            {"accountId": "li", "content": "Meet @[https://www.linkedin.com/in/guest]", "fileIndex": 0,
             "firstComment": "Read more https://example.org", "scheduledFor": instant()},
            {"accountId": "ig", "content": "Join us", "userTags": tags, "collaborators": ["@team"],
             "fileIndex": 0, "scheduledFor": instant(3)},
            {"accountId": "private", "content": "My update", "fileIndex": 0, "scheduledFor": instant(2)}]}
        result = self.rpc(PREVIEW, plan)
        self.assertFalse(result["isError"], result["content"][0])
        self.assertEqual([block["type"] for block in result["content"]], ["text", "image"])
        preview = result["structuredContent"]
        self.assertNotIn("secret-file", str(result))
        self.assertEqual(preview["posts"][0]["content"], "Meet @[Guest](urn:li:person:42)")
        self.assertEqual(preview["posts"][2]["owner"], "personal")
        self.assertFalse(self.provider.writes or self.tickets)
        confirm = {"previewId": preview["previewId"], "files": [self.file], "confirmed": True}
        for invalid in (dict(confirm, confirmed=1), dict(confirm, posts=[]), dict(confirm, files=[self.clip])):
            self.assertTrue(self.rpc(CAMPAIGN, invalid)["isError"])
        self.assertFalse(self.tickets)
        self.provider.lose_reply = True
        receipt = self.call(CAMPAIGN, confirm)
        self.assertTrue(receipt["confirmed"], receipt)
        self.assertFalse(receipt["deliveryConfirmed"])
        for secret in ("secret-file", "secret-put", "media.zernio.com"):
            self.assertNotIn(secret, str(receipt))
        self.assertEqual(receipt, self.call(CAMPAIGN, confirm))
        self.assertEqual([mime for mime, _ in self.uploads], ["image/png"] * 3)
        self.assertEqual(len(self.provider.writes), 3)
        posts = {p["account_id"]: p for p in self.call(READ, self.window)["posts"]}
        self.assertEqual(posts["li"]["first_comment"], "Read more https://example.org")
        self.assertEqual(posts["ig"]["user_tags"], tags)
        self.assertEqual(posts["ig"]["collaborators"], ["team"])
        self.assertEqual(posts["private"]["scheduled_for"], instant(2))
        self.provider.posts["job-1"]["platforms"][0]["platformOptions"].pop("firstComment")
        del self.provider.posts["job-2"]
        retry = self.call(CAMPAIGN, confirm)
        self.assertEqual([x["confirmed"] for x in retry["outcomes"]], [False, False, True])
        self.assertEqual(len(self.provider.writes), 3)

    def test_directory_upload_scoped_to_grant_account_and_bytes(self):
        self.open_socials(directory=True)
        self.connect(0, 1)
        self.file_provider()
        request = {"file": self.file, "accountId": "li", "requestId": str(uuid4()), "confirmed": True}
        for bad in (dict(request, confirmed=False), dict(request, accountId="private"),
                    dict(request, file=dict(self.file, mime_type="image/jpeg"))):
            self.assertTrue(self.rpc(UPLOAD, bad)["isError"])
        self.assertFalse(self.tickets)
        receipt = self.call(UPLOAD, request)
        self.assertEqual(receipt, self.call(UPLOAD, request))
        self.assertTrue(self.rpc(UPLOAD, dict(request, file=self.clip))["isError"])
        self.assertEqual(len(self.uploads), 1)
        self.assertNotIn("https://", str(receipt))
        post = dict(self.body, mediaRef=receipt["mediaRef"])
        self.assertTrue(self.rpc(WRITE, dict(post, accountId="ig"))["isError"])
        self.assertTrue(self.call(WRITE, post)["confirmed"])
        self.open_socials(directory=True)
        self.connect(0)
        self.assertTrue(self.rpc(WRITE, post)["isError"])

    def test_campaign_tiktok_explicit_creator_and_youtube_required_video(self):
        rows = ROWS + [dict(ACCOUNTS[1], id="yt", platform="youtube")]
        with override_settings(SOCIALS_ACCOUNTS=json.dumps(rows)), patch("community_chat.tests.test_socials_unit.ACCOUNTS", rows):
            self.open_socials()
            self.connect(4, len(ROWS))
            self.file_provider()
            tt = {"accountId": "tt", "scheduledFor": instant(), "audience": "PUBLIC_TO_EVERYONE",
                  "ownBrand": False, "fileIndex": 0, "content": "Watch now"}
            yt = {"accountId": "yt", "scheduledFor": instant(), "youtubeTitle": "First film",
                  "fileIndex": 0, "content": "a" * 4000}
            plan = {"campaignId": str(uuid4()), "files": [self.clip], "posts": [tt, yt]}
            for wrong in (dict(plan, files=[self.file]), dict(plan, posts=[dict(tt, durationSeconds=1)]),
                          dict(plan, posts=[dict(yt, youtubeTitle="")]), dict(plan, posts=[dict(tt, ownBrand=None)])):
                self.assertTrue(self.rpc(PREVIEW, wrong)["isError"])
            preview = self.call(PREVIEW, plan)
            self.assertEqual(preview["posts"][0]["tiktok"]["durationSeconds"], 4)
            self.assertIn("Music Usage", preview["posts"][0]["tiktok"]["consentRequired"])
            approve = {"confirmed": True, "previewId": preview["previewId"], "files": [self.clip]}
            for ids in ([], ["yt"], ["tt", "tt"]):
                self.assertTrue(self.rpc(CAMPAIGN, dict(approve, tiktokConsents=ids))["isError"])
            self.assertFalse(self.tickets)
            self.provider.video_seconds = 3
            approve["tiktokConsents"] = ["tt"]
            first = self.call(CAMPAIGN, approve)
            self.assertFalse(first["confirmed"])
            self.assertEqual(first["outcomes"][1]["post"]["youtube_title"], "First film")
            self.assertEqual(len(self.uploads), 1)
            self.provider.video_seconds = 60
            self.assertTrue(self.call(CAMPAIGN, approve)["confirmed"])
            self.assertEqual(len(self.provider.writes), 2)
            self.assertEqual(self.provider.writes[1][2]["platforms"][0]["platformOptions"]["privacyLevel"],
                             "PUBLIC_TO_EVERYONE")

    def test_campaign_binding_and_revocation(self):
        self.open_socials()
        tokens = self.connect(0, 1)
        post = {"accountId": "li", "scheduledFor": instant(), "content": "One"}
        plan = {"campaignId": str(uuid4()), "posts": [post]}
        for bad in ([post, post], [dict(post, accountId="private")], [dict(post, fileIndex=False)],
                    [dict(post, firstComment="https://example.org/?sig=private")],
                    [dict(post, content="Hello @[not-a-profile]")], [dict(post, imageUrl=JPEG+"?key=private")],
                    [dict(post, userTags=[{"username": "bob"}])]):
            self.assertTrue(self.rpc(PREVIEW, dict(plan, posts=bad))["isError"])
        first = self.call(PREVIEW, plan)
        second = self.call(PREVIEW, dict(plan, posts=[dict(post, content="Two")]))
        approval = {"confirmed": True, "previewId": first["previewId"]}
        self.assertTrue(self.call(CAMPAIGN, approval)["confirmed"])
        self.assertTrue(self.rpc(CAMPAIGN, dict(approval, previewId=second["previewId"]))["isError"])
        self.open_socials()
        self.connect(0, 1)
        self.assertTrue(self.rpc(CAMPAIGN, approval)["isError"])
        self.access = tokens["access_token"]
        self.admin.return_value = False
        self.assertTrue(self.rpc(CAMPAIGN, approval)["isError"])
        self.assertEqual(len(self.provider.writes), 1)

    def test_old_connection_refresh_cannot_add_upload_access(self):
        self.open_socials()
        intent = cache.get(oauth.key("intent", self.request_id))
        del intent["socialCampaigns"]
        cache.set(oauth.key("intent", self.request_id), intent)
        tokens = self.connect(0)
        self.access = oauth.token_exchange(dict(self.query, grant_type="refresh_token",
                                                refresh_token=tokens["refresh_token"]))["access_token"]
        self.assertEqual([item["name"] for item in self.rpc()["tools"]], [READ, WRITE])
        self.assertTrue(self.rpc(UPLOAD, {})["isError"])
        self.http.assert_not_called()

    def test_tiktok_photo_preview_conversion_description_consent_and_readback(self):
        self.open_socials()
        self.connect(4)
        self.file_provider()
        row = {"accountId": "tt", "scheduledFor": instant(), "content": "Community day",
               "photoDescription": "Meet the makers #community", "fileIndex": 0,
               "ownBrand": True, "audience": "SELF_ONLY"}
        plan = {"campaignId": str(uuid4()), "posts": [row], "files": [self.file]}
        preview = self.call(PREVIEW, plan)
        review, = preview["posts"]
        self.assertEqual(review["media"]["mimeType"], "image/jpeg")
        self.assertEqual(review["tiktok"]["creatorNickname"], "Creative Team")
        self.assertEqual(review["tiktok"]["description"], row["photoDescription"])
        self.assertIn("fallbackMusic", review["tiktok"])
        self.assertEqual(review["tiktok"]["disclosure"], "Promotional content")
        self.assertFalse(self.uploads)
        approval = {"previewId": preview["previewId"], "confirmed": True, "files": [self.file]}
        self.assertTrue(self.rpc(CAMPAIGN, approval)["isError"])
        outcome, = self.call(CAMPAIGN, dict(approval, tiktokConsents=["tt"]))["outcomes"]
        self.assertTrue(outcome["confirmed"])
        self.assertEqual(outcome["post"]["photo_description"], row["photoDescription"])
        self.assertEqual(hashlib.sha256(self.uploads[0][1]).hexdigest(), review["media"]["sha256"])
        opts = self.provider.posts["job-1"]["platforms"][0]["platformOptions"]
        self.assertIs(opts["autoAddMusic"], False)
        self.assertEqual(opts["commercialContentType"], "brand_organic")
        opts["commercialContentType"] = "none"
        retry = self.call(CAMPAIGN, dict(approval, tiktokConsents=["tt"]))
        self.assertEqual(retry["outcomes"][0]["error"], "unverified")
        self.assertEqual(len(self.provider.writes), 1)

    def test_mid_upload_revocation_stops_transfer_and_scheduling(self):
        self.open_socials()
        self.connect(0)
        self.file_provider()
        plan = {"campaignId": str(uuid4()), "posts": [
            {"accountId": "li", "scheduledFor": instant(), "content": "One", "fileIndex": 0}], "files": [self.file]}
        preview = self.call(PREVIEW, plan)
        grant_id = oauth.authenticate_token(self.access).grant["id"]
        send = self.http.side_effect

        def revoke_after_ticket(request, **kwargs):
            reply = send(request, **kwargs)
            if request.url.endswith("/media/uploads"):
                oauth.revoke_grant(grant_id)
            return reply

        self.http.side_effect = revoke_after_ticket
        self.rpc(CAMPAIGN, {"confirmed": True, "previewId": preview["previewId"], "files": [self.file]}, status=401)
        self.assertTrue(self.tickets)
        self.assertFalse(self.uploads or self.provider.writes)

    def test_campaign_full_network_mix_direct_media_and_no_implicit_destinations(self):
        self.open_socials()
        self.connect(0, 1, 3, 5, 6)
        rows = [{"accountId": name, "scheduledFor": instant(), "content": "Hello " + name}
                for name in ("li", "ig", "fb", "x")]
        rows[0].update(videoUrl="https://public.example.org/launch.mov", firstComment="Thanks")
        rows[1].update(videoUrl=VIDEO, userTags=[{"username": "@friend"}])
        rows[2].update(imageUrl="https://public.example.org/launch.png")
        rows[3].update(imageUrl="https://public.example.org/launch.webp", content="Hello @friend")
        body = {"campaignId": str(uuid4()), "posts": rows}
        for invalid in (dict(rows[1], userTags=[{"username": "guest", "x": 0.5, "y": 0.5}]),
                        dict(rows[1], userTags=[{"username": "mlai"}]),
                        dict(rows[1], userTags=[{"username": "guest"}, {"username": "@Guest"}]),
                        dict(rows[3], firstComment="No"),
                        dict(rows[2], imageUrl="https://files.oaiusercontent.com/sensitive.png")):
            self.assertTrue(self.rpc(PREVIEW, dict(body, posts=[invalid]))["isError"])
        preview = self.call(PREVIEW, body)
        self.assertFalse(self.provider.writes)
        self.assertNotIn("public.example.org/", str(preview))
        approval = {"confirmed": True, "previewId": preview["previewId"]}
        self.provider.outage = "fb"
        first = self.call(CAMPAIGN, approval)
        self.assertEqual([x["confirmed"] for x in first["outcomes"]], [True, True, False, True])
        self.provider.outage = ""
        result = self.call(CAMPAIGN, approval)
        self.assertTrue(result["confirmed"])
        self.assertEqual(len(self.provider.writes), 4)
        self.assertEqual({p["account_id"] for p in self.call(READ, self.window)["posts"]}, {"li", "ig", "fb", "x"})
        cache.delete("social-preview:" + preview["previewId"])
        self.assertTrue(self.rpc(CAMPAIGN, approval)["isError"])
