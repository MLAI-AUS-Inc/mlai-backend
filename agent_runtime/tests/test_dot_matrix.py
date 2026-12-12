import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.http import Http404
from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from agent_runtime import dot_matrix, event_webhooks
from agent_runtime.native_views import NativeConversationView


CHANNEL = "9ff24666-30c0-4b13-a245-e0abe72d35ef"
ROOM = "!dot:matrix.invalid"
HUMAN = "@human:matrix.invalid"
DOT = "@dot:matrix.invalid"


def event(event_id, sender=DOT, kind="m.room.message", content=None, at=2500):
    return {"event_id": event_id, "room_id": ROOM, "sender": sender, "type": kind,
            "origin_server_ts": at, "content": content or {"msgtype": "m.text", "body": "Ready."}}


def members(*joined, invited=()):
    return {"chunk": [{"type": "m.room.member", "state_key": user, "content": {"membership": membership}}
                      for membership, users in (("join", joined), ("invite", invited)) for user in users]}


def poll():
    return event("$poll", kind=dot_matrix.POLL_START, content={"au.mlai.dot.presentation": {"version": 1, "kind": "question"}, dot_matrix.POLL_START: {
        "max_selections": 1, "question": {dot_matrix.TEXT: "Which file should I summarize?"},
        "answers": [{"id": "accept", dot_matrix.TEXT: "First file"},
                    {"id": "decline", dot_matrix.TEXT: "Second file"}]}})


class DotMatrixTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("agent_runtime.bridge_signin.has_link_history", return_value=False))
        self.binding = dot_matrix.Binding("https://matrix.invalid", CHANNEL, ROOM, HUMAN, DOT, 2000, "synthetic-token")

    def test_binding_requires_exact_owner_and_retires_watch_only_after_acceptance(self):
        installation = SimpleNamespace(pk="dot", owner_id=1, app_id="openai-dot", community_id="test")
        with TemporaryDirectory() as directory, override_settings(AGENT_RUNTIME_NATIVE_ENABLED=True,
                AGENT_RUNTIME_DOT_MATRIX_ORIGIN=self.binding.origin,
                AGENT_RUNTIME_DOT_MATRIX_BINDINGS_FILE=str(Path(directory) / "bindings.json")):
            path = Path(directory) / "bindings.json"
            entry = {"channel": CHANNEL, "room": ROOM, "human": HUMAN, "dot": DOT,
                     "token": "synthetic-token", "since_ms": 2000, "owner_id": 1}
            path.write_text(json.dumps({"dot": entry}))
            self.assertEqual(dot_matrix.configured_binding(installation), self.binding)
            with patch("agent_runtime.bridge_signin.has_link_history", return_value=True):
                self.assertIsNone(dot_matrix.configured_binding(installation))
            self.assertTrue(event_webhooks.native_mentions_allowed(SimpleNamespace(installation=installation)))
            path.write_text(json.dumps({"dot": {**entry, "retire_legacy_watch": True}}))
            self.assertFalse(event_webhooks.native_mentions_allowed(SimpleNamespace(installation=installation)))
            path.write_text(json.dumps({"dot": {**entry, "owner_id": 2}}))
            with self.assertRaises(dot_matrix.BridgeUnavailable):
                dot_matrix.configured_binding(installation)

    @patch("agent_runtime.dot_matrix.requests.request")
    def test_relations_use_v1_while_messages_and_identity_use_v3(self, http):
        response = http.return_value.__enter__.return_value
        response.status_code = 200
        response.raw.read.return_value = b"{}"
        self.binding.request("GET", "account/whoami")
        self.binding.room_request("GET", "messages")
        self.binding.room_request("GET", "relations/%24sent/m.thread")
        self.binding.room_request("GET", "relations/%24poll/m.reference")
        self.assertEqual([call.args[1] for call in http.call_args_list], [
            "https://matrix.invalid/_matrix/client/v3/account/whoami",
            "https://matrix.invalid/_matrix/client/v3/rooms/%21dot%3Amatrix.invalid/messages",
            "https://matrix.invalid/_matrix/client/v1/rooms/%21dot%3Amatrix.invalid/relations/%24sent/m.thread",
            "https://matrix.invalid/_matrix/client/v1/rooms/%21dot%3Amatrix.invalid/relations/%24poll/m.reference",
        ])

    @patch.object(dot_matrix.Binding, "request")
    def test_wrong_room_members_deny_before_message_request(self, request):
        request.side_effect = [{"user_id": HUMAN}, members(DOT, HUMAN, "@guest:matrix.invalid")]
        with self.assertRaises(PermissionDenied):
            self.binding.verify_room()
        self.assertEqual(request.call_count, 2)

    @patch.object(dot_matrix.Binding, "request")
    def test_pending_guest_invitation_is_not_an_owner_only_room(self, request):
        request.side_effect = [{"user_id": HUMAN}, members(DOT, HUMAN, invited=("@guest:matrix.invalid",))]
        with self.assertRaises(PermissionDenied):
            self.binding.verify_room()
        self.assertEqual(request.call_count, 2)

    @patch.object(dot_matrix.Binding, "request")
    def test_exact_bridge_service_member_is_allowed_but_its_messages_are_ignored(self, request):
        bot = "@chatgptdotsbot:matrix.invalid"
        binding = dot_matrix.Binding(self.binding.origin, CHANNEL, ROOM, HUMAN, DOT, 2000,
                                     "synthetic-token", (bot,))
        request.side_effect = [{"user_id": HUMAN}, members(DOT, HUMAN, bot),
                               {"join_rule": "invite"}, {"history_visibility": "shared"}, None]
        binding.verify_room()
        self.assertFalse(binding.accepts(event("$service", bot)))

    @override_settings(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True)
    @patch("agent_runtime.native_views.get_object_or_404")
    @patch("agent_runtime.native_sources.current_device")
    @patch.object(dot_matrix, "available_room")
    @patch.object(dot_matrix, "recent_messages")
    def test_django_route_scopes_room_read_to_signed_in_installation_owner(
            self, messages, room, device, lookup):
        request = APIRequestFactory().get("/", HTTP_X_MLAI_PUBLIC_KEY="a" * 64)
        owner = SimpleNamespace(is_authenticated=True, is_active=True, pk=1)
        force_authenticate(request, user=owner)
        lookup.return_value.app_id = "openai-dot"
        room.return_value = self.binding
        messages.return_value = {"messages": []}
        response = NativeConversationView.as_view()(request, installation_id="dot", channel_id=CHANNEL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(lookup.call_args.kwargs, {"pk": "dot", "owner": owner, "app_id__in": ("openai-dot",)})
        device.assert_called_once_with(owner, public_key="a" * 64)
        room.assert_called_once_with(lookup.return_value, CHANNEL)
        messages.assert_called_once_with(self.binding)

    @override_settings(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True)
    @patch("agent_runtime.native_views.get_object_or_404", side_effect=Http404)
    @patch("agent_runtime.native_sources.current_device")
    @patch.object(dot_matrix, "available_room")
    def test_unavailable_installation_cannot_open_or_send_in_native_conversation(self, room, device, lookup):
        factory = APIRequestFactory()
        owner = SimpleNamespace(is_authenticated=True, is_active=True, pk=1)
        requests = [
            factory.get("/", HTTP_X_MLAI_PUBLIC_KEY="a" * 64),
            factory.post("/", {"text": "Hello", "transaction_id": "synthetic-request"}, format="json",
                         HTTP_X_MLAI_PUBLIC_KEY="a" * 64),
        ]
        for request in requests:
            force_authenticate(request, user=owner)
            response = NativeConversationView.as_view()(request, installation_id="unavailable", channel_id=CHANNEL)
            self.assertEqual(response.status_code, 404)
        self.assertEqual(lookup.call_count, 2)
        self.assertTrue(all(call.kwargs["app_id__in"] == ("openai-dot",) for call in lookup.call_args_list))
        device.assert_not_called()
        room.assert_not_called()

    @patch.object(dot_matrix.Binding, "request")
    def test_room_encryption_fails_closed(self, request):
        request.side_effect = [{"user_id": HUMAN}, members(DOT, HUMAN),
            {"join_rule": "invite"}, {"history_visibility": "invited"}, {"algorithm": "m.megolm.v1.aes-sha2"}]
        with self.assertRaises(dot_matrix.BridgeUnavailable):
            self.binding.verify_room()

    @patch.object(dot_matrix.Binding, "room_request")
    def test_read_only_exposes_recent_messages_from_bound_room_members(self, request):
        ending = event("$end", kind=dot_matrix.POLL_END,
            content={"m.relates_to": {"rel_type": "m.reference", "event_id": "$poll"}})
        request.return_value = {"chunk": [ending, poll(), event("$fresh", HUMAN),
            event("$guest", "@guest:matrix.invalid"), event("$before-link", at=1000)]}
        rows = dot_matrix.recent_messages(self.binding)["messages"]
        self.assertEqual([row["id"] for row in rows], ["$fresh", "$poll"])
        self.assertTrue(rows[-1]["closed"])
        self.assertEqual(rows[-1]["choices"][0], {"id": "accept", "label": "First file"})

    @patch.object(dot_matrix.Binding, "room_request")
    def test_vote_checks_provider_choices_and_uses_one_transaction_per_question(self, request):
        vote = event("$vote", HUMAN, dot_matrix.POLL_RESPONSE, {
            dot_matrix.POLL_RESPONSE: {"answers": ["decline"]},
            "m.relates_to": {"rel_type": "m.reference", "event_id": "$poll"}})
        request.side_effect = [poll(), {"chunk": []}, {"event_id": "$vote"}, vote]
        self.assertEqual(dot_matrix.vote(self.binding, "$poll", "decline"), {"event_id": "$vote"})
        args, kwargs = request.call_args_list[2]
        self.assertEqual(args[0], "PUT")
        self.assertTrue(args[1].startswith(f"send/{dot_matrix.POLL_RESPONSE}/mlai-vote-"))
        self.assertEqual(kwargs["body"][dot_matrix.POLL_RESPONSE], {"answers": ["decline"]})

        request.reset_mock()
        request.side_effect = [poll()]
        with self.assertRaises(ValidationError):
            dot_matrix.vote(self.binding, "$poll", "accept-always")
        self.assertEqual(request.call_count, 1)

        request.side_effect = [poll(), {"chunk": []}, {"event_id": "$vote"}, vote]
        with self.assertRaisesRegex(ValidationError, "did not record"):
            dot_matrix.vote(self.binding, "$poll", "accept")

    @patch.object(dot_matrix.Binding, "room_request")
    def test_retry_returns_the_original_matching_vote_even_after_provider_closure(self, request):
        relation = {"rel_type": "m.reference", "event_id": "$poll"}
        original = event("$decision", HUMAN, dot_matrix.POLL_RESPONSE, {
            dot_matrix.POLL_RESPONSE: {"answers": ["decline"]}, "m.relates_to": relation})
        close = event("$end", DOT, dot_matrix.POLL_END, {"m.relates_to": relation})
        other = event("$different", HUMAN, dot_matrix.POLL_RESPONSE, {
            dot_matrix.POLL_RESPONSE: {"answers": ["accept"]}, "m.relates_to": relation})
        for history in ([original], [close, original]):
            with self.subTest(history=history):
                request.reset_mock()
                request.side_effect = [poll(), {"chunk": history}]
                self.assertEqual(dot_matrix.vote(self.binding, "$poll", "decline"), {"event_id": "$decision"})
                self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "GET"])
        for history in ([close], [other], [original, other]):
            with self.subTest(history=history):
                request.reset_mock()
                request.side_effect = [poll(), {"chunk": history}]
                with self.assertRaisesRegex(ValidationError, "already been answered or closed"):
                    dot_matrix.vote(self.binding, "$poll", "decline")
                self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "GET"])

    @patch.object(dot_matrix.Binding, "room_request")
    def test_conversational_confirmation_stays_text(self, request):
        request.return_value = {"event_id": "$text"}
        dot_matrix.send_text(self.binding, "Yes", "synthetic-idempotency-key")
        self.assertEqual(request.call_args.args, ("PUT", "send/m.room.message/mlai-text-synthetic-idempotency-key"))
        self.assertEqual(request.call_args.kwargs["body"]["body"], "Yes")
        with self.assertRaises(ValidationError):
            dot_matrix.send_text(self.binding, "!dots accept x", "synthetic-idempotency-key")
        self.assertEqual(request.call_count, 1)

    @patch.object(dot_matrix.Binding, "room_request")
    def test_explicit_reply_in_thread_is_forwarded(self, request):
        answer = event("$answer", content={"msgtype": "m.text", "body": "For the shared channel.",
            "m.relates_to": {"rel_type": "m.thread", "event_id": "$sent", "m.in_reply_to": {"event_id": "$sent"}}})
        request.return_value = {"chunk": [event("$private"), poll(), answer]}
        self.assertEqual(dot_matrix.reply_to_shared_request(self.binding, "$sent"), "For the shared channel.")
        request.assert_called_once_with("GET", "relations/%24sent/m.thread", params={"limit": 50})

    @patch.object(dot_matrix.Binding, "room_request")
    def test_plain_reply_is_discovered_without_forwarding_the_quoted_body(self, request):
        relation = {"m.in_reply_to": {"event_id": "$sent"}}
        answer = event("$answer", content={"msgtype": "m.text",
            "body": "> <@me:example> private quotation\r\n> another line\r\n\r\nPublic answer.",
            "formatted_body": "<mx-reply>private quotation</mx-reply>Public answer.", "m.relates_to": relation})
        request.side_effect = [{"chunk": []}, {"chunk": [answer, event("$unrelated")], "end": "older"}]
        self.assertEqual(dot_matrix.reply_to_shared_request(self.binding, "$sent"), "Public answer.")
        args, kwargs = request.call_args
        self.assertEqual(args, ("GET", "messages"))
        self.assertEqual(kwargs["params"]["dir"], "b")
        self.assertEqual(kwargs["params"]["limit"], 50)
        self.assertEqual(json.loads(kwargs["params"]["filter"]), {"types": ["m.room.message"], "senders": [DOT]})

    @patch.object(dot_matrix.Binding, "room_request")
    def test_private_text_approvals_and_task_progress_stay_in_the_dm(self, request):
        direct = {"m.in_reply_to": {"event_id": "$sent"}}
        thread = {"rel_type": "m.thread", "event_id": "$sent"}
        content = {"msgtype": "m.text", "body": "Private", "m.relates_to": direct}
        invalid_relations = [
            None, thread, {**thread, **direct, "is_falling_back": True},
            {**direct, "m.in_reply_to": {"event_id": "$other"}},
            {**direct, "m.in_reply_to": {"event_id": "$sent", "com.beeper.cross_room_id": "!other:example"}},
            {**thread, "m.in_reply_to": {"event_id": "$other"}}, {**thread, **direct, "event_id": "$other"},
            {**direct, "rel_type": "m.replace", "event_id": "$sent"},
        ]
        events = [
            event("$other-owner", sender=HUMAN, content=content),
            {**event("$another-room", content=content), "room_id": "!other:example"},
            event("$stale", at=1, content=content), event("$unrelated"), poll(),
            event("$poll-text", kind=dot_matrix.POLL_START, content=content),
            event("$poll-fallback", content={**content, dot_matrix.POLL_START: {}}),
            event("$command", content={**content, "msgtype": "m.notice"}),
            event("$bad-quote", content={**content, "body": "> <@me:example> quoted only\nno separator"}),
            event("$quote-only", content={**content, "body": "> private\n\n"}),
        ]
        for relation in invalid_relations:
            events.append(event("$invalid", content={**content, "m.relates_to": relation}))
        request.return_value = {"chunk": events}
        self.assertIsNone(dot_matrix.reply_to_shared_request(self.binding, "$sent"))
        self.assertEqual(request.call_count, 2)

    @patch.object(dot_matrix.Binding, "room_request")
    def test_shared_reply_lookup_is_bounded(self, request):
        request.side_effect = [{"chunk": []}, {"chunk": [event("$unrelated")] * 51}]
        with self.assertRaises(dot_matrix.BridgeUnavailable):
            dot_matrix.reply_to_shared_request(self.binding, "$sent")
        self.assertEqual(request.call_count, 2)
