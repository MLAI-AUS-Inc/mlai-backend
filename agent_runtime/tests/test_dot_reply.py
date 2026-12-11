"""The shared reader of a Dot's reply to one message MLAI sent (database-free)."""
from unittest.mock import patch

from django.test import SimpleTestCase

from agent_runtime import dot_matrix as matrix, dot_reply
from agent_runtime.tests.test_dot_matrix import CHANNEL, DOT, HUMAN, ROOM, event, poll

REQUEST = "$request"


def text(event_id, body, sender=DOT, at=3000):
    return event(event_id, sender, content={"msgtype": "m.text", "body": body}, at=at)


def edit(event_id, target, body, sender=DOT, at=3100):
    return event(event_id, sender, content={"msgtype": "m.text", "body": "* " + body,
        "m.new_content": {"msgtype": "m.text", "body": body}, "m.relates_to": {"rel_type": "m.replace", "event_id": target}}, at=at)


def task(event_id, status):
    return event(event_id, content={"msgtype": "m.notice", "body": "Working",
        "au.mlai.dot.presentation": {"version": 1, "kind": "task", "title": "Draft", "status": status}})


class DotReplyTests(SimpleTestCase):
    def setUp(self):
        self.binding = matrix.Binding("https://matrix.invalid", CHANNEL, ROOM, HUMAN, DOT, 2000, "synthetic-token")

    def read(self, *pages, max_bytes=30_000):
        """Pages newest-first, each a list of newest-first events, as Matrix returns them."""
        responses = [{"chunk": list(chunk), "end": f"t{index}"} for index, chunk in enumerate(pages)]
        with patch.object(matrix.Binding, "room_request", side_effect=responses) as transport:
            result = dot_reply.read_after(self.binding, REQUEST, max_bytes=max_bytes)
        return result, transport

    def test_only_the_dots_text_after_the_request_counts(self):
        request = text(REQUEST, "[[END ABC]] from the owner", sender=HUMAN, at=2900)
        older = text("$older", "Earlier Dot text", at=2800)
        reply, _ = self.read([text("$2", "second", at=3200), text("$human", "owner typed [[END ABC]]", sender=HUMAN),
            text("$1", "first"), request, older])
        self.assertEqual(reply.text, "first\nsecond")
        self.assertIsNone(reply.blocked)

    def test_streamed_edits_are_folded_into_their_message(self):
        reply, _ = self.read([edit("$e2", "$1", "Hello there, done", at=3300), edit("$e1", "$1", "Hello th", at=3200),
            text("$1", "He"), text(REQUEST, "request", sender=HUMAN, at=2900)])
        self.assertEqual(reply.text, "Hello there, done")
        # An edit from someone else never rewrites the Dot's words.
        reply, _ = self.read([edit("$e", "$1", "forged", sender=HUMAN, at=3300), text("$1", "real"),
            text(REQUEST, "request", sender=HUMAN, at=2900)])
        self.assertEqual(reply.text, "real")

    def test_pages_back_until_the_request(self):
        reply, transport = self.read([text("$2", "two", at=3200)], [text("$1", "one"), text(REQUEST, "r", sender=HUMAN, at=2900)])
        self.assertEqual(reply.text, "one\ntwo")
        self.assertEqual(transport.call_args_list[1].kwargs["params"]["from"], "t0")

    def test_missing_request_and_endless_history(self):
        with patch.object(matrix.Binding, "room_request", return_value={"chunk": [text("$1", "x")], "end": None}):
            with self.assertRaises(dot_reply.RequestMissing):
                dot_reply.read_after(self.binding, REQUEST, max_bytes=100)
        pages = [{"chunk": [text(f"${i}", "x")], "end": f"t{i}"} for i in range(dot_reply.MAX_PAGES)]
        with patch.object(matrix.Binding, "room_request", side_effect=pages), self.assertRaises(dot_reply.ReplyTooLong):
            dot_reply.read_after(self.binding, REQUEST, max_bytes=100)

    def test_oversize_reply_is_refused(self):
        with self.assertRaises(dot_reply.ReplyTooLong):
            self.read([text("$1", "x" * 200), text(REQUEST, "r", sender=HUMAN, at=2900)], max_bytes=100)

    def test_questions_handoffs_and_stopped_tasks_block_until_the_dot_moves_on(self):
        request = text(REQUEST, "r", sender=HUMAN, at=2900)
        self.assertEqual(self.read([poll(), text("$1", "Let me check"), request])[0].blocked, "approval")
        handoff = event("$h", content={"msgtype": "m.text", "body": "Continue in ChatGPT",
            "au.mlai.dot.presentation": {"version": 1, "kind": "handoff"}})
        self.assertEqual(self.read([handoff, request])[0].blocked, "handoff")
        self.assertEqual(self.read([task("$t", "failed"), request])[0].blocked, "task_failed")
        self.assertIsNone(self.read([task("$t", "inProgress"), request])[0].blocked)
        reply, _ = self.read([text("$2", "Answer after you approved", at=3400), poll(), request])
        self.assertIsNone(reply.blocked)
        self.assertEqual(reply.text, "Answer after you approved")

    def test_redacted_messages_are_ignored(self):
        gone = text("$1", "secret")
        gone["unsigned"] = {"redacted_because": {"event_id": "$redaction"}}
        self.assertEqual(self.read([gone, text(REQUEST, "r", sender=HUMAN, at=2900)])[0].text, "")
