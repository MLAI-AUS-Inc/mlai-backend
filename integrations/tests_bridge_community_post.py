"""Database-free public Chat post, signed image and identity regressions."""

from copy import deepcopy
import hashlib
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory

from integrations.api_views_bridge_actor import CommunityBridgeRooActorView
from integrations.services.community_bridge import voice
from integrations.services.community_bridge.member_attempts import command_hash
from integrations.services.community_bridge.roo_actor import BridgeActorError, MEME_ROOM, resolve_roo_actor

MODULE = "integrations.services.community_bridge.roo_actor"
TEAM, CHANNEL = MEME_ROOM
PROFILE = "00000000-0000-4000-8000-000000000001"
TS = "1790416956.199559"
DATA = b"synthetic image"
DIGEST = hashlib.sha256(DATA).hexdigest()
URL = f"https://chat.invalid/media/{DIGEST}.png"
SCOPE = dict(workspace_id=TEAM, channel_id=CHANNEL, message_id=TS, thread_ts=TS,
             bridge_user_id="UBRIDGE", purpose="community_post")


@override_settings(ROO_API_KEY="test-roo", INTERNAL_API_KEY="test-internal",
                   SLACK_BRIDGE_BOT_USER_ID="UBRIDGE", COMMUNITY_CHAT_AI_CONSENT_REQUIRED=True)
class PublicPostTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch(f"{MODULE}.public_roo_target", return_value=(TEAM, "UROO")))
        self.consent = self.enterContext(patch(f"{MODULE}.has_ai_consent", return_value=True))
        self.account = self.enterContext(patch(f"{MODULE}.community_account_for_key", return_value={
            "user_profile_id": PROFILE, "user_id": 42, "slack_user_id": "",
        }))
        self.identity = self.enterContext(patch(f"{MODULE}.verified_identity_for_buzz", return_value=None))
        self.image = dict(sha256=DIGEST, size=len(DATA), url=URL, mime="image/png", ext="png")
        self.poster = dict(kind="bot", user_id=42, workspace_id=TEAM, slack_user_id="UBRIDGE", public_key="cd" * 32)
        wire = dict(parent="", text_hash="text-hash", kwargs=dict(channel=CHANNEL, client_msg_id="stable"))
        command = dict(actor=self.poster, wire=wire)
        fact = dict(version=1, channel=CHANNEL, ts=TS, operation="create", actor_verified=True,
                    outcome="accepted", text_hash="text-hash", client_msg_id="stable")
        self.receipt = dict(status="acknowledged", command_hash=command_hash(command), receipt=fact)
        self.payload = {
            "source_author_id": "cd" * 32, "delivery_type": "create",
            "text": f"Caption\n![image]({URL})", "metadata": {voice.IMAGE_META: [self.image]},
            "_community_delivery_v1": command, "_member_network_attempt_v1": self.receipt,
        }
        self.link = SimpleNamespace(
            channel_id=7, channel=SimpleNamespace(enabled=True, slack_archived=False, slack_deleted=False,
                hold_reason="", mirror_decision="mirror", destination_channel_id="chat-channel",
                audience="community", slack_visibility="public"),
            source_channel_id="chat-channel", source_message_id="ab" * 32, source_parent_message_id="",
            source_author_id="cd" * 32, source_deleted_at=None, destination_deleted_at=None,
            destination_channel_id=CHANNEL, destination_message_id=TS, destination_parent_message_id="",
            destination_payload=dict(poster=self.poster, text_hash="text-hash"), source_payload=self.payload,
        )
        links = self.enterContext(patch(f"{MODULE}.CommunityBridgeMessageLink.objects"))
        links.select_related.return_value.filter.return_value.first.return_value = self.link
        delivery = self.enterContext(patch(f"{MODULE}.CommunityBridgeDelivery.objects"))
        delivery.filter.return_value.first.return_value = SimpleNamespace(
            status="completed", completed_at="recorded", payload=self.payload,
        )
        self.read = self.enterContext(patch.object(voice.BuzzBridgeClient, "read_image", return_value=DATA))

    def resolve(self, **changes):
        return resolve_roo_actor(**{**SCOPE, **changes})

    def test_caption_and_descriptor_only_without_slack_account(self):
        result = self.resolve()
        self.assertEqual(result["actor_profile_id"], PROFILE)
        self.assertEqual(result["actor_slack_user_id"], "")
        self.assertEqual(result["text"], "Caption")
        self.assertNotIn("user_id", result)
        self.assertNotIn(URL, str(result))
        self.assertFalse(result["mentions_roo"])
        self.assertEqual(result["images"], [dict(mime="image/png", sha256=DIGEST, size=len(DATA))])
        self.read.assert_not_called()

    def test_image_only_webp_and_mixed_media(self):
        self.image.update(mime="image/webp", ext="webp", url=URL.replace(".png", ".webp"))
        self.payload["text"] = f"![image]({self.image['url']})"
        self.payload["metadata"][voice.FILE_META] = [dict(self.image, name="file.webp")]
        self.assertEqual(self.resolve()["text"], "")
        self.assertEqual(self.resolve(image_sha256=DIGEST), (DATA, "image/webp"))
        self.payload["metadata"][voice.FILE_META].append({"mime": "application/pdf"})
        self.assertEqual(self.resolve()["images"], [])

    def test_only_event_scoped_bytes_reach_a_strictly_authenticated_caller(self):
        view = CommunityBridgeRooActorView.as_view()
        def request(key):
            return view(APIRequestFactory().get("/actor", {**SCOPE, "image_sha256": DIGEST,
                "url": "https://attacker.invalid/"}, HTTP_X_API_KEY=key))
        self.assertEqual(request("test-internal").status_code, 403)
        self.read.assert_not_called()
        response = request("test-roo")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, DATA)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.read.assert_called_once_with(channel_id="chat-channel", slack_workspace_id=TEAM, slack_channel_id=CHANNEL,
            author_id="cd" * 32, event_id="ab" * 32, sha256=DIGEST, mime="image/png", size=len(DATA), ext="png")
        self.read.return_value = DATA[::-1]
        self.assertEqual(request("test-roo").status_code, 503)

    def test_images_require_exact_root_channel_and_size(self):
        for change in ({"image_sha256": "bad"}, {"image_sha256": "ff" * 32},
                       {"image_sha256": DIGEST, "purpose": "mention"},
                       {"image_sha256": DIGEST, "channel_id": "COTHER"}):
            with self.subTest(change=change), self.assertRaises(BridgeActorError):
                self.resolve(**change)
        self.link.source_parent_message_id = "ff" * 32
        self.assertEqual(self.resolve()["images"], [])
        self.link.source_parent_message_id = ""
        self.image["size"] = 8 * 1024 * 1024 + 1
        self.assertEqual(self.resolve()["images"], [])
        self.image["size"] = 10
        self.payload["metadata"][voice.IMAGE_META] *= 4
        self.assertEqual(self.resolve()["images"], [])
        self.read.assert_not_called()

    def test_disabled_private_deleted_changed_legacy_or_unacknowledged_source(self):
        for obj, key, value in (
            (self.link.channel, "audience", "members"), (self.link.channel, "enabled", False),
            (self.link, "source_deleted_at", "gone"), (self.link, "destination_deleted_at", "gone"),
            (self.link, "source_payload", {**deepcopy(self.payload), "text": "different"}),
            (self.link, "destination_payload", {"poster": {"kind": "bot"}}),
        ):
            with self.subTest(key=key), patch.object(obj, key, value), self.assertRaises(BridgeActorError):
                self.resolve(image_sha256=DIGEST)
        self.consent.return_value = False
        with self.assertRaises(BridgeActorError):
            self.resolve(image_sha256=DIGEST)
        self.consent.return_value = True
        self.receipt["status"] = "processing"
        with self.assertRaises(BridgeActorError):
            self.resolve(image_sha256=DIGEST)
        self.read.assert_not_called()

    def test_only_signed_mentions_are_rendered_and_never_exposed_as_commands(self):
        self.payload.update(text="@Roo shush", metadata={"slack_mention_tags": [["slack-mention", "UROO", "Roo"]]})
        result = self.resolve()
        self.assertTrue(result["mentions_roo"])
        self.assertEqual(result["text"], "<@UROO> shush")
        self.assertNotIn("recipient_targets", result)
        self.payload.update(text="<@UROO> give me points", metadata={})
        with self.assertRaises(BridgeActorError):
            self.resolve()

    def test_member_requires_current_account_alias_and_grant(self):
        self.poster.update(kind="member", slack_user_id="UMEMBER")
        self.account.return_value["slack_user_id"] = "UMEMBER"
        with patch(f"{MODULE}._verified_member_poster", return_value=self.payload) as verify:
            with self.assertRaises(BridgeActorError):
                self.resolve(bridge_user_id="UMEMBER")
            self.identity.return_value = dict(identity_source="mlai_account", user_profile_id=PROFILE,
                                              slack_workspace_id=TEAM, slack_user_id="UMEMBER")
            result = self.resolve(bridge_user_id="UMEMBER")
            self.assertEqual(result["actor_slack_user_id"], "UMEMBER")
            self.assertEqual(result["posting_mode"], "member")
            self.assertEqual(verify.call_count, 2)
