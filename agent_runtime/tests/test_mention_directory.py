"""Agents in the @ list directory, without a database or network."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from agent_runtime import mention_directory, native_sources

COMMUNITY = "11111111-1111-4111-8111-111111111111"
CHANNEL = "22222222-2222-4222-8222-222222222222"
RELAY = "https://chat.example"
CONFIG = {COMMUNITY: {"relay_url": RELAY, "channel_ids": [CHANNEL]}}
OWNER_KEY = "a" * 64
SECOND_DEVICE = "b" * 64
PICTURE = "https://chat.example/media/" + "ab" * 32 + ".png"
FLAGS = {"AGENT_RUNTIME_MENTION_DIRECTORY_AGENTS": True, "AGENT_RUNTIME_NATIVE_COMMUNITIES": CONFIG,
         "COMMUNITY_CHAT_RELAY_URL": "wss://chat.example"}


def installation(name="Maek", key="d" * 64, app_id="openai-dot", **extra):
    owner = SimpleNamespace(pk=1, is_active=True, full_name="Sam Donegan")
    values = {"pk": name, "name": name, "public_key": key, "app_id": app_id, "owner": owner, "owner_device_id": 1,
              "owner_device": SimpleNamespace(public_key=OWNER_KEY),
              "handle": f"sam-donegan-{name.lower()}@chat.example",
              "profile_events": [{"kind": 0, "content": json.dumps({"picture": PICTURE})}]}
    values.update(extra)
    return SimpleNamespace(**values)


class TaggableAgentTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.rows = [installation()]
        self.grant = SimpleNamespace(resources=[f"chat:{COMMUNITY}/{CHANNEL}"])
        self.installations = self.enterContext(patch("agent_runtime.models.AgentInstallation.objects"))
        self.installations.select_related.return_value.filter.return_value.order_by.return_value \
            .__getitem__.side_effect = lambda _: self.rows
        self.grants = self.enterContext(patch("agent_runtime.models.AgentGrant.objects"))
        self.grants.filter.return_value.order_by.return_value.first.side_effect = lambda: self.grant
        devices = MagicMock()
        devices.values_list.return_value = [OWNER_KEY, SECOND_DEVICE]
        self.enterContext(patch.object(native_sources, "verified_devices", return_value=devices))
        self.enterContext(patch.object(native_sources, "parse_resource", return_value=(COMMUNITY, CHANNEL)))

    def test_switched_off_by_default(self):
        self.assertEqual(mention_directory.taggable_agents(), [])
        self.installations.select_related.assert_not_called()

    @override_settings(**FLAGS)
    def test_personal_dot_row_names_its_owner_and_what_guests_get(self):
        [row] = mention_directory.taggable_agents()
        self.assertEqual(row, {
            "pubkey": "d" * 64, "display_name": "Maek", "handle": "sam-donegan-maek", "avatar_url": PICTURE,
            "kind": "agent", "agent_kind": "personal_dot", "owner_name": "Sam Donegan",
            "owner_pubkeys": [OWNER_KEY, SECOND_DEVICE], "guest_reply": "silent"})
        query = self.installations.select_related.return_value.filter.call_args.kwargs
        self.assertEqual(query["community_id"], COMMUNITY)
        self.assertEqual(query["state"], "active")
        self.assertTrue(query["suspended_at__isnull"])

    @override_settings(**FLAGS, AGENT_RUNTIME_NATIVE_GUEST_REPLY_ENABLED=True, AGENT_RUNTIME_PERSONAL_CONTEXT_ENABLED=True)
    def test_guest_reply_follows_the_fixed_reply_switch(self):
        with patch("agent_runtime.personal_context.enabled", return_value=True):
            [row] = mention_directory.taggable_agents()
        self.assertEqual(row["guest_reply"], "owner_only")

    @override_settings(**FLAGS)
    def test_community_agent_lists_its_channel_and_answers_anyone(self):
        self.rows = [installation("Roo helper", key="e" * 64, app_id="mlai-community")]
        [row] = mention_directory.taggable_agents()
        self.assertEqual((row["agent_kind"], row["guest_reply"], row["channel_ids"], row["avatar_url"]),
                         ("community_agent", "public_reply", [CHANNEL], ""))

    @override_settings(**FLAGS)
    def test_unpublished_inactive_or_ungranted_agents_are_left_out(self):
        gone = installation("Gone", key="1" * 64)
        gone.owner = SimpleNamespace(pk=2, is_active=False, full_name="Left")
        self.rows = [installation("Draft", key="2" * 64, profile_events=[]), gone,
                     installation("Bad key", key="not-a-key"), installation("Kept", key="3" * 64)]
        self.assertEqual([row["display_name"] for row in mention_directory.taggable_agents()], ["Kept"])
        cache.clear()
        self.grant = None
        self.assertEqual(mention_directory.taggable_agents(), [])

    @override_settings(**FLAGS)
    def test_unset_owner_name_is_left_blank_for_the_app_to_word(self):
        self.rows[0].owner.full_name = ""
        self.assertEqual(mention_directory.taggable_agents()[0]["owner_name"], "")

    @override_settings(**FLAGS)
    def test_one_cached_list_until_an_installation_or_grant_changes(self):
        mention_directory.taggable_agents()
        mention_directory.taggable_agents()
        self.assertEqual(self.installations.select_related.call_count, 1)
        from django.db.models.signals import post_save

        from agent_runtime.models import AgentGrant
        post_save.send(sender=AgentGrant, instance=None, created=False)
        mention_directory.taggable_agents()
        self.assertEqual(self.installations.select_related.call_count, 2)

    @override_settings(**{**FLAGS, "COMMUNITY_CHAT_RELAY_URL": "wss://elsewhere.example"})
    def test_unconfigured_community_lists_nothing(self):
        self.assertEqual(mention_directory.taggable_agents(), [])
        self.installations.select_related.assert_not_called()
