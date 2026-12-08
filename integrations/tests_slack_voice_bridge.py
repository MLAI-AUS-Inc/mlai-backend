"""Exercise the file-share wire contract without a database or Slack token."""

import hashlib
import io
import wave
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from integrations.services.community_bridge import member_attempts, member_delivery, voice
from integrations.services.community_bridge.store import _normalize_slack_event


def sample_audio():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        output.writeframes(b"\x00\x01" * 160)
    return buffer.getvalue()


@override_settings(SLACK_VOICE_UPLOAD_CHANNELS="CVOICE", MESSAGE_SYNC_SLACK_USER_APP_ID="")
class SlackVoiceBridgeTests(SimpleTestCase):
    def test_member_worker_uses_read_only_reconciliation_on_the_same_file_after_a_retry(self):
        from integrations.services.community_bridge import observability

        channel = SimpleNamespace(slack_channel_id="CVOICE", slack_workspace_id="TVOICE")
        actor = {"kind": "member", "slack_user_id": "UVOICE"}
        wire = {
            "method": "chat_postMessage", "voice_file_id": "FVOICE", "parent": "",
            "text_hash": member_delivery.text_hash("hello"),
            "kwargs": {"channel": "CVOICE", "client_msg_id": "example", "text": "hello"},
        }
        command = {"version": 1, "actor": actor, "wire": wire}
        row = SimpleNamespace(
            payload={member_delivery.MEMBER_STAMP: command}, source_platform="buzz",
            target_platform="slack", source_parent_message_id="", delivery_type="create", save=Mock(),
        )
        delivery = {"id": 1}
        attempt = {"id": "same-attempt", "started_at": "2023-11-14T22:13:20+00:00"}
        client = Mock()
        client.mutation_started = False
        client.call.side_effect = [
            {"ok": True, "messages": []},
            {"ok": True, "messages": [
                {"ts": "1700000000.000001", "user": "UVOICE", "files": [{"id": "FVOICE"}]},
            ]},
        ]

        def file_write(method, **kwargs):
            self.assertEqual(method, voice.COMPLETE)
            self.assertEqual(kwargs["files"], [{"id": "FVOICE", "title": "Voice message.wav"}])
            client.mutation_started = True

        client.voice_call.side_effect = file_write
        with ExitStack() as stack:
            mocks = {
                "_stamp_identity": Mock(return_value=(channel, {}, None)),
                "_choose": Mock(return_value=(object(), actor)),
                "_prepare": Mock(return_value=command),
                "_fence": Mock(side_effect=lambda *_, **__: nullcontext((row, channel, None, client))),
                "_same_command": Mock(),
                "_check_frozen_broadcast": Mock(),
                "_finish_slack": Mock(),
                "guard_delivery": Mock(),
            }
            for name, mocked in mocks.items():
                stack.enter_context(patch.object(member_delivery, name, mocked))
            stack.enter_context(patch.object(member_delivery.access, "enabled", return_value=True))
            stack.enter_context(patch.object(observability, "send"))
            stack.enter_context(patch.object(observability, "send_failure"))
            stack.enter_context(patch.object(member_attempts, "arm", side_effect=[(attempt, False), (attempt, True)]))
            record = stack.enter_context(patch.object(member_attempts, "record"))
            with self.assertRaises(member_delivery.MemberDeliveryDeferred):
                member_delivery.execute(delivery)
            self.assertEqual(record.call_args.args[3], "uncertain")
            member_delivery.execute(delivery)

        self.assertEqual(client.voice_call.call_count, 1)
        self.assertEqual([call.args[0] for call in client.call.call_args_list],
                         ["conversations_history", "conversations_history"])
        self.assertEqual(row.payload[member_attempts.ATTEMPT_KEY]["receipt"]["voice_file_id"], "FVOICE")
        mocks["_finish_slack"].assert_called_once()

    def test_signed_wav_uses_one_native_slack_file_and_exact_share_receipt(self):
        audio = sample_audio()
        digest = hashlib.sha256(audio).hexdigest()
        url = f"https://chat.example/media/{digest}.wav"
        body = f"Release check\n[Voice message]({url})"
        author, event_id = "a" * 64, "b" * 64
        event = {"delivery_type": "create", "source_message_id": event_id, "source_author_id": author, "text": body}
        raw = {"kind": 9, "event_id": event_id, "pubkey": author, "tags": [
            ["imeta", f"url {url}", f"x {digest}", f"size {len(audio)}", "m audio/wav", "duration 0.01"],
        ]}
        attachment = voice.from_callback(event, raw)
        self.assertEqual(attachment, {"url": url, "sha256": digest, "size": len(audio)})
        row = SimpleNamespace(
            delivery_type="create", source_platform="buzz", source_channel_id="chat-room", source_message_id=event_id,
            payload={**event, "metadata": {voice.META: attachment}},
        )
        channel = SimpleNamespace(slack_channel_id="CVOICE", slack_workspace_id="TVOICE")
        client = Mock()
        client.voice_call.return_value = {"ok": True, "file_id": "FVOICE", "upload_url": "https://files.slack.com/upload/v1/test"}
        upload = Mock()
        upload.__enter__ = Mock(return_value=SimpleNamespace(status_code=200))
        upload.__exit__ = Mock(return_value=False)
        wire = {
            "kwargs": {"channel": "CVOICE", "client_msg_id": "stable", "text": body},
            "parent": "1700000000.000001",
        }
        with (
            patch.object(voice, "guard_delivery"),
            patch.object(voice.BuzzBridgeClient, "read_voice", return_value=audio) as read,
            patch.object(voice.requests, "post", return_value=upload) as post,
        ):
            wire = voice.prepare(row, channel, client, wire)
        self.assertEqual(read.call_args.kwargs["event_id"], event_id)
        self.assertEqual(post.call_args.kwargs["data"], audio)
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(wire["voice_file_id"], "FVOICE")
        self.assertEqual(wire["kwargs"]["text"], "Release check")
        voice.share(client, wire)
        client.voice_call.assert_called_with(
            voice.COMPLETE, channel_id="CVOICE", files=[{"id": "FVOICE", "title": "Voice message.wav"}],
            initial_comment="Release check", thread_ts="1700000000.000001",
        )
        before = client.voice_call.call_count
        attempt = {"started_at": "2023-11-14T22:13:20+00:00"}
        actor = {"kind": "member", "slack_user_id": "UVOICE"}
        message = {"ts": "1700000000.000002", "thread_ts": wire["parent"], "user": "UVOICE",
                   "files": [{"id": "FVOICE"}]}
        client.call.return_value = {"ok": True, "messages": [message, {**message, "user": "UOTHER"}]}
        result = voice.reconcile(client, channel, actor, wire, attempt)
        self.assertEqual(result["ts"], message["ts"])
        fact = member_attempts.receipt(result, channel, actor, wire, "create")
        self.assertTrue(fact["actor_verified"])
        self.assertEqual(fact["voice_file_id"], "FVOICE")
        self.assertIsNotNone(member_attempts.response_from_receipt(fact, actor, wire, "create"))
        client.call.return_value = {"ok": True, "messages": [{**message, "files": [{"id": "FOTHER"}]}]}
        with self.assertRaises(member_delivery.MemberDeliveryDeferred):
            voice.reconcile(client, channel, actor, wire, attempt)
        self.assertEqual(client.voice_call.call_count, before)

    def test_slack_audio_file_share_enters_existing_protected_attachment_path(self):
        event = {
            "type": "message", "subtype": "file_share", "channel": "CVOICE",
            "channel_type": "channel", "ts": "1700000000.000001", "user": "UVOICE",
            "files": [{"id": "FVOICE", "title": "Voice message", "mimetype": "audio/mp4",
                       "permalink": "https://workspace.slack.com/files/UVOICE/FVOICE/voice.m4a"}],
        }
        normalized = _normalize_slack_event({"team_id": "TVOICE", "event": event})
        self.assertEqual(normalized["metadata"]["slack_file_ids"], ["FVOICE"])
        self.assertEqual(normalized["attachments"], [
            {"title": "Voice message", "url": event["files"][0]["permalink"]},
        ])
        event["files"][0]["mimetype"] = "application/pdf"
        self.assertIsNone(_normalize_slack_event({"team_id": "TVOICE", "event": event}))


@override_settings(DEFAULT_BACKEND_URL="https://api.example", SECRET_KEY="image-link-test")
class SlackImageBridgeTests(SimpleTestCase):
    """MLAI Chat images reach Slack as image blocks, never as raw markdown."""

    def _signed(self, images, body):
        author, event_id = "a" * 64, "b" * 64
        event = {"delivery_type": "create", "source_message_id": event_id, "source_author_id": author, "text": body}
        raw = {"kind": 9, "event_id": event_id, "pubkey": author, "tags": [
            ["imeta", f"url {url}", f"x {digest}", f"size {size}", f"m {mime}", "dim 10x10"]
            for url, digest, size, mime in images
        ]}
        return event, raw

    def _row(self, event, images):
        return SimpleNamespace(
            pk=7, delivery_type="create", source_platform="buzz", source_channel_id="chat-room",
            source_message_id=event["source_message_id"],
            payload={**event, "metadata": {voice.IMAGE_META: images}},
        )

    def test_signed_images_become_image_blocks_without_markdown(self):
        first, second = b"\xff\xd8first-jpeg", b"\x89PNGsecond"
        d1, d2 = hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest()
        u1, u2 = f"https://chat.example/media/{d1}.jpg", f"https://chat.example/media/{d2}.png"
        webp = "e" * 64
        u3 = f"https://chat.example/media/{webp}.webp"
        body = f"*Ryan (MLAI Chat)*\n\nThe goodies are here!\n![image]({u1})\n![image]({u2})\n![image]({u3})"
        event, raw = self._signed(
            [(u1, d1, len(first), "image/jpeg"), (u2, d2, len(second), "image/png"), (u3, webp, 9, "image/webp"),
             ("https://chat.example/media/" + "c" * 64 + ".jpg", "c" * 64, 5, "image/jpeg")],  # not in body
            body,
        )
        images = voice.images_from_callback(event, raw)
        self.assertEqual([image["url"] for image in images], [u1, u2, u3])
        self.assertEqual(voice.images_from_callback({**event, "delivery_type": "edit"}, raw), [])

        client = Mock()
        channel = SimpleNamespace(slack_channel_id="CIMG", slack_workspace_id="TIMG")
        wire = {"kwargs": {"channel": "CIMG", "client_msg_id": "stable", "text": body}, "parent": ""}
        wire = voice.prepare(self._row(event, images), channel, client, wire)
        client.voice_call.assert_not_called()  # no Slack upload, no files:write needed
        text = f"*Ryan (MLAI Chat)*\n\nThe goodies are here!\n![image]({u3})"  # WebP stays a link
        self.assertEqual(wire["kwargs"]["text"], text)
        self.assertEqual(wire["text_hash"], member_delivery.text_hash(text))
        blocks = wire["kwargs"]["blocks"]
        self.assertEqual(blocks[0], {"type": "section", "text": {"type": "mrkdwn", "text": text}})
        self.assertEqual([block["type"] for block in blocks], ["section", "image", "image"])
        link = blocks[1]["image_url"]
        self.assertTrue(link.startswith("https://api.example/api/v1/integrations/bridge/slack-image/"))
        self.assertNotIn(d1, link)

        token = link.rsplit("/", 1)[1]
        with patch.object(voice.BuzzBridgeClient, "read_image", return_value=first) as read:
            self.assertEqual(voice.read_linked_image(token), (first, "image/jpeg"))
        self.assertEqual(read.call_args.kwargs, {
            "channel_id": "chat-room", "slack_workspace_id": "TIMG", "slack_channel_id": "CIMG",
            "event_id": event["source_message_id"], "author_id": event["source_author_id"],
            "sha256": d1, "size": len(first), "mime": "image/jpeg", "ext": "jpg",
        })
        from django.core import signing

        with self.assertRaises(signing.BadSignature):
            voice.read_linked_image(token[:-2] + "xx")
        with patch.object(voice.BuzzBridgeClient, "read_image", return_value=b"tampered"):
            with self.assertRaises(voice.BuzzBridgeError):
                voice.read_linked_image(token)

    def test_image_view_serves_only_signed_images(self):
        from django.test import RequestFactory

        from integrations.api_views_bridge import SlackBridgeImageView

        view = SlackBridgeImageView.as_view()
        with patch.object(voice, "read_linked_image", return_value=(b"png-bytes", "image/png")):
            response = view(RequestFactory().get("/x"), token="good")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(response.content, b"png-bytes")
        response = view(RequestFactory().get("/x"), token="not-a-token")
        self.assertEqual(response.status_code, 404)

    def test_long_text_is_split_into_valid_sections(self):
        text = "\n".join(["x" * 2000, "y" * 2000, "z" * 7000])
        blocks = voice.message_blocks(text, [{"type": "image", "image_url": "https://a/b", "alt_text": "Image"}])
        sections = [block["text"]["text"] for block in blocks if block["type"] == "section"]
        self.assertTrue(all(len(value) <= voice.SECTION_LIMIT for value in sections))
        self.assertEqual("".join(sections).replace("\n", ""), text.replace("\n", ""))
        self.assertEqual(blocks[-1]["type"], "image")

    def test_strip_image_links(self):
        url = "https://chat.example/media/" + "d" * 64 + ".jpg"
        self.assertEqual(voice.strip_image_links(f"see ![pic]({url}) here", [url]), "see  here")
        self.assertEqual(voice.strip_image_links(f"Edited\n![image]({url})", [url]), "Edited")
