from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from slack_sdk.errors import SlackApiError

from integrations.services import slack_mention_directory as directory
from integrations.services import slack_dm_mirror as mirror
from integrations.services import slack_mentions as mentions
from integrations.services import slack_workspace_users as snapshots
from integrations.services.message_sync.scheduler import BudgetDeferred


@override_settings(
    COMMUNITY_CHAT_RELAY_URL="wss://chat.mlai.au",
    COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TMLAI",
    COMMUNITY_CHAT_ROO_SLACK_USER_ID="UROO",
    MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID="TMLAI",
    SLACK_BRIDGE_BOT_TOKEN="synthetic-directory-token",
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class WorkspaceMentionTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.user = SimpleNamespace(pk=1, is_active=True)
        self.authority = SimpleNamespace(grant_id=1, user_id=2, connection_id=3,
            workspace_id="TMLAI", slack_user_id="UREADER", consent_generation="consent",
            consent_version="current", oauth_generation="oauth", scopes=("users:read", "channels:read", "channels:history"),
            access_token="synthetic-user-token")
        self.client = MagicMock()
        self.client.conversations_info.return_value = {"ok": True, "channel": {
            "id": "CPUBLIC", "is_private": False, "is_channel": True, "is_member": True}}
        self.client.conversations_members.return_value = {"members": ["UALICE"]}
        self.client.users_list.return_value = {
            "members": [
                {
                    "id": "UALICE",
                    "team_id": "TMLAI",
                    "profile": {
                        "display_name": "Alice",
                        "email": "private@example.test",
                    },
                },
                {"id": "UBOT", "is_bot": True, "team_id": "TMLAI", "name": "Other app"},
                {"id": "UDELETED", "deleted": True},
                {"id": "UFOREIGN", "team_id": "TOTHER"},
            ]
        }
        patches = [
            patch.object(directory, "require_community_access"),
            patch.object(
                directory.directory, "read", side_effect=lambda authority, connection, method, **kwargs: getattr(self.client, method)(**kwargs)
            ),
            patch.object(directory.SlackDmMirrorConversation, "objects"),
            patch.object(directory.CommunityBridgeChannel, "objects"),
            patch(
                "integrations.services.slack_mentions.CommunityBridgeIdentityLink.objects"
            ),
            patch.object(directory.directory, "capture_reader", side_effect=lambda workspace, **kwargs: self.authority if workspace == "TMLAI" else None),
            patch.object(directory.directory, "fence", side_effect=lambda *args, **kwargs: nullcontext((None, None))),
            patch.object(directory.mirror, "_invoke_slack_with_locked_connection", side_effect=lambda authority, connection, method, **kwargs: getattr(self.client, method)(**kwargs)),
        ]
        self.mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.mocks[
            2
        ].select_related.return_value.filter.return_value.first.return_value = None
        self.mocks[3].filter.return_value.first.return_value = SimpleNamespace(
            slack_channel_id="CPUBLIC", audience="community"
        )
        self.mocks[4].filter.return_value.values_list.return_value = []

    def search(self, **kwargs):
        return directory.search_workspace_mentions(
            self.user, channel_id="11111111-1111-4111-8111-111111111111", **kwargs
        )

    def test_no_import_grant_can_find_roo_people_and_apps_without_emails(self):
        result = self.search()
        self.assertEqual(
            [u["slack_user_id"] for u in result["users"]], ["UROO", "UALICE", "UBOT"]
        )
        self.assertNotIn("private@example.test", str(result))
        self.assertTrue(result["users"][1]["is_member"])
        self.assertFalse(result["users"][0]["is_member"])

    def test_search_follows_an_empty_matching_page_to_later_people(self):
        self.client.users_list.side_effect = [
            {"members": [], "response_metadata": {"next_cursor": "second"}},
            {"members": [{"id": "ULATER", "team_id": "TMLAI", "name": "Later Person"}]},
        ]
        first = self.search(query="later")
        self.assertEqual(first["users"], [])
        self.assertTrue(first["next_cursor"])
        second = self.search(query="later", cursor=first["next_cursor"])
        self.assertEqual(second["users"][0]["slack_user_id"], "ULATER")

    def test_imported_reference_can_resolve_a_nonmember_by_exact_slack_id(self):
        result = self.search(query="UBOT")
        self.assertEqual(result["workspace_id"], "TMLAI")
        self.assertEqual([u["slack_user_id"] for u in result["users"]], ["UBOT"])
        self.assertFalse(result["users"][0]["is_member"])
        # Ordinary name searches remain valid even when they begin with U/W.
        self.client.users_list.return_value = {
            "members": [{"id": "UURSULA", "name": "Ursula"}]
        }
        cache.clear()
        self.assertEqual(
            self.search(query="ursula")["users"][0]["display_name"], "Ursula"
        )

    @override_settings(COMMUNITY_CHAT_ROO_POINTS_PUBLIC_KEY="cc" * 32)
    def test_public_directory_names_only_the_real_roo_as_the_worker_alias(self):
        rows = {user["slack_user_id"]: user for user in self.search()["users"]}
        self.assertEqual(rows["UROO"]["mention_alias_pubkey"], "cc" * 32)
        self.assertNotIn("mention_alias_pubkey", rows["UALICE"])
        self.assertNotIn("mention_alias_pubkey", rows["UBOT"])

    def test_snapshot_resolves_an_exact_id_without_provider_reads(self):
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        self.client.users_list.reset_mock()
        result = self.search(query="UBOT")
        self.assertEqual([u["slack_user_id"] for u in result["users"]], ["UBOT"])
        self.client.users_list.assert_not_called()

    def test_paused_private_import_never_uses_owner_token_or_claims_membership(self):
        self.mocks[
            2
        ].select_related.return_value.filter.return_value.first.return_value = SimpleNamespace(
            status="paused"
        )
        self.mocks[3].filter.return_value.first.return_value = None
        result = self.search(query="roo")
        self.assertIsNone(result["users"][0]["is_member"])
        self.assertFalse(result["users"][0]["native_only"])
        self.client.conversations_members.assert_not_called()

    def test_membership_scope_failure_does_not_hide_directory_or_claim_empty_membership(
        self,
    ):
        self.client.conversations_members.side_effect = SlackApiError(
            "scope", {"error": "missing_scope"}
        )
        for _ in range(2):
            result = self.search(query="alice")
            self.assertIsNone(result["users"][0]["is_member"])
            self.assertFalse(result["membership_pending"])

    def test_private_source_fails_closed_before_membership_read(self):
        self.client.conversations_info.return_value = {"ok": True, "channel": {
            "id": "CPUBLIC", "is_private": True, "is_channel": True, "is_member": True}}
        with self.assertRaises(mirror.SlackDmMirrorAuthorizationError):
            self.search()
        self.client.users_list.assert_not_called()

    def test_snapshot_cursor_keeps_original_order_during_refresh(self):
        self.client.users_list.return_value = {
            "members": [
                {"id": "UBOB", "team_id": "TMLAI", "name": "Bob Person"},
                {"id": "UCARL", "team_id": "TMLAI", "name": "Carl Person"},
            ]
        }
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        first = self.search(query="person", limit=1)
        self.assertEqual(first["users"][0]["slack_user_id"], "UBOB")
        _, scope = snapshots.configured_scope()
        snapshot_key = snapshots.cache_key(scope, "snapshot")
        saved = cache.get(snapshot_key)
        saved["completed_at"] = 0
        cache.set(snapshot_key, saved, timeout=snapshots.SNAPSHOT_TTL_SECONDS)
        self.client.users_list.return_value = {
            "members": [
                {"id": "UAARDVARK", "team_id": "TMLAI", "name": "Aardvark Person"},
                {"id": "UBOB", "team_id": "TMLAI", "name": "Bob Person"},
                {"id": "UCARL", "team_id": "TMLAI", "name": "Carl Person"},
            ]
        }
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        second = self.search(query="person", cursor=first["next_cursor"], limit=1)
        self.assertEqual(second["users"][0]["slack_user_id"], "UCARL")
        self.assertEqual(self.search(query="person", limit=1)["users"][0]["slack_user_id"], "UAARDVARK")

    def test_owner_private_search_can_use_public_names_with_owner_validation(self):
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        self.client.users_list.reset_mock()
        validate = MagicMock()
        read = MagicMock(side_effect=AssertionError("unexpected Slack read"))
        result = mentions._search_directory(
            workspace="TMLAI", channel="DPRIVATE",
            private=SimpleNamespace(
                participant_slack_ids=["UALICE"], participant_profiles={}
            ),
            query="alice", cursor="", limit=7, read=read,
            cache_key=lambda category, value: f"private:{category}:{value}",
            validate=validate,
        )
        self.assertEqual(result["users"][0]["slack_user_id"], "UALICE")
        self.assertTrue(result["users"][0]["is_member"])
        validate.assert_called_once()
        read.assert_not_called()

    def test_roo_remains_available_while_provider_budget_is_deferred(self):
        self.client.users_list.side_effect = BudgetDeferred(3)
        result = self.search(query="roo")
        self.assertEqual(result["users"][0]["slack_user_id"], "UROO")
        self.assertEqual(result["retry_after_seconds"], 3)
        self.assertTrue(result["next_cursor"])

    def test_unapproved_members_cannot_read_directory(self):
        self.mocks[0].side_effect = PermissionError("approval required")
        with self.assertRaises(PermissionError):
            self.search()
        self.client.auth_test.assert_not_called()

    def test_active_private_import_still_uses_owner_boundary(self):
        grant = SimpleNamespace(status="active", revoked_at=None)
        self.mocks[
            2
        ].select_related.return_value.filter.return_value.first.return_value = SimpleNamespace(
            status="live", grant=grant
        )
        with patch.object(
            directory, "search_mentions", return_value={"users": []}
        ) as private:
            self.search()
        self.assertIs(private.call_args.args[0], grant)
        self.client.auth_test.assert_not_called()

    def test_background_warm_searches_all_pages_without_live_directory_calls(self):
        self.client.users_list.side_effect = [
            {
                "members": [
                    {"id": "UBOB", "team_id": "TMLAI", "name": "Bob Person"},
                    {"id": "UCARL", "team_id": "TMLAI", "name": "Carl Person"},
                ],
                "response_metadata": {"next_cursor": "page-2"},
            },
            {
                "members": [
                    {
                        "id": "UALICE", "team_id": "TMLAI",
                        "profile": {
                            "display_name": "Alice Person",
                            "email": "secret@example.test",
                        },
                    }
                ],
                "response_metadata": {"next_cursor": ""},
            },
        ]
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        self.assertIsNone(snapshots.cached_workspace_users("TMLAI"))
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        self.assertEqual(len(snapshots.cached_workspace_users("TMLAI")), 3)
        self.client.users_list.reset_mock()

        first = self.search(query="person", limit=1)
        self.assertEqual(first["users"][0]["slack_user_id"], "UALICE")
        self.assertTrue(first["users"][0]["is_member"])
        self.assertTrue(first["next_cursor"])
        second = self.search(query="person", cursor=first["next_cursor"], limit=1)
        third = self.search(query="person", cursor=second["next_cursor"], limit=1)
        self.assertEqual(
            [second["users"][0]["slack_user_id"], third["users"][0]["slack_user_id"]],
            ["UBOB", "UCARL"],
        )
        self.assertEqual(third["next_cursor"], "")
        self.assertNotIn("secret@example.test", str(snapshots.cached_workspace_users("TMLAI")))
        self.client.users_list.assert_not_called()

    def test_warm_deferral_keeps_last_complete_snapshot_and_avoids_retry_spin(self):
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        workspace, scope = snapshots.configured_scope()
        snapshot_key = snapshots.cache_key(scope, "snapshot")
        saved = cache.get(snapshot_key)
        saved["completed_at"] = 0
        cache.set(snapshot_key, saved, timeout=snapshots.SNAPSHOT_TTL_SECONDS)
        self.client.users_list.side_effect = BudgetDeferred(3)
        self.assertEqual(snapshots.warm_workspace_directory_once(), 0)
        calls = self.client.users_list.call_count
        self.assertEqual(snapshots.warm_workspace_directory_once(), 0)
        self.assertEqual(self.client.users_list.call_count, calls)
        self.assertEqual(len(snapshots.cached_workspace_users(workspace)), 2)

    def test_snapshot_is_bound_to_member_consent_and_workspace_not_bot_token(self):
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        self.assertIsNone(snapshots.cached_workspace_users("TOTHER"))
        with override_settings(SLACK_BRIDGE_BOT_TOKEN="another-installation"):
            self.assertIsNotNone(snapshots.cached_workspace_users("TMLAI"))
        self.authority.oauth_generation = "new-oauth"
        self.assertIsNone(snapshots.cached_workspace_users("TMLAI"))
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        self.authority.consent_generation = "new-consent"
        self.assertIsNone(snapshots.cached_workspace_users("TMLAI"))
        self.mocks[5].side_effect = None
        self.mocks[5].return_value = None
        self.assertEqual(snapshots.warm_workspace_directory_once(), 0)
        self.assertIsNone(snapshots.cached_workspace_users("TMLAI"))
        self.client.auth_test.assert_not_called()

    def test_repeat_search_reuses_public_channel_proof_for_a_minute(self):
        self.search(query="alice")
        self.search(query="ali")
        self.search(query="al")
        self.assertEqual(self.client.conversations_info.call_count, 1)
        cache.clear()
        self.search(query="alice")
        self.assertEqual(self.client.conversations_info.call_count, 2)

    def test_proof_is_not_reused_once_the_bridge_sees_the_channel_go_private(self):
        self.search(query="alice")
        self.mocks[3].filter.return_value.first.return_value = SimpleNamespace(
            slack_channel_id="CPUBLIC", audience="community", slack_visibility="private"
        )
        self.client.conversations_info.return_value = {"ok": True, "channel": {
            "id": "CPUBLIC", "is_private": True, "is_channel": True, "is_member": True}}
        with self.assertRaises(mirror.SlackDmMirrorAuthorizationError):
            self.search(query="alice")
        self.assertEqual(self.client.conversations_info.call_count, 2)

    def test_failed_proof_is_not_cached(self):
        self.client.conversations_info.return_value = {"ok": True, "channel": {
            "id": "CPUBLIC", "is_private": True, "is_channel": True, "is_member": True}}
        for _ in range(2):
            with self.assertRaises(mirror.SlackDmMirrorAuthorizationError):
                self.search()
        self.assertEqual(self.client.conversations_info.call_count, 2)

    def test_membership_by_id_reports_members_without_a_directory_search(self):
        result = directory.workspace_mention_membership(
            self.user, channel_id="11111111-1111-4111-8111-111111111111",
            slack_user_ids=["UALICE", "UBOB", "UALICE"],
        )
        self.assertEqual(result["members"], {"UALICE": True, "UBOB": False})
        self.assertFalse(result["native_only"])
        self.assertFalse(result["membership_pending"])
        self.client.users_list.assert_not_called()

    def test_membership_by_id_is_unknown_when_membership_cannot_be_read(self):
        self.client.conversations_members.side_effect = SlackApiError(
            "scope", {"error": "missing_scope"}
        )
        result = directory.workspace_mention_membership(
            self.user, channel_id="11111111-1111-4111-8111-111111111111",
            slack_user_ids=["UALICE"],
        )
        self.assertEqual(result["members"], {"UALICE": None})

    def test_membership_by_id_uses_owner_participants_for_a_live_private_mirror(self):
        grant = SimpleNamespace(status="active", revoked_at=None)
        self.mocks[
            2
        ].select_related.return_value.filter.return_value.first.return_value = SimpleNamespace(
            status="live", grant=grant, participant_slack_ids=["UBOB"]
        )
        result = directory.workspace_mention_membership(
            self.user, channel_id="11111111-1111-4111-8111-111111111111",
            slack_user_ids=["UALICE", "UBOB"],
        )
        self.assertEqual(result["members"], {"UALICE": False, "UBOB": True})
        self.client.conversations_info.assert_not_called()

    def test_membership_by_id_rejects_bad_ids(self):
        for ids in ("UALICE", [], ["not-an-id"], ["U1"] * 51):
            with self.assertRaises(mirror.SlackDmMirrorError):
                directory.workspace_mention_membership(
                    self.user, channel_id="11111111-1111-4111-8111-111111111111",
                    slack_user_ids=ids,
                )

    def test_directory_lists_the_whole_snapshot_without_slack_calls(self):
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        self.client.reset_mock()
        result = directory.workspace_mention_directory(self.user)
        self.assertEqual(
            [person["slack_user_id"] for person in result["users"]], ["UALICE", "UBOT", "UROO"]
        )
        self.assertNotIn("search", result["users"][0])
        self.assertNotIn("is_member", result["users"][0])
        self.assertNotIn("private@example.test", str(result))
        self.assertEqual(len(result["version"]), 32)
        self.client.users_list.assert_not_called()
        self.client.conversations_info.assert_not_called()
        unchanged = directory.workspace_mention_directory(self.user, version=result["version"])
        self.assertEqual(unchanged, {"workspace_id": "TMLAI", "version": result["version"], "unchanged": True})

    def test_directory_asks_to_retry_before_the_first_snapshot(self):
        result = directory.workspace_mention_directory(self.user)
        self.assertEqual(result["users"], [])
        self.assertEqual(result["retry_after_seconds"], directory.DIRECTORY_RETRY_SECONDS)
        self.client.users_list.assert_not_called()

    def test_directory_adds_chat_identity_for_linked_people(self):
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        self.mocks[4].filter.return_value.values_list.return_value = ["UALICE"]
        with patch(
            "integrations.services.community_bridge.identity.verified_identity_for_slack",
            return_value={"buzz_pubkey": "ab" * 32, "user_profile_id": 7},
        ):
            result = directory.workspace_mention_directory(self.user)
        alice = result["users"][0]
        self.assertEqual((alice["pubkey"], alice["profile_id"]), ("ab" * 32, 7))
        self.assertNotIn("pubkey", result["users"][1])

    def test_directory_marks_people_and_slack_apps(self):
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        result = directory.workspace_mention_directory(self.user)
        kinds = {person["slack_user_id"]: (person["kind"], person.get("agent_kind")) for person in result["users"]}
        self.assertEqual(kinds, {"UALICE": ("human", None), "UBOT": ("agent", "slack_bot"),
                                 "UROO": ("agent", "slack_bot")})
        self.assertNotIn("agents", result)

    def test_directory_lists_chat_agents_and_versions_them(self):
        self.assertEqual(snapshots.warm_workspace_directory_once(), 1)
        plain = directory.workspace_mention_directory(self.user)
        maek = {"pubkey": "d" * 64, "display_name": "Maek", "kind": "agent", "agent_kind": "personal_dot",
                "owner_name": "Sam", "owner_pubkeys": ["a" * 64], "guest_reply": "owner_only"}
        with patch.object(directory, "taggable_agents", return_value=[maek]):
            result = directory.workspace_mention_directory(self.user)
            self.assertEqual(result["agents"], [maek])
            self.assertNotEqual(result["version"], plain["version"])
            self.assertEqual(result["users"], plain["users"])
            unchanged = directory.workspace_mention_directory(self.user, version=result["version"])
            self.assertTrue(unchanged["unchanged"])
        with patch.object(directory, "taggable_agents", return_value=[{**maek, "guest_reply": "silent"}]):
            changed = directory.workspace_mention_directory(self.user, version=result["version"])
        self.assertNotIn("unchanged", changed)
        self.assertEqual(changed["agents"][0]["guest_reply"], "silent")

    def test_agents_are_listed_before_the_first_slack_snapshot(self):
        maek = {"pubkey": "d" * 64, "display_name": "Maek", "kind": "agent"}
        with patch.object(directory, "taggable_agents", return_value=[maek]):
            result = directory.workspace_mention_directory(self.user)
        self.assertEqual((result["users"], result["agents"]), ([], [maek]))
        self.assertEqual(result["retry_after_seconds"], directory.DIRECTORY_RETRY_SECONDS)

    def test_unapproved_members_cannot_read_the_people_list(self):
        self.mocks[0].side_effect = PermissionError("approval required")
        with self.assertRaises(PermissionError):
            directory.workspace_mention_directory(self.user)

    def test_membership_without_ids_lists_the_channel_members(self):
        self.client.conversations_members.return_value = {"members": ["UBOB", "UALICE"]}
        result = directory.workspace_mention_membership(
            self.user, channel_id="11111111-1111-4111-8111-111111111111",
        )
        self.assertEqual(result["member_ids"], ["UALICE", "UBOB"])
        self.assertEqual(result["members"], {})
        again = directory.workspace_mention_membership(
            self.user, channel_id="11111111-1111-4111-8111-111111111111",
        )
        self.assertEqual(again["member_ids"], ["UALICE", "UBOB"])
        self.assertEqual(self.client.conversations_members.call_count, 1)
        self.assertEqual(self.client.conversations_info.call_count, 1)

    def test_membership_without_ids_is_unknown_without_proof(self):
        self.client.conversations_info.side_effect = SlackApiError(
            "gone", {"error": "not_in_channel"}
        )
        result = directory.workspace_mention_membership(
            self.user, channel_id="11111111-1111-4111-8111-111111111111",
        )
        self.assertIsNone(result["member_ids"])
        self.assertFalse(result["native_only"])

    @override_settings(COMMUNITY_CHAT_ROO_POINTS_PUBLIC_KEY="cc" * 32)
    def test_membership_names_roo_worker_alias_for_public_rooms(self):
        result = directory.workspace_mention_membership(
            self.user, channel_id="11111111-1111-4111-8111-111111111111",
        )
        self.assertEqual(result["mention_aliases"], {"UROO": "cc" * 32})
        self.mocks[3].filter.return_value.first.return_value = SimpleNamespace(
            slack_channel_id="CPUBLIC", audience="members"
        )
        cache.clear()
        result = directory.workspace_mention_membership(
            self.user, channel_id="11111111-1111-4111-8111-111111111111",
        )
        self.assertEqual(result["mention_aliases"], {})

    def test_membership_in_a_channel_not_connected_to_slack_is_known_empty(self):
        self.mocks[3].filter.return_value.first.return_value = None
        result = directory.workspace_mention_membership(
            self.user, channel_id="11111111-1111-4111-8111-111111111111",
            slack_user_ids=["UALICE"],
        )
        self.assertEqual(result["members"], {"UALICE": False})
        self.assertTrue(result["native_only"])
        self.client.conversations_info.assert_not_called()
