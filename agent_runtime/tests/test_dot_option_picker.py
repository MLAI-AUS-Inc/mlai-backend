from dataclasses import replace
from unittest.mock import patch

from django.test import SimpleTestCase
from rest_framework.exceptions import PermissionDenied, ValidationError

from agent_runtime import dot_matrix as matrix, dot_timeline as timeline
from agent_runtime.tests.test_dot_matrix import CHANNEL, DOT, HUMAN, ROOM, event


def picker(labels=("Star", "Moon")):
    question = "Which icon?"
    answers = [{"id": f"choice-{i}", matrix.TEXT: label} for i, label in enumerate(labels)]
    width = len(str(len(labels))) + 1
    options = "\n".join(f"{str(i) + '.':<{width}} {label}" for i, label in enumerate(labels, 1))
    return event("$picker", kind=matrix.POLL_START, content={"msgtype": "m.text", "body": f"{question}\n\n{options}",
        matrix.POLL_START: {"kind": "org.matrix.msc3381.poll.disclosed", "max_selections": 1,
                            "question": {matrix.TEXT: question}, "answers": answers}})


class BeeperPickerTests(SimpleTestCase):
    def setUp(self):
        self.binding = matrix.Binding("https://matrix.invalid", CHANNEL, ROOM, HUMAN, DOT, 2000, "test", act_as=HUMAN)
        self.revision = self.binding.fingerprint()

    @patch.object(matrix.Binding, "room_request")
    def test_rich_timeline_and_vote_verify_the_same_original(self, room):
        original = picker()
        room.side_effect = [{"chunk": [original]}, {"chunk": []}, {"chunk": []}]
        row = matrix.recent_messages(self.binding, rich=True)["messages"][0]
        self.assertEqual((row["interaction_kind"], row["poll_state"]), ("question", "open"))
        self.assertEqual([option["label"] for option in row["choices"]], ["Star", "Moon"])
        self.assertIn("m.replace", room.call_args_list[1].args[1])
        receipt = event("$vote", HUMAN, matrix.POLL_RESPONSE, {
            matrix.POLL_RESPONSE: {"answers": ["choice-1"]},
            "m.relates_to": {"rel_type": "m.reference", "event_id": "$picker"}})
        room.side_effect = [original, {"chunk": []}, {"chunk": []}, {"event_id": "$vote"}, receipt]
        self.assertEqual(matrix.vote(self.binding, "$picker", "choice-1", binding_revision=self.revision), {"event_id": "$vote"})
        self.assertEqual(room.call_args_list[-2].kwargs["body"][matrix.POLL_RESPONSE], {"answers": ["choice-1"]})
        room.side_effect = [{"chunk": [original]}]
        self.assertNotIn("choices", matrix.recent_messages(self.binding)["messages"][0])
        room.side_effect = [original]
        with self.assertRaises(ValidationError):
            matrix.vote(self.binding, "$picker", "choice-1")

    def test_matching_the_caption_or_some_option_ids_cannot_authorize_a_vote(self):
        original = picker()
        raw = original["content"][matrix.POLL_START]
        answers = raw["answers"]
        variants = [
            {timeline.PRESENTATION: {"version": 2, "kind": "question"}},
            {timeline.PRESENTATION: {"version": 1, "kind": "approval"}}, {timeline.PRESENTATION: None},
            {"body": "Different question"}, {"m.new_content": {}}, {"m.relates_to": {"rel_type": "m.replace"}},
            {matrix.POLL_START: {**raw, "max_selections": 2}},
            {matrix.POLL_START: {**raw, "kind": "org.matrix.msc3381.poll.undisclosed"}},
            {matrix.POLL_START: {**raw, "answers": list(reversed(answers))}},
            {matrix.POLL_START: {**raw, "answers": [*answers, {"id": "decline", matrix.TEXT: "Decline"}]}},
        ]
        for command in ("accept", "accept-conversation", "accept-always", "decline"):
            variants.append({matrix.POLL_START: {**raw, "answers": [{**answers[0], "id": command}, answers[1]]}})
        for change in variants:
            with self.subTest(change=change):
                root = {**original, "content": {**original["content"], **change}}
                with patch.object(matrix.Binding, "room_request", return_value=root) as room, self.assertRaises(ValidationError):
                    matrix.vote(self.binding, "$picker", "choice-0", binding_revision=self.revision)
                self.assertEqual(room.call_count, 1)
        for root in (dict(original, sender=HUMAN), dict(original, room_id="!other:matrix.invalid"),
                     dict(original, origin_server_ts=0)):
            with patch.object(matrix.Binding, "room_request", return_value=root), self.assertRaises(PermissionDenied):
                matrix.vote(self.binding, "$picker", "choice-0", binding_revision=self.revision)
        self.assertEqual(timeline.interaction_kind(original, picker_binding=replace(self.binding, act_as="")), "unknown")
        self.assertEqual(timeline.interaction_kind(picker(("One", "One")), picker_binding=self.binding), "unknown")
        self.assertEqual(timeline.interaction_kind(picker(tuple(map(str, range(10)))), picker_binding=self.binding), "question")

    @patch.object(matrix.Binding, "room_request")
    def test_edits_and_unavailable_history_stay_read_only_and_relinked_screens_cannot_vote(self, room):
        for edits in ({"chunk": [{"event_id": "$new"}]}, {"chunk": [], "next_batch": "more"}, {}):
            room.side_effect = [{"chunk": [picker()]}, edits]
            row = matrix.recent_messages(self.binding, rich=True)["messages"][0]
            self.assertEqual((row["poll_state"], row["provider_url"]), ("unavailable", timeline.PROVIDER_HOME))
            room.side_effect = [picker(), edits]
            with self.assertRaises(matrix.BridgeUnavailable):
                matrix.vote(self.binding, "$picker", "choice-0", binding_revision=self.revision)
        room.reset_mock()
        with self.assertRaises(matrix.BindingChanged):
            matrix.vote(self.binding, "$picker", "choice-1", binding_revision="old binding")
        room.assert_not_called()
