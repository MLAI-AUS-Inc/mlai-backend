"""Exercise Socials from authenticated consent through MCP and an offline provider."""
import base64
import hashlib
import json
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import requests
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import admin_access, socials
from community_chat.startups import agent_connections
from community_chat.throttles import CommunityChatScopedThrottle
from roo import permissions
from startup_updates.mcp import config, oauth, private_drafts, registry, views
from .test_pulse_own_ai import ACCEPT, UNIFIED, account
from .test_socials_unit import ACCOUNTS, EDITOR, JPEG, RESHARE, SAM, VIDEO, VIEWER, MockProvider, instant
from .test_startup_mcp import grant

ROWS = ACCOUNTS + [
    dict(ACCOUNTS[1], id="fb", platform="facebook", platform_user_id="123:page:13"),
    dict(ACCOUNTS[1], id="tt", platform="tiktok"),
    dict(ACCOUNTS[1], id="x", platform="twitter"),
    dict(ACCOUNTS[2], id="private-x", platform="twitter"),
    dict(ACCOUNTS[2], id="member", platform="linkedin"),
]
SCOPE = "socials:schedule"
READ, WRITE = "get_social_calendar", "schedule_social_post"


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

    def open_socials(self, client_name="ChatGPT", callback="https://chatgpt.com/connector/oauth/test", scope=SCOPE):
        client = oauth.register_client({"client_name": client_name, "redirect_uris": [callback]})
        self.query.update(client_id=client["client_id"], redirect_uri=callback, resource=config.socials_url())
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

    def test_openai_socials_uses_separate_consent_and_only_two_tools(self):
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
                # The submitted directory app and clients omitting the resource stay private.
                for resource in (config.mlai_url(), None):
                    original = oauth.create_intent(dict(self.query, resource=resource, scope=""))
                    self.assertTrue(original["privateDraftsOnly"])
                    self.assertEqual(set(original["scopes"]), private_drafts.SCOPES)
                self.connect(0)
                tools = self.rpc()["tools"]
                self.assertEqual([t["name"] for t in tools], [READ, WRITE])
                for item in tools:
                    self.assertEqual(item["_meta"]["securitySchemes"], [{"type": "oauth2", "scopes": [SCOPE]}])
                    self.assertEqual(item["annotations"]["destructiveHint"], item["name"] == WRITE)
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
                receipt = self.call(WRITE, dict(self.body, requestId=str(uuid4()), videoUrl=VIDEO))
                self.assertTrue(receipt["confirmed"])
                self.assertEqual(receipt["account"]["id"], "li")
                posts = self.call(READ, self.window)["posts"]
                self.assertIn(receipt["post"]["id"], [p["id"] for p in posts])

    def test_socials_code_cannot_be_redeemed_for_the_directory_or_valley(self):
        screen = self.open_socials()
        for target, scope in ((config.mlai_url(), SCOPE), (config.socials_url(), "article:publish")):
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
        self.assertEqual([tool["name"] for tool in self.rpc()["tools"]], [READ, WRITE])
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
        self.assertEqual(len(self.rpc()["tools"]), 2)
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
            self.assertEqual({tool["name"] for tool in self.rpc()["tools"]}, {READ, WRITE})

    def test_calendar_pages_and_source_account_restriction(self):
        self.connect(0)
        for index in range(51):
            key = str(uuid4())
            self.call(WRITE, dict(self.body, requestId=key, content=f"Event {index}"))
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
        self.assertEqual({d["name"] for d in definitions}, {READ, WRITE})
        for item in definitions:
            self.assertEqual(item["securitySchemes"], [{"type": "oauth2", "scopes": [SCOPE]}])
            self.assertEqual(item["annotations"]["readOnlyHint"], item["name"] == READ)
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
            self.assertFalse({t["name"] for t in registry.catalogue(principal)} & {READ, WRITE})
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
