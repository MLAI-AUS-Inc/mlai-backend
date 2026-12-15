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


    @override_settings(SLACK_BRIDGE_BOT_USER_ID="UECHO")
    def test_public_caption_keeps_parent_identity_without_sharing_private_media(self):
        event = {
            "type": "message", "subtype": "file_share", "channel": "CFILE",
            "channel_type": "channel", "ts": "1700000000.000001", "user": "UFILE",
            "text": "Review the proposal",
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "PRIVATE"}}],
            "attachments": [{"text": "PRIVATE"}],
            "files": [{"id": "FIMAGE", "mimetype": "image/png", "title": "PRIVATE",
                       "permalink": "https://workspace.slack.com/files/PRIVATE",
                       "url_private": "https://files.slack.com/PRIVATE"}],
        }
        def normalize(data):
            return _normalize_slack_event({"team_id": "TWORK", "event": data})

        update = {"type": "message", "subtype": "message_changed", "channel": "CFILE",
                  "channel_type": "channel", "hidden": True, "message": event}
        for data in (event, update):
            normalized = normalize(data)
            self.assertEqual(normalized["source_channel_id"], event["channel"])
            self.assertEqual(normalized["source_message_id"], event["ts"])
            self.assertEqual(normalized["text"], event["text"])
            self.assertEqual(normalized["metadata"]["slack_display_markdown"], event["text"])
            self.assertEqual(normalized["attachments"], [])
            self.assertNotIn("PRIVATE", repr(normalized))
        self.assertEqual(normalize(event)["metadata"]["slack_file_ids"], ["FIMAGE"])
        self.assertTrue(normalize(event)["metadata"]["slack_file_caption"])
        for changed in ({"is_private": True}, {"hidden": True}, {"channel_type": "group"},
                        {"channel_type": "mpim"}, {"channel_type": "im"}, {"is_ext_shared": True},
                        {"user": "UECHO"}, {"user": ""}, {"files": [{"id": "invalid"}]},
                        {"ts": "not-a-ts"}, {"text": " "}):
            with self.subTest(changed=changed):
                self.assertIsNone(normalize({**event, **changed}))
                self.assertIsNone(normalize({**update, "message": {**event, **changed}}))

    def test_explicit_empty_caption_edit_is_neutral_without_copying_the_old_text(self):
        message = {
            "subtype": "file_share", "ts": "1700000000.000001", "user": "UFILE", "text": "  ",
            "files": [{"id": "FIMAGE", "title": "PRIVATE"}],
            "attachments": [{"text": "PRIVATE"}], "blocks": [{"text": "PRIVATE"}],
        }
        edit = {
            "type": "message", "subtype": "message_changed", "channel": "CFILE",
            "channel_type": "channel", "event_ts": "1700000002.000001",
            "previous_message": {**message, "text": "PRIVATE"},
        }
        def normalize(value):
            return _normalize_slack_event({"team_id": "TWORK", "event": {**edit, "message": value}})

        cleared = normalize(message)
        self.assertEqual(cleared["delivery_type"], "edit")
        self.assertEqual(cleared["text"], "File caption removed.")
        self.assertEqual(cleared["metadata"]["slack_display_markdown"], cleared["text"])
        self.assertEqual(cleared["attachments"], [])
        self.assertNotIn("PRIVATE", repr(cleared))
        self.assertIsNone(normalize({k: v for k, v in message.items() if k != "text"}))
        for changes in ({"text": None}, {"is_private": True}, {"is_shared": True}, {"files": []}):
            self.assertIsNone(normalize({**message, **changes}))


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


@override_settings(DEFAULT_BACKEND_URL="https://api.example", SECRET_KEY="voice-link-test",
                   SLACK_VOICE_UPLOAD_CHANNELS="")
class SlackVoiceLinkFallbackTests(SimpleTestCase):
    """A voice note always reaches Slack playable: a native file, or a signed link."""

    def _voice(self, *, linked_form=False):
        audio = sample_audio()
        digest = hashlib.sha256(audio).hexdigest()
        url = f"https://chat.example/media/{digest}.wav"
        line = f"[Voice message](<{url}>)" if linked_form else f"[Voice message]({url})"
        body = f"*Sam (MLAI Chat)*\nListen to this\n{line}"
        event_id, author = "b" * 64, "a" * 64
        attachment = {"url": url, "sha256": digest, "size": len(audio)}
        row = SimpleNamespace(
            delivery_type="create", source_platform="buzz", source_channel_id="chat-room",
            source_message_id=event_id,
            payload={"source_author_id": author, "text": body, "metadata": {voice.META: attachment}},
        )
        channel = SimpleNamespace(slack_channel_id="CANY", slack_workspace_id="TVOICE")
        wire = {"kwargs": {"channel": "CANY", "client_msg_id": "stable", "text": body}, "parent": ""}
        return audio, digest, row, channel, wire

    def _token(self, wire):
        text = wire["kwargs"]["text"]
        start = text.index("<https://api.example/api/v1/integrations/bridge/slack-voice/") + 1
        link = text[start:text.index("|", start)]
        return link.rsplit("/", 1)[1]

    def test_member_without_files_write_gets_a_signed_playable_link(self):
        for linked_form in (False, True):
            with self.subTest(linked_form=linked_form):
                audio, digest, row, channel, wire = self._voice(linked_form=linked_form)
                client = Mock(spec=["voice_call", "can_upload_files"])
                client.can_upload_files.return_value = False
                wire = voice.prepare(row, channel, client, wire)
                client.voice_call.assert_not_called()
                self.assertNotIn("voice_file_id", wire)
                text = wire["kwargs"]["text"]
                self.assertNotIn("chat.example/media", text)
                self.assertTrue(text.startswith("*Sam (MLAI Chat)*\nListen to this\n<https://api.example/"))
                self.assertTrue(text.endswith(f"|{voice.VOICE_LINK_LABEL}>"))
                self.assertNotIn(digest, text)
                self.assertEqual(wire["text_hash"], member_delivery.text_hash(text))

                token = self._token(wire)
                with patch.object(voice.BuzzBridgeClient, "read_voice", return_value=audio) as read:
                    self.assertEqual(voice.read_linked_voice(token), audio)
                self.assertEqual(read.call_args.kwargs, {
                    "channel_id": "chat-room", "slack_workspace_id": "TVOICE", "slack_channel_id": "CANY",
                    "event_id": "b" * 64, "author_id": "a" * 64, "sha256": digest, "size": len(audio),
                })
                from django.core import signing

                with self.assertRaises(signing.BadSignature):
                    voice.read_linked_voice(token[:-2] + "xx")
                with patch.object(voice.BuzzBridgeClient, "read_voice", return_value=b"tampered" * 10):
                    with self.assertRaises(voice.BuzzBridgeError):
                        voice.read_linked_voice(token)

    def test_every_channel_uploads_by_default_and_off_turns_uploads_off(self):
        with override_settings(SLACK_VOICE_UPLOAD_CHANNELS=""):
            self.assertIsNone(voice.upload_channels())
        with override_settings(SLACK_VOICE_UPLOAD_CHANNELS="C1, C2"):
            self.assertEqual(voice.upload_channels(), {"C1", "C2"})
        with override_settings(SLACK_VOICE_UPLOAD_CHANNELS="off"):
            self.assertEqual(voice.upload_channels(), frozenset())
            _, _, row, channel, wire = self._voice()
            client = Mock(spec=["voice_call", "can_upload_files"])
            client.can_upload_files.return_value = True
            wire = voice.prepare(row, channel, client, wire)
            client.voice_call.assert_not_called()
            self.assertIn("/bridge/slack-voice/", wire["kwargs"]["text"])

    def test_uploader_in_any_channel_gets_a_native_file(self):
        audio, _, row, channel, wire = self._voice()
        client = Mock(spec=["voice_call", "can_upload_files"])
        client.can_upload_files.return_value = True
        client.voice_call.return_value = {"ok": True, "file_id": "FVOICE",
                                          "upload_url": "https://files.slack.com/upload/v1/test"}
        upload = Mock()
        upload.__enter__ = Mock(return_value=SimpleNamespace(status_code=200))
        upload.__exit__ = Mock(return_value=False)
        with (
            patch.object(voice, "guard_delivery"),
            patch.object(voice.BuzzBridgeClient, "read_voice", return_value=audio),
            patch.object(voice.requests, "post", return_value=upload),
        ):
            wire = voice.prepare(row, channel, client, wire)
        self.assertEqual(wire["voice_file_id"], "FVOICE")
        self.assertEqual(wire["kwargs"]["text"], "*Sam (MLAI Chat)*\nListen to this")

    def test_permanent_slack_refusal_falls_back_to_the_link_and_transient_errors_retry(self):
        from slack_sdk.errors import SlackApiError

        audio, _, row, channel, wire = self._voice()
        client = Mock(spec=["voice_call", "can_upload_files"])
        client.can_upload_files.return_value = True
        client.voice_call.side_effect = SlackApiError("refused", {"ok": False, "error": "missing_scope"})
        with (
            patch.object(voice, "guard_delivery"),
            patch.object(voice.BuzzBridgeClient, "read_voice", return_value=audio),
        ):
            linked = voice.prepare(row, channel, client, dict(wire))
            self.assertNotIn("voice_file_id", linked)
            self.assertIn("/bridge/slack-voice/", linked["kwargs"]["text"])
            client.voice_call.side_effect = SlackApiError("slow down", {"ok": False, "error": "ratelimited"})
            with self.assertRaises(SlackApiError):
                voice.prepare(row, channel, client, dict(wire))

    def test_member_client_reports_its_files_write_scope(self):
        client = member_delivery._Client(None, None, SimpleNamespace(scopes=("chat:write",)), None)
        self.assertFalse(client.can_upload_files())
        client.authority = SimpleNamespace(scopes=("chat:write", "files:write"))
        self.assertTrue(client.can_upload_files())
        client.read_only = True
        self.assertFalse(client.can_upload_files())

    def test_voice_view_plays_whole_file_and_byte_ranges(self):
        from django.test import RequestFactory

        from integrations.api_views_bridge import SlackBridgeVoiceView

        audio = sample_audio()
        view = SlackBridgeVoiceView.as_view()
        with patch.object(voice, "read_linked_voice", return_value=audio):
            whole = view(RequestFactory().get("/x"), token="good")
            part = view(RequestFactory().get("/x", HTTP_RANGE="bytes=0-43"), token="good")
            tail = view(RequestFactory().get("/x", HTTP_RANGE="bytes=-10"), token="good")
            beyond = view(RequestFactory().get("/x", HTTP_RANGE=f"bytes={len(audio)}-"), token="good")
        self.assertEqual(whole.status_code, 200)
        self.assertEqual(whole["Content-Type"], "audio/wav")
        self.assertEqual(whole["Accept-Ranges"], "bytes")
        self.assertEqual(whole.content, audio)
        self.assertEqual(part.status_code, 206)
        self.assertEqual(part.content, audio[:44])
        self.assertEqual(part["Content-Range"], f"bytes 0-43/{len(audio)}")
        self.assertEqual(tail.content, audio[-10:])
        self.assertEqual(beyond.status_code, 416)
        self.assertEqual(view(RequestFactory().get("/x"), token="not-a-token").status_code, 404)


@override_settings(DEFAULT_BACKEND_URL="https://api.example", SECRET_KEY="file-link-test",
                   SLACK_VOICE_UPLOAD_CHANNELS="")
class SlackFileBridgeTests(SimpleTestCase):
    """Chat video, documents and WebP reach Slack as a native file or a signed link."""

    def _message(self, items, body):
        author, event_id = "a" * 64, "b" * 64
        event = {"delivery_type": "create", "source_message_id": event_id, "source_author_id": author, "text": body}
        raw = {"kind": 9, "event_id": event_id, "pubkey": author, "tags": [
            ["imeta", f"url {url}", f"x {digest}", f"size {size}", f"m {mime}", *extra]
            for url, digest, size, mime, extra in items
        ]}
        return event, raw

    def _row(self, event, files):
        return SimpleNamespace(
            pk=9, delivery_type="create", source_platform="buzz", source_channel_id="chat-room",
            source_message_id=event["source_message_id"],
            payload={**event, "metadata": {voice.FILE_META: files}},
        )

    def _pdf(self):
        content = b"%PDF-1.7 board notes %%EOF"
        digest = hashlib.sha256(content).hexdigest()
        return content, digest, f"https://chat.example/media/{digest}.pdf"

    def test_callback_records_every_other_signed_file_but_not_voice_or_block_images(self):
        audio = sample_audio()
        voice_digest = hashlib.sha256(audio).hexdigest()
        voice_url = f"https://chat.example/media/{voice_digest}.wav"
        _, pdf_digest, pdf_url = self._pdf()
        video_url = "https://chat.example/media/" + "c" * 64 + ".mp4"
        webp_url = "https://chat.example/media/" + "d" * 64 + ".webp"
        jpeg_url = "https://chat.example/media/" + "e" * 64 + ".jpg"
        hidden_url = "https://chat.example/media/" + "f" * 64 + ".zip"  # not in the text
        body = (f"Files\n[Voice message]({voice_url})\n[Board <notes>.pdf]({pdf_url})\n"
                f"![video]({video_url})\n![image]({webp_url})\n![image]({jpeg_url})")
        event, raw = self._message([
            (voice_url, voice_digest, len(audio), "audio/wav", ["duration 1"]),
            (pdf_url, pdf_digest, 26, "application/pdf", ["filename Board <notes>.pdf"]),
            (video_url, "c" * 64, 4_000_000, "video/mp4", []),
            (webp_url, "d" * 64, 900, "image/webp", []),
            (jpeg_url, "e" * 64, 900, "image/jpeg", []),
            (hidden_url, "f" * 64, 10, "application/zip", []),
        ], body)
        files = voice.files_from_callback(event, raw)
        self.assertEqual([item["url"] for item in files], [pdf_url, video_url, webp_url])
        self.assertEqual([item["name"] for item in files], ["Board notes .pdf", "Video.mp4", "Image.webp"])
        self.assertEqual(files[1]["mime"], "video/mp4")
        self.assertEqual(voice.files_from_callback({**event, "delivery_type": "edit"}, raw), [])
        oversized = self._message([(pdf_url, pdf_digest, voice.MAX_FILE_BYTES + 1, "application/pdf", [])], body)
        self.assertEqual(voice.files_from_callback(*oversized), [])

    def test_member_without_upload_gets_signed_links_that_open_each_file(self):
        content, digest, url = self._pdf()
        big_url = "https://chat.example/media/" + "c" * 64 + ".mp4"
        big = {"sha256": "c" * 64, "size": voice.MAX_LINKED_FILE_BYTES + 1, "url": big_url,
               "mime": "video/mp4", "ext": "mp4", "name": "Launch.mp4"}
        pdf = {"sha256": digest, "size": len(content), "url": url, "mime": "application/pdf",
               "ext": "pdf", "name": "Q&A.pdf"}
        body = f"*Sam (MLAI Chat)*\nHere you go\n[Q&A.pdf](<{url}>)\n![video]({big_url})"
        event = {"delivery_type": "create", "source_message_id": "b" * 64, "source_author_id": "a" * 64}
        row = self._row(event, [pdf, big])
        channel = SimpleNamespace(slack_channel_id="CFILE", slack_workspace_id="TFILE")
        client = Mock(spec=["voice_call", "can_upload_files"])
        client.can_upload_files.return_value = False
        wire = {"kwargs": {"channel": "CFILE", "client_msg_id": "stable", "text": body}, "parent": ""}
        wire = voice.prepare(row, channel, client, wire)
        client.voice_call.assert_not_called()
        text = wire["kwargs"]["text"]
        self.assertNotIn("chat.example/media", text)
        lines = text.split("\n")
        self.assertEqual(lines[:2], ["*Sam (MLAI Chat)*", "Here you go"])
        self.assertTrue(lines[2].startswith("<https://api.example/api/v1/integrations/bridge/slack-file/"))
        self.assertTrue(lines[2].endswith("|:page_facing_up: Q&amp;A.pdf>"))
        self.assertEqual(lines[3], ":film_frames: Launch.mp4 (open it in MLAI Chat)")
        self.assertEqual(wire["text_hash"], member_delivery.text_hash(text))

        token = lines[2][1:lines[2].index("|")].rsplit("/", 1)[1]
        with patch.object(voice.BuzzBridgeClient, "read_file", return_value=content) as read:
            self.assertEqual(voice.read_linked_file(token), (content, "application/pdf", "Q&A.pdf"))
        self.assertEqual(read.call_args.kwargs, {
            "channel_id": "chat-room", "slack_workspace_id": "TFILE", "slack_channel_id": "CFILE",
            "event_id": "b" * 64, "author_id": "a" * 64, "sha256": digest, "size": len(content),
            "mime": "application/pdf", "ext": "pdf",
        })
        from django.core import signing

        with self.assertRaises(signing.BadSignature):
            voice.read_linked_file(token[:-2] + "xx")
        with patch.object(voice.BuzzBridgeClient, "read_file", return_value=b"tampered"):
            with self.assertRaises(voice.BuzzBridgeError):
                voice.read_linked_file(token)

    def test_uploader_shares_a_lone_file_natively_with_its_name(self):
        content, digest, url = self._pdf()
        item = {"sha256": digest, "size": len(content), "url": url, "mime": "application/pdf",
                "ext": "pdf", "name": "Board notes.pdf"}
        event = {"delivery_type": "create", "source_message_id": "b" * 64, "source_author_id": "a" * 64}
        channel = SimpleNamespace(slack_channel_id="CFILE", slack_workspace_id="TFILE")
        client = Mock(spec=["voice_call", "can_upload_files"])
        client.can_upload_files.return_value = True
        client.voice_call.return_value = {"ok": True, "file_id": "FDOC",
                                          "upload_url": "https://files.slack.com/upload/v1/doc"}
        upload = Mock()
        upload.__enter__ = Mock(return_value=SimpleNamespace(status_code=200))
        upload.__exit__ = Mock(return_value=False)
        wire = {"kwargs": {"channel": "CFILE", "client_msg_id": "stable",
                           "text": f"Minutes attached\n[Board notes.pdf]({url})"}, "parent": "1.2"}
        with (
            patch.object(voice, "guard_delivery"),
            patch.object(voice.BuzzBridgeClient, "read_file", return_value=content),
            patch.object(voice.requests, "post", return_value=upload) as posted,
        ):
            wire = voice.prepare(self._row(event, [item]), channel, client, wire)
        self.assertEqual(wire["voice_file_id"], "FDOC")
        self.assertEqual(wire["voice_file_title"], "Board notes.pdf")
        self.assertEqual(wire["kwargs"]["text"], "Minutes attached")
        self.assertEqual(posted.call_args.kwargs["data"], content)
        self.assertEqual(client.voice_call.call_args.kwargs,
                         {"filename": "Board notes.pdf", "length": len(content)})

        client.voice_call.reset_mock()
        voice.share(client, wire)
        self.assertEqual(client.voice_call.call_args.args, (voice.COMPLETE,))
        self.assertEqual(client.voice_call.call_args.kwargs, {
            "channel_id": "CFILE", "files": [{"id": "FDOC", "title": "Board notes.pdf"}],
            "initial_comment": "Minutes attached", "thread_ts": "1.2",
        })

    def test_permanent_refusal_or_several_files_fall_back_to_links(self):
        from slack_sdk.errors import SlackApiError

        content, digest, url = self._pdf()
        item = {"sha256": digest, "size": len(content), "url": url, "mime": "application/pdf",
                "ext": "pdf", "name": "notes.pdf"}
        other = {**item, "sha256": "c" * 64, "url": "https://chat.example/media/" + "c" * 64 + ".pdf",
                 "name": "more.pdf"}
        event = {"delivery_type": "create", "source_message_id": "b" * 64, "source_author_id": "a" * 64}
        channel = SimpleNamespace(slack_channel_id="CFILE", slack_workspace_id="TFILE")
        client = Mock(spec=["voice_call", "can_upload_files"])
        client.can_upload_files.return_value = True
        client.voice_call.side_effect = SlackApiError("refused", {"ok": False, "error": "no_permission"})
        base = {"kwargs": {"channel": "CFILE", "client_msg_id": "stable", "text": f"[notes.pdf]({url})"},
                "parent": ""}
        with (
            patch.object(voice, "guard_delivery"),
            patch.object(voice.BuzzBridgeClient, "read_file", return_value=content),
        ):
            linked = voice.prepare(self._row(event, [item]), channel, client, dict(base))
            self.assertNotIn("voice_file_id", linked)
            self.assertIn("/bridge/slack-file/", linked["kwargs"]["text"])
            client.voice_call.reset_mock()
            several = voice.prepare(self._row(event, [item, other]), channel, client, dict(base))
            client.voice_call.assert_not_called()
            self.assertEqual(several["kwargs"]["text"].count("/bridge/slack-file/"), 2)
            client.voice_call.side_effect = SlackApiError("slow down", {"ok": False, "error": "ratelimited"})
            with self.assertRaises(SlackApiError):
                voice.prepare(self._row(event, [item]), channel, client, dict(base))

    def test_file_view_plays_media_inline_and_downloads_everything_else(self):
        from django.test import RequestFactory

        from integrations.api_views_bridge import SlackBridgeFileView

        view = SlackBridgeFileView.as_view()
        video = b"\x00\x00\x00\x18ftypmp42" + b"x" * 100
        with patch.object(voice, "read_linked_file", return_value=(video, "video/mp4", "Launch day.mp4")):
            whole = view(RequestFactory().get("/x"), token="good")
            part = view(RequestFactory().get("/x", HTTP_RANGE="bytes=4-11"), token="good")
        self.assertEqual(whole.status_code, 200)
        self.assertEqual(whole["Content-Type"], "video/mp4")
        self.assertTrue(whole["Content-Disposition"].startswith('inline; filename="Launch day.mp4"'))
        # The browser's own player loads the file again from the page's origin;
        # a sandbox would make that origin opaque and the video would never load.
        self.assertNotIn("sandbox", whole["Content-Security-Policy"])
        self.assertIn("default-src 'none'", whole["Content-Security-Policy"])
        self.assertEqual(part.status_code, 206)
        self.assertEqual(part.content, video[4:12])
        page = b"<html><script>alert(1)</script></html>"
        with patch.object(voice, "read_linked_file", return_value=(page, "text/html", 'a"b.html')):
            html = view(RequestFactory().get("/x"), token="good")
        self.assertEqual(html["Content-Type"], "application/octet-stream")
        self.assertTrue(html["Content-Disposition"].startswith('attachment; filename="a_b.html"'))
        self.assertEqual(html["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", html["Content-Security-Policy"])
        self.assertEqual(view(RequestFactory().get("/x"), token="not-a-token").status_code, 404)
