from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from agent_runtime import dot_assets, dot_matrix as matrix, dot_timeline
from agent_runtime.native_views import NativeConversationMediaView, NativeConversationView
from agent_runtime.tests.test_dot_matrix import CHANNEL, DOT, HUMAN, ROOM, event, poll


class DotPresentationTests(SimpleTestCase):
    def setUp(self):
        self.binding = matrix.Binding("https://matrix.invalid", CHANNEL, ROOM, HUMAN, DOT, 2000, "synthetic-token")
        self.provider_owner = "@chatgpt-dots_human=fake:matrix.invalid"

    def row(self, root, related=()):
        with patch.object(matrix.Binding, "room_request", side_effect=[{"chunk": [root]}, {"chunk": list(related)}]):
            return matrix.recent_messages(self.binding, rich=True)["messages"][0]

    def test_native_questions_and_approval_or_unknown_handoffs(self):
        original = poll()
        self.assertEqual(self.row(original)["poll_state"], "open")
        for marker in ({"version": 1, "kind": "approval"}, None, {"version": True, "kind": "question"}):
            root = poll()
            root["content"][dot_timeline.PRESENTATION] = marker
            rich = self.row(root)
            self.assertEqual(rich["poll_state"], "unavailable")
            self.assertEqual(rich["provider_url"], dot_timeline.PROVIDER_HOME)
            self.assertEqual(rich["choices"][0]["label"], "First file")
            with patch.object(matrix.Binding, "room_request", return_value={"chunk": [root]}):
                old = matrix.recent_messages(self.binding)["messages"][0]
            self.assertNotIn("choices", old)
            self.assertIn("First file", old["text"])
            with patch.object(matrix.Binding, "room_request", return_value=root) as transport, self.assertRaises(ValidationError):
                matrix.vote(self.binding, root["event_id"], "accept")
            self.assertEqual(transport.call_count, 1)

    def test_vote_is_submitted_until_native_closure_and_records_exact_answer(self):
        rel = {"rel_type": "m.reference", "event_id": "$poll"}
        vote = event("$decision", HUMAN, matrix.POLL_RESPONSE, {matrix.POLL_RESPONSE: {"answers": ["accept"]}, "m.relates_to": rel})
        end = event("$ended", DOT, matrix.POLL_END, {"m.relates_to": rel, matrix.TEXT: "Closed in ChatGPT"})
        self.assertEqual(self.row(poll(), [vote])["poll_state"], "submitted")
        result = self.row(poll(), [vote, end])
        self.assertEqual((result["poll_state"], result["selected_choice"], result["closure_text"]),
                         ("closed", "accept", "Closed in ChatGPT"))
        self.assertEqual(self.row(poll(), [dict(vote, sender=self.provider_owner)])["poll_state"], "open")
        with patch.object(matrix.Binding, "room_request", side_effect=[{"chunk": [poll()]}, {"chunk": [], "next_batch": "more"}]):
            self.assertEqual(matrix.recent_messages(self.binding, rich=True)["messages"][0]["poll_state"], "unavailable")

    def test_history_cursor_is_bound_and_stops_at_enrollment(self):
        with patch.object(matrix.Binding, "room_request", return_value={"chunk": [event("$a")], "end": "opaque"}):
            page = matrix.recent_messages(self.binding, rich=True)
        self.assertEqual(page["binding_revision"], self.binding.fingerprint())
        cursor = page["next_cursor"]
        self.assertEqual(dot_timeline.read_cursor(self.binding, cursor), "opaque")
        for invalid in ("opaque", cursor + "x"):
            with self.assertRaises(ValidationError):
                dot_timeline.read_cursor(self.binding, invalid)
        with self.assertRaises(ValidationError):
            dot_timeline.read_cursor(replace(self.binding, since_ms=2050), cursor)
        with patch.object(matrix.Binding, "room_request", return_value={"chunk": [event("$old", at=1000)], "end": "past"}):
            end = matrix.recent_messages(self.binding, before=cursor, rich=True)
        self.assertEqual(end["messages"], [])
        self.assertIsNone(end["next_cursor"])
        with self.assertRaises(matrix.BindingChanged):
            matrix.require_revision(self.binding, "stale")

    def test_verified_native_owner_and_message_types(self):
        binding = replace(self.binding, provider_owner=self.provider_owner, service_users=(self.provider_owner, "@service:matrix.invalid"))
        payload = event("$echo", self.provider_owner, content={"msgtype": "m.text", "body": "Yes"})
        text = event("$reply", content={"msgtype": "m.text", "body": "Allow once? https://chatgpt.com/dots/home"})
        task = event("$task", content={"msgtype": "m.notice", "body": "Research\nWorking", dot_timeline.PRESENTATION: {
            "version": 1, "kind": "task", "title": "Research", "status": "inProgress"}})
        forged = dict(task, sender=HUMAN, event_id="$forged")
        with patch.object(matrix.Binding, "room_request", return_value={"chunk": [forged, task, text, payload,
                        dict(payload, sender="@service:matrix.invalid", event_id="$service"), dict(payload, room_id="!other:matrix.invalid")]}):
            rows = matrix.recent_messages(binding, rich=True)["messages"]
        self.assertEqual([(r["sender"], r["kind"]) for r in rows],
                         [("owner", "text"), ("dot", "text"), ("dot", "task"), ("owner", "notice")])
        self.assertNotIn("provider_url", rows[1])
        self.assertEqual(rows[2]["task"], {"title": "Research", "status": "inProgress"})

    def test_changes_replace_original_only_for_the_same_sender_and_room(self):
        root = event("$original")
        change = event("$edit", content={"msgtype": "m.text", "body": "* revised",
            "m.relates_to": {"rel_type": "m.replace", "event_id": "$original"},
            "m.new_content": {"msgtype": "m.text", "body": "revised"}})
        for replacement, expected in ((change, "revised"), (dict(change, sender=HUMAN), "Ready."),
                                      (dict(change, room_id="!other:matrix.invalid"), "Ready.")):
            with patch.object(matrix.Binding, "room_request", return_value={"chunk": [replacement, root]}):
                rows = matrix.recent_messages(self.binding, rich=True)["messages"]
            self.assertEqual([(row["id"], row["text"]) for row in rows], [("$original", expected)])
        root["unsigned"] = {"m.relations": {"m.replace": change}}
        self.assertEqual(self.row(root)["text"], "revised")

    def test_verified_link_previews_do_not_imply_citations_or_browser_access(self):
        content = {"msgtype": "m.text", "body": "Reference", "com.beeper.linkpreviews": [
            {"og:title": "Source", "og:url": "https://example.org", "matched_url": "https://example.org"},
            {"og:title": "wrong scheme", "matched_url": "javascript:alert(1)"},
            {"og:title": "substituted", "matched_url": "https://one.example", "og:url": "https://two.example"},
            {"og:title": "userinfo", "matched_url": "https://wrong:identity@example.org/"}]}
        row = self.row(event("$link", content=content))
        self.assertEqual(row["link_previews"], [{"url": "https://example.org", "title": "Source"}])
        self.assertEqual(row["kind"], "text")
        self.assertNotIn("provider_url", row)

    def test_same_device_scope_is_reverified_before_media_and_writes(self):
        owner = SimpleNamespace(is_active=True, is_authenticated=True, pk=42)
        factory = APIRequestFactory()
        def invoke(view, request):
            force_authenticate(request, user=owner)
            return view.as_view()(request, installation_id="dot", channel_id=CHANNEL)
        with patch("agent_runtime.native_sources.require_native"), patch("agent_runtime.native_views.get_object_or_404") as installation, \
                patch("agent_runtime.native_sources.current_device") as device, patch.object(matrix, "available_room", return_value=self.binding), \
                patch.object(dot_assets, "serve") as media, patch.object(matrix, "send_text") as send:
            installation.return_value.app_id = "openai-dot"
            params = {"binding_revision": self.binding.fingerprint(), "event_id": "$media"}
            key = {"HTTP_X_MLAI_PUBLIC_KEY": "a" * 64}
            device.side_effect = PermissionDenied("Unverified device")
            self.assertEqual(invoke(NativeConversationMediaView, factory.get("/", params, **key)).status_code, 403)
            device.side_effect = None
            self.assertEqual(invoke(NativeConversationMediaView, factory.get("/", dict(params, binding_revision="stale"), **key)).status_code, 409)
            media.assert_not_called()
            response = invoke(NativeConversationView, factory.post("/", {"text": "Hello", "transaction_id": "synthetic-idempotency-id",
                        "binding_revision": "stale"}, format="json", **key))
            self.assertEqual(response.status_code, 409)
            send.assert_not_called()
            self.assertEqual(installation.call_args.kwargs["owner"], owner)

    def test_passive_media_and_range_are_authorized_against_the_exact_event(self):
        png = b"\x89PNG\r\n\x1a\nfile bytes"
        content = {"msgtype": "m.image", "body": "example.png", "url": "mxc://matrix.invalid/abc",
                   "info": {"size": len(png), "mimetype": "image/png"}}
        self.assertEqual(self.row(event("$image", content=content))["asset"]["media_type"], "image")
        with patch.object(matrix.Binding, "room_request", return_value=event("$image", content=content)) as room, \
                patch.object(dot_assets, "_download", return_value=png):
            response = dot_assets.serve(self.binding, "$image", "bytes=2-5")
            self.assertEqual((response.status_code, response["Content-Type"], response.content), (206, "image/png", png[2:6]))
            self.assertEqual(response["Content-Range"], f"bytes 2-5/{len(png)}")
            self.assertEqual(dot_assets.serve(self.binding, "$image", "bytes=200-300").status_code, 416)
            self.assertEqual(room.call_count, 2)
        with patch.object(matrix.Binding, "room_request", return_value=event("$image", content=content)), \
                patch.object(dot_assets, "_download", return_value=b"<svg>" + b"a" * (len(png)-5)):
            self.assertEqual(dot_assets.serve(self.binding, "$image")["Content-Type"], dot_assets.OCTETS)
        for rejected in (dict(content, url="mxc://another.invalid/abc"), dict(content, url="https://matrix.invalid/abc"),
                         dict(content, file={}), dict(content, info={"size": dot_assets.MAX_BYTES + 1})):
            self.assertIsNone(dot_assets.describe_asset(self.binding, rejected))
        with patch.object(matrix.Binding, "room_request", return_value=event("$other", content=content)), \
                patch.object(dot_assets, "_download") as download, self.assertRaises(NotFound):
            dot_assets.serve(self.binding, "$image")
        download.assert_not_called()
