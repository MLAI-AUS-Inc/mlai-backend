"""Member rollout of private inboxes: who may enroll without an invitation."""
import json
import tempfile
from uuid import uuid4

from django.test import SimpleTestCase, override_settings

from agent_runtime import native_providers, private_inbox_link

COMMUNITY = str(uuid4())
OTHER_COMMUNITY = str(uuid4())
OPEN = dict(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True,
            AGENT_RUNTIME_PRIVATE_INBOX_FILE="",
            AGENT_RUNTIME_PRIVATE_INBOX_ALL_MEMBERS_ENABLED=True,
            AGENT_RUNTIME_PRIVATE_INBOX_ALL_MEMBERS_PROVIDERS=frozenset({"claude-duet"}),
            AGENT_RUNTIME_NATIVE_COMMUNITIES={COMMUNITY: {"relay_url": "https://chat.example"}})


class PrivateInboxMemberRolloutTests(SimpleTestCase):
    @override_settings(**{**OPEN, "AGENT_RUNTIME_PRIVATE_INBOX_ALL_MEMBERS_ENABLED": False})
    def test_off_by_default_keeps_invitation_only(self):
        self.assertFalse(private_inbox_link.available("claude-duet", 42, COMMUNITY))
        self.assertFalse(private_inbox_link.configured("claude-duet"))
        self.assertEqual(private_inbox_link.candidate_providers(42), set())
        self.assertFalse(native_providers.private_dm_available("claude-duet", 42, COMMUNITY))

    @override_settings(**OPEN)
    def test_any_member_of_a_native_community_may_enroll_the_listed_provider(self):
        self.assertTrue(private_inbox_link.available("claude-duet", 42, COMMUNITY))
        self.assertTrue(private_inbox_link.available("claude-duet", "7", COMMUNITY))
        self.assertTrue(private_inbox_link.configured("claude-duet"))
        self.assertEqual(private_inbox_link.candidate_providers(42), {"claude-duet"})
        self.assertTrue(native_providers.private_dm_available("claude-duet", 42, COMMUNITY))

    @override_settings(**OPEN)
    def test_unlisted_provider_other_community_and_invalid_owner_stay_closed(self):
        self.assertFalse(private_inbox_link.available("meta-muse", 42, COMMUNITY))
        self.assertFalse(private_inbox_link.available("grok-bot", 42, COMMUNITY))
        self.assertFalse(private_inbox_link.available("claude-duet", 42, OTHER_COMMUNITY))
        self.assertFalse(private_inbox_link.available("claude-duet", 0, COMMUNITY))
        self.assertFalse(private_inbox_link.available("claude-duet", None, COMMUNITY))
        self.assertEqual(private_inbox_link.candidate_providers("not-an-id"), set())

    @override_settings(**{**OPEN, "AGENT_RUNTIME_PRIVATE_INBOX_ALL_MEMBERS_PROVIDERS": frozenset({"claude-duet", "grok-bot"})})
    def test_only_inbox_providers_can_be_opened(self):
        self.assertEqual(private_inbox_link.open_providers(), {"claude-duet"})

    @override_settings(**{**OPEN, "AGENT_RUNTIME_NATIVE_ENABLED": False})
    def test_native_kill_switch_closes_the_rollout(self):
        self.assertEqual(private_inbox_link.open_providers(), frozenset())
        self.assertFalse(private_inbox_link.available("claude-duet", 42, COMMUNITY))

    def test_invitations_still_add_providers_alongside_the_rollout(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as registry:
            json.dump([{"owner_id": "42", "community_id": COMMUNITY, "providers": ["meta-muse"]}], registry)
            registry.flush()
            with override_settings(**{**OPEN, "AGENT_RUNTIME_PRIVATE_INBOX_FILE": registry.name}):
                self.assertEqual(private_inbox_link.invitations(42, COMMUNITY), {"meta-muse", "claude-duet"})
                self.assertEqual(private_inbox_link.invitations(43, COMMUNITY), {"claude-duet"})
                self.assertEqual(private_inbox_link.candidate_providers(42), {"meta-muse", "claude-duet"})
