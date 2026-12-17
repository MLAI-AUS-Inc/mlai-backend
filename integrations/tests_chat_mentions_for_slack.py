"""Database-free checks that Chat picks reach Slack as mentions in private chats."""

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from integrations.services.slack_channel_mentions import (
    chat_mentions_for_slack,
    render_slack_mentions,
)

ROO_KEY = "cc" * 32
SHAN_KEY = "aa" * 32
OTHER_KEY = "bb" * 32
IDENTITY = "integrations.services.community_bridge.identity.verified_identity_for_buzz"


def identities(mapping):
    def lookup(*, slack_workspace_id, buzz_pubkey):
        assert slack_workspace_id == "TMLAI"
        slack_id = mapping.get(buzz_pubkey)
        if slack_id is None:
            return None
        return {"identity_source": "mlai_account", "slack_user_id": slack_id}

    return lookup


@override_settings(
    COMMUNITY_CHAT_RELAY_URL="wss://chat.mlai.au",
    COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TMLAI",
    COMMUNITY_CHAT_ROO_SLACK_USER_ID="UROO",
    COMMUNITY_CHAT_ROO_POINTS_PUBLIC_KEY=ROO_KEY,
)
class ChatMentionsForSlackTests(SimpleTestCase):
    text = "@Roo give 5 points to @Shan for test"
    tags = [["mlai-mention", ROO_KEY, "Roo"], ["mlai-mention", SHAN_KEY, "Shan"]]

    def mentions(self, text=None, tags=None, kind="private_channel", linked=None):
        with patch(IDENTITY, side_effect=identities({SHAN_KEY: "USHAN"} if linked is None else linked)):
            return chat_mentions_for_slack(
                self.text if text is None else text,
                self.tags if tags is None else tags,
                workspace_id="TMLAI",
                conversation_kind=kind,
            )

    def test_picked_roo_and_member_become_slack_mentions_in_a_private_channel(self):
        added = self.mentions()
        self.assertEqual(
            added, [["slack-mention", "UROO", "Roo"], ["slack-mention", "USHAN", "Shan"]]
        )
        text, ids = render_slack_mentions(self.text, added)
        self.assertEqual(text, "<@UROO> give 5 points to <@USHAN> for test")
        self.assertEqual(ids, ["UROO", "USHAN"])

    def test_roo_is_left_alone_outside_private_channels(self):
        for kind in ("im", "mpim"):
            self.assertEqual(self.mentions(kind=kind), [["slack-mention", "USHAN", "Shan"]])

    def test_another_workspace_gets_no_roo_or_people(self):
        with patch(IDENTITY, return_value=None):
            added = chat_mentions_for_slack(
                self.text, self.tags, workspace_id="TOTHER", conversation_kind="private_channel"
            )
        self.assertEqual(added, [])

    def test_unlinked_members_and_other_identity_sources_stay_plain(self):
        self.assertEqual(self.mentions(linked={}), [["slack-mention", "UROO", "Roo"]])
        with patch(IDENTITY, return_value={"identity_source": "slack", "slack_user_id": "USHAN"}):
            added = chat_mentions_for_slack(
                "@Shan hi", [self.tags[1]], workspace_id="TMLAI", conversation_kind="im"
            )
        self.assertEqual(added, [])

    def test_names_already_picked_from_slack_are_not_repeated(self):
        tags = [*self.tags, ["slack-mention", "USHAN", "Shan"]]
        self.assertEqual(self.mentions(tags=tags), [["slack-mention", "UROO", "Roo"]])

    def test_a_label_naming_two_slack_people_stays_plain(self):
        tags = [["mlai-mention", SHAN_KEY, "Sam"], ["mlai-mention", OTHER_KEY, "Sam"]]
        added = self.mentions(
            text="@Sam hi", tags=tags, linked={SHAN_KEY: "USAM1", OTHER_KEY: "USAM2"}
        )
        self.assertEqual(added, [])

    def test_roo_key_under_another_label_is_not_roo(self):
        self.assertEqual(
            self.mentions(text="@Bot hi", tags=[["mlai-mention", ROO_KEY, "Bot"]]), []
        )

    def test_names_missing_from_the_text_and_bad_tags_add_nothing(self):
        self.assertEqual(self.mentions(text="no mentions here"), [])
        self.assertEqual(self.mentions(tags=[["mlai-mention", "bad", "Roo"]]), [])

    def test_never_more_than_twenty_slack_mentions(self):
        existing = [["slack-mention", f"U{i:03d}", f"P{i}"] for i in range(20)]
        self.assertEqual(self.mentions(tags=[*self.tags, *existing]), [])
