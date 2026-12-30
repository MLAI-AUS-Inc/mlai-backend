"""Private reactions and reply delivery on encrypted DM rows, with no database or network."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from uuid import uuid4

from django.db.models import Q
from django.test import SimpleTestCase
from rest_framework.exceptions import PermissionDenied, ValidationError

from agent_runtime import grok_routine_transport as grok, private_inbox_transport as inbox
from agent_runtime.models import AgentEvent
from agent_runtime.private_dm_timeline import HistoryUnavailable


class PrivateReactionTests(SimpleTestCase):
    def setUp(self):
        self.current = self.enterContext(patch.object(inbox.private_inbox_link, "require_current"))
        self.grok_current = self.enterContext(patch.object(grok.grok_routine_link, "require_current"))
        self.webhook = self.enterContext(patch.object(grok.webhook_transport, "post_webhook"))
        self.enterContext(patch("django.db.transaction.atomic"))
        self.query = self.enterContext(patch.object(AgentEvent.objects, "filter"))
        self.rows = self.query.return_value
        self.rows.filter.return_value = self.rows
        self.rows.select_for_update.return_value = self.rows
        self.binding = SimpleNamespace(installation=SimpleNamespace(app_id="claude-duet", pk=uuid4()),
                                       revision="a" * 64)
        self.timeline = inbox._timeline(self.binding)
        self.row = AgentEvent(pk=42, **self.timeline._defaults("Private answer", "agent", "message.reply"))
        self.row.payload["reply_to"] = "$inbox-41"
        self.row.save = Mock()
        self.rows.first.return_value = self.row
        self.rows.order_by.return_value = [self.row]

    def history(self, rich=True):
        return self.timeline.history(self.binding.revision, None, rich, 24)["messages"][0]

    def test_replace_remove_and_retry_stay_on_the_encrypted_answer(self):
        txn = uuid4().hex
        original = dict(self.row.payload)
        self.assertNotIn("my_reaction", self.history())
        result = inbox.react(self.binding, "$inbox-42", "🧑🏽‍💻", txn)
        self.assertEqual(result, {"emoji": "🧑🏽‍💻"})
        self.current.assert_called_once_with(self.binding)
        self.query.assert_called_with(source="private-inbox", resource=self.timeline.resource)
        self.rows.select_for_update.assert_called_once_with()
        self.rows.filter.assert_called_once_with(pk=42)
        self.row.save.assert_called_once_with(update_fields=["payload"])
        self.assertNotIn(txn, str(self.row.payload))
        self.assertNotIn("🧑🏽‍💻", str(self.row.payload))
        self.assertEqual(self.history()["my_reaction"], "🧑🏽‍💻")
        self.assertNotIn("my_reaction", self.history(rich=False))
        self.assertEqual(self.history()["reply_to"], "$inbox-41")
        self.assertEqual(inbox.react(self.binding, "$inbox-42", "🧑🏽‍💻", txn), result)
        with self.assertRaises(ValidationError):
            inbox.react(self.binding, "$inbox-42", "👍", txn)
        self.row.save.assert_called_once()
        inbox.react(self.binding, "$inbox-42", "😍", uuid4().hex)
        self.assertEqual(self.history()["my_reaction"], "😍")
        # Retrying an older request must not overwrite a more recent choice.
        self.assertEqual(inbox.react(self.binding, "$inbox-42", "🧑🏽‍💻", txn), {"emoji": "😍"})
        self.assertEqual(inbox.react(self.binding, "$inbox-42", "", uuid4().hex), {"emoji": ""})
        self.assertNotIn("my_reaction", self.history())
        self.assertNotIn("reaction", self.row.payload)
        self.assertEqual(self.row.save.call_count, 3)
        self.assertEqual({k: self.row.payload[k] for k in original}, original)
        self.assertEqual(self.history()["text"], "Private answer")

    def test_pending_muse_text_and_queue_state_are_unchanged(self):
        self.binding.installation.app_id = "meta-muse"
        self.timeline = inbox._timeline(self.binding)
        self.row = AgentEvent(pk=42, **self.timeline._defaults("Original request", "human", "message.request"))
        self.row.payload.update(state="pending", request_digest="opaque")
        self.row.save = Mock()
        self.rows.first.return_value = self.row
        with patch.object(inbox, "send_text") as send:
            for _ in range(12):
                inbox.react(self.binding, "$inbox-42", "❤️", uuid4().hex)
            send.assert_not_called()
        self.assertEqual(self.row.payload["state"], "pending")
        self.assertEqual(self.row.payload["request_digest"], "opaque")
        self.assertEqual(self.timeline.decrypt(self.row), "Original request")
        self.assertEqual(len(self.row.payload["reaction_receipts"]), 8)

    def test_grok_visibility_matches_history_and_never_triggers_webhook(self):
        self.binding.installation.app_id = "grok-bot"
        self.timeline = grok._timeline(self.binding)
        self.row.payload = self.timeline._defaults("A bot answer", "agent", "message.reply")["payload"]
        self.row.payload["reply_to"] = "$grok-41"
        self.assertEqual(grok.react(self.binding, "$grok-42", "👍", uuid4().hex), {"emoji": "👍"})
        self.grok_current.assert_called_once_with(self.binding)
        self.query.assert_called_with(source="grok-private-dm", resource=self.timeline.resource)
        visible = Q(payload__state__in=["accepted", "replied"]) | Q(event_type="message.reply")
        self.assertEqual(self.rows.filter.call_args_list, [call(visible), call(pk=42)])
        result = grok.recent_messages(self.binding, rich=True)
        self.rows.filter.assert_called_with(visible)
        self.assertEqual(result["messages"][0]["my_reaction"], "👍")
        self.rows.first.return_value = None
        with self.assertRaises(PermissionDenied):
            grok.react(self.binding, "$grok-9", "👍", uuid4().hex)
        self.row.save.assert_called_once()
        self.webhook.assert_not_called()

    def test_invalid_ids_emoji_and_transactions_do_not_reach_the_query(self):
        for event_id in (None, 123, "42", "$grok-42", "$inbox-0", "$inbox-01", "$inbox-9223372036854775808"):
            with self.subTest(event_id=event_id), self.assertRaises(ValidationError):
                inbox.react(self.binding, event_id, "👍", uuid4().hex)
        for emoji, txn in (("👍👍", uuid4().hex), ("!approve", uuid4().hex), ("", "invalid")):
            with self.assertRaises(ValidationError):
                inbox.react(self.binding, "$inbox-42", emoji, txn)
        self.query.assert_not_called()
        self.row.save.assert_not_called()

    def test_revoked_binding_or_missing_target_cannot_write(self):
        for transport, check, target in ((inbox, self.current, "$inbox-42"), (grok, self.grok_current, "$grok-42")):
            check.side_effect = PermissionDenied("Revoked")
            with self.assertRaises(PermissionDenied):
                transport.react(self.binding, target, "👍", uuid4().hex)
            check.side_effect = None
        self.query.assert_not_called()
        self.rows.first.return_value = None
        with self.assertRaises(PermissionDenied):
            inbox.react(self.binding, "$inbox-42", "👍", uuid4().hex)
        self.row.save.assert_not_called()

    def test_annotations_cannot_move_across_rows_or_revisions(self):
        inbox.react(self.binding, "$inbox-42", "❤️", uuid4().hex)
        self.row.pk = 43
        with self.assertRaises(HistoryUnavailable):
            self.timeline._reaction(self.row)
        self.row.pk = 42
        self.binding.revision = "b" * 64
        with self.assertRaises(HistoryUnavailable):
            inbox._timeline(self.binding)._reaction(self.row)


class PrivateReplyDeliveryTests(SimpleTestCase):
    """Exercise real message encryption and provider payloads with only persistence and I/O mocked."""

    quote = ("Replying to assistant message $inbox-42 (selected text, context only)\n"
             "> five minutes per team\n\nCan we add one minute?")

    def setUp(self):
        self.binding = SimpleNamespace(installation=SimpleNamespace(pk=uuid4()), revision="a" * 64)
        self.enterContext(patch("django.db.transaction.Atomic.__enter__", return_value=None))
        self.enterContext(patch("django.db.transaction.Atomic.__exit__", return_value=False))
        self.enterContext(patch.object(AgentEvent.objects, "get_or_create", side_effect=self.store))
        self.query = self.enterContext(patch.object(AgentEvent.objects, "filter"))
        self.rows = self.query.return_value.select_for_update.return_value
        self.rows.filter.return_value = self.rows

    def store(self, *, source, source_event_id, defaults):
        self.event = AgentEvent(pk=43, source=source, source_event_id=source_event_id, **defaults)
        self.event.save = Mock()
        self.rows.order_by.return_value.first.return_value = self.event
        self.rows.get.return_value = self.event
        return self.event, True

    def test_muse_and_duet_decrypt_the_exact_selected_quote_and_follow_up(self):
        self.enterContext(patch.object(inbox.private_inbox_link, "require_current"))
        self.enterContext(patch.object(inbox.private_inbox_link, "callback_binding", return_value=self.binding))
        for app_id in ("meta-muse", "claude-duet"):
            with self.subTest(app_id=app_id):
                self.binding.installation.app_id = app_id
                receipt = inbox.send_text(self.binding, self.quote, uuid4().hex)
                self.assertEqual(receipt, {"event_id": "$inbox-43"})
                self.assertEqual(self.event.payload["state"], "pending")
                self.assertNotIn("five minutes per team", str(self.event.payload))
                message = inbox.next_message(app_id)
                self.query.assert_called_with(source=inbox.SOURCE, resource=self.event.resource)
                self.assertEqual(set(message), {"request_id", "text"})
                self.assertEqual(message["text"], self.quote)
                self.assertEqual(hashlib.sha256(message["request_id"].encode()).hexdigest(),
                                 self.event.payload["request_digest"])

    def test_grok_posts_the_exact_selected_quote_and_follow_up(self):
        self.binding.installation.app_id = "grok-bot"
        self.binding.webhook_url = "https://example.invalid/routine"
        self.binding.webhook_secret = "synthetic-secret"
        self.enterContext(patch.object(grok.grok_routine_link, "require_current"))
        post = self.enterContext(patch.object(grok.webhook_transport, "post_webhook",
                                              return_value=SimpleNamespace(status=200)))
        receipt = grok.send_text(self.binding, self.quote, uuid4().hex)
        self.assertEqual(receipt, {"event_id": "$grok-43"})
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], self.binding.webhook_url)
        packet = json.loads(post.call_args.args[1])
        self.assertEqual(set(packet), {"request_id", "message"})
        self.assertEqual(packet["message"], self.quote)
        self.assertEqual(hashlib.sha256(packet["request_id"].encode()).hexdigest(),
                         self.event.payload["request_digest"])
        self.assertEqual(self.event.payload["state"], "accepted")
