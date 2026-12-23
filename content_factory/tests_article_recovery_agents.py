"""No provider calls. Real private DM envelope storage with simulated external boundaries."""
from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as Obj
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from agent_runtime import dot_matrix, dot_timeline, grok_routine_link, grok_routine_transport as grok
from agent_runtime import private_inbox_link, private_inbox_transport as inbox
from agent_runtime.models import AgentEvent
from agent_runtime.policy import AgentPermissionDenied, validate_resource
from agent_runtime.webhook_transport import CallbackEndpointError, WebhookResponse
from . import article_recovery_agents as agents
from . import article_recovery_agents_routes as routes


PROVIDERS = ("openai-dot", "grok-bot", "meta-muse", "claude-duet")
DEVICE = "a" * 64
SECOND = "b" * 64
CANARY = "untrusted\u202e<script>secret?key=abc</script>"


def fixture():
    user = Obj(pk=1234, is_active=True)
    site = Obj(pk=uuid4(), authorized_by_id=user.pk, state="connected", organization=Obj(), organization_id=2,
               generation=5, configuration_version=17, branch=CANARY, app_root=CANARY, github_repo=CANARY,
               repository_id=123, installation_id="123")
    case = {"site": site, "companyId": str(uuid4()), "id": "d" * 64, "revision": "e" * 64,
            "sourceSha": "f" * 40, "optional": False, "category": "public_start", "diagnostics": CANARY}
    return {"user": user, "case": case, "public_key": DEVICE}


def matrix(app_id="openai-dot"):
    return dot_matrix.Binding("https://example.invalid", str(uuid4()), "!test", "@member", "@agent",
                              100, "dummy", app_id=app_id)


@override_settings(ARTICLES_RECOVERY_SEND_ENABLED=True, ARTICLES_RECOVERY_PROVIDERS=PROVIDERS,
                   ARTICLES_RECOVERY_DIRECT_PROVIDERS=())
class AgentCapabilityTests(SimpleTestCase):
    def setUp(self):
        self.access = self.enterContext(patch.object(agents, "user_may_use_organization", return_value=True))
        self.kw = fixture()

    def test_closed_templates_are_non_identifying_and_bounded(self):
        from .repair_facts_contract import PUBLIC
        self.assertEqual(set(agents.ISSUES), PUBLIC)
        for category in PUBLIC:
            brief = agents.brief(category)
            self.assertLessEqual(len(brief.encode()), 2048)
            self.assertNotIn("://", brief)
            self.assertIn("advice only", brief)
            self.assertIn("do not use other tools", brief)
        with self.assertRaises(NotFound):
            agents.brief(CANARY)

    def test_review_date_accepts_only_a_typed_active_deadline_and_never_echoes_staff_receipts(self):
        from .article_recovery_views import _review_at
        from .website_staff_fixing import KEY
        now = timezone.now()
        staff = {"since": now.isoformat(), "founder_update_due_at": "2026-12-17T11:00:00+11:00"}
        op = Obj(updated_at=now, receipt={KEY: staff})
        self.assertEqual(_review_at(op), "2026-12-17T00:00:00+00:00")
        # A missing or closed staff deadline cannot promise a review tomorrow.
        for raw in (CANARY, [CANARY], {}, "2026-12-17T01:00:00", "0001-01-01T00:00:00+10:00"):
            staff["founder_update_due_at"] = raw
            self.assertIsNone(_review_at(op))
        staff.update(exit="ready", founder_update_due_at="2026-12-17T11:00:00+11:00")
        self.assertIsNone(_review_at(op))

    def test_invalid_device_hides_even_existing_private_status(self):
        for key in (None, "", DEVICE[:-1], "G" * 64):
            data = dict(self.kw, public_key=key)
            self.assertEqual(agents.options(**data),
                             {"brief": agents.brief("public_start"), "agents": [], "delivery": None})
            self.assertIsNone(agents.status(**data))

    def test_team_membership_does_not_replace_connection_ownership_or_current_access(self):
        with self.assertRaises(NotFound):
            agents.options(**dict(self.kw, user=Obj(pk=1, is_active=True)))
        self.access.return_value = False
        with self.assertRaises(NotFound):
            agents.status(**self.kw)

    def test_private_resource_and_generic_events_cannot_intersect(self):
        with self.assertRaises(AgentPermissionDenied):
            validate_resource(agents._resource(uuid4()))

    def test_direct_routes_are_independent_and_do_not_enable_coding(self):
        self.assertEqual(routes.MODE, "steps")
        for app in PROVIDERS:
            self.assertTrue(routes.enabled(app))
            self.assertEqual(routes.enabled(app, direct=True), app == "openai-dot")
        with self.settings(ARTICLES_RECOVERY_DIRECT_PROVIDERS=PROVIDERS):
            self.assertFalse(routes.enabled("claude-duet", direct=True))
            for app in ("grok-bot", "meta-muse"):
                self.assertTrue(routes.enabled(app, direct=True))
        with self.settings(ARTICLES_RECOVERY_SEND_ENABLED=False):
            for app in PROVIDERS:
                self.assertFalse(routes.enabled(app))
        with self.settings(ARTICLES_RECOVERY_PROVIDERS="openai-dot"):
            self.assertFalse(routes.enabled("openai-dot"))
        for mode in ("patch", "investigate"):
            with patch.object(routes, "MODE", mode), self.settings(ARTICLES_RECOVERY_DIRECT_PROVIDERS=PROVIDERS):
                for app in PROVIDERS:
                    self.assertFalse(routes.enabled(app))
                    self.assertFalse(routes.enabled(app, direct=True))

    def test_direct_binding_verifies_room_only_on_live_action_and_names_do_not_cross_routes(self):
        self.enterContext(patch.object(routes.native_providers, "private_dm_available", return_value=True))
        self.enterContext(patch.object(grok_routine_link, "serves", return_value=False))
        self.enterContext(patch.object(routes.bridge_signin, "require_connected"))
        self.enterContext(patch.object(routes.dot_link, "current", return_value=(None, "proof")))
        relay = self.enterContext(patch.object(routes.dot_link, "require_membership"))
        with self.settings(ARTICLES_RECOVERY_DIRECT_PROVIDERS=("grok-bot", "meta-muse")):
            for app in ("openai-dot", "grok-bot", "meta-muse"):
                room = matrix(app)
                row = Obj(pk=uuid4(), name=CANARY, app_id=app, owner_id=1234, community_id=uuid4(), native_cursor={})
                with patch.object(dot_matrix, "configured_binding", return_value=room), \
                        patch.object(dot_matrix, "available_room", return_value=room) as live:
                    first = routes._route(row, live=False)
                    self.assertNotIn(CANARY, first.label)
                    row.pk = uuid4()
                    self.assertNotEqual(first.label, routes._route(row, live=False).label)
                    live.assert_not_called()
                    selected = routes._route(row, live=True)
                    self.assertTrue(selected.direct)
                    live.assert_called_once_with(row, room.channel)
        self.assertEqual(relay.call_count, 3)

    def test_inbox_requires_pairing_and_roundtrip_after_key_issue(self):
        self.enterContext(patch.object(routes.native_providers, "private_dm_available", return_value=True))
        row = Obj(pk=uuid4(), name="Same", app_id="meta-muse", owner_id=1234, community_id=uuid4(),
                  native_cursor={"private_inbox": {"channel": str(uuid4()), "nonce": "n", "context": "c"}})
        binding = private_inbox_link.Binding(row, Obj(pk=uuid4()), str(uuid4()), "1" * 64)
        self.enterContext(patch.object(private_inbox_link, "payload_fields", return_value={"native_dm_channel_id": binding.channel}))
        fetch = self.enterContext(patch.object(private_inbox_link, "binding", return_value=binding))
        self.assertIsNone(routes._route(row, live=False))
        fetch.assert_not_called()
        row.native_cursor["private_inbox"]["digest"] = "first"
        with patch.object(routes, "_paired_inbox", return_value=False):
            self.assertIsNone(routes._route(row, live=False))
        with patch.object(routes, "_paired_inbox", return_value=True):
            original = routes._route(row, live=True)
            fetch.assert_called_with(row, binding.channel, relay=True)
            row.native_cursor["private_inbox"]["digest"] = "replacement"
            self.assertNotEqual(original.revision, routes._route(row, live=True).revision)

    def test_device_and_registration_community_are_both_bound(self):
        device = Obj(pk=uuid4(), verified_at=timezone.now())
        with patch.object(routes.native_sources, "require_native"), \
                patch.object(routes.native_sources, "current_device", return_value=device) as current, \
                patch.object(routes.native_sources, "community_for_relay", return_value=("a", {})) as configured:
            args = (self.kw["user"], DEVICE)
            first = routes.device_context(*args)
            current.assert_called_with(args[0], public_key=DEVICE)
            configured.return_value = ("b", {})
            self.assertNotEqual(first, routes.device_context(*args))


@override_settings(ARTICLES_RECOVERY_SEND_ENABLED=True, ARTICLES_RECOVERY_PROVIDERS=PROVIDERS,
                   ARTICLES_RECOVERY_DIRECT_PROVIDERS=())
class AgentReceiptTests(TestCase):
    """Exercise the event uniqueness constraint, transport records and receipt reconciliation."""

    def setUp(self):
        self.kw = fixture()
        self.case = self.kw["case"]
        self.enterContext(patch.object(agents, "user_may_use_organization", return_value=True))
        self.enterContext(patch.object(routes, "device_context", side_effect=lambda user, key: ("community", key)))
        self.members = []
        self.bindings = {}
        for app in PROVIDERS:
            row, grant, channel = Obj(pk=uuid4(), app_id=app), Obj(pk=uuid4()), str(uuid4())
            if app == "openai-dot":
                binding, transport = matrix(), dot_matrix
            elif app == "grok-bot":
                binding = grok_routine_link.Binding(row, grant, channel, uuid4().hex, "bot",
                    "https://example.invalid/trigger", "test-key", "test-token")
                transport = grok
            else:
                binding = private_inbox_link.Binding(row, grant, channel, uuid4().hex)
                transport = inbox
            self.bindings[app] = binding
            self.members.append(routes.Route(str(row.pk), app, app, binding.fingerprint(), binding, transport))
        self.enterContext(patch.object(routes, "choices", side_effect=self.choices))
        self.enterContext(patch.object(private_inbox_link, "require_current"))
        self.enterContext(patch.object(grok_routine_link, "require_current"))
        self.enterContext(patch.object(private_inbox_link, "callback_binding", side_effect=self.bindings.get))
        self.enterContext(patch.object(grok_routine_link, "callback_binding", side_effect=self.bindings.get))
        self.post = self.enterContext(patch.object(grok.webhook_transport, "post_webhook", return_value=WebhookResponse(200, b"")))
        self.matrix = self.enterContext(patch.object(dot_matrix.Binding, "room_request", return_value={"event_id": "$outbound"}))

    def choices(self, user, site, community, *, installation_id=None, live=False):
        return [r for r in self.members if routes.enabled(r.app_id) and installation_id in (None, r.installation_id)]

    def select(self, app, **kwargs):
        options = agents.options(**{**self.kw, **kwargs})
        return next(r for r in options["agents"] if r["provider"] == app)

    def send(self, choice, *, key=None, revalidate=None, **kwargs):
        return agents.send(**{**self.kw, **kwargs}, idempotency_key=key or str(uuid4()),
                           action_token=choice["token"], revalidate=lambda lock=False: self.case if lock or not revalidate else revalidate())

    def test_four_reviewed_choices_are_read_only_and_exactly_scoped(self):
        self.assertEqual(AgentEvent.objects.count(), 0)
        choices = agents.options(**self.kw)
        self.assertEqual([c["provider"] for c in choices["agents"]], list(PROVIDERS))
        for c in choices["agents"]:
            self.assertEqual(c["mode"], "steps")
            self.assertEqual(c["preview"], choices["brief"])
            self.assertEqual(c["inbox"], c["provider"] in ("meta-muse", "claude-duet"))
            self.assertLessEqual(len(c["token"]), 512)
        self.assertNotIn("untrusted", json.dumps(choices))
        self.assertEqual(AgentEvent.objects.count(), 0)
        self.post.assert_not_called()
        self.matrix.assert_not_called()

    def test_device_stale_branch_company_and_token_mutation_are_rejected_before_claim(self):
        choice = self.select("openai-dot")
        with self.assertRaises(agents.Changed):
            self.send(choice, public_key=SECOND)
        for key, value in (("companyId", str(uuid4())), ("sourceSha", "9" * 40), ("revision", "9" * 64)):
            with self.assertRaises(agents.Changed):
                self.send(choice, case={**self.case, key: value})
        self.case["site"].branch = "other"
        with self.assertRaises(agents.Changed):
            self.send(choice)
        for token in ("", CANARY, "X" * 5000, choice["token"][3:], None):
            with self.assertRaises(agents.Changed):
                self.send({"token": token})
        with self.assertRaises(ValidationError):
            self.send(self.select("openai-dot"), key=CANARY)
        self.assertFalse(AgentEvent.objects.exists())
        self.matrix.assert_not_called()

    def test_holder_revalidated_after_live_room_lookup_no_send_on_scope_or_flag_change(self):
        choice = self.select("openai-dot")
        with self.assertRaises(agents.Changed):
            self.send(choice, revalidate=lambda: {**self.case, "id": "9" * 64})
        def revoke():
            self.members[0] = replace(self.members[0], revision="different")
            return self.case
        with self.assertRaises(agents.Changed):
            self.send(self.select("openai-dot"), revalidate=revoke)
        self.matrix.assert_not_called()
        self.assertEqual(agents.options(**self.kw)["agents"], [])

    def test_issued_token_expires_and_disabling_provider_stops_dispatch(self):
        with patch("time.time", return_value=100):
            choice = self.select("openai-dot")
        with self.assertRaises(agents.Changed):
            self.send(choice)
        valid = self.select("openai-dot")
        with self.settings(ARTICLES_RECOVERY_SEND_ENABLED=False), self.assertRaises(agents.Changed):
            self.send(valid)
        self.matrix.assert_not_called()

    def test_two_devices_and_two_bots_cannot_send_while_a_trigger_is_in_flight(self):
        first = self.select("grok-bot")
        second = self.select("grok-bot", public_key=SECOND)
        different = self.select("openai-dot", public_key=SECOND)
        def trigger(url, body, headers, **kwargs):
            self.assertEqual(json.loads(body)["message"], first["preview"])
            self.assertEqual(self.send(second, public_key=SECOND)["state"], "preparing")
            with self.assertRaises(agents.Changed):
                self.send(different, public_key=SECOND)
            return WebhookResponse(200, b"")
        self.post.side_effect = trigger
        self.assertEqual(self.send(first)["state"], "sent")
        self.assertEqual(self.send(second, public_key=SECOND)["state"], "sent")
        self.assertEqual(self.post.call_count, 1)
        self.matrix.assert_not_called()

    def test_grok_uncertain_trigger_no_replay_even_after_expiry(self):
        self.post.side_effect = CallbackEndpointError("timeout")
        choice = self.select("grok-bot")
        self.assertEqual(self.send(choice)["state"], "unknown")
        self.assertEqual(self.send(choice)["state"], "unknown")
        self.assertEqual(self.post.call_count, 1)
        with patch.object(agents.timezone, "now", return_value=timezone.now() + timedelta(minutes=31)):
            self.assertEqual(agents.status(**self.kw)["state"], "expired")
            self.assertEqual(agents.options(**self.kw)["agents"], [])

    def test_grok_early_and_duplicate_reply_outrank_timeout_without_rendering_user_content(self):
        def trigger(url, body, headers, **kwargs):
            for _ in range(2):
                grok.reply("grok-bot", json.loads(body)["request_id"], "fixed " + CANARY)
            raise CallbackEndpointError("timeout")
        self.post.side_effect = trigger
        choice = self.select("grok-bot")
        original = deepcopy(self.case)
        self.assertEqual(self.send(choice)["state"], "replied")
        self.assertEqual(agents.status(**self.kw)["state"], "replied")
        self.assertEqual(self.case, original)
        self.assertNotIn("untrusted", json.dumps(agents.options(**self.kw)))
        self.assertEqual(self.post.call_count, 1)

    def test_grok_positive_rejection_needs_a_new_reviewed_assignment_with_new_key(self):
        self.post.return_value = WebhookResponse(403, b"")
        choice = self.select("grok-bot")
        key = str(uuid4())
        self.assertEqual(self.send(choice, key=key)["state"], "rejected")
        retry = self.select("grok-bot")
        self.assertEqual(self.send(choice)["state"], "rejected")
        self.assertEqual(self.send(retry, key=key)["state"], "rejected")
        self.assertEqual(self.post.call_count, 1)
        self.post.return_value = WebhookResponse(200, b"")
        self.assertEqual(self.send(retry)["state"], "sent")
        self.assertEqual(self.post.call_count, 2)
        self.assertFalse(agents.options(**self.kw)["agents"])

    def test_crash_after_grok_rejection_needs_matching_transport_proof_before_retry(self):
        self.post.return_value = WebhookResponse(403, b"")
        choice = self.select("grok-bot")
        with patch.object(agents, "_finish", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            self.send(choice)
        receipt = AgentEvent.objects.get(source=agents.SOURCE)
        self.assertEqual(receipt.payload["state"], "preparing")
        options = agents.options(**self.kw)
        self.assertEqual(options["delivery"]["state"], "rejected")
        self.assertEqual([route["provider"] for route in options["agents"]], ["grok-bot"])
        retry = options["agents"][0]
        transport = AgentEvent.objects.get(source=grok.SOURCE)
        AgentEvent.objects.filter(pk=transport.pk).update(payload_hash="0" * 64)
        self.assertEqual(self.send(retry)["state"], "preparing")
        self.assertEqual(self.post.call_count, 1)
        AgentEvent.objects.filter(pk=transport.pk).update(payload_hash=transport.payload_hash)
        self.post.return_value = WebhookResponse(200, b"")
        self.assertEqual(self.send(retry)["state"], "sent")
        self.assertEqual(self.post.call_count, 2)

    def test_grok_retry_token_cannot_extend_a_deadline(self):
        self.post.return_value = WebhookResponse(403, b"")
        self.assertEqual(self.send(self.select("grok-bot"))["state"], "rejected")
        retry = self.select("grok-bot")
        with patch.object(agents.timezone, "now", return_value=timezone.now() + timedelta(minutes=31)):
            self.assertEqual(self.send(retry)["state"], "expired")
        self.assertEqual(self.post.call_count, 1)

    def test_muse_and_duet_use_only_reviewed_text_and_private_metadata_isolated_by_binding(self):
        for app in ("meta-muse", "claude-duet"):
            self.case["id"] = uuid4().hex * 2
            choice = self.select(app)
            self.assertEqual(self.send(choice)["state"], "queued")
            turn = inbox.next_message(app)
            self.assertEqual(turn["text"], choice["preview"])
            self.assertEqual(inbox.next_message(app), turn)
            self.assertEqual(agents.status(**self.kw)["state"], "queued")
            inbox.reply(app, turn["request_id"], "Fixed " + CANARY)
            self.assertEqual(agents.status(**self.kw)["state"], "replied")
            assignment = AgentEvent.objects.get(**agents._key(self.kw["user"], self.case))
            raw = json.dumps(assignment.payload)
            for secret in (choice["id"], choice["token"], choice["preview"], self.case["companyId"],
                           self.bindings[app].channel, self.case["sourceSha"], "untrusted", app):
                self.assertNotIn(secret, raw)
            self.members[:] = [r for r in self.members if r.app_id != app]
            receipt = agents.status(**self.kw)
            self.assertIsNone(receipt["installationId"])
            self.assertIsNone(receipt["channelId"])
        self.matrix.assert_not_called()
        self.post.assert_not_called()

    def test_muse_expiry_even_if_silent_never_promotes_or_resends(self):
        choice = self.select("meta-muse")
        self.send(choice)
        with patch.object(agents.timezone, "now", return_value=timezone.now() + timedelta(days=1, minutes=1)):
            self.assertEqual(agents.options(**self.kw)["delivery"]["state"], "expired")
            self.assertEqual(agents.options(**self.kw)["agents"], [])
            self.assertIsNone(inbox.next_message("meta-muse"))

    def test_matrix_requires_a_correlated_reply_not_a_poll_handoff_or_newer_unrelated_message(self):
        choice = self.select("openai-dot")
        self.assertEqual(self.send(choice)["state"], "sent")
        self.assertEqual(self.matrix.call_args.kwargs["body"]["body"], choice["preview"])
        self.assertEqual(agents.status(**self.kw)["state"], "sent")
        self.assertEqual(self.matrix.call_count, 1)
        event = {"event_id": "$reply", "sender": "@agent", "room_id": "!test", "origin_server_ts": 200,
                 "type": "m.room.message", "content": {"body": "fixed", "msgtype": "m.text",
                    "m.relates_to": {"m.in_reply_to": {"event_id": "$outbound"}}}}
        for other in ({"sender": "@other"}, {"room_id": "!other"}, {"type": dot_matrix.POLL_START},
                      {"state_key": ""}, {"unsigned": ["malformed"]}, {"unsigned": {"redacted_because": {}}},
                      {"unsigned": {"m.relations": {"m.replace": {}}}},
                      {"content": {**event["content"], dot_timeline.PRESENTATION: ["malformed"]}},
                      {"content": {"body": "unrelated", "msgtype": "m.text"}},
                      {"content": {**event["content"], dot_timeline.PRESENTATION: {"version": 1, "kind": "approval"}}}):
            self.matrix.return_value = {"chunk": [{**event, **other}]}
            self.assertEqual(agents.status(**self.kw, refresh=True)["state"], "sent")
        self.matrix.return_value = {"chunk": [event]}
        self.assertEqual(agents.status(**self.kw, refresh=True)["state"], "replied")

    def test_crash_after_persisting_inbox_request_reconciles_without_dispatch(self):
        choice = self.select("claude-duet")
        with patch.object(agents, "_finish", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            self.send(choice)
        self.assertEqual(self.send(choice)["state"], "queued")
        self.assertEqual(AgentEvent.objects.filter(source=inbox.SOURCE).count(), 1)
        message = inbox.next_message("claude-duet")
        self.assertEqual(message["text"], choice["preview"])
        self.assertEqual(agents.purge(self.case["site"].pk), 1)
        self.assertIsNone(agents.status(**self.kw))
        self.assertEqual(inbox.next_message("claude-duet"), message)

    def test_erasure_before_or_after_claim_cannot_resurrect_a_receipt(self):
        choice = self.select("openai-dot")
        with self.assertRaises(agents.Changed):
            agents.send(**self.kw, idempotency_key=str(uuid4()), action_token=choice["token"],
                        revalidate=lambda lock=False: None)
        self.assertFalse(AgentEvent.objects.exists())
        self.matrix.assert_not_called()

        def erased(*args, **kwargs):
            agents.purge(self.case["site"].pk)
            return {"event_id": "$outbound"}

        self.matrix.side_effect = erased
        with self.assertRaises(agents.Changed):
            self.send(choice)
        self.matrix.assert_called_once()
        self.assertFalse(AgentEvent.objects.exists())

    def test_ambiguous_matrix_crash_is_locked_and_purge_leaves_dm_history_untouched(self):
        choice = self.select("openai-dot")
        with patch.object(agents, "_finish", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            self.send(choice)
        with patch.object(agents.timezone, "now", return_value=timezone.now() + timedelta(minutes=3)):
            self.assertEqual(self.send(choice)["state"], "unknown")
        self.assertEqual(self.matrix.call_count, 1)
        self.assertFalse(agents.purge(uuid4()))
        self.assertEqual(agents.purge(self.case["site"].pk), 1)
        self.assertIsNone(agents.status(**self.kw))


@override_settings(ARTICLES_RECOVERY_ENABLED=True, ARTICLES_RECOVERY_SEND_ENABLED=True,
                   ARTICLES_RECOVERY_PROVIDERS=("openai-dot",), AGENT_RUNTIME_ENABLED=True,
                   AGENT_RUNTIME_NATIVE_ENABLED=True, COMMUNITY_CHAT_RELAY_URL="wss://chat.example.invalid",
                   CONTENT_FACTORY_URL="https://factory.example.invalid", CONTENT_FACTORY_API_KEY="synthetic",
                   CONTENT_FACTORY_READ_ONLY=False, MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED=False,
                   ROOT_URLCONF="community_chat.my_startup_urls")
class AgentOwnerTests(TestCase):
    """Real Chat credentials, founder membership, agent grant, DM receipt and HTTP facade."""
    mock_case = True

    def setUp(self):
        from django.contrib.auth import get_user_model
        from agent_runtime import native_installations
        from agent_runtime.models import AgentGrant, AgentInstallation
        from community_chat.account_sessions import issue_account_session
        from community_chat.models import CommunityChatDevice
        from founder_tools.models import StartupMembership, VibeRaisingCompany, VibeRaisingProfile
        from organizations.models import Organization
        from . import article_recovery_views as views
        from .website_models import WebsiteConnection

        # SQLite can reuse the same account ID after a test transaction rolls
        # back. Isolate that account's throttle counters without removing limits.
        self.enterContext(self.settings(CACHES={"default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": uuid4().hex}}))
        moment, community = timezone.now(), str(uuid4())
        user = get_user_model()
        self.owner, self.member = user.objects.bulk_create(
            [user(email=f"{uuid4().hex}@example.invalid") for _ in range(2)])
        self.org = Organization.objects.create(name="Example", domain="website.example.invalid")
        profile = VibeRaisingProfile.objects.create(user=self.owner, role="founder")
        self.company = VibeRaisingCompany.objects.create(profile=profile, name="Example", organization=self.org,
                                                    membership_policy=VibeRaisingCompany.SHARED_ACCESS)
        self.memberships = StartupMembership.objects.bulk_create([StartupMembership(company=self.company,
            user=actor, source="fixture", joined_at=moment) for actor in (self.owner, self.member)])
        self.site = WebsiteConnection.objects.create(organization=self.org, authorized_by=self.owner,
            repository_id=42, github_repo="private/project", branch="release", installation_id="734")
        self.case = {**fixture()["case"], "site": self.site, "companyId": str(self.company.pk),
                     "head": "", "op": Obj(receipt={}, updated_at=moment)}
        self.enterContext(self.settings(ARTICLES_RECOVERY_ORGANIZATIONS=(str(self.org.pk),),
            AGENT_RUNTIME_NATIVE_COMMUNITIES={community: {"relay_url": "https://chat.example.invalid"}}))
        self.headers, self.sessions = [], []
        for actor, key in ((self.owner, DEVICE), (self.member, SECOND)):
            device = CommunityChatDevice.objects.create(user=actor, public_key=key, status="verified",
                                                        verified_at=moment, platform="desktop")
            credentials = issue_account_session(actor, Obj(client_id=device.client_id, public_key=key,
                installation_id=device.installation_id, platform=device.platform,
                origin="https://chat.example.invalid", device_name="synthetic"))
            self.sessions.append(credentials)
            self.headers.append({"HTTP_AUTHORIZATION": "Bearer " + credentials.access_token,
                                 "HTTP_X_MLAI_PUBLIC_KEY": key})
        self.bot = AgentInstallation.objects.create(owner=self.owner, app_id="openai-dot", community_id=community,
            owner_device=CommunityChatDevice.objects.get(user=self.owner), name="Aster", public_key="3"*64,
            owner_attestation=["synthetic"], state="active", is_active=True)
        self.grant = AgentGrant.objects.create(installation=self.bot, scopes=native_installations.DOT_SCOPES,
            resources=[f"community:{community}:channel:{uuid4()}"], expires_at=moment + timedelta(days=1))
        self.room = matrix()
        self.enterContext(patch("community_chat.onboarding.require_community_access"))
        self.enterContext(patch("community_chat.email_change.retired_signer", return_value=False))
        self.enterContext(patch.object(routes.bridge_signin, "require_connected"))
        self.enterContext(patch.object(dot_matrix, "configured_binding", return_value=self.room))
        self.enterContext(patch.object(native_installations, "sources_available", return_value=True))
        self.verify = self.enterContext(patch.object(dot_matrix.Binding, "verify_room"))
        self.send_dm = self.enterContext(patch.object(dot_matrix.Binding, "room_request", return_value={"event_id": "$owner"}))
        if self.mock_case:
            self.select = self.enterContext(patch.object(views.recovery, "selected", return_value=self.case))
            self.check = self.enterContext(patch.object(views.checks, "status", return_value={
                "state": "idle", "canCheck": True, "canContinue": False}))
            self.support = self.enterContext(patch.object(views.recovery, "support", return_value="available"))
        self.path = f"/vibe-marketing/website-connection/recovery/?company_id={self.company.pk}"

    def get(self):
        response = self.client.get(self.path, **self.headers[0])
        self.assertEqual(response.status_code, 200, response.content[:200])
        self.assertEqual(response["Cache-Control"], "private, no-store")
        return response.json()["case"]

    def post(self, body, actor=0):
        return self.client.post(self.path, data=json.dumps(body), content_type="application/json",
                                **self.headers[actor])

    def request_body(self, card):
        return {"action": "send", "token": card["agents"][0]["token"], "caseId": card["id"],
                "revision": card["revision"], "idempotencyKey": str(uuid4())}

    def advice_history(self):
        return list(AgentEvent.objects.filter(source=agents.metrics.SOURCE, payload__event="advice")
                    .order_by("pk").values_list("payload__outcome", flat=True))

    def verification_lease(self):
        from . import article_recovery as recovery, article_recovery_checks as checks
        from .models import OrganizationContentConfig
        from .website_connections import contract_for
        OrganizationContentConfig.objects.create(organization=self.org, website_connection=self.site,
                                                 github_repo=self.site.github_repo)
        self.enterContext(self.settings(ARTICLES_RECOVERY_CHECK_ENABLED=True, ROO_API_KEY="fixture-service-key"))
        self.case["request"] = {}
        self.case["run"] = Obj(run_id="setup-one")
        self.enterContext(patch.object(checks, "_resolve", return_value=self.case))
        self.enterContext(patch.object(checks, "_target", return_value={
            "origin": self.site.site_url, "listing": "/blog/", "action": "connect"}))
        job = self.site.operations.create(action=checks.ACTION, generation=self.site.generation,
            state="ac_verifying", attempts=1, next_attempt_at=timezone.now() + timedelta(minutes=1),
            idempotency_key=uuid4().hex, payload={"sha": "c" * 40, "challenge": uuid4().hex * 2})
        job.payload["binding"] = recovery.digest(checks._body(job, self.case, job.payload["sha"]))
        job.save(update_fields=["payload"])
        params = {k: v for k, v in contract_for(self.site).items() if k not in ("app_root", "branch")}
        params.update(operation_id=str(job.pk), operation_attempt=1, deletion_epoch=0, action="read",
                      expected_source_sha=job.payload["sha"])
        return job, params

    def worker_read(self, params, *, token=False, head=False):
        from rest_framework.test import APIRequestFactory
        from .website_views import WebsiteConnectionAuthorizeView
        from .service_views import ContentFactoryTokenView
        view = ContentFactoryTokenView if token else WebsiteConnectionAuthorizeView
        factory = APIRequestFactory()
        req = (factory.head if head else factory.get)("/worker-read/", params, HTTP_X_API_KEY="fixture-service-key")
        return view.as_view()(req)

    def test_only_plain_worker_read_can_use_a_verification_lease(self):
        from .website_connections import authority_guard
        from .website_contract import WebsiteAuthorityError
        from .website_operations import reserve_workflow_operation, validate_operation
        from .website_tokens import mint_website_token
        job, params = self.verification_lease()
        with patch("integrations.services.github_app.create_installation_access_token") as mint:
            with self.assertRaises(WebsiteAuthorityError), authority_guard(params, action="read"):
                self.fail("A generic read admitted a verification credential.")
            with self.assertRaises(WebsiteAuthorityError):
                reserve_workflow_operation(self.site, workflow="article_system_setup",
                    payload={**params, "client_request_id": uuid4().hex})
            with self.assertRaises(WebsiteAuthorityError):
                mint_website_token({**params, "permission_mode": "read"})
            for flags in ({"worker_cleanup": True}, {"restoration": True}, {"draft_resume_id": "other"},
                          {"cancellation": True}, {"cancellation_receipt": True}):
                with self.assertRaises(WebsiteAuthorityError):
                    validate_operation(self.site, params, recovery_read=True, **flags)
            for change in ({"job_id": "other"}, {"run_id": ""}, {"setup_run_id": "other"},
                           {"permission_profile": "ci_evidence"}, {"permission_profile": "workflow_files"},
                           {"permission_mode": "write"}, {"connection_target_id": "other"},
                           {"action": "setup"}, {"action": "ci_attestation"}, {"action": "verified_setup_recovery"},
                           {"expected_source_sha": "0" * 40}, {"branch": "other"}, {"app_root": "other"},
                           {"action": ["preview", "read"]}, {"operation_attempt": [9, 1]},
                           {"preflight": "0"}, {"client_request_id": "reserve"}):
                with self.subTest(change=change):
                    for token in (False, True):
                        reply = self.worker_read({**params, "permission_mode": "read", **change}, token=token)
                        self.assertIn(reply.status_code, (400, 409))
                        self.assertNotIn("article_recheck_binding", reply.data)
                        self.assertNotIn("github_token", reply.data)
            for key in ("action", "domain", "repository_id", "deletion_epoch", "expected_source_sha"):
                self.assertEqual(self.worker_read({k: v for k, v in params.items() if k != key}).status_code, 409)
            self.assertEqual(self.worker_read(params, token=True).status_code, 409)
            for token in (True, False):
                reply = self.worker_read({**params, "permission_mode": "read"}, token=token, head=True)
                self.assertEqual(reply.status_code, 409)
            mint.assert_not_called()
        reply = self.worker_read(params)
        self.assertEqual(reply.status_code, 200, reply.data)
        self.assertEqual(reply.data["article_recheck_binding"], job.payload["binding"])
        self.assertEqual(self.site.operations.count(), 1)
        normal = self.site.operations.create(action="workflow", state="running", generation=self.site.generation,
            idempotency_key=uuid4().hex, payload={"attempt": 1, "workflow": "repo_scan"})
        with authority_guard({**params, "operation_id": str(normal.pk)}, action="read") as ordinary:
            self.assertFalse(hasattr(ordinary, "_article_recheck_binding"))
        legacy = self.worker_read({**params, "operation_id": str(normal.pk), "job_id": "ordinary"})
        self.assertEqual(legacy.status_code, 200)
        self.assertNotIn("article_recheck_binding", legacy.data)

    def test_verification_head_check_cannot_replace_the_current_website_snapshot(self):
        job, params = self.verification_lease()
        saved = self.site.scan_snapshots.create(generation=self.site.generation, run_id="current",
            source_sha=self.case["sourceSha"], fingerprint="4" * 64, detector_version="github_head")
        with patch("content_factory.website_connections.verify_repository_head") as verify_head:
            reply = self.worker_read(params)
            self.assertEqual(reply.status_code, 200, reply.data)
            self.assertEqual(reply.data["article_recheck_binding"], job.payload["binding"])
            self.assertEqual(verify_head.call_args.args[1], params["expected_source_sha"])
            self.assertEqual(self.site.scan_snapshots.get().pk, saved.pk)
            self.assertEqual(self.site.scan_snapshots.get().source_sha, self.case["sourceSha"])

    def test_read_token_has_two_live_fences_and_revoke_on_race(self):
        from .website_operations import validate_operation
        job, params = self.verification_lease()
        params["permission_mode"] = "read"
        issued = Obj(token="synthetic", as_content_factory_payload=lambda **kw: {"github_token": "synthetic"})
        mint = self.enterContext(patch("integrations.services.github_app.create_installation_access_token",
            return_value=issued))
        revoke = self.enterContext(patch("integrations.http_client.delete"))
        with patch("content_factory.website_operations.validate_operation", wraps=validate_operation) as validate:
            reply = self.worker_read(params, token=True)
            self.assertEqual(reply.status_code, 200, reply.data)
            self.assertEqual(reply.data["permission_mode"], "read")
            self.assertEqual(reply.data["permission_profile"], "repository")
            self.assertEqual(validate.call_count, 4)  # Before and under lock, before and after minting.
            self.assertTrue(all(call.kwargs.get("recovery_read") is True for call in validate.call_args_list))
            self.assertEqual(mint.call_args.kwargs["permission_mode"], "read")
            self.assertFalse(mint.call_args.kwargs["use_cache"])
            revoke.assert_not_called()

        def expire(**kwargs):
            job.state = "ac_unknown"
            job.save(update_fields=["state"])
            return issued

        mint.side_effect = expire
        reply = self.worker_read(params, token=True)
        self.assertEqual(reply.status_code, 409)
        self.assertNotIn("github_token", reply.data)
        revoke.assert_called_once()
        self.assertFalse(self.site.scan_snapshots.exists())

    def test_replacing_a_verification_lease_during_credential_issuance_is_not_a_renewal(self):
        from . import article_recovery as recovery, article_recovery_checks as checks
        job, params = self.verification_lease()
        def replace_lease(**kwargs):
            job.payload["challenge"] = uuid4().hex * 2
            job.payload["binding"] = recovery.digest(checks._body(job, self.case, job.payload["sha"]))
            job.save(update_fields=["payload"])
            return Obj(token="synthetic", as_content_factory_payload=lambda **kw: {"github_token": "synthetic"})

        with patch("integrations.services.github_app.create_installation_access_token", side_effect=replace_lease), \
                patch("integrations.http_client.delete") as revoke:
            reply = self.worker_read({**params, "permission_mode": "read"}, token=True)
            self.assertEqual(reply.status_code, 409)
            self.assertNotIn("github_token", reply.data)
            revoke.assert_called_once()

    def test_a_verification_credential_is_withheld_if_the_revocation_index_is_missing(self):
        from . import website_tokens
        job, params = self.verification_lease()
        target = website_tokens.token_index_key(self.site.pk, f"operation:{job.pk}")
        store = website_tokens.cache.set

        def lose_reference(key, value, **kwargs):
            return False if key == target else store(key, value, **kwargs)

        issued = Obj(token="synthetic", as_content_factory_payload=lambda **kw: {"github_token": "synthetic"})
        with patch.object(website_tokens.cache, "set", side_effect=lose_reference), \
                patch("integrations.services.github_app.create_installation_access_token", return_value=issued), \
                patch("integrations.http_client.delete") as revoke:
            reply = self.worker_read({**params, "permission_mode": "read"}, token=True)
            self.assertEqual(reply.status_code, 409)
            self.assertNotIn("github_token", reply.data)
            revoke.assert_called_once()

    def test_owner_can_review_then_send_once_via_real_chat_session_and_reopen(self):
        card = self.get()
        self.assertEqual(len(card["agents"]), 1)
        self.assertEqual(card["agents"][0]["id"], str(self.bot.pk))
        self.assertEqual(card["agents"][0]["preview"], card["brief"])
        self.assertNotIn("private/project", json.dumps(card))
        self.assertNotIn("untrusted", json.dumps(card))
        self.verify.assert_not_called()
        self.send_dm.assert_not_called()
        self.assertFalse(AgentEvent.objects.filter(source=agents.SOURCE).exists())
        body = self.request_body(card)
        self.assertEqual(self.post({**body, "text": CANARY}).status_code, 400)
        self.assertEqual(self.post(body).status_code, 200)
        self.assertEqual(self.post(body).status_code, 200)
        self.verify.assert_called_once()
        self.send_dm.assert_called_once()
        self.assertEqual(self.send_dm.call_args.kwargs["body"]["body"], card["brief"])
        self.assertEqual(AgentEvent.objects.filter(source=agents.SOURCE).count(), 1)
        reopened = self.get()
        self.assertEqual(reopened["delivery"]["state"], "sent")
        self.assertEqual(reopened["delivery"]["installationId"], str(self.bot.pk))
        self.assertEqual(reopened["delivery"]["channelId"], self.room.channel)
        self.assertEqual(reopened["agents"], [])
        self.site.refresh_from_db()
        self.assertEqual((self.site.generation, self.site.state), (1, "connected"))

    def test_ambiguous_advice_history_is_idempotent_and_contains_no_identifying_data(self):
        self.send_dm.side_effect = dot_matrix.BridgeUnavailable()
        card = self.get()
        self.assertEqual(self.advice_history(), [])
        body = self.request_body(card)
        for _ in range(2):
            self.assertEqual(self.post(body).json()["case"]["delivery"]["state"], "unknown")
        self.send_dm.assert_called_once()
        self.assertEqual(self.advice_history(), ["preparing", "unknown"])
        record = AgentEvent.objects.get(source=agents.SOURCE)
        for payload in AgentEvent.objects.filter(source=agents.metrics.SOURCE).values_list("payload", flat=True):
            self.assertEqual(payload["mode"], "steps")
            for private in (card["brief"], card["id"], card["revision"], str(self.bot.pk), self.room.channel,
                            body["token"], self.bot.name, self.bot.app_id, record.payload["tx"], self.owner.email,
                            str(self.site.pk), str(self.company.pk), self.site.github_repo, "untrusted"):
                self.assertNotIn(private, json.dumps(payload))

    def test_explicit_reply_refresh_is_bounded_and_does_not_mutate_receipts_or_metrics(self):
        self.assertEqual(self.post(self.request_body(self.get())).status_code, 200)
        self.send_dm.return_value = {"chunk": [{"event_id": "$reply", "sender": "@agent", "room_id": "!test",
            "origin_server_ts": 200, "type": "m.room.message", "content": {"body": CANARY, "msgtype": "m.text",
                "m.relates_to": {"m.in_reply_to": {"event_id": "$owner"}}}}]}
        before = list(AgentEvent.objects.order_by("pk").values())
        for _ in range(6):
            response = self.client.get(self.path + "&refresh=1", **self.headers[0])
            self.assertEqual(response.json()["case"]["delivery"]["state"], "replied")
            self.assertNotIn("untrusted", response.content.decode())
        self.assertEqual(self.client.get(self.path + "&refresh=1", **self.headers[0]).status_code, 429)
        self.assertEqual(self.get()["delivery"]["state"], "sent")
        self.assertEqual(self.send_dm.call_count, 7)
        self.assertEqual(before, list(AgentEvent.objects.order_by("pk").values()))

    def test_no_dm_disclosure_when_grant_changes_during_explicit_reply_refresh(self):
        self.assertEqual(self.post(self.request_body(self.get())).status_code, 200)
        def revoked(*args, **kwargs):
            self.grant.revoked_at = timezone.now()
            self.grant.save(update_fields=["revoked_at"])
            return {"chunk": []}

        self.send_dm.side_effect = revoked
        response = self.client.get(self.path + "&refresh=1", **self.headers[0])
        self.assertEqual(response.status_code, 409)
        self.assertNotIn(self.room.channel, response.content.decode())
        self.assertIsNone(self.get()["delivery"]["channelId"])

    def private_bot(self, provider, link):
        self.bot.app_id = provider
        self.bot.native_cursor = {link.KEY: {}}
        self.bot.save(update_fields=["app_id", "native_cursor"])
        self.grant.scopes = [routes.native_providers.PRIVATE_DM_SCOPE]
        self.grant.save(update_fields=["scopes"])
        _, revision, *_ = link._context(self.bot)
        self.bot.native_cursor = {link.KEY: {
            "nonce": uuid4().hex, "context": revision, "channel": self.room.channel}}
        self.bot.save(update_fields=["native_cursor"])

    @override_settings(ARTICLES_RECOVERY_PROVIDERS=("meta-muse", "claude-duet"),
        AGENT_RUNTIME_PRIVATE_INBOX_FILE="", AGENT_RUNTIME_PRIVATE_INBOX_ALL_MEMBERS_ENABLED=True,
        AGENT_RUNTIME_PRIVATE_INBOX_ALL_MEMBERS_PROVIDERS=("meta-muse", "claude-duet"))
    def test_private_inbox_over_http_requires_actual_exchange_and_honours_rekey(self):
        # The same registration cannot back two providers in production.
        # Mutate this synthetic row between independent cases to test both.
        relay = self.enterContext(patch.object(private_inbox_link.native_messaging,
            "owner_dm_channel", return_value=self.room.channel))
        for app in ("meta-muse", "claude-duet"):
            self.case["id"] = uuid4().hex * 2
            self.private_bot(app, private_inbox_link)
            self.assertFalse(self.get()["agents"])
            key = private_inbox_link.issue_key(self.bot, {"replace": False})
            scope = private_inbox_link.connector_scope(app, key.encode())
            self.assertIsNotNone(scope)
            self.bot.refresh_from_db()
            self.assertFalse(self.get()["agents"])
            binding = private_inbox_link.binding(self.bot, self.room.channel)
            inbox.send_text(binding, "Check my test connection.", uuid4().hex)
            turn = inbox.next_message(scope)
            inbox.reply(scope, turn["request_id"], "Connected.")
            relay.reset_mock()
            card = self.get()
            relay.assert_not_called()
            self.assertEqual([c["provider"] for c in card["agents"]], [app])
            body = self.request_body(card)
            self.assertEqual(self.post(body).json()["case"]["delivery"]["state"], "queued")
            turn = inbox.next_message(scope)
            self.assertEqual(turn["text"], card["brief"])
            inbox.reply(scope, turn["request_id"], CANARY)
            reply = self.get()
            self.assertEqual(reply["delivery"]["state"], "replied")
            self.assertNotIn("untrusted", json.dumps(reply))
            private_inbox_link.issue_key(self.bot, {"replace": True})
            self.assertIsNone(private_inbox_link.connector_scope(app, key.encode()))
            self.assertIsNone(self.get()["delivery"]["channelId"])
            self.assertEqual(self.post(body).status_code, 409)
            self.case["id"] = uuid4().hex * 2
            self.assertFalse(self.get()["agents"])
        self.send_dm.assert_not_called()

    @override_settings(ARTICLES_RECOVERY_PROVIDERS=("grok-bot",), AGENT_RUNTIME_GROK_ROUTINE_FILE="")
    def test_grok_trigger_and_correlated_reply_over_http_use_the_exact_registered_room(self):
        config = {"owner_id": str(self.owner.pk), "community_id": str(self.bot.community_id),
            "installation_id": str(self.bot.pk), "bot_id": "synthetic", "webhook_host": "routine.example.invalid",
            "webhook_url": "https://routine.example.invalid/inbox", "webhook_secret": uuid4().hex,
            "reply_token": uuid4().hex}
        self.enterContext(self.settings(AGENT_RUNTIME_GROK_ROUTINE_PILOT=config))
        relay = self.enterContext(patch.object(grok_routine_link.native_messaging,
            "owner_dm_channel", return_value=self.room.channel))
        hook = self.enterContext(patch.object(grok.webhook_transport, "post_webhook",
            return_value=WebhookResponse(200, b"")))
        self.private_bot("grok-bot", grok_routine_link)
        card = self.get()
        relay.assert_not_called()
        self.assertEqual([c["provider"] for c in card["agents"]], ["grok-bot"])
        relay.return_value = str(uuid4())
        self.assertEqual(self.post(self.request_body(card)).status_code, 409)
        hook.assert_not_called()
        relay.return_value = self.room.channel
        body = self.request_body(self.get())
        self.assertEqual(self.post(body).json()["case"]["delivery"]["state"], "sent")
        self.assertEqual(self.post(body).status_code, 200)
        hook.assert_called_once()
        message = json.loads(hook.call_args.args[1])
        self.assertEqual(message["message"], card["brief"])
        scope = grok_routine_link.connector_scope(config["reply_token"].encode())
        grok.reply(scope, message["request_id"], CANARY)
        self.assertEqual(self.get()["delivery"]["state"], "replied")
        self.assertEqual(self.advice_history(), ["preparing", "rejected", "preparing", "sent"])
        self.assertEqual(self.post(body).json()["case"]["delivery"]["state"], "replied")
        self.assertEqual(self.advice_history(), ["preparing", "rejected", "preparing", "sent", "replied"])
        hook.assert_called_once()
        self.send_dm.assert_not_called()

    def test_teammate_without_private_agent_authority_cannot_read_or_send_and_removed_owner_denied(self):
        body = self.request_body(self.get())
        for response in (self.client.get(self.path, **self.headers[1]), self.post(body, actor=1)):
            self.assertIn(response.status_code, (403, 404))
            self.assertNotIn(str(self.bot.pk), response.content.decode())
        self.memberships[0].removed_at = timezone.now()
        self.memberships[0].save(update_fields=["removed_at"])
        self.assertEqual(self.post(body).status_code, 404)
        self.send_dm.assert_not_called()

    def test_a_valid_review_never_authorizes_repository_or_tool_access(self):
        body = self.request_body(self.get())
        for extra in ({"action": "patch"}, {"action": "investigate"}, {"mode": "patch"},
                      {"mode": "investigate"}, {"tools": ["shell"]}, {"repository": "other/site"},
                      {"channelId": self.room.channel}, {"preview": CANARY}, {"provider": "openai-dot"}):
            self.assertEqual(self.post({**body, **extra}).status_code, 400)
        self.assertFalse(AgentEvent.objects.filter(source=agents.SOURCE).exists())
        self.verify.assert_not_called()
        self.send_dm.assert_not_called()

    @override_settings(ARTICLES_RECOVERY_PROVIDERS=("grok-bot", "meta-muse"),
                       AGENT_RUNTIME_GROK_ROUTINE_FILE="", AGENT_RUNTIME_GROK_ROUTINE_PILOT={},
                       AGENT_RUNTIME_PRIVATE_INBOX_FILE="")
    def test_direct_pilots_stay_separate_from_routine_and_inbox_authority(self):
        self.grant.scopes = [routes.native_providers.PRIVATE_DM_SCOPE]
        self.grant.save(update_fields=["scopes"])
        self.enterContext(patch.object(routes.bridge_signin, "enabled_for_owner", return_value=True))
        for app in ("grok-bot", "meta-muse"):
            self.case["id"] = uuid4().hex * 2
            self.bot.app_id = app
            self.bot.save(update_fields=["app_id"])
            room = replace(self.room, app_id=app)
            with patch.object(dot_matrix, "configured_binding", return_value=room):
                with self.settings(ARTICLES_RECOVERY_DIRECT_PROVIDERS=()):
                    self.assertFalse(self.get()["agents"])
                with self.settings(ARTICLES_RECOVERY_DIRECT_PROVIDERS=(app,)):
                    card = self.get()
                    self.assertFalse(card["agents"][0]["inbox"])
                    self.assertEqual(card["agents"][0]["mode"], "steps")
                    body = self.request_body(card)
                    with self.settings(ARTICLES_RECOVERY_DIRECT_PROVIDERS=()):
                        self.assertEqual(self.post(body).status_code, 409)
                    self.assertEqual(self.post(body).json()["case"]["delivery"]["state"], "sent")
                    self.assertEqual(self.send_dm.call_args.kwargs["body"]["body"], card["brief"])
        self.assertEqual(self.send_dm.call_count, 2)

    def test_changed_grant_or_expired_session_cannot_use_token(self):
        body = self.request_body(self.get())
        self.grant.generation += 1
        self.grant.save(update_fields=["generation"])
        self.assertEqual(self.post(body).status_code, 409)
        session = self.sessions[0].session
        session.revoked_at = timezone.now()
        session.save(update_fields=["revoked_at"])
        self.assertEqual(self.post(body).status_code, 401)
        self.send_dm.assert_not_called()

    def test_bearer_cannot_substitute_another_verified_device_of_same_owner(self):
        from community_chat.models import CommunityChatDevice
        body = self.request_body(self.get())
        other = CommunityChatDevice.objects.create(user=self.owner, public_key="7" * 64,
            status="verified", verified_at=timezone.now(), platform="desktop")
        self.headers[0]["HTTP_X_MLAI_PUBLIC_KEY"] = other.public_key
        for response in (self.client.get(self.path, **self.headers[0]), self.post(body)):
            self.assertEqual(response.status_code, 401)
            self.assertNotIn(str(self.bot.pk), response.content.decode())
        self.headers[0].pop("HTTP_X_MLAI_PUBLIC_KEY")
        card = self.get()
        self.assertEqual(card["agents"], [])
        self.assertTrue(card["brief"])
        self.assertEqual(self.post(body).status_code, 401)
        self.verify.assert_not_called()
        self.send_dm.assert_not_called()

    def test_logout_during_live_room_check_stops_before_send(self):
        def logout():
            session = self.sessions[0].session
            session.revoked_at = timezone.now()
            session.save(update_fields=["revoked_at"])

        self.verify.side_effect = logout
        self.assertEqual(self.post(self.request_body(self.get())).status_code, 401)
        self.verify.assert_called_once()
        self.send_dm.assert_not_called()
        self.assertEqual(AgentEvent.objects.get(source=agents.SOURCE).payload["state"], "rejected")

    @override_settings(COMMUNITY_CHAT_ALLOWED_ORIGINS=["https://chat.example.invalid"])
    def test_cookie_requires_matching_browser_key_and_origin(self):
        from community_chat.account_cookies import ACCESS_COOKIE
        body = self.request_body(self.get())
        self.client.cookies[ACCESS_COOKIE] = self.sessions[0].access_token
        self.headers[0].pop("HTTP_AUTHORIZATION")
        self.headers[0]["HTTP_X_MLAI_PUBLIC_KEY"] = SECOND
        self.assertEqual(self.client.get(self.path, **self.headers[0]).status_code, 401)
        self.headers[0]["HTTP_X_MLAI_PUBLIC_KEY"] = DEVICE
        self.assertEqual(self.post(body).status_code, 401)
        self.headers[0]["HTTP_ORIGIN"] = "https://other.example.invalid"
        self.assertEqual(self.post(body).status_code, 401)
        self.send_dm.assert_not_called()
        self.headers[0]["HTTP_ORIGIN"] = "https://chat.example.invalid"
        self.assertEqual(self.post(body).status_code, 200)
        self.send_dm.assert_called_once()

    @override_settings(ARTICLES_RECOVERY_SUPPORT_ENABLED=True)
    def test_only_advice_and_staff_support_available_when_factory_not_writable(self):
        from . import article_recovery_views as views
        request_check = self.enterContext(patch.object(views.checks, "request_check"))
        consume = self.enterContext(patch.object(views.checks, "consume"))
        for index, unavailable in enumerate(({"CONTENT_FACTORY_READ_ONLY": True}, {"CONTENT_FACTORY_URL": ""})):
            with self.subTest(unavailable=unavailable), self.settings(**unavailable):
                self.case["id"] = str(index) * 64
                self.check.return_value = {"state": "idle", "canCheck": True, "canContinue": False}
                card = self.get()
                self.assertFalse(card["check"]["canCheck"])
                body = self.request_body(card)
                action = {k: v for k, v in body.items() if k != "token"}
                self.assertEqual(self.post({**body, "extra": True}).status_code, 503)
                self.assertEqual(self.post({**action, "action": "support"}).status_code, 200)
                self.support.assert_any_call(self.case, request=True)
                self.assertEqual(self.post(body).status_code, 200)
                self.assertEqual(self.post({**action, "action": "check"}).status_code, 503)
                self.check.return_value = {"state": "verified", "canCheck": False, "canContinue": True}
                self.assertFalse(self.get()["check"]["canContinue"])
                self.assertEqual(self.post({**action, "action": "continue"}).status_code, 503)
        self.assertEqual(self.send_dm.call_count, 2)
        request_check.assert_not_called()
        consume.assert_not_called()
