"""Database-free contracts for one-click provider sign-in through the private bridge."""

import base64
import hashlib
import json
import logging
from types import SimpleNamespace
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4

from django.core.cache import caches
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from agent_runtime import connected_profile, bridge_signin as signin, dot_link_views as views, dot_matrix as matrix, models
from agent_runtime.policy import AgentPermissionDenied

INSTALLATION = UUID("4c9d2b55-1b7c-4b3f-9a32-2a54d6f2b0c1")
OTHER = UUID("0b6b1f3e-0a14-4d76-8c3c-6f6c2a8f5e11")
CHANNEL = "5f0d6f4e-7a65-4b8e-9d0b-1b2c3d4e5f60"
KEY = "e" * 64
OWNER = "@mlai-u7:bridge.invalid"
BOT = "@chatgpt-dotsbot:bridge.invalid"
# Ghost names as the pinned bridge escapes them: "dot:<account>:<dot>" and "human:<account>:<user>".
GHOST = "@chatgpt-dots_dot=3aacct1=3ag-abc:bridge.invalid"
SELF = "@chatgpt-dots_human=3aacct1=3auser1:bridge.invalid"
ROOM = "!dot:bridge.invalid"
# Synthetic values shaped like provider credentials; they must never leave the forwarding call.
ACCESS = "synthetic-access-" + "a" * 40
SESSION = "synthetic-session-" + "s" * 40
DOT_LOGIN = hashlib.sha256(b"acct1\0user1").hexdigest()
SETTINGS = dict(
    AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True,
    AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED=True, AGENT_RUNTIME_BRIDGE_SIGNIN_USERS=frozenset({"7"}),
    AGENT_RUNTIME_BRIDGE_PROVISION_URL="https://provision.bridge.invalid",
    AGENT_RUNTIME_BRIDGE_PROVISION_SECRET="p" * 40, AGENT_RUNTIME_BRIDGE_MATRIX_TOKEN="t" * 40,
    AGENT_RUNTIME_BRIDGE_MATRIX_SERVER="bridge.invalid", AGENT_RUNTIME_DOT_MATRIX_ORIGIN="https://matrix.bridge.invalid",
    AGENT_RUNTIME_DOT_MATRIX_BINDINGS_FILE="", AGENT_RUNTIME_DOT_MATRIX_CA_FILE="",
)


class Query:
    """The few queryset operations bridge_signin uses, over an in-memory list."""

    def __init__(self, rows):
        self.rows = list(rows)

    @staticmethod
    def _value(row, key):
        if key.startswith("metadata__"):
            return row.metadata.get(key.split("__", 1)[1].removesuffix("__in"))
        if key == "grant__installation__app_id__in":
            return row.grant.installation.app_id
        if key.startswith("grant__installation_id"):
            return row.grant.installation_id
        return getattr(row, key.removesuffix("__in").removesuffix("__lt"))

    def _match(self, row, lookups):
        for key, wanted in lookups.items():
            value = self._value(row, key)
            if key.endswith("__lt"):
                if value >= wanted:
                    return False
                continue
            if (value not in wanted) if key.endswith("__in") else (value != wanted):
                return False
        return True

    def filter(self, **lookups):
        return Query(row for row in self.rows if self._match(row, lookups))

    def exclude(self, **lookups):
        return Query(row for row in self.rows if not self._match(row, lookups))

    def order_by(self, key):
        return Query(sorted(self.rows, key=lambda row: row.pk, reverse=key.startswith("-")))

    def select_related(self, *_):
        return self

    def values_list(self, key, flat=False):
        return Query(self._value(row, key) for row in self.rows)

    def distinct(self):
        return Query(dict.fromkeys(self.rows))

    def exists(self):
        return bool(self.rows)

    def first(self):
        return self.rows[0] if self.rows else None

    def __getitem__(self, item):
        return self.rows[item]

    def __iter__(self):
        return iter(self.rows)


class FakeBridge:
    """Provisioning API and homeserver, as the pinned chatgpt-dots bridge answers them."""

    def __init__(self):
        self.calls = []
        self.room_ready = True
        self.rooms = {ROOM: {OWNER: "invite", GHOST: "join", SELF: "join", BOT: "join"}}
        self.login_state = "CONNECTED"
        self.logged_in = []
        self.step_reply = None
        self.start_status = 200
        self.users = set()
        self.avatar = None

    def __call__(self, method, url, *, token, params=None, body=None):
        parts = urlsplit(url)
        path = unquote(parts.path)
        self.calls.append((method, path, dict(params or {}), body, token))
        if "/_matrix/provision/" in path:
            assert token == "p" * 40
            return self.provision(method, path.split("/_matrix/provision/", 1)[1], params or {}, body)
        assert token == "t" * 40 and parts.netloc == "matrix.bridge.invalid"
        return self.homeserver(method, path.split("/_matrix/client/v3/", 1)[1], params or {})

    def provision(self, method, path, params, body):
        if path == "v3/login/start/cookies":
            if self.start_status != 200:
                return self.start_status, {"errcode": "M_UNKNOWN", "error": "Bridge exploded"}
            return 200, {"login_id": "proc1", "type": "cookies", "step_id": "chatgpt-dots.cookies",
                         "txn_id": "txn1", "instructions": "Sign in to ChatGPT.",
                         "cookies": {"url": "https://chatgpt.com/auth/login", "extract_js": "(async () => 1)()",
                                     "fields": [{"id": "access_token"}, {"id": "session_token"}]}}
        if path.startswith("v3/login/step/"):
            if self.step_reply:
                return self.step_reply
            if body != {"access_token": ACCESS, "session_token": SESSION}:
                return 400, {"errcode": "M_BAD_STATE", "error": "ChatGPT sign-in didn't provide a renewable session."}
            self.logged_in.append(DOT_LOGIN)
            return 200, {"login_id": "proc1", "type": "complete", "step_id": "chatgpt-dots.complete",
                         "complete": {"user_login_id": DOT_LOGIN}}
        if path == "v3/whoami":
            logins = [{"id": login, "state": {"state_event": self.login_state}} for login in self.logged_in]
            return 200, {"bridge_bot": BOT, "logins": logins}
        if path.startswith("v3/logout/"):
            login = path.rsplit("/", 1)[1]
            if login not in self.logged_in:
                return 404, {"errcode": "M_NOT_FOUND"}
            self.logged_in.remove(login)
            return 200, {}
        if path.startswith("v3/login/cancel/"):
            return 200, {}
        raise AssertionError(path)

    def homeserver(self, method, path, params):
        user = params["user_id"]
        if path == "register":
            if user in self.users:
                return 400, {"errcode": "M_USER_IN_USE"}
            self.users.add(user)
            return 200, {}
        rooms = self.rooms if self.room_ready else {}
        if path == "sync":
            return 200, {"rooms": {"invite": {room: {"invite_state": {"events": [
                {"type": "m.room.member", "sender": getattr(self, "bot", BOT), "state_key": user,
                 "content": {"membership": "invite"}}]}} for room, people in rooms.items()
                                              if people.get(user) == "invite"}}}
        if path.startswith("rooms/") and path.endswith("/join"):
            self.rooms[path.split("/")[1]][user] = "join"
            return 200, {}
        if path == "joined_rooms":
            return 200, {"joined_rooms": [room for room, people in rooms.items() if people.get(user) == "join"]}
        if path.startswith("profile/"):
            if path.split("/", 1)[1] != GHOST:
                raise AssertionError(path)
            return 200, {"displayname": "Maek", **({"avatar_url": self.avatar} if self.avatar else {})}
        if path.startswith("rooms/") and path.endswith("/members"):
            people = self.rooms[path.split("/")[1]]
            return 200, {"chunk": [{"type": "m.room.member", "state_key": who, "content": {"membership": state}}
                                   for who, state in people.items()]}
        raise AssertionError(path)


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class FakeDownload:
    """requests.get for the homeserver's authenticated media download."""

    def __init__(self, status=200, data=PNG):
        self.status, self.data, self.calls = status, data, []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        outer = self

        class Response:
            status_code = outer.status
            raw = SimpleNamespace(read=lambda limit, decode_content: outer.data[:limit])

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False
        return Response()


@override_settings(**SETTINGS)
class BridgeSignInTests(SimpleTestCase):
    def setUp(self):
        caches["dot_link"].clear()
        self.events = []
        from agent_runtime import bridge_selection
        self.enterContext(patch.object(bridge_selection, "_lock", side_effect=lambda *args: nullcontext()))
        self.enterContext(patch.object(bridge_selection, "_claims", side_effect=lambda: BridgeSignInTests.claims(self)))
        self.enterContext(patch.object(signin, "DOT_EXTRACT_SHA256", hashlib.sha256(b"(async () => 1)()").hexdigest()))
        self.enterContext(patch.object(signin.dot_link, "lock_current_grant", side_effect=lambda grant, _: grant))
        self.membership = self.enterContext(patch("agent_runtime.native_installations.sources_available", return_value=True))
        self.owner = SimpleNamespace(pk=7, is_active=True, is_authenticated=True)
        self.device = SimpleNamespace(pk=2, public_key=KEY)
        self.row = self.installation(INSTALLATION, owner_id=7)
        self.grant = SimpleNamespace(pk=uuid4(), installation=self.row, installation_id=self.row.pk, resources=["synthetic-registration"])
        self.bridge = FakeBridge()
        self.enterContext(patch.object(signin, "_call", side_effect=self.bridge))
        self.enterContext(patch.object(signin.dot_link, "current", side_effect=lambda row: (self.grant, f"ctx-{row.pk}")))
        self.enterContext(patch.object(signin, "_records", side_effect=lambda row: Query(self.events).filter(
            grant__installation_id=row.pk, event_type__in=signin.RECORDS)))
        objects = SimpleNamespace(filter=lambda **lookups: Query(self.events).filter(**lookups))
        self.enterContext(patch.object(signin.AgentAuditEvent, "objects", objects))
        self.enterContext(patch.object(signin.runtime, "audit", side_effect=self.audit))
        self.verify = self.enterContext(patch.object(matrix.Binding, "verify_room"))
        self.open_dm = self.enterContext(patch("agent_runtime.native_messaging.owner_dm_channel", return_value=CHANNEL))

    def installation(self, pk, *, owner_id, active=True):
        return SimpleNamespace(pk=pk, app_id="openai-dot", owner_id=owner_id, owner=self.owner, is_active=active,
                               state="active", owner_device=self.device, owner_device_id=2)

    def audit(self, event_type, *, grant, **metadata):
        row = SimpleNamespace(pk=len(self.events) + 1, event_type=event_type, created_at=timezone.now(),
                              metadata=json.loads(json.dumps(metadata)),
                              grant=grant)
        self.events.append(row)
        return row

    def claims(self):
        from agent_runtime import bridge_selection
        closed = {e.metadata.get("attempt") for e in self.events if e.event_type == bridge_selection.CLOSED}
        return Query(e for e in self.events if e.event_type == bridge_selection.CLAIMED and e.metadata["attempt"] not in closed)

    def sign_in(self):
        step = signin.start(self.row)["step"]
        return signin.submit(self.row, {"step_id": step["step_id"],
                                        "fields": {"access_token": ACCESS, "session_token": SESSION}})

    # Switching on --------------------------------------------------------

    def test_off_unless_switched_on_configured_and_allowlisted(self):
        self.assertTrue(signin.enabled_for(self.row))
        for change in ({"AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED": False}, {"AGENT_RUNTIME_BRIDGE_SIGNIN_USERS": frozenset()},
                       {"AGENT_RUNTIME_BRIDGE_PROVISION_SECRET": "short"},
                       {"AGENT_RUNTIME_BRIDGE_PROVISION_URL": "http://provision.bridge.invalid"},
                       {"AGENT_RUNTIME_BRIDGE_MATRIX_SERVER": "bad server"}):
            with self.subTest(change=change), override_settings(**change):
                self.assertFalse(signin.enabled_for(self.row))
                self.assertIsNone(signin.payload_fields(self.row))
                self.assertIsNone(signin.binding_for(self.row))
                self.assertIsNone(signin.connection(self.row))
                for operation in (signin.start, signin.status, signin.disconnect, signin.cancel):
                    self.assertRaises(PermissionDenied, operation, self.row)
        self.row.app_id = "grok-bot"
        self.assertFalse(signin.enabled_for(self.row))
        self.assertEqual(self.bridge.calls, [])

    def test_dot_all_members_is_an_explicit_dot_only_setting(self):
        for owner_id in (11, 12):
            self.assertFalse(signin.enabled_for_owner("openai-dot", owner_id))
        with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS_ENABLED=True):
            for owner_id in (11, 12):
                self.assertTrue(signin.enabled_for_owner("openai-dot", owner_id))
            for owner_id in (None, "anonymous", 0, "0", -1, "bad", "*"):
                self.assertFalse(signin.enabled_for_owner("openai-dot", owner_id))
            for app_id in ("grok-bot", "meta-muse", "unknown"):
                self.assertFalse(signin.enabled_for_owner(app_id, 11))
            with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED=False):
                self.assertFalse(signin.enabled_for_owner("openai-dot", 11))
            with override_settings(AGENT_RUNTIME_BRIDGE_PROVISION_SECRET=""):
                self.assertFalse(signin.enabled_for_owner("openai-dot", 11))

    def test_restarted_dot_attempt_rejects_the_previous_provider_step(self):
        first = signin.start(self.row, KEY)["step"]
        self.assertRaises(PermissionDenied, signin.start, self.row, "other-verified-device")
        current = signin.start(self.row, KEY)["step"]
        self.assertNotEqual(first["step_id"], current["step_id"])
        fields = {"access_token": ACCESS, "session_token": SESSION}
        self.assertRaises(PermissionDenied, signin.submit, self.row, {"step_id": first["step_id"], "fields": fields}, KEY)
        self.assertFalse(any("/login/step/" in c[1] for c in self.bridge.calls))
        self.assertTrue(signin.submit(self.row, {"step_id": current["step_id"], "fields": fields}, KEY)["linked"])

    def test_dot_extractor_requires_the_reviewed_script_and_exact_first_party_login_page(self):
        original = self.bridge.provision("POST", "v3/login/start/cookies", {}, None)[1]
        for url in ("https://chatgpt.com.invalid/auth/login", "https://member@chatgpt.com/auth/login",
                    "https://chatgpt.com:444/auth/login", "http://chatgpt.com/auth/login", "https://chatgpt.com/other"):
            candidate = {**original, "cookies": {**original["cookies"], "url": url}}
            self.assertRaises(matrix.BridgeUnavailable, signin._step, candidate)
        altered = {**original, "cookies": {**original["cookies"], "extract_js": "synthetic-other-script"}}
        self.assertRaises(matrix.BridgeUnavailable, signin._step, altered)
        self.assertEqual(signin._step(original)[1]["type"], "cookies")
        self.assertEqual(signin._refusal({"error": "untrusted " + ACCESS}), "ChatGPT did not accept this sign-in. Please try again.")

    def test_two_eligible_members_bind_only_their_own_dot_and_private_channel(self):
        with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_ALL_USERS_ENABLED=True):
            fixtures = {}
            for owner_id, identifier in ((11, INSTALLATION), (12, OTHER)):
                row = self.installation(identifier, owner_id=owner_id)
                grant = SimpleNamespace(pk=uuid4(), installation=row, installation_id=identifier)
                account = "acct" + str(owner_id)
                adapter = PersonalBridge("openai-dot", owner_id, account, "user" + str(owner_id))
                channel = str(uuid4())
                fixtures[owner_id] = (row, adapter, channel)
                self.grant = grant
                self.open_dm.return_value = channel
                with patch.object(signin, "_call", side_effect=adapter):
                    start = signin.start(row, KEY)
                    submit = {"step_id": start["step"]["step_id"], "fields": {"access_token": ACCESS, "session_token": SESSION}}
                    self.assertRaises(PermissionDenied, signin.cancel, row, "another-device")
                    self.assertRaises(PermissionDenied, signin.submit, row, submit, "another-device")
                    self.assertEqual(signin.submit(row, submit, KEY)["native_dm_channel_id"], channel)
            first, first_adapter, first_dm = fixtures[11]
            second, second_adapter, second_dm = fixtures[12]
            self.assertNotEqual(first_dm, second_dm)
            for row, adapter, channel in fixtures.values():
                binding = signin.binding_for(row)
                self.assertEqual((binding.channel, binding.provider_owner, binding.human),
                                 (channel, adapter.self_ghost, adapter.owner))
            self.grant = SimpleNamespace(pk=uuid4(), installation=second, installation_id=second.pk)
            with patch.object(signin, "_call", side_effect=second_adapter):
                signin.disconnect(second)
            self.assertFalse(second_adapter.logged_in)
            self.assertTrue(first_adapter.logged_in)
            self.assertEqual(signin.binding_for(first).channel, first_dm)
            self.assertIsNone(signin.binding_for(second))

    def test_dot_requires_matching_account_and_cleans_expired_session_even_after_shutdown(self):
        from agent_runtime import bridge_selection
        del self.bridge.rooms[ROOM][SELF]
        self.bridge.rooms[ROOM][SELF.replace("user1", "a-different-owner")] = "join"
        self.assertEqual(self.sign_in()["state"], "finishing")
        self.assertIsNone(signin.binding_for(self.row))
        [claim] = list(self.claims())
        claim.created_at -= timedelta(seconds=signin.TTL + 1)
        with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_ENABLED=False), patch.object(
                models.AgentInstallation, "objects", SimpleNamespace(filter=lambda **_: Query([self.row]))):
            self.assertEqual(signin.check_connections(), 1)
        self.assertFalse(self.bridge.logged_in)
        self.assertFalse(self.claims().exists())
        self.assertTrue(any(e.event_type == bridge_selection.CLOSED for e in self.events))

    def test_transient_dm_open_failure_keeps_the_claim_until_the_relay_recovers(self):
        from agent_runtime.sources import SourceUnavailable
        self.open_dm.side_effect = SourceUnavailable()
        self.assertEqual(self.sign_in()["state"], "finishing")
        self.assertTrue(self.claims().exists())
        self.open_dm.side_effect = None
        self.assertTrue(signin.status(self.row)["linked"])
        self.assertFalse(self.claims().exists())

    def test_rejected_private_dm_cleans_the_new_session(self):
        self.open_dm.side_effect = PermissionDenied("Native relay rejected this agent's authority.")
        with self.assertRaisesMessage(PermissionDenied, "relay rejected"):
            self.sign_in()
        self.assertFalse(self.bridge.logged_in)
        self.assertFalse(self.claims().exists())
        self.assertIsNone(caches["dot_link"].get(signin._pending_key(self.row)))

    def test_failed_dot_logout_blocks_local_access_and_preserves_a_retryable_cleanup(self):
        self.sign_in()
        original = self.bridge.provision
        def unavailable(method, path, params, body):
            return (403, {"error": "synthetic provider refused logout"}) if path.startswith("v3/logout/") else original(method, path, params, body)
        with patch.object(self.bridge, "provision", side_effect=unavailable):
            self.assertEqual(signin.disconnect(self.row)["session_cleanup"], "pending")
        self.assertIsNone(signin.binding_for(self.row))
        [claim] = list(self.claims())
        claim.created_at -= timedelta(seconds=signin.TTL + 1)
        with patch.object(models.AgentInstallation, "objects", SimpleNamespace(filter=lambda **_: Query([self.row]))):
            self.assertEqual(signin.check_connections(), 1)
        self.assertFalse(self.bridge.logged_in)

    # Sign-in -------------------------------------------------------------

    def test_start_returns_the_bridge_step_without_its_login_handle(self):
        result = signin.start(self.row)
        self.assertEqual(result["method"], signin.METHOD)
        self.assertEqual(result["expires_in"], 900)
        step = result["step"]
        self.assertEqual(step["type"], "cookies")
        self.assertEqual(step["cookies"]["url"], "https://chatgpt.com/auth/login")
        self.assertNotIn("proc1", json.dumps(result))
        self.assertNotIn("txn1", json.dumps(result))
        self.assertIn(OWNER, self.bridge.users)
        self.assertEqual(signin.payload_fields(self.row), {"native_link_available": True,
                         "native_link_method": signin.METHOD, "native_link_state": "none"})
        self.assertEqual(signin.status(self.row)["state"], "signing_in")
        # A second start cancels the first bridge login.
        signin.start(self.row)
        self.assertIn(("POST", "/_matrix/provision/v3/login/cancel/proc1"), [call[:2] for call in self.bridge.calls])

    def test_sign_in_binds_one_room_and_never_keeps_or_logs_credentials(self):
        with self.assertLogs(level=logging.DEBUG) as captured:
            logging.getLogger("agent_runtime").debug("start")
            result = self.sign_in()
        self.assertEqual(result, {"linked": True, "state": "connected", "native_dm_channel_id": CHANNEL})
        step_call = next(call for call in self.bridge.calls if "/login/step/" in call[1])
        self.assertEqual(step_call[1], "/_matrix/provision/v3/login/step/proc1/chatgpt-dots.cookies/cookies")
        self.assertEqual(step_call[2], {"txn_id": "txn1", "user_id": OWNER})
        self.verify.assert_called_once_with()
        self.open_dm.assert_called_once_with(self.row, self.grant)
        linked = [event for event in self.events if event.event_type == signin.LINKED]
        self.assertEqual(len(linked), 1)
        self.assertEqual({key: linked[0].metadata[key] for key in ("room", "channel", "human", "dot", "login")},
                         {"room": ROOM, "channel": CHANNEL, "human": OWNER, "dot": GHOST, "login": DOT_LOGIN})
        self.assertEqual(linked[0].metadata["service_users"], sorted([BOT, SELF]))
        everything = json.dumps([event.metadata for event in self.events]) + "\n".join(captured.output)
        everything += repr(caches["dot_link"].get(signin._pending_key(self.row)))
        for secret in (ACCESS, SESSION):
            self.assertNotIn(secret, everything)
        binding = signin.binding_for(self.row)
        self.assertEqual((binding.room, binding.human, binding.dot, binding.channel, binding.act_as),
                         (ROOM, OWNER, GHOST, CHANNEL, OWNER))
        self.assertNotIn("t" * 40, repr(binding))
        self.assertEqual(signin.payload_fields(self.row)["native_dm_channel_id"], CHANNEL)
        self.assertEqual(matrix.configured_binding(self.row).room, ROOM)

    def test_room_created_after_sign_in_is_picked_up_by_the_next_poll_once(self):
        self.bridge.room_ready = False
        self.assertEqual(self.sign_in(), {"linked": False, "state": "finishing"})
        self.assertEqual(signin.status(self.row), {"linked": False, "state": "finishing"})
        self.bridge.room_ready = True
        self.assertTrue(signin.status(self.row)["linked"])
        self.assertTrue(signin.status(self.row)["linked"])
        self.assertEqual(sum(event.event_type == signin.LINKED for event in self.events), 1)
        # Every room check is a distinct sync, so Synapse cannot answer from its cache with a stale invite list.
        filters = [call[2]["filter"] for call in self.bridge.calls if call[1].endswith("/sync")]
        self.assertGreaterEqual(len(filters), 2)
        self.assertEqual(len(set(filters)), len(filters))

    def test_ambiguous_or_shared_rooms_are_never_bound(self):
        for rooms in ({ROOM: {OWNER: "join", GHOST: "join", "@stranger:bridge.invalid": "join"}},
                      {ROOM: {OWNER: "join", GHOST: "join"}, "!two:bridge.invalid": {OWNER: "join", GHOST: "join"}},
                      {ROOM: {OWNER: "join", "@someone:bridge.invalid": "join"}},
                      {ROOM: {OWNER: "join", GHOST: "join", "@chatgpt-dots_second:bridge.invalid": "join"}},
                      {ROOM: {OWNER: "join", GHOST: "join", "@chatgpt-dots_dot=3aacct1=3ag-other:bridge.invalid": "join"}},
                      {ROOM: {OWNER: "join", GHOST: "join", SELF: "join",
                              "@chatgpt-dots_human=3aacct1=3auser2:bridge.invalid": "join"}},
                      {ROOM: {OWNER: "join", SELF: "join"}}):
            with self.subTest(rooms=rooms):
                caches["dot_link"].clear()
                self.bridge.rooms, self.bridge.logged_in, self.events = rooms, [], []
                self.assertEqual(self.sign_in(), {"linked": False, "state": "finishing"})
                self.assertFalse(any(event.event_type == signin.LINKED for event in self.events))

    def test_stale_foreign_or_malformed_steps_are_refused(self):
        step = signin.start(self.row)["step"]
        good = {"access_token": ACCESS, "session_token": SESSION}
        for data in ({"step_id": "other", "fields": good}, {"fields": good}, {"step_id": step["step_id"]},
                     {"step_id": step["step_id"], "fields": good, "login_id": "proc1"},
                     {"step_id": step["step_id"], "fields": {}},
                     {"step_id": step["step_id"], "fields": {"bad key": "x"}},
                     {"step_id": step["step_id"], "fields": {"access_token": 3}},
                     {"step_id": step["step_id"], "fields": {"access_token": "x" * 16385}},
                     {"step_id": step["step_id"], "fields": {"access_token": "a\x00b"}}, []):
            with self.subTest(data=data):
                self.assertRaises((PermissionDenied, ValidationError), signin.submit, self.row, data)
        self.assertFalse(any("/login/step/" in call[1] for call in self.bridge.calls))
        # A different enrollment context (new device or grant) cannot finish this attempt.
        with patch.object(signin.dot_link, "current", return_value=(self.grant, "changed")):
            self.assertRaises(PermissionDenied, signin.submit, self.row, {"step_id": step["step_id"], "fields": good})
        caches["dot_link"].clear()
        self.assertRaises(PermissionDenied, signin.submit, self.row, {"step_id": step["step_id"], "fields": good})

    def test_bridge_refusals_are_shown_and_end_the_attempt(self):
        step = signin.start(self.row)["step"]
        with self.assertRaisesMessage(signin.SignInFailed, "ChatGPT did not accept this sign-in"):
            signin.submit(self.row, {"step_id": step["step_id"], "fields": {"access_token": "x", "session_token": "y"}})
        self.assertIsNone(caches["dot_link"].get(signin._pending_key(self.row)))
        step = signin.start(self.row)["step"]
        self.bridge.step_reply = (403, {"errcode": "M_FORBIDDEN",
                                        "error": "This ChatGPT account is already connected to another Beeper account."})
        with self.assertRaisesMessage(signin.SignInFailed, "another MLAI member"):
            signin.submit(self.row, {"step_id": step["step_id"], "fields": {"access_token": "x", "session_token": "y"}})
        step = signin.start(self.row)["step"]
        self.bridge.step_reply = (404, {"errcode": "M_NOT_FOUND"})
        with self.assertRaisesMessage(signin.SignInFailed, "expired"):
            signin.submit(self.row, {"step_id": step["step_id"], "fields": {"access_token": "x", "session_token": "y"}})
        self.bridge.start_status = 502
        self.assertRaises(matrix.BridgeUnavailable, signin.start, self.row)
        self.bridge.start_status = 401
        self.assertRaises(matrix.BridgeUnavailable, signin.start, self.row)

    def test_new_or_empty_dot_offers_safe_setup_instructions(self):
        cases = [
            ("FI.MAU.CHATGPT_DOTS.NO_DOT", ACCESS, "Create a Dot"),
            ("M_BAD_STATE", "Send a message to your Dot in ChatGPT first, then connect again.", "Send your Dot a message"),
            ("M_BAD_STATE", "No Dot is selected in ChatGPT. Pick your Dot at chatgpt.com/dots, then connect again.", "Select your primary Dot"),
            ("M_BAD_STATE", "Send a message to your Dot in ChatGPT first, then connect again." + ACCESS, "did not accept"),
        ]
        for code, message, expected in cases:
            self.bridge.step_reply = 400, {"errcode": code, "error": message}
            with self.assertRaisesMessage(signin.SignInFailed, expected) as ctx:
                self.sign_in()
            self.assertNotIn(ACCESS, str(ctx.exception))
            self.assertIsNone(signin.binding_for(self.row))

    def test_provider_account_already_linked_to_another_member_never_logs_out_the_owner(self):
        other = self.installation(OTHER, owner_id=8)
        other_grant = SimpleNamespace(pk=uuid4(), installation=other, installation_id=OTHER)
        self.audit(signin.LINKED, grant=other_grant, login=DOT_LOGIN, room="!else:bridge.invalid",
                   channel=str(uuid4()), human="@mlai-u8:bridge.invalid", dot=GHOST, since_ms=5)
        with self.assertRaisesMessage(signin.SignInFailed, "another MLAI member"):
            self.sign_in()
        self.assertFalse(any("/v3/logout/" in call[1] for call in self.bridge.calls))
        self.assertIsNone(signin.binding_for(self.row))

    def test_closing_the_window_cancels_the_bridge_login(self):
        signin.start(self.row)
        self.assertEqual(signin.cancel(self.row), {"linked": False, "state": "none"})
        self.assertIn("/_matrix/provision/v3/login/cancel/proc1", [call[1] for call in self.bridge.calls])
        self.assertIsNone(caches["dot_link"].get(signin._pending_key(self.row)))

    # After sign-in --------------------------------------------------------

    def test_ended_session_shows_reconnect_refuses_sends_and_reconnect_keeps_the_dm(self):
        self.sign_in()
        first = next(event for event in self.events if event.event_type == signin.LINKED).metadata
        self.bridge.login_state = "BAD_CREDENTIALS"
        with patch.object(models.AgentInstallation, "objects",
                          SimpleNamespace(filter=lambda **lookups: Query([self.row]))):
            self.assertEqual(signin.check_connections(), 1)
            caches["dot_link"].delete("bridge-signin:checked")
            self.assertEqual(signin.check_connections(), 0)
        self.assertEqual(signin.connection(self.row), "reconnect_required")
        self.assertEqual(signin.payload_fields(self.row)["native_link_state"], "reconnect_required")
        with self.assertRaises(ValidationError):
            signin.require_connected(self.row)
        self.assertEqual(signin.binding_for(self.row).channel, CHANNEL)
        self.bridge.login_state = "CONNECTED"
        self.bridge.logged_in = []
        self.sign_in()
        start = next(call for call in reversed(self.bridge.calls) if call[1].endswith("/login/start/cookies"))
        self.assertEqual(start[2]["login_id"], DOT_LOGIN)
        latest = [event for event in self.events if event.event_type == signin.LINKED][-1].metadata
        self.assertEqual((latest["channel"], latest["since_ms"]), (first["channel"], first["since_ms"]))
        self.assertEqual(self.open_dm.call_count, 1)
        self.assertEqual(signin.connection(self.row), "connected")
        signin.require_connected(self.row)

    def test_unknown_bridge_state_denies_send_and_resumes_only_when_connected(self):
        self.sign_in()
        self.bridge.login_state = "UPSTREAM-SENTINEL"
        with patch.object(models.AgentInstallation, "objects", SimpleNamespace(filter=lambda **_: Query([self.row]))):
            self.assertEqual(signin.check_connections(), 1)
            self.assertRaises(ValidationError, signin.require_connected, self.row)
            self.assertNotIn("UPSTREAM-SENTINEL", str(self.events[-1].metadata))
            for event in (None, {}, "CONNECTED"):
                self.bridge.login_state = event
                caches["dot_link"].delete("bridge-signin:checked")
                self.assertEqual(signin.check_connections(), int(event == "CONNECTED"))
            signin.require_connected(self.row)

    def test_scheduler_ignores_health_of_superseded_link(self):
        self.sign_in()
        original = signin._latest_binding(signin._records(self.row))
        self.audit(signin.LINKED, grant=self.grant, **original.metadata)
        self.assertEqual(signin._store_health(self.row, original, "BAD_CREDENTIALS"), 0)
        self.assertEqual(signin.connection(self.row), "connected")
        replacement = signin._latest_binding(signin._records(self.row))
        signin.disconnect(self.row)
        self.assertEqual(signin._store_health(self.row, replacement, "CONNECTED"), 0)
        self.assertIsNone(signin.binding_for(self.row))

    def test_disconnect_deletes_the_bridge_session_and_stops_serving_the_room(self):
        self.sign_in()
        self.assertEqual(signin.disconnect(self.row), {"linked": False, "state": "none"})
        self.assertEqual(self.bridge.logged_in, [])
        self.assertIsNone(signin.binding_for(self.row))
        self.assertEqual(signin.payload_fields(self.row)["native_link_state"], "none")
        self.assertNotIn("native_dm_channel_id", signin.payload_fields(self.row))

    def test_removed_dots_lose_their_stored_session(self):
        self.sign_in()
        self.row.is_active = False
        with patch.object(models.AgentInstallation, "objects",
                          SimpleNamespace(filter=lambda **lookups: Query([self.row]))):
            self.assertEqual(signin.check_connections(), 1)
        self.assertEqual(self.bridge.logged_in, [])
        self.assertIsNone(signin.record(self.row)[0])
        self.row.is_active = True
        self.sign_in()
        self.assertTrue(signin.release(self.row, reason="revoked"))
        self.assertEqual(self.bridge.logged_in, [])

    def test_bound_room_acts_as_the_owner_account(self):
        self.sign_in()
        binding = signin.binding_for(self.row)
        response = SimpleNamespace(status_code=200, raw=SimpleNamespace(read=lambda *_, **__: b'{"user_id": "x"}'))
        opened = type("Opened", (), {"__enter__": lambda self: response, "__exit__": lambda self, *args: False})
        with patch.object(matrix.requests, "request", return_value=opened()) as request:
            binding.request("GET", "account/whoami", params={"a": "b"})
        self.assertEqual(request.call_args.kwargs["params"], {"a": "b", "user_id": OWNER})
        self.assertTrue(request.call_args.args[1].startswith("https://matrix.bridge.invalid/_matrix/client/v3/"))

    def test_malformed_records_fail_closed(self):
        self.sign_in()
        linked = next(event for event in self.events if event.event_type == signin.LINKED)
        for key, value in (("human", "@mlai-u8:bridge.invalid"), ("room", "not-a-room"), ("channel", "x"),
                           ("since_ms", 0), ("dot", OWNER), ("service_users", ["a", "b", "c"])):
            with self.subTest(key=key):
                original = linked.metadata[key]
                linked.metadata[key] = value
                self.assertRaises(matrix.BridgeUnavailable, signin.binding_for, self.row)
                self.assertNotIn("native_dm_channel_id", signin.payload_fields(self.row))
                linked.metadata[key] = original

    def test_messaging_switched_off_gives_a_clear_refusal(self):
        self.open_dm.side_effect = AgentPermissionDenied("dot_messaging_unavailable")
        with self.assertRaisesMessage(PermissionDenied, "not switched on"):
            self.sign_in()

    # The Dot's picture ----------------------------------------------------

    def test_dot_picture_is_read_only_from_the_bridge_homeserver(self):
        download = FakeDownload()
        with patch.object(signin.requests, "get", side_effect=download):
            self.assertIsNone(signin.dot_picture(self.row))  # not signed in yet
            self.sign_in()
            self.assertIsNone(signin.dot_picture(self.row))  # the Dot has no picture
            self.bridge.avatar = "mxc://bridge.invalid/AbC_12-x"
            self.assertEqual(signin.dot_picture(self.row), (PNG, "image/png"))
            url, options = download.calls[-1]
            self.assertEqual(url, "https://matrix.bridge.invalid/_matrix/client/v1/media/download/bridge.invalid/AbC_12-x")
            self.assertEqual(options["params"]["user_id"], OWNER)
            self.assertEqual(options["headers"], {"Authorization": "Bearer " + "t" * 40})
            self.assertFalse(options["allow_redirects"])
            profile = [call for call in self.bridge.calls if call[1].startswith("/_matrix/client/v3/profile/")]
            self.assertEqual(profile[-1][2]["user_id"], OWNER)
            # Media named on any other server, or a malformed link, is never fetched.
            calls = len(download.calls)
            for avatar in ("mxc://elsewhere.invalid/AbC", "https://example.invalid/a.png", "mxc://bridge.invalid/../x"):
                self.bridge.avatar = avatar
                self.assertIsNone(signin.dot_picture(self.row))
            self.assertEqual(len(download.calls), calls)
            self.bridge.avatar = "mxc://bridge.invalid/AbC"
            for status, data in ((404, PNG), (200, b"<svg onload=alert(1)>"), (200, PNG + b"\x00" * signin.MAX_PICTURE_BYTES)):
                download.status, download.data = status, data
                self.assertIsNone(signin.dot_picture(self.row))
            download.status, download.data = 500, PNG
            self.assertRaises(matrix.BridgeUnavailable, signin.dot_picture, self.row)
        for data, kind in ((b"\xff\xd8\xff\xe0rest", "image/jpeg"), (b"GIF89a...", "image/gif"),
                           (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"), (b"BM....", None)):
            self.assertEqual(signin.picture_type(data), kind)

    def test_private_dot_profile_uses_bound_identity_and_keeps_the_community_alias(self):
        self.sign_in()
        self.row.name = "My community alias"
        self.row.profile_events = []
        self.bridge.avatar = "mxc://bridge.invalid/AbC"
        with patch.object(signin.requests, "get", side_effect=FakeDownload(200, PNG)):
            profile = connected_profile.read(self.row)
            self.assertEqual(profile["provider_name"], "Maek")
            self.assertEqual(profile["name"], "Maek")
            self.assertEqual(profile["picture"]["sha256"], hashlib.sha256(PNG).hexdigest())
            self.assertEqual(self.row.name, "My community alias")
            with self.assertRaises(connected_profile.ProfileChanged):
                connected_profile.guard_public_picture(self.row, None)
            with patch.object(connected_profile.runtime, "locked") as locked:
                locked.return_value.get.return_value = self.row
                choices = {"binding_revision": profile["binding_revision"], "preference_revision": profile["preference_revision"],
                           "name_source": "installation", "picture_source": "cleared"}
                connected_profile.choose.__wrapped__(self.row, choices)
                with self.assertRaises(connected_profile.ProfileChanged):
                    connected_profile.choose.__wrapped__(self.row, choices)
            hidden = connected_profile.read(self.row)
            self.assertEqual(hidden["name"], self.row.name)
            self.assertIsNone(hidden["picture"])
            self.assertEqual(hidden["picture_source"], "cleared")
            with self.assertRaises(connected_profile.ProfileChanged):
                connected_profile.guard_public_picture(self.row, profile)

    def test_profile_outage_uses_only_a_still_verified_binding(self):
        self.sign_in()
        self.row.name, self.row.profile_events = "Alias", []
        with patch.object(connected_profile.time, "time", return_value=1000):
            self.assertEqual(connected_profile.read(self.row)["name"], "Maek")
        with patch.object(connected_profile.time, "time", return_value=1400), \
                patch.object(signin, "matrix", side_effect=matrix.BridgeUnavailable()):
            self.assertEqual(connected_profile.read(self.row)["name"], "Maek")
            self.verify.side_effect = PermissionDenied("The audience changed.")
            with self.assertRaises(PermissionDenied):
                connected_profile.read(self.row)

    def test_second_verified_device_reads_only_the_current_bound_profile(self):
        self.sign_in()
        self.row.name, self.row.profile_events = "Community alias", []
        root = f"/api/v1/agent-runtime/installations/{INSTALLATION}/link/profile/"
        with patch.object(views, "installation", return_value=self.row) as scoped, \
                patch.object(views.native_sources, "require_native"), \
                patch.object(views.native_sources, "current_device") as check:
            response = self.call("get", root, key="b" * 64)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["name"], "Maek")
            self.assertIsNone(response.data["picture"])
            self.assertEqual(response["Cache-Control"], "no-store")
            scoped.assert_called_once_with(INSTALLATION, owner=self.owner)
            check.assert_called_once_with(self.owner, public_key="b" * 64)
            check.side_effect = PermissionDenied("Device revoked.")
            self.assertEqual(self.call("get", root, key="b" * 64).status_code, 403)
            check.side_effect = None
            self.audit(signin.UNLINKED, grant=self.grant)
            self.assertEqual(self.call("get", root, key="b" * 64).status_code, 404)

    def test_owner_ghost_requires_the_matching_login_and_dot_account(self):
        linked = {"dot": GHOST, "service_users": [BOT, SELF],
                  "login": hashlib.sha256(b"acct1\0user1").hexdigest()}
        self.assertEqual(signin._verified_provider_owner(linked), SELF)
        self.assertEqual(signin._verified_provider_owner({**linked, "login": "a" * 64}), "")
        self.assertEqual(signin._verified_provider_owner({**linked, "dot": GHOST.replace("acct1", "acct2")}), "")
        self.assertEqual(signin._verified_provider_owner({**linked, "service_users": [SELF.replace("bridge.invalid", "other.invalid")]}), "")

    # Routes ---------------------------------------------------------------

    def call(self, method, path, data=None, key=KEY):
        factory = APIRequestFactory()
        request = getattr(factory, method)(path, data, format="json", HTTP_X_MLAI_PUBLIC_KEY=key)
        force_authenticate(request, user=self.owner)
        return resolve(path.split("?", 1)[0]).func(request, installation_id=INSTALLATION)

    def test_routes_need_the_owner_and_the_device_that_started_sign_in(self):
        root = f"/api/v1/agent-runtime/installations/{INSTALLATION}/link/"
        with patch.object(views, "installation", return_value=self.row) as scoped, \
                patch.object(views.native_sources, "require_native"), \
                patch.object(views.native_sources, "current_device", return_value=self.device):
            self.assertEqual(self.call("get", root).data, {"linked": False, "state": "none"})
            self.assertEqual(self.call("post", root, {"authorize_bridge": False}).status_code, 400)
            started = self.call("post", root, {"authorize_bridge": True})
            self.assertEqual(started.status_code, 201)
            self.assertEqual(started["Cache-Control"], "no-store")
            step = started.data["step"]
            fields = {"step_id": step["step_id"], "fields": {"access_token": ACCESS, "session_token": SESSION}}
            # Another verified device of the same owner cannot finish the enrolling device's sign-in.
            with patch.object(views.native_sources, "current_device", return_value=SimpleNamespace(pk=3, public_key="b" * 64)):
                self.assertEqual(self.call("post", root + "step/", fields, key="b" * 64).status_code, 403)
            self.assertEqual(self.call("get", root + "step/").status_code, 405)
            done = self.call("post", root + "step/", fields)
            self.assertEqual(done.data["native_dm_channel_id"], CHANNEL)
            self.assertNotIn(ACCESS, json.dumps(done.data))
            self.assertEqual(self.call("post", root + "cancel/").data["state"], "connected")
            self.assertEqual(self.call("delete", root).data, {"linked": False, "state": "none"})
            self.assertEqual(scoped.call_args.kwargs, {"owner": self.owner})
            # The session belongs to the owner's account: another of their verified devices can start and finish it.
            other = "b" * 64
            with patch.object(views.native_sources, "current_device", return_value=SimpleNamespace(pk=3, public_key=other)):
                started = self.call("post", root, {"authorize_bridge": True}, key=other)
                self.assertEqual(started.status_code, 201)
                step = started.data["step"]
                fields = {"step_id": step["step_id"], "fields": {"access_token": ACCESS, "session_token": SESSION}}
                # The enrolling device cannot finish a sign-in that another device started.
                self.assertEqual(self.call("post", root + "step/", fields).status_code, 403)
                self.assertEqual(self.call("post", root + "step/", fields, key=other).data["native_dm_channel_id"], CHANNEL)
            revision = signin.binding_for(self.row).fingerprint()
            # The owner's app reads the Dot's ChatGPT picture to save it as the Dot's avatar.
            self.assertEqual(self.call("get", root + "picture/").status_code, 404)
            self.bridge.avatar = "mxc://bridge.invalid/AbC"
            with patch.object(signin.requests, "get", side_effect=FakeDownload()):
                picture = self.call("get", root + "picture/?publish=" + signin.binding_for(self.row).fingerprint())
            self.assertEqual(picture.status_code, 200)
            self.assertEqual(picture.data, {"type": "image/png", "data": base64.b64encode(PNG).decode(),
                                            "sha256": hashlib.sha256(PNG).hexdigest()})
            self.assertEqual(picture["Cache-Control"], "no-store")
            self.assertEqual(self.call("post", root + "picture/").status_code, 405)
            with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_USERS=frozenset()):
                self.assertEqual(self.call("delete", root).status_code, 403)
                self.assertEqual(self.call("get", root + "picture/?publish=" + revision).status_code, 403)
                self.assertEqual(self.call("post", root + "step/", fields).status_code, 403)
                self.assertEqual(self.call("post", root + "cancel/").status_code, 403)


# A second bridge, shaped as a link-approval provider would answer. No such provider is built in yet.
SECOND = signin.Provider("Second", "link", "@second_", "bot=3a", "self=3a")
SECOND_BOT = "@secondbot:bridge.invalid"
SECOND_GHOST = "@second_bot=3aacct9=3ab-1:bridge.invalid"
SECOND_SELF = "@second_self=3aacct9=3au-1:bridge.invalid"
SECOND_ROOM = "!second:bridge.invalid"
# The bridge login id is derived from the account and the owner's own user, as the first bridge derives it.
SECOND_LOGIN = hashlib.sha256(b"acct9\0u-1").hexdigest()
SECOND_SETTINGS = dict(
    AGENT_RUNTIME_BRIDGES={"second-bot": {"provision_url": "https://second.bridge.invalid",
                                          "provision_secret": "q" * 40}},
    AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS=frozenset({"openai-dot", "second-bot"}),
)


class SecondBridge(FakeBridge):
    def __init__(self):
        super().__init__()
        self.rooms = {SECOND_ROOM: {OWNER: "invite", SECOND_GHOST: "join", SECOND_SELF: "join", SECOND_BOT: "join"}}

    def __call__(self, method, url, *, token, params=None, body=None):
        parts = urlsplit(url)
        path = unquote(parts.path)
        self.calls.append((method, path, dict(params or {}), body, token))
        if "/_matrix/provision/" in path:
            # Each bridge is reached at its own address with its own secret.
            assert (parts.netloc, token) == ("second.bridge.invalid", "q" * 40), (parts.netloc, token)
            return self.provision(method, path.split("/_matrix/provision/", 1)[1], params or {}, body)
        return self.homeserver(method, path.split("/_matrix/client/v3/", 1)[1], params or {})

    def provision(self, method, path, params, body):
        if path == "v3/login/start/link":
            return 200, {"login_id": "proc2", "type": "display_and_wait", "step_id": "second.approve",
                         "instructions": "Approve this sign-in in Second.",
                         "display_and_wait": {"type": "code", "data": "https://second.invalid/approve/abc"}}
        if path.startswith("v3/login/step/"):
            if self.step_reply:
                return self.step_reply
            assert path == "v3/login/step/proc2/second.approve/display_and_wait" and body is None
            self.logged_in.append(SECOND_LOGIN)
            return 200, {"login_id": "proc2", "type": "complete", "step_id": "second.complete",
                         "complete": {"user_login_id": SECOND_LOGIN}}
        if path == "v3/whoami":
            logins = [{"id": login, "state": {"state_event": self.login_state}} for login in self.logged_in]
            return 200, {"bridge_bot": SECOND_BOT, "logins": logins}
        return super().provision(method, path, params, body)

    def homeserver(self, method, path, params):
        if path == f"profile/{SECOND_GHOST}":
            return 200, {"displayname": "Second bot"}
        return super().homeserver(method, path, params)


@override_settings(**SETTINGS, **SECOND_SETTINGS)
class SecondProviderTests(SimpleTestCase):
    """A bridge added beside the first differs only by its record and its settings."""

    installation, audit = BridgeSignInTests.installation, BridgeSignInTests.audit

    def setUp(self):
        self.enterContext(patch.dict(signin.PROVIDERS, {"second-bot": SECOND}))
        BridgeSignInTests.setUp(self)
        self.row.app_id = "second-bot"
        self.bridge = SecondBridge()
        self.bridge.bot = SECOND_BOT
        self.enterContext(patch.object(signin, "_call", side_effect=self.bridge))

    def sign_in(self):
        step = signin.start(self.row)["step"]
        return signin.submit(self.row, {"step_id": step["step_id"]})

    def test_each_provider_has_its_own_switch_address_and_secret(self):
        self.assertTrue(signin.enabled_for(self.row))
        for change in ({"AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS": frozenset({"openai-dot"})},
                       {"AGENT_RUNTIME_BRIDGES": {}},
                       {"AGENT_RUNTIME_BRIDGES": {"second-bot": {"provision_url": "https://second.bridge.invalid",
                                                                 "provision_secret": "short"}}},
                       {"AGENT_RUNTIME_BRIDGES": "not a mapping"}):
            with self.subTest(change=change), override_settings(**change):
                self.assertFalse(signin.enabled_for(self.row))
                self.assertRaises(PermissionDenied, signin.start, self.row)
                # The first bridge is untouched by the second one's settings.
                self.assertTrue(signin.switched_on("openai-dot"))
        self.assertEqual(self.bridge.calls, [])
        # A provider with no record is never reachable, whatever the settings say.
        with override_settings(AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS=frozenset({"unknown-bot"}),
                               AGENT_RUNTIME_BRIDGES={"unknown-bot": SECOND_SETTINGS["AGENT_RUNTIME_BRIDGES"]["second-bot"]}):
            self.assertFalse(signin.switched_on("unknown-bot"))
            self.assertRaises(matrix.BridgeUnavailable, signin.provision, "GET", "v3/whoami", OWNER, app_id="unknown-bot")

    def test_link_approval_sign_in_binds_the_second_bridges_room(self):
        step = signin.start(self.row)["step"]
        self.assertEqual((step["type"], step["display_and_wait"]["data"]),
                         ("display_and_wait", "https://second.invalid/approve/abc"))
        result = signin.submit(self.row, {"step_id": step["step_id"]})
        self.assertTrue(result["linked"])
        linked, _ = signin.record(self.row)
        self.assertEqual((linked["provider"], linked["room"], linked["dot"], linked["login"]),
                         ("second-bot", SECOND_ROOM, SECOND_GHOST, SECOND_LOGIN))
        self.assertEqual(linked["service_users"], sorted([SECOND_BOT, SECOND_SELF]))
        self.assertEqual(signin._verified_provider_owner(linked), SECOND_SELF)
        # The first bridge's ghosts mean nothing in a second-bridge room.
        self.assertFalse(signin._ghost_identity(GHOST, "second-bot"))
        self.assertEqual(list(signin._ghost_identity(SECOND_GHOST, "second-bot")), ["bot", "acct9", "b-1"])

    def test_wording_names_the_provider(self):
        self.bridge.step_reply = (400, {"errcode": "M_BAD_STATE", "error": ""})
        step = signin.start(self.row)["step"]
        with self.assertRaises(signin.SignInFailed) as refused:
            signin.submit(self.row, {"step_id": step["step_id"]})
        self.assertIn("Second did not accept this sign-in", str(refused.exception))
        self.assertEqual(signin.provider_name(self.row), "Second")
        self.assertEqual(signin.provider_name(SimpleNamespace(app_id="unknown-bot")), "The provider")


PILOT_BRIDGES = {app_id: {"users": ["7"], "provision_url": "https://provision.bridge.invalid",
                          "provision_secret": "p" * 40, "sign_in_origins": ["https://login.provider.invalid"]}
                 for app_id in ("grok-bot", "meta-muse")}


VERIFY_MATRIX_ROOM = matrix.Binding.verify_room


class PersonalBridge(FakeBridge):
    """A private provisioning service with two same-named bots or a single Muse main chat."""

    def __init__(self, app_id, owner_id=7, account="acct9", external_owner="owner7"):
        super().__init__()
        self.app_id = app_id
        self.events_by_room = {}
        self.receipts = {}
        self.provider = signin.PROVIDERS[app_id]
        self.bot = "@fixture-bot:bridge.invalid"
        self.login = hashlib.sha256((account + "\0" + external_owner).encode()).hexdigest()
        self.owner = f"@mlai-u{owner_id}:bridge.invalid"
        self.self_ghost = self.provider.ghost_prefix + self.provider.self_ghost + f"{account}=3a{external_owner}:bridge.invalid"
        ids = ("alpha", "beta") if app_id == "grok-bot" else ("muse",) if app_id == "meta-muse" else (account,)
        self.rooms = {f"!{name}:bridge.invalid": {
            self.owner: "invite", self.bot: "join", self.self_ghost: "join",
            self.provider.ghost_prefix + self.provider.agent_ghost + f"{account}=3a{name}:bridge.invalid": "join"}
            for name in ids}

    def provision(self, method, path, params, body):
        if path == "v3/login/start/" + self.provider.flow:
            if self.app_id == "openai-dot":
                return super().provision(method, path, params, body)
            step = {"login_id": "fixture1", "step_id": "authorize", "instructions": "Authorize the test account."}
            if self.app_id == "grok-bot":
                return 200, {**step, "type": "display_and_wait",
                             "display_and_wait": {"type": "url", "data": "https://login.provider.invalid/start"}}
            return 200, {**step, "type": "user_input", "user_input": {"fields": [
                {"type": "2fa_code", "name": "Verification code", "id": "code"}]}}
        if path.startswith("v3/login/step/"):
            expected = {"openai-dot": {"access_token": ACCESS, "session_token": SESSION}, "grok-bot": None,
                        "meta-muse": {"code": "184217"}}[self.app_id]
            assert body == expected
            if self.login not in self.logged_in:
                self.logged_in.append(self.login)
            return 200, {"type": "complete", "complete": {"user_login_id": self.login}}
        if path == "v3/whoami":
            return 200, {"bridge_bot": self.bot,
                         "logins": [{"id": login, "state": {"state_event": self.login_state}} for login in self.logged_in]}
        return super().provision(method, path, params, body)

    def homeserver(self, method, path, params):
        if path.startswith("profile/"):
            return 200, {"displayname": "Personal assistant"}
        status, reply = super().homeserver(method, path, params)
        if path == "sync":
            for invitation in reply["rooms"]["invite"].values():
                invitation["invite_state"] = {"events": [{"type": "m.room.member", "state_key": params["user_id"],
                    "sender": self.bot, "content": {"membership": "invite"}}]}
        return status, reply

    def exchange(self, binding, method, path, *, body=None, **options):
        """The private adapter's Matrix DM, including deterministic echo and stable transaction receipts."""
        if path == "account/whoami":
            return {"user_id": binding.human}
        prefix = f"rooms/{binding.room}/"
        path = unquote(path)
        assert path.startswith(prefix)
        suffix = path[len(prefix):]
        if suffix == "members":
            return self.homeserver("GET", path, {"user_id": binding.human})[1]
        if suffix == "state/m.room.join_rules":
            return {"join_rule": "invite"}
        if suffix == "state/m.room.history_visibility":
            return {"history_visibility": "joined"}
        if suffix == "state/m.room.encryption":
            return None
        events = self.events_by_room.setdefault(binding.room, [])
        if suffix == "messages":
            return {"chunk": list(reversed(events))}
        if method == "PUT" and suffix.startswith("send/m.room.message/"):
            key = (binding.room, suffix)
            if key not in self.receipts:
                for sender, content in ((binding.human, body), (binding.dot, {
                        "msgtype": "m.text", "body": "Received " + body["body"]})):
                    event_id = "$event-" + str(len(events) + 1)
                    events.append({"sender": sender, "event_id": event_id, "room_id": binding.room,
                                   "origin_server_ts": binding.since_ms + len(events) + 1,
                                   "type": "m.room.message", "content": content})
                    if sender == binding.human:
                        self.receipts[key] = event_id
            return {"event_id": self.receipts[key]}
        raise AssertionError("Unexpected fixture route " + suffix)


@override_settings(**SETTINGS, AGENT_RUNTIME_BRIDGES=PILOT_BRIDGES,
                   AGENT_RUNTIME_BRIDGE_SIGNIN_PROVIDERS=frozenset(PILOT_BRIDGES))
class PersonalProviderLinkTests(SimpleTestCase):
    installation, audit, call = BridgeSignInTests.installation, BridgeSignInTests.audit, BridgeSignInTests.call

    def setUp(self):
        BridgeSignInTests.setUp(self)
        self.enterContext(patch.object(views, "installation", side_effect=lambda *_, **kw: self.row))
        self.enterContext(patch.object(views.native_sources, "require_native"))
        self.enterContext(patch.object(views.native_sources, "current_device", return_value=self.device))
        self.root = f"/api/v1/agent-runtime/installations/{INSTALLATION}/link/"

    def adapter(self, app_id):
        self.row.app_id = app_id
        self.bridge = PersonalBridge(app_id)
        self.enterContext(patch.object(signin, "_call", side_effect=self.bridge))

    def login_step(self):
        started = self.call("post", self.root, {"authorize_bridge": True})
        self.assertEqual(started.status_code, 201)
        return started.data["step"]

    def complete(self):
        step = self.login_step()
        data = {"step_id": step["step_id"]}
        if step["type"] == "user_input":
            data["fields"] = {"code": "184217"}
        return self.call("post", self.root + "step/", data)

    def test_grok_choice_is_device_bound_and_retry_returns_the_original_dm(self):
        self.adapter("grok-bot")
        result = self.complete().data
        self.assertEqual(result["state"], "choose_agent")
        first, second = sorted(result["choices"], key=lambda c: c["description"])
        self.assertEqual(first["name"], second["name"])
        self.assertNotEqual(first["handle"], second["handle"])
        self.assertNotIn("bridge.invalid", json.dumps(result))
        self.assertEqual(self.call("get", self.root, key="f"*64).data["state"], "signing_in")
        choose = self.root + "choose/"
        self.assertEqual(self.call("post", choose, {"handle": first["handle"]}, key="f"*64).status_code, 403)
        self.assertEqual(self.call("post", choose, {"handle": "a"*64}).status_code, 403)
        picked = {"handle": first["handle"]}
        self.assertEqual(self.call("post", choose, picked).data["native_dm_channel_id"], CHANNEL)
        self.assertEqual(self.call("post", choose, picked).data["native_dm_channel_id"], CHANNEL)
        self.assertEqual(self.call("post", choose, {"handle": second["handle"]}).status_code, 403)
        self.assertEqual(len([e for e in self.events if e.event_type == signin.LINKED]), 1)
        bound = signin.binding_for(self.row)
        self.assertEqual((bound.app_id, bound.room, bound.provider_owner),
                         ("grok-bot", "!alpha:bridge.invalid", self.bridge.self_ghost))

    def test_choice_rechecks_room_membership_and_login_identity(self):
        self.adapter("grok-bot")
        choice = next(c for c in self.complete().data["choices"] if c["description"] == "alpha")
        alpha = self.bridge.rooms["!alpha:bridge.invalid"]
        alpha["@visitor:bridge.invalid"] = "invite"
        self.assertEqual(self.call("post", self.root + "choose/", {"handle": choice["handle"]}).status_code, 403)
        self.assertEqual(self.call("get", self.root).data["state"], "choose_agent")
        del alpha["@visitor:bridge.invalid"]
        del alpha[self.bridge.self_ghost]
        alpha["@grok-bot_self=3aacct9=3aanother:bridge.invalid"] = "join"
        self.assertEqual(self.call("post", self.root + "choose/", {"handle": choice["handle"]}).status_code, 403)
        self.assertIsNone(signin.binding_for(self.row))

    def test_sibling_bot_reuses_login_and_removing_one_preserves_the_other(self):
        self.adapter("grok-bot")
        choice = next(c for c in self.complete().data["choices"] if c["description"] == "alpha")
        self.call("post", self.root + "choose/", {"handle": choice["handle"]})
        first = self.row
        self.row = self.installation(OTHER, owner_id=7)
        self.row.app_id = "grok-bot"
        self.grant = SimpleNamespace(pk=uuid4(), installation=self.row, installation_id=OTHER, resources=["synthetic-registration"])
        second_dm = str(uuid4())
        self.open_dm.return_value = second_dm
        step = self.login_step()
        self.assertEqual(step["display_and_wait"], {"type": "nothing"})
        self.assertEqual(self.call("post", self.root + "cancel/").data["state"], "none")
        self.assertTrue(self.bridge.logged_in)
        self.assertEqual(self.complete().data["native_dm_channel_id"], second_dm)
        self.assertEqual(signin.binding_for(self.row).room, "!beta:bridge.invalid")
        self.assertTrue(signin.release(first, reason="revoked"))
        self.assertTrue(self.bridge.logged_in)
        self.assertEqual(signin.binding_for(self.row).channel, second_dm)
        self.assertTrue(signin.release(self.row, reason="revoked"))
        self.assertEqual(self.bridge.logged_in, [])

    def test_cancel_ends_unclaimed_session_and_invalidates_handles(self):
        self.adapter("grok-bot")
        choice = self.complete().data["choices"][0]
        self.assertEqual(self.call("post", self.root + "cancel/", key="f"*64).status_code, 403)
        self.assertEqual(self.call("post", self.root + "cancel/").data["state"], "none")
        self.assertFalse(self.bridge.logged_in)
        self.assertEqual(self.call("post", self.root + "choose/", {"handle": choice["handle"]}).status_code, 403)

    def test_muse_code_single_main_conversation_and_reconnect(self):
        self.adapter("meta-muse")
        step = self.login_step()
        extra = {"step_id": step["step_id"], "fields": {"code": "184217", "unrequested": "extra"}}
        self.assertEqual(self.call("post", self.root + "step/", extra).status_code, 400)
        self.assertEqual(self.complete().data["native_dm_channel_id"], CHANNEL)
        first = signin.binding_for(self.row)
        self.bridge.rooms["!replacement:bridge.invalid"] = self.bridge.rooms.pop(first.room)
        self.assertEqual(self.complete().data["native_dm_channel_id"], CHANNEL)
        current = signin.binding_for(self.row)
        self.assertEqual((current.room, current.since_ms, current.dot), ("!replacement:bridge.invalid", first.since_ms, first.dot))
        self.assertNotIn("184217", json.dumps([e.metadata for e in self.events]))
        self.assertEqual(self.open_dm.call_count, 1)

    def test_foreign_login_claim_refused_without_logging_out_the_holder(self):
        self.adapter("grok-bot")
        other = self.installation(OTHER, owner_id=8)
        other.app_id = self.row.app_id
        other_grant = SimpleNamespace(pk=uuid4(), installation=other, installation_id=OTHER)
        self.audit(signin.LINKED, grant=other_grant, provider=other.app_id, login=self.bridge.login,
                   human="@mlai-u8:bridge.invalid")
        self.assertEqual(self.complete().status_code, 400)
        self.assertFalse(any("/v3/logout/" in c[1] for c in self.bridge.calls))
        self.assertIsNone(signin.binding_for(self.row))

    def test_private_chat_round_trip_through_the_link_and_conversation_routes(self):
        from django.http import Http404
        from agent_runtime import native_views

        def owner_row(_query, *, pk, owner, **kwargs):
            if pk != self.row.pk or owner.pk != self.row.owner_id or self.row.app_id not in kwargs["app_id__in"]:
                raise Http404()
            return self.row

        self.enterContext(patch.object(native_views, "get_object_or_404", side_effect=owner_row))
        self.enterContext(patch.object(matrix.Binding, "verify_room", VERIFY_MATRIX_ROOM))
        for app_id in ("grok-bot", "meta-muse"):
            with self.subTest(provider=app_id):
                caches["dot_link"].clear()
                self.events.clear()
                self.adapter(app_id)
                with patch.object(matrix.Binding, "request", autospec=True, side_effect=self.bridge.exchange):
                    result = self.complete().data
                    if app_id == "grok-bot":
                        result = self.call("post", self.root + "choose/",
                                           {"handle": result["choices"][0]["handle"]}).data
                    path = f"/api/v1/agent-runtime/installations/{INSTALLATION}/conversation/{result['native_dm_channel_id']}/"

                    def conversation(method, data=None, user=None):
                        factory = APIRequestFactory()
                        request = getattr(factory, method)(path + "?presentation=2", data, format="json",
                                                           HTTP_X_MLAI_PUBLIC_KEY=KEY)
                        force_authenticate(request, user=user or self.owner)
                        route = resolve(path)
                        return route.func(request, **route.kwargs)

                    timeline = conversation("get")
                    self.assertEqual(timeline.status_code, 200)
                    request = {"text": "Private marker", "transaction_id": "fixture-message-1431",
                               "binding_revision": timeline.data["binding_revision"]}
                    self.assertEqual(conversation("post", request).status_code, 202)
                    self.assertEqual(conversation("post", request).data, {"event_id": "$event-1"})
                    rows = conversation("get").data["messages"]
                    self.assertEqual([(r["sender"], r["text"]) for r in rows],
                                     [("owner", "Private marker"), ("dot", "Received Private marker")])
                    self.assertEqual(conversation("post", {**request, "binding_revision": "old"}).status_code, 409)
                    guest = SimpleNamespace(pk=8, is_active=True, is_authenticated=True)
                    self.assertEqual(conversation("get", user=guest).status_code, 404)
                    self.assertEqual(len(self.bridge.receipts), 1)

    def test_each_new_provider_requires_its_own_allowlist_and_signin_origins(self):
        self.adapter("grok-bot")
        with override_settings(AGENT_RUNTIME_BRIDGES={"grok-bot": {**PILOT_BRIDGES["grok-bot"], "users": []}}):
            self.assertEqual(self.call("post", self.root, {"authorize_bridge": True}).status_code, 403)
        with override_settings(AGENT_RUNTIME_BRIDGES={"grok-bot": {**PILOT_BRIDGES["grok-bot"], "sign_in_origins": []}}):
            self.assertEqual(self.call("post", self.root, {"authorize_bridge": True}).status_code, 503)
