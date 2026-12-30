"""Private agent enrollment and chat through the real owner API with synthetic upstream transports."""
import hashlib
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from coincurve import PrivateKey
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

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

    @override_settings(AGENT_RUNTIME_ENABLED=False)
    def test_native_owner_chat_session_cannot_claim_a_sibling_device(self):
        from django.urls import resolve
        from rest_framework.test import APIRequestFactory
        from community_chat.account_cookies import ACCESS_COOKIE
        from community_chat.account_sessions import issue_account_session

        sibling_key = native_crypto.public_key(PrivateKey())
        CommunityChatDevice.objects.create(user=self.owner, public_key=sibling_key, status="verified", verified_at=timezone.now())
        credential = issue_account_session(self.owner, SimpleNamespace(public_key=self.device.public_key,
            client_id="mlai-chat-desktop", installation_id=uuid4(), origin="https://chat.example", platform="desktop", device_name="First"))
        path = "/api/v1/agent-runtime/installations/"
        view = resolve(path).func
        factory = APIRequestFactory()
        for mode in ("bearer", "cookie"):
            for key, expected in ((self.device.public_key, 200), (sibling_key, 401), (None, 200)):
                with self.subTest(auth=mode, device=key):
                    headers = {"HTTP_X_MLAI_PUBLIC_KEY": key} if key is not None else {}
                    if mode == "bearer":
                        headers["HTTP_AUTHORIZATION"] = "Bearer " + credential.access_token
                    request = factory.get(path, {"community": COMMUNITY}, **headers)
                    if mode == "cookie":
                        request.COOKIES[ACCESS_COOKIE] = credential.access_token
                    self.assertEqual(view(request).status_code, expected)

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

    def private_relay_fixture(self, keys, *, allow_mentions=False, allow_dm=True):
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
            if not allow_dm:
                raise PermissionDenied("Private channel access denied by relay.")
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
        if auth["app_id"] == "grok-bot" or "private_inbox" in installation.native_cursor:
            # A private connector can be the only configured transport. Exercise the actual
            # worker dispatch, including its provider checks, after signed confirmation.
            from agent_runtime.management.commands.run_agent_scheduler import tick
            with (patch("agent_runtime.native_invocations.poll_native_mentions", return_value=0),
                  patch("agent_runtime.native_invocations.dispatch_native_replies", return_value=0),
                  patch("agent_runtime.native_invocations.expire_native_invocations", return_value=0),
                  patch("agent_runtime.native_guest.answer_guest_mentions", return_value=0),
                  patch("agent_runtime.dot_matrix_shared.dispatch", return_value=0),
                  patch("content_factory.article_voice_reshape_worker.dispatch", return_value=0),
                  patch("agent_runtime.bridge_signin.check_connections", return_value=0)):
                result = tick(native=True)
            self.assertEqual(result["errors"], {})
            self.assertEqual(result.get("native_provisioned_" + auth["app_id"]), 1)
        else:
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
        for app_id in bridge_signin.SELECTABLE_PROVIDERS:
            product = native_providers.PRIVATE_AGENTS[app_id]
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

    def test_scheduler_finishes_logout_after_private_room_refusal(self):
        from agent_runtime import bridge_selection, bridge_signin
        from agent_runtime.tests.test_bridge_signin import PILOT_BRIDGES, SETTINGS, PersonalBridge

        app_id = "meta-muse"
        adapter = {**PILOT_BRIDGES[app_id], "users": [str(self.owner.pk)]}
        self.enterContext(override_settings(**SETTINGS, AGENT_RUNTIME_BRIDGES={app_id: adapter},
            AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS=(app_id,)))
        bridge_signin.cache.clear()
        call = self.private_owner_api(self.owner, self.device.public_key)
        self.private_relay_fixture({self.device.public_key}, allow_dm=False)
        auth = {"app_id": app_id, "community_id": COMMUNITY, "name": "Muse", "consent_version": "meta-muse-private-dm-v1",
                "owner_public_key": self.device.public_key, "idempotency_key": uuid4().hex}
        installation = self.prove_private_installation(call, self.owner_key, auth)
        root = f"installations/{installation.pk}/link/"
        fixture = PersonalBridge(app_id, owner_id=self.owner.pk)
        logout_available = False

        def upstream(method, url, **kwargs):
            if "/v3/logout/" in url and not logout_available:
                return 503, {}
            return fixture(method, url, **kwargs)

        with patch.object(bridge_signin, "_call", side_effect=upstream):
            step = call("post", root, {"authorize_bridge": True}, status=201)["step"]
            call("post", root + "step/", {"step_id": step["step_id"], "fields": {"code": "184217"}}, status=403)
            self.assertEqual(fixture.logged_in, [fixture.login])
            self.assertFalse(call("get", root)["linked"])
            claims = bridge_selection._claims().filter(grant__installation=installation)
            self.assertEqual(claims.count(), 1)
            logout_available = True
            when = timezone.now() + timedelta(seconds=bridge_signin.TTL + 1)
            with patch.object(timezone, "now", return_value=when):
                self.assertEqual(bridge_signin.check_connections(), 1)
            self.assertEqual(claims.count(), 0)
            self.assertEqual(fixture.logged_in, [])

    def test_two_members_connect_their_own_hosted_dot_without_an_openai_plugin(self):
        from agent_runtime import bridge_signin, dot_matrix
        from agent_runtime.tests.test_bridge_signin import ACCESS, SESSION, SETTINGS, PersonalBridge

        other = get_user_model().objects.create(email=f"dot-member-{uuid4().hex}@example.test", is_active=True)
        other_key = PrivateKey()
        other_device = CommunityChatDevice.objects.create(user=other, public_key=native_crypto.public_key(other_key),
            status="verified", verified_at=timezone.now())
        config = {**SETTINGS, "AGENT_RUNTIME_BRIDGE_SIGNIN_USERS": (),
                  "AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS_ENABLED": True, "AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS": ("openai-dot",),
                  "AGENT_RUNTIME_PERSONAL_CONTEXT_ENABLED": True, "AGENT_RUNTIME_DOT_MEMBERS_ENABLED": False,
                  "AGENT_RUNTIME_OAUTH_CLIENTS": {}, "AGENT_RUNTIME_DOT_SETUP_URL": "", "AGENT_RUNTIME_MCP_EVENTS_ENABLED": False}
        self.enterContext(override_settings(**config))
        self.enterContext(patch.object(bridge_signin, "DOT_EXTRACT_SHA256", hashlib.sha256(b"(async () => 1)()").hexdigest()))
        bridge_signin.cache.clear()
        self.private_relay_fixture({self.device.public_key, other_device.public_key}, allow_mentions=True)
        chats = []
        for member, key in ((self.owner, self.owner_key), (other, other_key)):
            call = self.private_owner_api(member, native_crypto.public_key(key))
            with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS_ENABLED=False):
                disabled = call("get", "apps/", {"relay_url": "https://chat.example"})["apps"][0]
                self.assertEqual(disabled["status"], "setup_required")
            available = call("get", "apps/", {"relay_url": "https://chat.example"})["apps"][0]
            self.assertEqual(available["status"], "available")
            auth = {"app_id": "openai-dot", "community_id": COMMUNITY, "name": "Personal Dot",
                    "owner_public_key": native_crypto.public_key(key), "consent_version": available["registration_consent_version"],
                    "idempotency_key": uuid4().hex}
            with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS_ENABLED=False):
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

    @override_settings(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True,
                     AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED=False, AGENT_RUNTIME_OAUTH_CLIENTS={})
    def test_owner_grok_routine_enrollment_and_private_dm(self):
        from django.urls import resolve
        from rest_framework.test import APIRequestFactory
        from agent_runtime import grok_routine_link, webhook_transport

        config = {"owner_id": str(self.owner.pk), "community_id": COMMUNITY, "bot_id": "pilot-bot",
                  "reply_token": "r" * 48}
        self.enterContext(override_settings(AGENT_RUNTIME_GROK_ROUTINE_PILOT=config))
        guest = get_user_model().objects.create(email="grok-guest@example.test", is_active=True)
        sibling_key = native_crypto.public_key(PrivateKey())
        CommunityChatDevice.objects.create(user=self.owner, public_key=sibling_key, status="verified", verified_at=timezone.now())
        owner = self.private_owner_api(self.owner, self.device.public_key)
        sibling = self.private_owner_api(self.owner, sibling_key)
        channels = self.private_relay_fixture({self.device.public_key})
        auth = {"app_id": "grok-bot", "community_id": COMMUNITY, "name": "My Grok",
                "owner_public_key": self.device.public_key, "consent_version": "grok-bot-private-dm-v1",
                "idempotency_key": uuid4().hex}
        url = "/mcp/grok-routine"
        callback = resolve(url).func
        factory = APIRequestFactory()

        def rpc(method, params=None, token=None):
            request = factory.post(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                                   format="json", HTTP_AUTHORIZATION="Bearer " + (token or config["reply_token"]))
            return callback(request)

        def reply(request_id, text):
            return rpc("tools/call", {"name": "reply_to_mlai_dm", "arguments": {"request_id": request_id, "text": text}}).data["result"]

        self.assertEqual(rpc("tools/list", token="wrong").status_code, 401)
        self.assertEqual(rpc("tools/list").data["result"]["tools"][0]["name"], "reply_to_mlai_dm")
        self.assertTrue(reply("a" * 43, "premature")["isError"])
        apps = {app["id"]: app for app in owner("get", "apps/", {"relay_url": "https://chat.example"})["apps"]}
        self.assertEqual(apps["grok-bot"]["native_connection"]["mode"], "grok_routine")
        self.assertIn("Approve the routine in Grok", apps["grok-bot"]["instructions"])
        self.assertNotIn("mode", apps["meta-muse"]["native_connection"])
        owner("post", "enrollments/", auth, user=guest, status=403)
        owner("post", "enrollments/", {**auth, "community_id": str(uuid4())}, status=403)
        installation = self.prove_private_installation(owner, self.owner_key, auth)
        root = f"installations/{installation.pk}/"
        self.assertEqual(native_installations.installation_payload(installation)["native_link_mode"], "grok_routine")
        with override_settings(AGENT_RUNTIME_NATIVE_PERSONAL_LIMIT=5):
            owner("post", "enrollments/", {**auth, "idempotency_key": uuid4().hex}, status=403)
        owner("post", root + "link/", {"authorize_bridge": True}, status=403)
        config = {**config, "installation_id": str(installation.pk), "webhook_host": "routine.example.test",
                  "webhook_url": "https://routine.example.test/hooks/pilot", "webhook_secret": "w" * 48}
        self.enterContext(override_settings(AGENT_RUNTIME_GROK_ROUTINE_PILOT=config))
        with override_settings(AGENT_RUNTIME_GROK_ROUTINE_PILOT={**config, "webhook_url": "https://other.example.test/hooks/pilot"}):
            owner("post", root + "link/", {"authorize_bridge": True}, status=403)
        owner("post", root + "link/", {"authorize_bridge": False}, status=400)
        step = owner("post", root + "link/", {"authorize_bridge": True}, status=201)["step"]["step_id"]
        sibling("post", root + "link/step/", {"step_id": step}, status=403)
        sibling("post", root + "link/cancel/", {}, status=403)
        owner("post", root + "link/step/", {"step_id": step, "channel": str(uuid4())}, status=400)
        linked = owner("post", root + "link/step/", {"step_id": step})
        self.assertEqual(owner("post", root + "link/step/", {"step_id": step}), linked)
        self.assertEqual(linked["native_dm_channel_id"], channels[str(installation.pk)])
        channel = linked["native_dm_channel_id"]
        path = root + f"conversation/{channel}/"
        owner("get", path, user=guest, status=404)
        owner("get", root + f"conversation/{uuid4()}/", status=404)
        conversation = owner("get", path, {"presentation": "2"})
        request = {"text": "private routine check", "transaction_id": uuid4().hex,
                   "binding_revision": conversation["binding_revision"]}
        owner("post", path, {**request, "binding_revision": "stale"}, status=409)
        captured = {}

        def webhook(url, body, headers, **kwargs):
            self.assertEqual((url, headers.get("Authorization")), (config["webhook_url"], "Bearer " + config["webhook_secret"]))
            captured.update(json.loads(body))
            self.assertEqual(captured["message"], request["text"])
            self.assertFalse(reply(captured["request_id"], "message received")["isError"])
            return SimpleNamespace(status=200)

        with patch.object(webhook_transport, "post_webhook", side_effect=webhook) as triggered:
            first = owner("post", path, request, status=202)
            self.assertEqual(first, owner("post", path, request, status=202))
            triggered.assert_called_once()
        rows = owner("get", path, {"presentation": "2"})["messages"]
        self.assertEqual([(row["sender"], row["text"]) for row in rows],
                         [("owner", request["text"]), ("dot", "message received")])
        self.assertTrue(reply(captured["request_id"], "different second response")["isError"])
        self.membership = False
        owner("get", path, status=403)
        self.assertTrue(reply(captured["request_id"], "message received")["isError"])
        self.membership = True
        channels[str(installation.pk)] = str(uuid4())
        owner("get", path, status=403)
        self.assertTrue(reply(captured["request_id"], "message received")["isError"])
        channels[str(installation.pk)] = channel
        with override_settings(AGENT_RUNTIME_GROK_ROUTINE_PILOT={**config, "bot_id": "different-bot"}):
            self.assertEqual(owner("get", root + "link/")["state"], "reconnect_required")
            owner("get", path, status=404)
            self.assertTrue(reply(captured["request_id"], "message received")["isError"])
        owner("post", root + "state/", {"state": "paused"})
        self.assertTrue(reply(captured["request_id"], "message received")["isError"])
        owner("post", root + "state/", {"state": "active"})
        self.assertEqual(owner("get", path, {"presentation": "2"})["binding_revision"], request["binding_revision"])
        owner("delete", root + "link/")
        self.assertIsNone(grok_routine_link.callback_binding(grok_routine_link.connector_scope(config["reply_token"].encode())))
        self.assertTrue(reply(captured["request_id"], "message received")["isError"])
        self.assertEqual(native_installations.limits(self.owner, COMMUNITY)["personal_used"], 0)

    @override_settings(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True,
                       AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED=False, AGENT_RUNTIME_OAUTH_CLIENTS={})
    def test_hosted_grok_owners_link_and_reply_independently(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from django.urls import resolve
        from rest_framework.test import APIRequestFactory
        from agent_runtime import grok_routine_link as link, webhook_transport

        second = get_user_model().objects.create(email="second-grok@example.test", is_active=True)
        second_key = PrivateKey()
        second_public = native_crypto.public_key(second_key)
        CommunityChatDevice.objects.create(user=second, public_key=second_public, status="verified", verified_at=timezone.now())
        self.private_relay_fixture({self.device.public_key, second_public})
        configs = [{"owner_id": str(user.pk), "community_id": COMMUNITY, "bot_id": str(uuid4()),
                    "webhook_host": "api2.cursor.sh", "webhook_url": "https://api2.cursor.sh/automations/webhook/" + uuid4().hex,
                    "webhook_secret": uuid4().hex, "reply_token": uuid4().hex} for user in (self.owner, second)]
        filename = Path(self.enterContext(TemporaryDirectory())) / "routines.json"
        filename.write_text(json.dumps(configs))
        self.enterContext(override_settings(AGENT_RUNTIME_GROK_ROUTINE_FILE=str(filename)))
        rooms, turns = [], []
        for user, key, config in zip((self.owner, second), (self.owner_key, second_key), configs):
            public = native_crypto.public_key(key)
            owner = self.private_owner_api(user, public)
            installation = self.prove_private_installation(owner, key, {
                "app_id": "grok-bot", "community_id": COMMUNITY, "name": "My Grok", "owner_public_key": public,
                "consent_version": "grok-bot-private-dm-v1", "idempotency_key": uuid4().hex})
            root = f"installations/{installation.pk}/"
            step = owner("post", root + "link/", {"authorize_bridge": True}, status=201)["step"]
            channel = owner("post", root + "link/step/", {"step_id": step["step_id"]})["native_dm_channel_id"]
            path = root + f"conversation/{channel}/"
            rooms.append((owner, path, root))
            revision = owner("get", path, {"presentation": "2"})["binding_revision"]
            with patch.object(webhook_transport, "post_webhook", return_value=SimpleNamespace(status=200)) as post:
                owner("post", path, {"text": "question-" + config["bot_id"], "transaction_id": uuid4().hex,
                                     "binding_revision": revision}, status=202)
            url, body, headers = post.call_args.args
            self.assertEqual((url, headers["Authorization"]), (config["webhook_url"], "Bearer " + config["webhook_secret"]))
            turns.append(json.loads(body)["request_id"])

        def callback(index, turn):
            url = "/mcp/grok-routine"
            packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "reply_to_mlai_dm",
                      "arguments": {"request_id": turn, "text": "answer-" + configs[index]["bot_id"]}}}
            request = APIRequestFactory().post(url, packet, format="json",
                HTTP_AUTHORIZATION="Bearer " + configs[index]["reply_token"])
            return resolve(url).func(request)

        for i, (owner, path, _) in enumerate(rooms):
            other = 1 - i
            owner("get", rooms[other][1], status=404)
            self.assertTrue(callback(other, turns[i]).data["result"]["isError"])
            self.assertFalse(callback(i, turns[i]).data["result"]["isError"])
            history = owner("get", path)["messages"]
            self.assertEqual([m["text"] for m in history], [tag + configs[i]["bot_id"] for tag in ("question-", "answer-")])

        with override_settings(AGENT_RUNTIME_GROK_ROUTINE_FILE="", AGENT_RUNTIME_GROK_ROUTINE_PILOT=configs[0]):
            self.assertIsNone(link.callback_binding(link.connector_scope(configs[0]["reply_token"].encode())))
        invalid_hook = {**configs[0], "webhook_host": "other.example.test",
                        "webhook_url": "https://other.example.test/automations/webhook/example"}
        missing_url = {key: value for key, value in configs[0].items() if key != "webhook_url"}
        for invalid in (invalid_hook, {**configs[0], "webhook_secret": ""}, missing_url):
            filename.write_text(json.dumps([invalid, configs[1]]))
            self.assertFalse(link.available_for_owner(self.owner.pk, COMMUNITY))
            self.assertEqual(callback(0, turns[0]).status_code, 401)
            self.assertTrue(link.available_for_owner(second.pk, COMMUNITY))
            self.assertFalse(callback(1, turns[1]).data["result"]["isError"])
        filename.write_text(json.dumps(configs))
        stale_scope = link.connector_scope(configs[0]["reply_token"].encode())
        rotated = [{**configs[0], "reply_token": uuid4().hex}, configs[1]]
        installation = AgentInstallation.objects.get(owner=self.owner, app_id="grok-bot")
        channel = link.status(installation, self.device.public_key)["native_dm_channel_id"]
        original = link.binding(installation, channel)

        def rotate_during_membership_check(*args):
            filename.write_text(json.dumps(rotated))
            return channel

        with patch.object(link.native_messaging, "owner_dm_channel", side_effect=rotate_during_membership_check):
            snapshot = link.binding(installation, channel)
        self.assertEqual(snapshot, original)
        with patch.object(webhook_transport, "post_webhook") as post:
            owner, path, _ = rooms[0]
            owner("post", path, {"text": "after rotation", "transaction_id": uuid4().hex,
                                 "binding_revision": original.revision}, status=404)
            post.assert_not_called()
        self.assertIsNone(link.callback_binding(stale_scope))
        self.assertEqual(callback(0, turns[0]).status_code, 401)
        self.assertFalse(callback(1, turns[1]).data["result"]["isError"])
        for field in ("reply_token", "webhook_url", "owner_id", "bot_id"):
            filename.write_text(json.dumps([configs[0], {**configs[1], field: configs[0][field]}]))
            self.assertEqual(callback(0, turns[0]).status_code, 401)
        filename.unlink()
        self.assertEqual(callback(1, turns[1]).status_code, 401)

    @override_settings(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True,
                       AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED=False, AGENT_RUNTIME_NATIVE_PERSONAL_LIMIT=3,
                       AGENT_RUNTIME_OAUTH_CLIENTS={}, AGENT_RUNTIME_NATIVE_DURABLE_WATCH=False)
    def test_personal_inboxes_end_to_end(self):
        """Exercise signed owner setup, Chat session keys and real MCP calls, stubbing only the relay."""
        import tempfile
        from django.urls import resolve
        from rest_framework.test import APIRequestFactory
        from community_chat.account_sessions import issue_account_session
        from agent_runtime import native_providers, private_inbox_link
        from agent_runtime.models import AgentEvent

        other = get_user_model().objects.create(email="inbox-other@example.test", is_active=True)
        registry = self.enterContext(tempfile.NamedTemporaryFile())
        providers = ["meta-muse", "claude-duet"]
        entry = {"owner_id": str(self.owner.pk), "community_id": COMMUNITY, "providers": providers}

        def config(entries):
            registry.seek(0)
            registry.truncate()
            registry.write(json.dumps(entries).encode())
            registry.flush()

        self.enterContext(override_settings(AGENT_RUNTIME_PRIVATE_INBOX_FILE=registry.name,
            CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": uuid4().hex}}))
        config([entry, entry])
        self.assertFalse(private_inbox_link.configured("meta-muse"))
        config([entry])
        self.assertEqual(native_installations.limits(other, COMMUNITY)["personal_limit"], 3)
        self.assertFalse(private_inbox_link.available("claude-duet", self.owner.pk, uuid4()))
        self.private_relay_fixture({self.device.public_key})
        owner = self.private_owner_api(self.owner, self.device.public_key)
        catalog = owner("get", "apps/", {"relay_url": "https://chat.example"})
        self.assertEqual(catalog["limits"]["personal_limit"], 4)
        apps = {item["id"]: item for item in catalog["apps"]}
        factory = APIRequestFactory()

        def session_for(user, device):
            return issue_account_session(user, SimpleNamespace(public_key=device, platform="desktop", device_name="Inbox",
                client_id="mlai-chat-desktop", installation_id=uuid4(), origin="https://chat.example")).access_token

        session = session_for(self.owner, self.device.public_key)

        def key(root, *, replace=False, status=201, credential=session):
            path = "/api/v1/agent-runtime/" + root + "link/inbox-key/"
            match = resolve(path)
            req = factory.post(path, {"replace": replace}, format="json",
                HTTP_X_MLAI_PUBLIC_KEY=self.device.public_key, HTTP_AUTHORIZATION="Bearer " + credential)
            result = match.func(req, **match.kwargs)
            self.assertEqual(result.status_code, status)
            if status == 201:
                self.assertEqual(result["Cache-Control"], "no-store")
                return result.data["token"]

        def rpc(provider, token, name=None, args=None, *, http=200, **extra):
            url = "/mcp/" + provider
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call" if name else "tools/list",
                    "params": {"name": name, "arguments": args or {}} if name else {}}
            request = factory.post(url, body, format="json", HTTP_AUTHORIZATION="Bearer " + token, **extra)
            response = resolve(url).func(request)
            self.assertEqual(response.status_code, http)
            self.assertEqual(response["Cache-Control"], "no-store")
            return response.data.get("result", response.data)

        connections = {}
        for app, tag in zip(providers, ("muse", "duet")):
            self.assertEqual(apps[app]["native_connection"]["mode"], "private_inbox")
            auth = {"app_id": app, "community_id": COMMUNITY, "name": native_providers.PRIVATE_AGENTS[app].name,
                    "owner_public_key": self.device.public_key, "consent_version": apps[app]["registration_consent_version"],
                    "idempotency_key": uuid4().hex}
            owner("post", "enrollments/", auth, user=other, status=403)
            owner("post", "enrollments/", {**auth, "consent_version": "grok-bot-private-dm-v1"}, status=400)
            row = self.prove_private_installation(owner, self.owner_key, auth)
            owner("post", "enrollments/", {**auth, "idempotency_key": uuid4().hex}, status=403)
            root = f"installations/{row.pk}/"
            key(root, status=404)
            nonce = owner("post", root + "link/", {"authorize_bridge": True}, status=201)["step"]["step_id"]
            owner("post", root + "link/step/", {"step_id": nonce, "fields": {}}, status=400)
            connected = owner("post", root + "link/step/", {"step_id": nonce})
            path = root + "conversation/" + connected["native_dm_channel_id"] + "/"
            owner("get", path, user=other, status=404)
            owner("post", root + "link/inbox-key/", {"replace": False}, status=403)  # no Chat session
            token = key(root)
            key(root, status=409)
            self.assertNotIn(token, json.dumps(owner("get", "installations/", {"community": COMMUNITY})))
            row.refresh_from_db()
            self.assertNotIn(token, json.dumps(row.native_cursor))
            self.assertTrue(native_installations.installation_payload(row)["native_inbox_paired"])
            rpc(app, token, http=403, HTTP_ORIGIN="https://example.org")
            rpc(app, "wrong", http=401)
            read, answer = "read_next_" + tag + "_dm", "reply_to_" + tag + "_dm"
            self.assertEqual([t["name"] for t in rpc(app, token)["tools"]], [read, answer])
            self.assertIn("error", rpc(app, token, read, {"owner": other.pk}))
            rev = owner("get", path, {"presentation": "2"})["binding_revision"]
            message = {"text": "Hello " + tag, "transaction_id": uuid4().hex, "binding_revision": rev}
            receipt = owner("post", path, message, status=202)
            self.assertEqual(owner("post", path, message, status=202), receipt)
            turn = json.loads(rpc(app, token, read)["content"][0]["text"])["message"]
            self.assertEqual(turn["text"], message["text"])
            connections[app] = (token, read, answer, turn, root, path, message)

        for app in providers:
            token, read, answer, turn, root, path, message = connections[app]
            other_token, _, _, other_turn, _, _, _ = connections[next(p for p in providers if p != app)]
            rpc(app, other_token, http=401)
            self.assertTrue(rpc(app, token, answer, {"request_id": other_turn["request_id"], "text": "wrong"})["isError"])
            self.membership = False
            self.assertTrue(rpc(app, token, read)["isError"])
            self.membership = True
            reply = {"request_id": turn["request_id"], "text": "Reply to " + turn["text"]}
            self.assertFalse(rpc(app, token, answer, reply)["isError"])
            self.assertFalse(rpc(app, token, answer, reply)["isError"])
            self.assertTrue(rpc(app, token, answer, {**reply, "text": "duplicate"})["isError"])
            history = owner("get", path, {"presentation": "2"})["messages"]
            self.assertEqual([item["text"] for item in history], [turn["text"], reply["text"]])
            self.assertEqual(history[1]["reply_to"], history[0]["id"])
            owner("post", path, {**message, "transaction_id": uuid4().hex}, status=202)
            new_token = key(root, replace=True)
            rpc(app, token, http=401)
            self.assertIsNone(json.loads(rpc(app, new_token, read)["content"][0]["text"])["message"])
            self.assertTrue(rpc(app, new_token, answer, reply)["isError"])  # previous key’s retry handle
            config([])
            rpc(app, new_token, http=401)
            owner("get", path, status=404)
            config([entry])
            owner("delete", root + "link/")
            rpc(app, new_token, http=401)
        self.assertEqual(AgentEvent.objects.filter(source="private-inbox", actor_kind="agent").count(), 2)

    @override_settings(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True,
                       AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED=False, AGENT_RUNTIME_NATIVE_PERSONAL_LIMIT=3,
                       AGENT_RUNTIME_OAUTH_CLIENTS={})
    def test_private_inboxes_isolate_two_members_using_the_same_provider(self):
        """Two signed members use the same connector endpoint and client transaction ID."""
        import tempfile
        from django.urls import resolve
        from rest_framework.test import APIRequestFactory
        from community_chat.account_sessions import issue_account_session
        from agent_runtime import native_providers

        second = get_user_model().objects.create(email="second-inbox@example.test", is_active=True)
        second_key = PrivateKey()
        second_public = native_crypto.public_key(second_key)
        CommunityChatDevice.objects.create(user=second, public_key=second_public, status="verified", verified_at=timezone.now())
        self.private_relay_fixture({self.device.public_key, second_public})
        members = [(self.owner, self.owner_key), (second, second_key)]
        providers = {"meta-muse": "muse", "claude-duet": "duet"}
        registry = self.enterContext(tempfile.NamedTemporaryFile())
        registry.write(json.dumps([{"owner_id": str(user.pk), "community_id": COMMUNITY,
                                    "providers": list(providers)} for user, _ in members]).encode())
        registry.flush()
        self.enterContext(override_settings(AGENT_RUNTIME_PRIVATE_INBOX_FILE=registry.name,
            CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": uuid4().hex}}))
        factory = APIRequestFactory()

        def invoke(app, token, name, **arguments):
            url = "/mcp/" + app
            request = factory.post(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments}}, format="json",
                HTTP_AUTHORIZATION="Bearer " + token)
            result = resolve(url).func(request)
            self.assertEqual(result.status_code, 200)
            return result.data["result"]

        for app, tag in providers.items():
            with self.subTest(provider=app):
                transaction_id = uuid4().hex
                rooms = []
                read, reply = f"read_next_{tag}_dm", f"reply_to_{tag}_dm"
                for user, key in members:
                    public = native_crypto.public_key(key)
                    owner = self.private_owner_api(user, public)
                    product = native_providers.PRIVATE_AGENTS[app]
                    row = self.prove_private_installation(owner, key, {
                        "app_id": app, "community_id": COMMUNITY, "name": product.name,
                        "owner_public_key": public, "consent_version": product.consent_version,
                        "idempotency_key": uuid4().hex})
                    root = f"installations/{row.pk}/"
                    nonce = owner("post", root + "link/", {"authorize_bridge": True}, status=201)["step"]["step_id"]
                    channel = owner("post", root + "link/step/", {"step_id": nonce})["native_dm_channel_id"]
                    path = root + f"conversation/{channel}/"
                    session = issue_account_session(user, SimpleNamespace(public_key=public, platform="desktop",
                        client_id="mlai-chat-desktop", installation_id=uuid4(), origin="https://chat.example", device_name="Inbox"))
                    url = "/api/v1/agent-runtime/" + root + "link/inbox-key/"
                    request = factory.post(url, {"replace": False}, format="json",
                        HTTP_X_MLAI_PUBLIC_KEY=public, HTTP_AUTHORIZATION="Bearer " + session.access_token)
                    match = resolve(url)
                    result = match.func(request, **match.kwargs)
                    self.assertEqual(result.status_code, 201)
                    token = result.data["token"]
                    revision = owner("get", path, {"presentation": "2"})["binding_revision"]
                    question = f"question-{user.pk}-{tag}"
                    owner("post", path, {"text": question, "binding_revision": revision,
                                         "transaction_id": transaction_id}, status=202)
                    turn = json.loads(invoke(app, token, read)["content"][0]["text"])["message"]
                    self.assertEqual(turn["text"], question)
                    rooms.append((owner, path, token, turn, channel))

                self.assertNotEqual(rooms[0][4], rooms[1][4])
                self.assertNotEqual(rooms[0][3]["request_id"], rooms[1][3]["request_id"])
                for index, (owner, path, token, turn, _) in enumerate(rooms):
                    _, other_path, _, other_turn, _ = rooms[1 - index]
                    owner("get", other_path, status=404)
                    self.assertTrue(invoke(app, token, reply, request_id=other_turn["request_id"], text="wrong")["isError"])
                    self.assertEqual(json.loads(invoke(app, token, read)["content"][0]["text"])["message"], turn)
                for owner, path, token, turn, _ in reversed(rooms):
                    answer = "answer-" + turn["text"]
                    self.assertFalse(invoke(app, token, reply, request_id=turn["request_id"], text=answer)["isError"])
                    history = owner("get", path, {"presentation": "2"})["messages"]
                    self.assertEqual([event["text"] for event in history], [turn["text"], answer])
                    self.assertEqual(history[1]["reply_to"], history[0]["id"])
                    self.assertIsNone(json.loads(invoke(app, token, read)["content"][0]["text"])["message"])
