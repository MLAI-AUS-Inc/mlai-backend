"""Private routine correlation, encrypted timeline and MCP authentication on the real database."""
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.db import connection, close_old_connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import resolve
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory

from agent_runtime import grok_routine_link as link, grok_routine_transport as transport
from agent_runtime.models import AgentEvent
from agent_runtime.webhook_transport import CallbackEndpointError, WebhookResponse


class PrivateRoutineTransportTests(TestCase):
    def setUp(self):
        self.endpoint = "/mcp/grok-routine"
        self.connector = secrets.token_urlsafe(32)
        self.binding = link.Binding(SimpleNamespace(pk=uuid4()), SimpleNamespace(pk=uuid4()),
            str(uuid4()), "a" * 64, "test-bot", "https://example.invalid/hook", secrets.token_urlsafe(32), self.connector)
        self.capability = self.enterContext(patch.object(link, "callback_binding", return_value=self.binding))
        self.enterContext(patch.object(link, "connector_scope", side_effect=lambda value:
            ("1", str(self.binding.installation.pk)) if value == self.connector.encode() else None))
        self.check = self.enterContext(patch.object(link, "require_current"))
        self.posts = []

        def trigger(url, body, headers, **kwargs):
            self.assertEqual(url, self.binding.webhook_url)
            self.assertEqual(headers, {"Authorization": "Bearer " + self.binding.webhook_secret})
            self.posts.append(json.loads(body))
            return WebhookResponse(200, b"")

        self.trigger = self.enterContext(patch.object(transport.webhook_transport, "post_webhook", side_effect=trigger))

    def rpc(self, method, params=None, *, token=None, extra=None, notification=False):
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notification:
            msg["id"] = 1
        token = self.connector if token is None else token
        headers = {"HTTP_AUTHORIZATION": "Bearer " + token, **(extra or {})}
        req = APIRequestFactory().post(self.endpoint, msg, format="json", **headers)
        return resolve(self.endpoint).func(req)

    def respond(self, request_id, text, **other):
        response = self.rpc("tools/call", {"name": "reply_to_mlai_dm", "arguments": {
            "text": text, "request_id": request_id, **other}})
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_single_tool_connector_and_pre_enrollment_discovery(self):
        self.capability.return_value = None
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "2025-06-18"}).data["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(self.rpc("notifications/initialized", notification=True).status_code, 202)
        result = self.rpc("tools/list").data["result"]
        self.assertEqual([tool["name"] for tool in result["tools"]], ["reply_to_mlai_dm"])
        self.capability.assert_not_called()
        self.assertTrue(self.respond(secrets.token_urlsafe(32), "hello")["result"]["isError"])
        self.assertEqual(AgentEvent.objects.count(), 0)
        self.assertIn("error", self.rpc("resources/list").data)
        self.assertIn("error", self.rpc("tools/call", {"name": "read_channel", "arguments": {}}).data)

    def test_only_connector_bearer_can_call_or_discover(self):
        for credential in ("", "invalid", self.binding.webhook_secret):
            with self.subTest(credential_length=len(credential)):
                self.assertEqual(self.rpc("tools/list", token=credential).status_code, 401)
        self.assertEqual(self.rpc("tools/list", extra={"HTTP_ORIGIN": "https://example.invalid"}).status_code, 403)
        self.capability.assert_not_called()

    def test_one_trigger_one_reply_same_dm_and_encrypted_storage(self):
        txn = uuid4().hex
        first = transport.send_text(self.binding, "owner marker", txn)
        self.assertEqual(transport.send_text(self.binding, "owner marker", txn), first)
        with self.assertRaises(ValidationError):
            transport.send_text(self.binding, "changed", txn)
        self.trigger.assert_called_once()
        packet, = self.posts
        self.assertEqual(set(packet), {"request_id", "message"})
        self.assertEqual(packet["message"], "owner marker")
        with self.assertRaises(ValidationError):
            transport.send_text(self.binding, "x" * 12001, uuid4().hex)
        self.assertFalse(self.respond(packet["request_id"], "bot marker")["result"]["isError"])
        self.assertFalse(self.respond(packet["request_id"], "bot marker")["result"]["isError"])
        self.assertTrue(self.respond(packet["request_id"], "changed")["result"]["isError"])
        self.assertIn("error", self.respond(packet["request_id"], "redirect", channel=str(uuid4())))
        text = json.dumps(list(AgentEvent.objects.values()), default=str)
        for private in (packet["request_id"], "bot marker", "owner marker", self.binding.webhook_secret, self.connector):
            self.assertNotIn(private, text)
        messages = transport.recent_messages(self.binding, rich=True)
        self.assertEqual(messages["binding_revision"], self.binding.revision)
        self.assertEqual(messages["messages"][1]["reply_to"], first["event_id"])
        self.assertEqual([(m["sender"], m["text"]) for m in messages["messages"]],
                         [("owner", "owner marker"), ("dot", "bot marker")])

    def test_the_webhook_says_when_the_owner_pressed_the_update_button(self):
        transport.send_text(self.binding, "owner marker", uuid4().hex)
        transport.send_text(self.binding, "Write my update.", uuid4().hex, owner_request="monthly_update")
        self.assertEqual([post.get("owner_request") for post in self.posts], [None, "monthly_update"])

    def test_callback_cannot_select_another_binding_or_reply_after_expiry(self):
        transport.send_text(self.binding, "owner marker", uuid4().hex)
        turn = self.posts[0]["request_id"]
        other = replace(self.binding, revision="b" * 64)
        self.capability.return_value = other
        self.assertTrue(self.respond(turn, "wrong room")["result"]["isError"])
        self.assertEqual(transport.recent_messages(other)["messages"], [])
        self.capability.return_value = None
        self.assertTrue(self.respond(turn, "revoked")["result"]["isError"])
        self.capability.return_value = self.binding
        self.assertTrue(self.respond(secrets.token_urlsafe(32), "unsolicited")["result"]["isError"])
        AgentEvent.objects.update(occurred_at=timezone.now() - timedelta(hours=1))
        self.assertTrue(self.respond(turn, "late")["result"]["isError"])
        self.assertEqual(AgentEvent.objects.count(), 1)

    def test_no_duplicate_after_ambiguous_http_timeout_and_late_reply_allowed(self):
        def timeout(url, body, headers, **kwargs):
            self.posts.append(json.loads(body))
            raise CallbackEndpointError("timeout")

        self.trigger.side_effect = timeout
        txn = uuid4().hex
        with self.assertRaises(transport.RoutineUnavailable):
            transport.send_text(self.binding, "owner marker", txn)
        with self.assertRaises(transport.RoutineUnavailable):
            transport.send_text(self.binding, "owner marker", txn)
        self.assertFalse(self.respond(self.posts[0]["request_id"], "late reply")["result"]["isError"])
        self.assertIn("event_id", transport.send_text(self.binding, "owner marker", txn))
        self.trigger.assert_called_once()

    def test_declined_trigger_cannot_receive_reply(self):
        def decline(url, body, headers, **kwargs):
            self.posts.append(json.loads(body))
            return WebhookResponse(403, b"private error")

        self.trigger.side_effect = decline
        with self.assertRaises(transport.RoutineUnavailable):
            transport.send_text(self.binding, "owner marker", uuid4().hex)
        self.assertTrue(self.respond(self.posts[0]["request_id"], "reply")["result"]["isError"])
        self.assertEqual(transport.recent_messages(self.binding)["messages"], [])

    def test_revocation_precedes_dispatch_and_early_callback_outranks_timeout(self):
        self.check.side_effect = PermissionDenied("revoked")
        with self.assertRaises(PermissionDenied):
            transport.send_text(self.binding, "private", uuid4().hex)
        self.trigger.assert_not_called()
        self.assertEqual(AgentEvent.objects.count(), 0)
        self.check.side_effect = None

        def early_callback(url, body, headers, **kwargs):
            self.assertFalse(self.respond(json.loads(body)["request_id"], "confirmed")["result"]["isError"])
            raise CallbackEndpointError("timeout")

        self.trigger.side_effect = early_callback
        txn = uuid4().hex
        receipt = transport.send_text(self.binding, "owner marker", txn)
        self.assertEqual(receipt, transport.send_text(self.binding, "owner marker", txn))
        self.trigger.assert_called_once()
        self.assertEqual([m["text"] for m in transport.recent_messages(self.binding)["messages"]],
                         ["owner marker", "confirmed"])

    def test_history_cursor_is_scoped_and_returns_older_messages(self):
        with patch.object(transport.dot_timeline, "PAGE_SIZE", 1):
            for marker in ("older", "newer"):
                transport.send_text(self.binding, marker, uuid4().hex)
            latest = transport.recent_messages(self.binding, rich=True)
            self.assertEqual(latest["messages"][0]["text"], "newer")
            earlier = transport.recent_messages(self.binding, before=latest["next_cursor"], rich=True)
            self.assertEqual(earlier["messages"][0]["text"], "older")
            self.assertIsNone(earlier["next_cursor"])
            with self.assertRaises(ValidationError):
                transport.recent_messages(replace(self.binding, revision="b" * 64), before=latest["next_cursor"], rich=True)


class PrivateRoutineConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_parallel_retries_trigger_once_and_only_one_different_reply_can_win(self):
        binding = link.Binding(SimpleNamespace(pk=uuid4()), SimpleNamespace(pk=uuid4()), str(uuid4()),
            "a" * 64, "test-bot", "https://example.invalid/hook", secrets.token_urlsafe(32), secrets.token_urlsafe(32))
        key = uuid4().hex
        outgoing = []

        def trigger(url, body, headers, **kwargs):
            outgoing.append(json.loads(body))
            return WebhookResponse(200, b"")

        def race(operation):
            rendezvous = Barrier(2)

            def run(index):
                close_old_connections()
                try:
                    rendezvous.wait(timeout=5)
                    return operation(index)
                except (PermissionDenied, transport.RoutineUnavailable):
                    return False
                finally:
                    connection.close()

            with ThreadPoolExecutor(max_workers=2) as workers:
                return list(workers.map(run, (1, 2)))

        with patch.object(link, "require_current"), patch.object(transport.webhook_transport, "post_webhook", side_effect=trigger):
            receipts = race(lambda _index: transport.send_text(binding, "marker", key))
        self.assertTrue(any(receipts))
        self.assertEqual(len(outgoing), 1)

        def submit(index):
            transport.reply(("1", binding.channel), outgoing[0]["request_id"], f"reply {index}")
            return True

        with patch.object(link, "callback_binding", return_value=binding):
            self.assertEqual(race(submit).count(True), 1)
        transcript = transport.recent_messages(binding)["messages"]
        self.assertEqual([turn["sender"] for turn in transcript], ["owner", "dot"])
