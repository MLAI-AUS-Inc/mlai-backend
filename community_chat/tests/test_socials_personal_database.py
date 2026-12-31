"""Committee membership and identity isolation with real rows and a synthetic scheduler."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import socials, socials_personal
from community_chat.socials_models import PersonalSocialAccount, PersonalSocialProfile
from community_chat.tests.test_socials_unit import ACCOUNTS, JPEG, ROOT, SAM, VIDEO, MockProvider, instant
from community_chat.tests_socials_zernio import page, response
from community_chat.throttles import CommunityChatScopedThrottle
from core.models import User
from roo.models import PointsAdmin
from startup_updates.mcp import config, socials as mcp

LOGIN = "https://zernio.com/connect/welcome?ticket=synthetic-private-ticket"
CONNECT = "personal/connect/"
FINISH = "personal/complete/"


@override_settings(SOCIALS_ENABLED=True, SOCIALS_ACCOUNTS=json.dumps(ACCOUNTS),
                   SOCIALS_ZERNIO_KEYS='{"team":"fake-team","personal":"fake-personal"}',
                   SOCIALS_PERSONAL_ZERNIO_KEY="fake-dedicated")
class PersonalSocialsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.sam, self.member, self.new = User.objects.bulk_create([
            User(email="sam@example.test", community_chat_profile_id=SAM),
            User(email="member@example.test"), User(email="new@example.test"),
        ])
        PointsAdmin.objects.bulk_create([
            PointsAdmin(user=self.sam, role="admin", slack_user_id="USAM"),
            PointsAdmin(user=self.member, role="committee", slack_user_id="UMEMBER"),
        ])
        self.verified = self.enterContext(patch("community_chat.admin_access.has_verified_installation", return_value=True))
        self.enterContext(patch.object(CommunityChatScopedThrottle, "allow_request", return_value=True))
        self.queue = MockProvider()
        self.http = self.enterContext(patch.object(requests.adapters.HTTPAdapter, "send", side_effect=self.send))
        self.rows = list(ACCOUNTS)
        self.enterContext(patch("community_chat.tests.test_socials_unit.ACCOUNTS", self.rows))
        self.profiles, self.attempts, self.details = {}, {}, {}
        self.health_override = {}
        self.account_override = {}
        self.url = LOGIN
        self.default = {"kind": "member", "id": "personal", "isDefault": True}
        self.day = timezone.now().astimezone(socials.MELBOURNE).date()
        self.data = {"account_id": "li", "request_id": str(uuid4()), "content": "Test", "scheduled_for": instant()}

    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        self.assertEqual(url.hostname, "api.zernio.com")
        path = url.path.removeprefix("/v2/")
        body = json.loads(request.body or "{}")
        if path == "profiles":
            self.assertEqual(request.headers["Idempotency-Key"], body["externalId"])
            self.assertNotIn("@", str(body))
            item = {**body, "id": f"p{len(self.profiles)}"}
            self.profiles[item["id"]] = item
            return response(item, 201)
        if path == "accounts":
            self.assertEqual(parse_qs(url.query)["includeOverLimit"], ["true"])
            self.assertIn(parse_qs(url.query)["profileId"][0], self.profiles)
            return page([])
        if path == "connections":
            self.assertEqual(request.headers["Authorization"], "Bearer fake-dedicated")
            self.assertEqual(body["scopes"], ["posting"])
            self.assertTrue(body["welcome"] and body["singleSelection"] and body["hostedSelection"])
            self.assertNotIn("redirectUrl", body)
            if body["platform"] == "instagram":
                self.assertEqual(body["loginMethod"], "instagram_login")
                self.assertTrue(body["forceReauth"])
            cid = f"c{len(self.attempts)}"
            item = {"id": cid, "platform": body["platform"], "profileId": body["profileId"],
                    "status": "awaiting_authorization", "error": None, "accountIds": []}
            self.attempts[cid] = item
            return response({**item, "authUrl": self.url}, 201)
        if path.startswith("connections/"):
            return response(self.attempts[path.split("/")[1]])
        if path.startswith("accounts/") and path.split("/")[1] in self.details:
            self.assertEqual(request.headers["Authorization"], "Bearer fake-dedicated")
            if path.endswith("/publishing-limits"):
                return response({"platform": "tiktok", "canPostMore": True, "creator": {"nickname": "Test Creator"},
                                 "privacyLevels": [{"value": "SELF_ONLY"}],
                                 "postingLimits": {"maxVideoDurationSec": 45}})
            if path.endswith("/health"):
                return response({**self.details[path.split("/")[1]], "needsReconnect": False, "canPost": True,
                                 "scopeAreas": {"posting": "granted"}, **self.health_override})
            if path.endswith("/destinations"):
                return page([self.default])
            return response({**self.details[path.split("/")[1]], **self.account_override})
        return self.queue.send(request, **kwargs)

    def approve(self, cid="c0", actor="personal-actor"):
        attempt = self.attempts[cid]
        ident = "a" + cid
        self.details[ident] = {
            "id": ident, "profileId": attempt["profileId"], "platform": attempt["platform"],
            "username": "@member", "platformUserId": actor, "status": "connected", "isActive": True,
            "isEnabled": True, "needsReconnection": False, "platformStatus": "active",
            "requestedScopeAreas": ["posting"],
        }
        self.rows.append({"id": ident, "profile_id": attempt["profileId"]})
        attempt.update(status="connected", accountIds=[ident])
        return ident

    def call(self, user, route="", data=None, status=200):
        path = ROOT + route
        factory = APIRequestFactory()
        request = (factory.get(path, {"start": self.day.isoformat(), "end": (self.day + timedelta(days=7)).isoformat(),
                                      "include_x": "1", "include_youtube": "1"}) if data is None
                   else factory.post(path, data, format="json"))
        force_authenticate(request, user=user)
        match = resolve(path)
        reply = match.func(request, **match.kwargs)
        self.assertEqual(reply.status_code, status, reply.data)
        self.assertEqual(reply["Cache-Control"], "no-store")
        for private in ("fake-dedicated", "fake-personal", "platformUserId", "profileId", "connection_id"):
            self.assertNotIn(private, str(reply.data))
        if route != CONNECT:
            self.assertNotIn(LOGIN, str(reply.data))
        return reply.data

    def start(self, user, platform="instagram", status=200):
        return self.call(user, CONNECT, {"platform": platform, "confirm_cost": True}, status)

    def finish(self, user, platform="instagram", status=200):
        return self.call(user, FINISH, {"platform": platform}, status)

    def sections(self, user):
        path = "/api/v1/community-chat/admin/access/"
        request = APIRequestFactory().get(path)
        force_authenticate(request, user=user)
        return resolve(path).func(request).data["sections"]

    def test_section_discovery_follows_current_role_even_before_onboarding(self):
        with self.settings(SOCIALS_ACCOUNTS="[]"):
            self.assertNotIn("socials", self.sections(self.new))
            appointment = PointsAdmin.objects.create(user=self.new, role="committee", slack_user_id="UNEW")
            self.assertIn("socials", self.sections(self.new))
            appointment.role = "admin"
            appointment.save()
            self.assertIn("socials", self.sections(self.new))
            appointment.role = "partner"
            appointment.save()
            self.assertNotIn("socials", self.sections(self.new))
            with self.settings(SOCIALS_ENABLED=False):
                self.assertNotIn("socials", self.sections(self.member))
            self.verified.return_value = False
            self.assertNotIn("socials", self.sections(self.sam))
            self.http.assert_not_called()

    def test_roster_join_change_and_removal_including_open_ai_selection(self):
        self.call(self.new, status=403)
        self.start(self.new, status=403)
        appointment = PointsAdmin.objects.create(user=self.new, role="partner", slack_user_id="UNEW")
        for role in ["portfolio_lead", "partner"]:
            appointment.role = role
            appointment.save()
            self.call(self.new, status=403)
        self.http.assert_not_called()
        appointment.role = "committee"
        appointment.save()
        session = SimpleNamespace(user_id=self.new.pk, installation_id=uuid4(), public_key="device")
        options = mcp.consent_accounts(self.new, session)
        self.assertEqual(len(options), 2)
        self.assertTrue(all(option["name"].startswith("MLAI · ") for option in options))
        self.assertEqual([a["id"] for a in self.call(self.new)["accounts"]], ["li", "ig"])
        shared = self.call(self.new, "posts/", self.data)["post"]
        self.assertIn(shared, self.call(self.member)["posts"])
        self.start(self.new)
        self.approve()
        appointment.is_active = False
        appointment.save()
        self.http.reset_mock()
        self.assertEqual(mcp.consent_accounts(self.new, session), [])
        self.call(self.new, status=403)
        self.call(self.new, "posts/", self.data, 403)
        self.call(self.new, shared["id"] + "/cancel/", {"account_id": "li", "revision": shared["revision"]}, 403)
        self.finish(self.new, status=403)
        self.assertFalse(PersonalSocialAccount.objects.filter(verified_at__isnull=False).exists())
        self.assertEqual(len(self.queue.posts), 1)
        self.http.assert_not_called()

    def test_member_adds_own_account_and_only_owner_can_see_publish_move_or_cancel_it(self):
        self.assertEqual(self.start(self.member), {"auth_url": LOGIN})
        self.assertEqual(self.finish(self.member), {"status": "pending"})
        pending = {"platform": "instagram", "status": "pending"}
        self.assertIn(pending, self.call(self.member)["personal_connections"])
        self.assertNotIn(pending, self.call(self.sam)["personal_connections"])
        self.finish(self.sam, status=409)
        ident = self.approve()
        self.assertEqual(self.finish(self.member), {"status": "connected"})
        self.assertEqual(self.finish(self.member), {"status": "connected"})
        result = self.call(self.member)
        self.assertEqual([a["id"] for a in result["accounts"]], ["li", "ig", ident])
        self.assertEqual(result["accounts"][-1]["owner"], "personal")
        self.assertFalse(any(o["platform"] == "instagram" for o in result["personal_connections"]))
        body = dict(self.data, account_id=ident, image_url=JPEG)
        private = self.call(self.member, "posts/", body)["post"]
        self.assertEqual(self.call(self.sam)["posts"], [])
        self.assertNotIn(ident, [a["id"] for a in self.call(self.sam)["accounts"]])
        self.call(self.sam, "posts/", body, 403)
        self.call(self.member, "posts/", dict(body, account_id="private"), 403)
        change = {"account_id": ident, "revision": private["revision"]}
        self.call(self.sam, private["id"] + "/move/", dict(change, scheduled_for=instant(5)), 403)
        self.call(self.sam, private["id"] + "/cancel/", change, 403)
        self.call(self.sam, "uploads/", {"account_id": ident, "size_bytes": 1, "request_id": str(uuid4())}, 403)
        self.assertEqual(len(self.queue.writes), 1)
        self.assertTrue(self.call(self.member, private["id"] + "/cancel/", change)["confirmed"])
        self.start(self.member, "twitter")
        self.assertEqual(len(self.profiles), 1)
        self.assertFalse(self.call(self.member)["posts"])

    @override_settings(VALLEY_MCP_PUBLIC_BASE_URL="https://api.example.test")
    def test_directory_shared_and_personal_publishing_follow_owner_and_active_appointment(self):
        self.start(self.member)
        personal = self.approve()
        self.assertEqual(self.finish(self.member), {"status": "connected"})

        def principal(user):
            session = SimpleNamespace(pk=uuid4(), user_id=user.pk, installation_id=uuid4(), public_key="test")
            grant = {"id": str(uuid4()), "resource": config.mlai_url(), "scopes": [config.SOCIALS_SCOPE],
                     "privateDraftsOnly": True, "directorySocials": True, "session_id": str(session.pk)}
            return SimpleNamespace(user=user, session=session, grant=grant)

        member, admin, other = map(principal, (self.member, self.sam, self.new))
        # The OAuth sessions here are synthetic. Recheck real roster and ownership
        # rows against the exact actor returned by the second grant lookup.
        principals = {actor.grant["id"]: actor for actor in (member, admin)}
        def lookup(grant_id, *, scope):
            self.assertEqual(scope, config.SOCIALS_SCOPE)
            return principals[grant_id]

        self.enterContext(patch.object(mcp.oauth, "valid_grant", side_effect=lookup))
        for actor in (member, admin):
            choices = mcp.consent_accounts(actor.user, actor.session, directory=True)
            self.assertEqual([c["owner"] for c in choices], ["mlai", "mlai", "personal"])
            self.assertIs(choices[-1]["isOwn"], True)
            actor.grant["social_accounts"] = mcp.validate_selection(
                actor.user, actor.session, [c["id"] for c in choices])
        self.assertEqual(set(mcp.authorised_accounts(member)), {"li", "ig", personal})
        self.assertEqual(set(mcp.authorised_accounts(admin)), {"li", "ig", "private"})
        with self.assertRaises(ValidationError):
            mcp.validate_selection(admin.user, admin.session, member.grant["social_accounts"][-1:])
        self.assertEqual(mcp.consent_accounts(other.user, other.session, directory=True), [])
        body = {"accountId": personal, "imageUrl": JPEG, "confirmed": True, "scheduledFor": instant(),
                "content": "Member video club", "requestId": str(uuid4())}
        self.http.reset_mock()
        with self.assertRaises(PermissionDenied):
            mcp.call_tool(admin, "schedule_social_post", body)
        self.http.assert_not_called()
        self.assertTrue(mcp.call_tool(member, "schedule_social_post", body)["confirmed"])
        shared = dict(body, accountId="li", requestId=str(uuid4()))
        self.assertTrue(mcp.call_tool(admin, "schedule_social_post", shared)["confirmed"])
        self.http.reset_mock()
        PointsAdmin.objects.filter(user=self.member).update(is_active=False)
        self.assertEqual(mcp.authorised_accounts(member), {})
        for attempt in (body, shared):
            with self.assertRaises(PermissionDenied):
                mcp.call_tool(member, "schedule_social_post", dict(attempt, requestId=str(uuid4())))
        self.http.assert_not_called()
        self.assertEqual(len(self.queue.writes), 2)

    def test_ownership_and_permission_fields_cannot_be_injected(self):
        for data in ({"platform": "linkedin"}, {"platform": "facebook", "confirm_cost": True},
                     {"platform": "twitter", "confirm_cost": 1}, {"platform": "youtube", "confirm_cost": False}):
            self.call(self.member, CONNECT, data, 400)
        for key in ("owner", "profile_id", "connection_id", "account_id", "scopes", "redirectUrl"):
            self.call(self.member, CONNECT, {"platform": "linkedin", "confirm_cost": True, key: "mlai"}, 400)
            self.call(self.member, FINISH, {"platform": "linkedin", key: "private"}, 400)
        self.verified.return_value = False
        self.start(self.member, status=403)
        self.finish(self.member, status=403)
        self.http.assert_not_called()
        self.assertFalse(PersonalSocialProfile.objects.exists())

    def test_empty_calendar_and_expired_attempt_can_be_recovered(self):
        with self.settings(SOCIALS_ACCOUNTS="[]"):
            data = self.call(self.member)
            self.assertEqual(data["accounts"], [])
            self.assertEqual(len(data["personal_connections"]), 5)
            self.start(self.member)
            self.attempts["c0"].update(status="failed", error={"message": "private"})
            self.assertEqual(self.finish(self.member), {"status": "expired"})
            self.assertFalse(PersonalSocialAccount.objects.exists())
            self.assertEqual(self.call(self.member)["personal_connections"], data["personal_connections"])

    def test_linkedin_organization_wrong_profile_extra_accounts_or_full_scopes_rejected(self):
        self.start(self.member, "linkedin")
        ident = self.approve()
        attempt = self.attempts["c0"]
        for extra in ({"profileId": "team"}, {"platform": "twitter"}, {"accountIds": ["private"]},
                      {"accountIds": [ident, "li"]}):
            with patch.dict(attempt, extra):
                self.finish(self.member, "linkedin", 409)
        for extra in ({"requestedScopeAreas": None}, {"requestedScopeAreas": ["posting", "ads"]},
                      {"profileId": "other"}, {"needsReconnection": True}):
            with patch.dict(self.account_override, extra):
                self.finish(self.member, "linkedin", 503)
        for extra in ({"scopeAreas": {"posting": "missing"}}, {"canPost": False}, {"profileId": "team"}):
            with patch.dict(self.health_override, extra):
                self.finish(self.member, "linkedin", 503)
        with patch.dict(self.default, kind="organization", urn="urn:li:organization:12"):
            self.finish(self.member, "linkedin", 503)
        self.assertNotIn(ident, socials.destinations_for(self.member))
        self.finish(self.member, "linkedin")
        with patch.dict(self.account_override, platformUserId="switched"):
            self.call(self.member, "posts/", dict(self.data, account_id=ident), 503)
            self.assertFalse(self.call(self.member)["accounts"][-1]["available"])
        self.assertFalse(self.queue.writes)

    def test_existing_personal_and_shared_identities_cannot_be_claimed_under_an_alias(self):
        self.start(self.member)
        ident = self.approve()
        for actor in ("14", "13"):
            with patch.dict(self.account_override, platformUserId=actor):
                self.finish(self.member, status=409)
        self.assertNotIn(ident, socials.destinations_for(self.member))

    def test_all_personal_networks_require_fresh_ai_consent_and_current_membership(self):
        session = SimpleNamespace(user_id=self.member.pk, installation_id=uuid4(), public_key="device")
        original = [opt["id"] for opt in mcp.consent_accounts(self.member, session)]
        for i, network in enumerate(socials_personal.NETWORKS):
            self.start(self.member, network)
            ident = self.approve(f"c{i}")
            self.assertEqual(self.finish(self.member, network), {"status": "connected"})
            self.assertNotIn(ident, socials.destinations_for(self.sam))
            self.assertNotIn(ident, [item["id"] for item in socials.calendar(
                self.member, self.day.isoformat(), (self.day + timedelta(days=7)).isoformat(),
                include_youtube=True, include_x=True, selection=original)["accounts"]])
            payload = dict(self.data, account_id=ident, video_url=VIDEO, request_id=str(uuid4()))
            if network == "tiktok":
                self.call(self.member, "posts/", payload, 400)
                payload.update(consent=True, own_brand=False, duration_seconds=26, audience="SELF_ONLY")
            elif network == "youtube":
                payload.update(youtube_title="My video")
            with self.assertRaises(socials.AdminError):
                socials.write(self.member, payload, selection=original)
            options = mcp.consent_accounts(self.member, session)
            selection = mcp.validate_selection(self.member, session, [options[-1]["id"]])
            self.assertTrue(socials.write(self.member, payload, selection=selection)["confirmed"])
        self.assertEqual(len(self.queue.writes), 5)
        self.assertEqual(self.call(self.sam)["posts"], [])
        self.assertNotIn("personal_connections", self.call(self.member))
        PointsAdmin.objects.filter(user=self.member).update(role="partner")
        self.assertFalse(mcp.consent_accounts(self.member, session))
        self.call(self.member, status=403)
        self.call(self.member, "posts/", payload, 403)
        self.assertEqual(len(self.queue.writes), 5)

    def test_different_private_profiles_cannot_claim_the_same_actor(self):
        self.start(self.member, "twitter")
        self.approve()
        self.finish(self.member, "twitter")
        self.start(self.sam, "twitter")
        self.approve("c1")
        self.finish(self.sam, "twitter", 409)
        self.assertEqual(len(self.profiles), 2)
        self.assertNotIn("ac1", socials.destinations_for(self.sam))
        self.assertNotIn("ac0", socials.destinations_for(self.sam))

    def test_feature_key_and_welcome_url_fail_closed(self):
        for key in ("", "fake-team", "fake-personal"):
            with self.settings(SOCIALS_PERSONAL_ZERNIO_KEY=key):
                self.start(self.member, status=403)
                self.assertNotIn("personal_connections", self.call(self.member))
        self.url = "https://zernio.com.attacker.test/connect/welcome?ticket=test"
        self.start(self.member, status=503)
        self.assertFalse(PersonalSocialAccount.objects.exists())

    def test_role_removed_during_provider_lookup_prevents_create_and_edit(self):
        post = self.call(self.member, "posts/", self.data)["post"]

        def revoke(*args):
            PointsAdmin.objects.filter(user=self.member).update(is_active=False)
            return []

        client = socials_personal.ZernioClient
        with patch.object(client, "find_posts", side_effect=revoke):
            self.call(self.member, "posts/", dict(self.data, request_id=str(uuid4())), 403)
        PointsAdmin.objects.filter(user=self.member).update(is_active=True)

        def get_post(post_id):
            revoke()
            return self.queue.posts[post_id]

        with patch.object(client, "get_post", side_effect=get_post):
            self.call(self.member, post["id"] + "/cancel/", {"account_id": "li", "revision": post["revision"]}, 403)
        self.assertEqual(len(self.queue.writes), 1)
        self.assertIn(post["id"], self.queue.posts)

    def test_loss_of_membership_while_checking_oauth_does_not_bind_an_account(self):
        self.start(self.member)
        self.approve()
        with patch.object(socials_personal, "require_mlai_admin", side_effect=[None, socials.AdminError()]):
            self.finish(self.member, status=403)
        self.assertFalse(PersonalSocialAccount.objects.filter(verified_at__isnull=False).exists())

    def test_private_identity_cannot_be_reconfigured_as_shared_during_key_rotation(self):
        self.start(self.member)
        ident = self.approve()
        self.finish(self.member)
        for change in ({"id": ident}, {"profile_id": "p0"}, {"platform_user_id": "personal-actor"}):
            with self.settings(SOCIALS_PERSONAL_ZERNIO_KEY="",
                               SOCIALS_ZERNIO_KEYS='{"team":"fake-team","p0":"alias"}',
                               SOCIALS_ACCOUNTS=json.dumps([dict(ACCOUNTS[1], **change)])):
                self.call(self.sam, status=403)

    def test_stale_connection_requires_both_expiry_and_an_empty_slot(self):
        self.start(self.member)
        client = socials_personal.ZernioClient
        with patch.object(client, "get_connection", side_effect=socials_personal.ZernioError("not_found")):
            self.finish(self.member, status=503)
            PersonalSocialAccount.objects.update(created_at=timezone.now() - timedelta(hours=4))
            with patch.object(client, "has_account", return_value=True):
                self.finish(self.member, status=503)
            self.assertEqual(self.finish(self.member), {"status": "expired"})
        self.assertFalse(PersonalSocialAccount.objects.exists())
