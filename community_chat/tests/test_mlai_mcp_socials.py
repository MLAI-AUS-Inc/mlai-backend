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
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import admin_access, socials
from community_chat.startups import agent_connections
from community_chat.throttles import CommunityChatScopedThrottle
from roo import permissions
from startup_updates.mcp import config, oauth, registry, views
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

    def rpc(self, name=None, args=None, status=200):
        data = {"id": 1, "jsonrpc": "2.0", "method": "tools/call" if name else "tools/list",
                "params": {"name": name, "arguments": args} if name else {}}
        request = self.factory.post("/mcp/mlai", data, format="json", HTTP_ACCEPT=ACCEPT,
                                    HTTP_AUTHORIZATION=f"Bearer {self.access}")
        response = views.MlaiMcpView.as_view(throttle_classes=())(request)
        self.assertEqual(response.status_code, status, response.content)
        for secret in (VIDEO, JPEG, "fake-team", "fake-personal", "externalId", "revision", "api_key"):
            self.assertNotIn(secret, response.content.decode())
        return json.loads(response.content).get("result")

    def call(self, name, args):
        result = self.rpc(name, args)
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    def test_consent_requires_live_role_verified_device_and_publishable_choices(self):
        self.user.community_chat_profile_id = EDITOR
        screen = self.consent().data
        self.assertEqual([a["name"] for a in screen["socialAccounts"]], ["MLAI · LinkedIn · MLAI Page"])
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
        blocked = self.consent().data
        self.assertEqual(blocked["scopes"], [])
        self.assertEqual(blocked["eligibility"]["code"], "socials_unavailable")
        self.assertEqual(self.consent([choice]).status_code, 400)
        self.http.assert_not_called()

    def test_active_linked_committee_role_still_needs_a_publisher_grant(self):
        self.admin.side_effect = permissions.is_mlai_admin_user
        self.user.community_chat_profile_id = EDITOR
        with patch.object(permissions.PointsAdmin.objects, "filter") as appointments:
            role = appointments.return_value.order_by.return_value.values_list.return_value.first
            role.return_value = "committee"
            self.connect(0)
            self.assertEqual(self.call(WRITE, self.body)["account"]["owner"], "mlai")
            appointments.assert_called_with(user=self.user, is_active=True, role__in=("admin", "committee"))
            role.return_value = None
            self.assertTrue(self.rpc(WRITE, self.body)["isError"])
            self.assertEqual(len(self.provider.writes), 1)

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
        for replacement in (dict(ROWS[0], platform_user_id="new"), dict(ROWS[0], publishers=[])):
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
