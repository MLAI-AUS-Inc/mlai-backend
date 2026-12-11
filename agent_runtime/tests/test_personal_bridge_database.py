"""Private agent enrollment and chat through the real owner API with synthetic upstream transports."""
import hashlib
import json
from unittest.mock import patch
from uuid import uuid4

from coincurve import PrivateKey
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from agent_runtime import native_crypto, native_installations, native_sources
from agent_runtime.models import AgentEnrollment, AgentInstallation
from agent_runtime.tests.test_native_database import AUDIENCE, CHANNEL, COMMUNITY
from community_chat.models import CommunityChatDevice


@override_settings(AGENT_RUNTIME_RESOURCE=AUDIENCE, AGENT_RUNTIME_NATIVE_COMMUNITIES={
    COMMUNITY: {"relay_url": "https://chat.example", "channel_ids": [CHANNEL]}})
class PersonalBridgeDatabaseTests(TestCase):
    def setUp(self):
        self.owner_key = PrivateKey()
        self.owner = get_user_model().objects.create(email="bridge-owner@example.test", is_active=True)
        self.device = CommunityChatDevice.objects.create(
            user=self.owner, public_key=native_crypto.public_key(self.owner_key), status="verified", verified_at=timezone.now())
        self.membership = True

    def private_owner_api(self, member, key):
        from django.urls import resolve
        from rest_framework.test import APIRequestFactory, force_authenticate
        factory = APIRequestFactory()

        def call(method, path, data=None, *, user=None, status=200):
            url = "/api/v1/agent-runtime/" + path
            request = getattr(factory, method)(url, data, format="json", HTTP_X_MLAI_PUBLIC_KEY=key)
            force_authenticate(request, user=user or member)
            match = resolve(url.split("?")[0])
            response = match.func(request, **match.kwargs)
            self.assertEqual(response.status_code, status, response.data)
            return response.data

        return call

    def private_relay_fixture(self, keys, *, allow_mentions=False):
        channels = {}

        def relay(_config, path, payload, **options):
            if path == "/events":
                return {"accepted": True, "event_id": payload["id"]}
            directive = payload[0]["native_agent"]
            self.assertIn(directive["owner_pubkey"], keys)
            if directive["operation"] == "channels":
                return {"channels": [{"id": CHANNEL, "name": "registration"}] if self.membership else []}
            if directive["operation"] == "mentions" and allow_mentions:
                return {"cursor": {"epoch": str(uuid4()), "sequence": 0}}
            self.assertEqual((directive["operation"], directive["participants"]), ("open_dm", []))
            return {"channel_id": channels.setdefault(directive["installation_id"], str(uuid4()))}

        self.enterContext(patch.object(native_sources, "_request", side_effect=relay))
        return channels

    def prove_private_installation(self, call, key, auth):
        enrollment = call("post", "enrollments/", auth, status=201)
        original = call("post", "enrollments/", auth, status=201)
        self.assertEqual(original["installation_id"], enrollment["installation_id"])
        db_enrollment = AgentEnrollment.objects.get(pk=enrollment["enrollment_id"])
        challenge = enrollment["challenge"]
        event = native_crypto.sign_event(key, kind=challenge["kind"], created_at=challenge["created_at"],
                                         tags=challenge["tags"], content=challenge["content"])
        digest = hashlib.sha256(
            f"nostr:agent-auth:{enrollment['bot_public_key']}:{enrollment['auth_conditions']}".encode()).digest()
        tag = json.dumps(["auth", native_crypto.public_key(key), enrollment["auth_conditions"], key.sign_schnorr(digest).hex()])
        result = call("post", f"enrollments/{db_enrollment.pk}/confirm/", {"event": event, "auth_tag": tag})
        installation = AgentInstallation.objects.get(pk=result["installation_id"])
        self.assertEqual(native_installations.provision_native_installations(app_id=auth["app_id"]), 1)
        return installation

    def test_personal_provider_private_dm_from_signed_enrollment(self):
        """Use the real owner API and ORM for every step; only upstream transports are simulated."""
        from agent_runtime import bridge_signin, dot_matrix, native_providers
        from agent_runtime.tests.test_bridge_signin import PILOT_BRIDGES, SETTINGS, PersonalBridge

        guest = get_user_model().objects.create(email=f"guest-{uuid4().hex}@example.test", is_active=True)
        adapters = {key: {**value, "users": [str(self.owner.pk)]} for key, value in PILOT_BRIDGES.items()}
        self.enterContext(override_settings(**SETTINGS, AGENT_RUNTIME_BRIDGES=adapters,
            AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS=tuple(adapters), AGENT_RUNTIME_NATIVE_PERSONAL_LIMIT=3,
            AGENT_RUNTIME_OAUTH_CLIENTS={}, AGENT_RUNTIME_DOT_SETUP_URL="",
            AGENT_RUNTIME_PERSONAL_CONTEXT_ENABLED=False))
        bridge_signin.cache.clear()

        call = self.private_owner_api(self.owner, self.device.public_key)
        channels = self.private_relay_fixture({self.device.public_key})
        apps = {app["id"]: app for app in call("get", "apps/", {"relay_url": "https://chat.example"})["apps"]}
        self.assertNotEqual(apps["openai-dot"]["status"], "available")
        for app_id, product in native_providers.PRIVATE_AGENTS.items():
            with self.subTest(provider=app_id):
                self.assertEqual(apps[app_id]["registration_consent_version"], product.consent_version)
                auth = {"app_id": app_id, "community_id": COMMUNITY, "name": product.name,
                        "owner_public_key": self.device.public_key, "consent_version": product.consent_version,
                        "idempotency_key": uuid4().hex}
                call("post", "enrollments/", auth, user=guest, status=403)
                installation = self.prove_private_installation(call, self.owner_key, auth)
                self.assertEqual(installation.grants.get().scopes, [native_providers.PRIVATE_DM_SCOPE])
                self.assertEqual(installation.grants.get().credentials.count(), 0)
                fixture = PersonalBridge(app_id, owner_id=self.owner.pk)
                dm_root = f"installations/{installation.pk}/"
                with patch.object(bridge_signin, "_call", side_effect=fixture), patch.object(
                        dot_matrix.Binding, "request", autospec=True, side_effect=fixture.exchange):
                    self.membership = False
                    call("post", dm_root + "link/", {"authorize_bridge": True}, status=403)
                    self.membership = True
                    step = call("post", dm_root + "link/", {"authorize_bridge": True}, status=201)["step"]
                    data = {"step_id": step["step_id"]}
                    if app_id == "meta-muse":
                        data["fields"] = {"code": "184217"}
                    linked = call("post", dm_root + "link/step/", data)
                    if app_id == "grok-bot":
                        self.assertEqual(linked["state"], "choose_agent")
                        selected = {"handle": linked["choices"][0]["handle"]}
                        linked = call("post", dm_root + "link/choose/", selected)
                        self.assertEqual(linked, call("post", dm_root + "link/choose/", selected))
                    self.assertEqual(linked["native_dm_channel_id"], channels[str(installation.pk)])
                    path = dm_root + f"conversation/{linked['native_dm_channel_id']}/"
                    call("get", path, user=guest, status=404)
                    timeline = call("get", path, {"presentation": "2"})
                    request = {"transaction_id": uuid4().hex, "text": "Private marker", "binding_revision": timeline["binding_revision"]}
                    first = call("post", path, request, status=202)
                    self.assertEqual(first, call("post", path, request, status=202))
                    rows = call("get", path, {"presentation": "2"})["messages"]
                    self.assertEqual([(r["sender"], r["text"]) for r in rows],
                                     [("owner", "Private marker"), ("dot", "Received Private marker")])
                    call("post", path, {**request, "binding_revision": "stale"}, status=409)
                    self.membership = False
                    call("get", path, status=403)
                    call("post", path, request, status=403)
                    self.membership = True
                    with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS=()):
                        call("post", path, request, status=404)
                    call("delete", dm_root + "link/")
                    installation.refresh_from_db()
                    self.assertFalse(installation.is_active)
                    self.assertEqual(native_installations.limits(self.owner, COMMUNITY)["personal_used"], 0)
                    self.assertEqual(fixture.logged_in, [])

    def test_two_members_connect_their_own_hosted_dot_without_an_openai_plugin(self):
        from agent_runtime import bridge_signin, dot_matrix
        from agent_runtime.tests.test_bridge_signin import ACCESS, SESSION, SETTINGS, PersonalBridge

        other = get_user_model().objects.create(email=f"dot-member-{uuid4().hex}@example.test", is_active=True)
        other_key = PrivateKey()
        other_device = CommunityChatDevice.objects.create(user=other, public_key=native_crypto.public_key(other_key),
            status="verified", verified_at=timezone.now())
        config = {**SETTINGS, "AGENT_RUNTIME_BRIDGE_SIGNIN_USERS": (),
                  "AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS": True, "AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS": ("openai-dot",),
                  "AGENT_RUNTIME_PERSONAL_CONTEXT_ENABLED": True, "AGENT_RUNTIME_DOT_MEMBERS_ENABLED": False,
                  "AGENT_RUNTIME_OAUTH_CLIENTS": {}, "AGENT_RUNTIME_DOT_SETUP_URL": "", "AGENT_RUNTIME_MCP_EVENTS_ENABLED": False}
        self.enterContext(override_settings(**config))
        self.enterContext(patch.object(bridge_signin, "DOT_EXTRACT_SHA256", hashlib.sha256(b"(async () => 1)()").hexdigest()))
        bridge_signin.cache.clear()
        self.private_relay_fixture({self.device.public_key, other_device.public_key}, allow_mentions=True)
        chats = []
        for member, key in ((self.owner, self.owner_key), (other, other_key)):
            call = self.private_owner_api(member, native_crypto.public_key(key))
            with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS=False):
                disabled = call("get", "apps/", {"relay_url": "https://chat.example"})["apps"][0]
                self.assertEqual(disabled["status"], "setup_required")
            available = call("get", "apps/", {"relay_url": "https://chat.example"})["apps"][0]
            self.assertEqual(available["status"], "available")
            auth = {"app_id": "openai-dot", "community_id": COMMUNITY, "name": "Personal Dot",
                    "owner_public_key": native_crypto.public_key(key), "consent_version": available["registration_consent_version"],
                    "idempotency_key": uuid4().hex}
            with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS=False):
                call("post", "enrollments/", auth, status=403)
            installation = self.prove_private_installation(call, key, auth)
            fixture = PersonalBridge("openai-dot", owner_id=member.pk, account=f"account{member.pk}", external_owner=f"person{member.pk}")
            root = f"installations/{installation.pk}/"
            with patch.object(bridge_signin, "_call", side_effect=fixture), patch.object(
                    dot_matrix.Binding, "request", autospec=True, side_effect=fixture.exchange):
                step = call("post", root + "link/", {"authorize_bridge": True}, status=201)["step"]
                self.assertEqual(step["type"], "cookies")
                linked = call("post", root + "link/step/", {"step_id": step["step_id"],
                              "fields": {"access_token": ACCESS, "session_token": SESSION}})
                path = root + f"conversation/{linked['native_dm_channel_id']}/"
                revision = call("get", path, {"presentation": "2"})["binding_revision"]
                marker = f"Private marker {member.pk}"
                call("post", path, {"transaction_id": uuid4().hex, "text": marker, "binding_revision": revision}, status=202)
                seen = call("get", path, {"presentation": "2"})["messages"]
                self.assertEqual([row["text"] for row in seen], [marker, "Received " + marker])
                self.membership = False
                call("get", path, status=403)
                self.membership = True
            chats.append((call, path, linked["native_dm_channel_id"]))
        self.assertNotEqual(chats[0][2], chats[1][2])
        chats[0][0]("get", chats[1][1], status=404)
        chats[1][0]("get", chats[0][1], status=404)
