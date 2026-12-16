"""Exercise the verified owner route through the actual Matrix request payload."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from agent_runtime import dot_interactions, dot_matrix as matrix, dot_timeline
from agent_runtime.native_reactions import validate_reaction
from agent_runtime.native_views import NativeConversationView
from agent_runtime.tests.test_dot_matrix import CHANNEL, DOT, HUMAN, ROOM, event, poll

TXN = "test-message-transaction"
PROVIDER_OWNER = "@verified-owner:matrix.invalid"


def reaction(event_id="$mine", target="$root", emoji="👍", sender=HUMAN):
    return event(event_id, sender, "m.reaction", {"m.relates_to": {
        "rel_type": "m.annotation", "event_id": target, "key": emoji,
    }})


class DotInteractionTests(SimpleTestCase):
    def setUp(self):
        self.binding = matrix.Binding("https://matrix.invalid", CHANNEL, ROOM, HUMAN, DOT, 2000,
                                      "synthetic", act_as=HUMAN, provider_owner=PROVIDER_OWNER)
        self.room = self.enterContext(patch.object(matrix.Binding, "room_request"))
        self.enterContext(patch("agent_runtime.native_sources.require_native"))
        self.enterContext(patch("agent_runtime.native_sources.current_device"))
        self.enterContext(patch("agent_runtime.native_views.get_object_or_404",
                                return_value=SimpleNamespace(app_id="openai-dot", owner_id=1)))
        self.enterContext(patch.object(matrix, "available_room", return_value=self.binding))
        self.connected = self.enterContext(patch("agent_runtime.bridge_signin.require_connected"))
        self.enterContext(patch("agent_runtime.bridge_signin.connection", return_value="connected"))

    def invoke(self, body=None):
        factory = APIRequestFactory()
        headers = {"HTTP_X_MLAI_PUBLIC_KEY": "a" * 64}
        request = (factory.get("/", {"presentation": 2}, **headers) if body is None
                   else factory.post("/", body, format="json", **headers))
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True, is_active=True, pk=1))
        return NativeConversationView.as_view()(request, installation_id="dot", channel_id=CHANNEL)

    def post(self, **fields):
        return self.invoke({"transaction_id": TXN, "binding_revision": self.binding.fingerprint(), **fields})

    def test_reply_transports_the_actual_selected_quote_and_exact_original_id(self):
        text = "Replying to assistant message $root (selected text, context only)\n> First option.\n\nPlease expand."
        target = event("$root")
        edit = event("$change", content={"msgtype": "m.text", "body": "* First option.",
            "m.relates_to": {"rel_type": "m.replace", "event_id": "$root"},
            "m.new_content": {"msgtype": "m.text", "body": "First option."}})
        target["unsigned"] = {"m.relations": {"m.replace": edit}}
        self.room.side_effect = [target, {"event_id": "$sent"}]
        result = self.post(text=text, reply_to="$root")
        self.assertEqual((result.status_code, result.data), (202, {"event_id": "$sent"}))
        self.assertEqual(self.room.call_args_list[0].args, ("GET", "event/%24root"))
        self.room.assert_called_with("PUT", "send/m.room.message/mlai-text-" + TXN, body={
            "msgtype": "m.text", "body": text, "m.relates_to": {"m.in_reply_to": {"event_id": "$root"}},
        })
        outbound = event("$sent", HUMAN, content=self.room.call_args.kwargs["body"])
        self.room.side_effect = [{"chunk": [outbound, target]}]
        page = self.invoke().data
        self.assertTrue(page["native_replies"])
        self.assertEqual(page["reaction_mode"], "matrix")
        self.assertEqual(page["messages"][0]["text"], "First option.")
        self.assertEqual(page["messages"][1]["reply_to"], "$root")
        self.assertEqual(page["messages"][1]["text"], text)

    def test_plain_send_legacy_reads_and_desktop_companion_remain_compatible(self):
        self.room.return_value = {"event_id": "$sent"}
        self.assertEqual(self.invoke({"text": "hi", "transaction_id": TXN}).status_code, 202)
        self.assertEqual(self.room.call_args.kwargs["body"], {"msgtype": "m.text", "body": "hi"})
        legacy = replace(self.binding, act_as="")
        self.room.return_value = {"chunk": [event("$hello")]}
        simple = matrix.recent_messages(legacy)
        self.assertEqual(set(simple), {"messages"})
        page = matrix.recent_messages(legacy, rich=True)
        self.assertTrue(page["native_replies"])
        self.assertNotIn("reaction_mode", page)
        with self.assertRaises(ValidationError):
            dot_interactions.react(legacy, "$hello", "🔥", TXN)

    def test_wrong_or_absent_binding_invalid_fields_and_disconnection_do_not_send(self):
        for field in ({"reply_to": "$root", "text": "hello"}, {"reaction_to": "$root", "emoji": "👍"}):
            self.assertEqual(self.invoke({**field, "transaction_id": TXN}).status_code, 409)
            self.assertEqual(self.post(**field, binding_revision="previous").status_code, 409)
            self.assertEqual(self.post(**field, choice="allow").status_code, 400)
        self.assertEqual(self.post(text="hello", reply_to=None).status_code, 400)
        self.assertEqual(self.post(text="!dots accept code", reply_to="$root").status_code, 400)
        self.assertEqual(self.post(text="🌻" * 3001, reply_to="$root").status_code, 400)
        self.assertEqual(self.post(reaction_to="$root", emoji="👍👍").status_code, 400)
        self.assertEqual(self.post(reaction_to="$root", emoji="👍", transaction_id="short").status_code, 400)
        self.connected.side_effect = PermissionDenied()
        self.assertEqual(self.post(reaction_to="$root", emoji="👍").status_code, 403)
        self.room.assert_not_called()

    def test_visibility_checks_for_replies_and_reactions(self):
        target = event("$root")
        for invalid in (None, dict(target, event_id="$other"), dict(target, room_id="!other"),
                        dict(target, origin_server_ts=1000), dict(target, sender="@guest"),
                        dict(target, type="m.reaction"), dict(target, state_key=""),
                        dict(target, unsigned={"redacted_because": {}}), dict(poll(), event_id="$root"),
                        dict(target, content={"m.relates_to": {"rel_type": "m.replace", "event_id": "$prior"}}),
                        dict(target, content={dot_timeline.PRESENTATION: {"kind": "handoff", "version": 1}})):
            with self.subTest(invalid=invalid):
                self.room.reset_mock()
                self.room.return_value = invalid
                self.assertIn(self.post(text="yes", reply_to="$root").status_code, (400, 403))
                self.assertIn(self.post(reaction_to="$root", emoji="👍").status_code, (400, 403))
                self.assertEqual([call.args[0] for call in self.room.call_args_list], ["GET", "GET"])
        self.room.return_value = event("$task", content={"msgtype": "m.notice", "body": "Working",
            dot_timeline.PRESENTATION: {"kind": "task", "version": 1, "title": "Task", "status": "thinking"}})
        self.assertEqual(self.post(reaction_to="$task", emoji="👍").status_code, 400)

    def test_only_explicit_same_room_reply_links_appear_in_the_timeline(self):
        for relation, expected in (
                ({"m.in_reply_to": {"event_id": "$a"}}, "$a"),
                ({"m.in_reply_to": {"event_id": "$a"}, "rel_type": "m.thread", "event_id": "$b"}, "$a"),
                ({"m.in_reply_to": {"event_id": "$a"}, "is_falling_back": True}, None),
                ({"m.in_reply_to": {"event_id": "$a", "room_id": "!other"}}, None),
                ({"m.in_reply_to": {"event_id": "$a", "com.beeper.cross_room_id": "!other"}}, None),
                ({"m.in_reply_to": {"event_id": "$root"}}, None)):
            current = event("$root", content={"msgtype": "m.text", "body": "hi", "m.relates_to": relation})
            self.room.return_value = {"chunk": [current]}
            self.assertEqual(self.invoke().data["messages"][0].get("reply_to"), expected)

    def test_matrix_annotation_replaces_previous_and_same_emoji_is_a_noop(self):
        self.room.side_effect = [event("$root"), {"chunk": [reaction()]}, {"event_id": "$new"}]
        result = self.post(reaction_to="$root", emoji="👩🏽‍💻")
        self.assertEqual((result.status_code, result.data), (202, {"emoji": "👩🏽‍💻"}))
        self.room.assert_called_with("PUT", "send/m.reaction/mlai-reaction-" + TXN,
                                     body=reaction(emoji="👩🏽‍💻")["content"])
        self.room.reset_mock()
        self.room.side_effect = [event("$root"), {"chunk": [reaction("$new", emoji="👩🏽‍💻")]}]
        self.assertEqual(self.post(reaction_to="$root", emoji="👩🏽‍💻").status_code, 202)
        self.assertEqual(self.room.call_count, 2)

    def test_reselecting_a_stale_emoji_replaces_the_newer_reaction(self):
        self.room.side_effect = [event("$root"), {"chunk": [reaction("$recent", emoji="🔥"), reaction()]},
                                 {"event_id": "$cleared"}, {"event_id": "$replacement"}]
        self.assertEqual(self.post(reaction_to="$root", emoji="👍").status_code, 202)
        self.assertEqual(self.room.call_args_list[-2].args, ("PUT", "redact/%24mine/mlai-unreact-" + TXN))
        self.room.assert_called_with("PUT", "send/m.reaction/mlai-reaction-" + TXN, body=reaction()["content"])

    def test_remove_cannot_redact_another_member_or_unrelated_event(self):
        events = [reaction(), reaction("$theirs", sender=DOT), reaction("$wrong", target="$other"),
                  reaction("$root"), event("$text", HUMAN), dict(reaction("$elsewhere"), room_id="!different"),
                  dict(reaction("$gone"), unsigned={"redacted_because": {"reason": "deleted"}})]
        self.room.side_effect = [event("$root"), {"chunk": events}, {"event_id": "$removed"}]
        result = self.post(reaction_to="$root", emoji="")
        self.assertEqual((result.status_code, result.data), (202, {"emoji": ""}))
        self.assertEqual(self.room.call_count, 3)
        self.room.assert_called_with("PUT", "redact/%24mine/mlai-unreact-" + TXN, body={})
        self.room.side_effect = [event("$root"), {"chunk": [], "next_batch": "incomplete"}]
        self.assertEqual(self.post(reaction_to="$root", emoji="").status_code, 503)

    def test_page_hydration_handles_replacements_and_a_reaction_separate_from_the_parent(self):
        events = [reaction("$other", target="$older"), reaction("$remote", emoji="🔥", sender=PROVIDER_OWNER),
                  reaction("$old"), reaction("$dot", sender=DOT), event("$root"), event("$unrelated")]
        self.room.side_effect = [{"chunk": events, "end": "previous"}]
        first = matrix.recent_messages(self.binding, rich=True)
        self.assertEqual(self.room.call_count, 1)
        self.assertEqual(first["messages"][-1]["my_reaction"], "🔥")
        self.assertNotIn("my_reaction", first["messages"][0])
        self.assertEqual(first["owner_reactions"], {"$older": "👍"})
        self.room.side_effect = [{"chunk": [event("$older"), event("$earlier")]}]
        older = matrix.recent_messages(self.binding, before=first["next_cursor"], rich=True)
        self.assertNotIn("owner_reactions", older)
        self.assertEqual(self.room.call_count, 2)
        self.assertEqual(self.room.call_args.kwargs["params"]["from"], "previous")

    def test_routine_dispatch_is_private_and_cannot_receive_native_reply_ids(self):
        transport = Mock()
        transport.recent_messages.return_value = {"messages": []}
        transport.react.return_value = {"emoji": "🎉"}
        def conversation(view, *_):
            view.routine = True
            view.installation = SimpleNamespace(app_id="claude-duet")
            return transport, self.binding
        with patch.object(NativeConversationView, "conversation", conversation):
            page = self.invoke().data
            self.assertEqual(page["reaction_mode"], "private")
            self.assertNotIn("native_replies", page)
            self.assertEqual(self.post(text="Hi", reply_to="$root").status_code, 400)
            self.assertEqual(self.post(reaction_to="$inbox-5", emoji="🎉").status_code, 202)
        transport.react.assert_called_once_with(self.binding, "$inbox-5", "🎉", TXN)
        transport.send_text.assert_not_called()
        transport.vote.assert_not_called()
        self.room.assert_not_called()

    def test_only_one_supported_unicode_emoji_or_empty(self):
        for valid in ["", "👍🏽", "🎉", "🇦🇺", "❤️", "👨‍👩‍👧‍👦"]:
            validate_reaction(valid, TXN)
        for invalid in [None, True, {}, 3, "mxc://example.org/x", "approve", ":smile:", "👍👍", "🏿", "🔥\n"]:
            with self.assertRaises(ValidationError):
                validate_reaction(invalid, TXN)
