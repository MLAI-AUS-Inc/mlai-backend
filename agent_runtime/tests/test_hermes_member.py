"""Exercise the real Slack reader and consent checks with synthetic, in-memory rows."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import call, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from agent_runtime import hermes_member, hermes_views, sources
from integrations.models import ExternalServiceConnection, SlackDmMirrorGrant
from integrations.services import slack_dm_mirror as dm
from integrations.services.slack_oauth_authority import stamp_slack_oauth_generation
from organizations.models import Organization


@override_settings(SLACK_OWNER_INVENTORY_ENABLED=True, MESSAGE_SYNC_ENABLED=True)
class ChatMemberConnectionTests(SimpleTestCase):
    def setUp(self):
        self.owner = get_user_model()(pk=41, is_active=True, slack_id="UABC")
        self.org = Organization(pk=24)
        self.connection = ExternalServiceConnection(
            pk=37, user=self.owner, organization=self.org, provider="slack", status="connected",
            external_account_id="TABC", access_token="synthetic-user-credential",
            scopes=["channels:read", "channels:history"],
            token_expires_at=timezone.now() + timedelta(hours=1),
            provider_metadata=stamp_slack_oauth_generation({
                "team": {"id": "TABC"}, "authed_user": {"id": "UABC"}, "token_source": "authed_user",
            }, 5),
        )
        self.grant = SlackDmMirrorGrant(
            pk=18, user=self.owner, connection=self.connection, status="active",
            slack_workspace_id="TABC", slack_user_id="UABC", consented_at=timezone.now(),
        )

        # Replace database I/O only. The mirror's identity, generation, scope and
        # expiry checks still run against the rows returned under the user lock.
        self.enterContext(patch.object(hermes_member.transaction, "atomic"))
        users = self.enterContext(patch.object(get_user_model().objects, "select_for_update"))
        users.return_value.get.return_value = self.owner
        self.candidates = self.enterContext(patch.object(SlackDmMirrorGrant.objects, "filter"))
        self.rows = [self.grant]
        self.candidates.return_value.select_related.return_value.order_by.return_value = self.rows
        grants = self.enterContext(patch.object(SlackDmMirrorGrant.objects, "select_for_update"))
        grants.return_value.filter.return_value.order_by.return_value = [self.grant]
        connections = self.enterContext(patch.object(ExternalServiceConnection.objects, "select_for_update"))
        self.locked = connections.return_value.filter.return_value.first
        self.locked.return_value = self.connection
        self.generation = self.enterContext(patch.object(dm, "current_slack_oauth_generation", return_value=5))
        self.authorized = self.enterContext(patch.object(hermes_member, "_connector_binding_authorized",
                                                        return_value=True))
        self.enterContext(patch.object(dm, "_refresh_slack_grant_token_if_due",
                                       side_effect=AssertionError("A review must never rotate Slack credentials.")))

    def assert_denied(self):
        with self.assertRaises(PermissionDenied):
            hermes_member.chat_connection(self.owner, "TABC")

    def test_verified_member_evidence_pins_identity_and_consent_without_credentials(self):
        connection, evidence = hermes_member.chat_connection(self.owner, "TABC")
        self.assertIs(connection, self.connection)
        self.assertEqual(evidence, [
            "mlai-chat", "41", "18", self.grant.consented_at.isoformat(),
            SlackDmMirrorGrant.CONSENT_VERSION, "TABC", "UABC", 5, "37", "24",
        ])
        self.authorized.assert_called_once_with(self.owner, self.org)
        self.candidates.assert_called_once_with(user_id=41, slack_workspace_id="TABC",
                                                status="active", revoked_at__isnull=True)

    def test_organization_connection_without_one_unambiguous_member_grant_is_denied(self):
        self.rows.clear()
        self.assert_denied()
        self.rows.extend([self.grant, SlackDmMirrorGrant(pk=19, slack_workspace_id="TABC", slack_user_id="UX")])
        self.assert_denied()
        self.locked.assert_not_called()

    def test_no_organization_access(self):
        self.authorized.side_effect = lambda user, organization: organization.pk == 99
        self.assert_denied()
        self.authorized.assert_called_once_with(self.owner, self.org)

    def test_bot_or_unproven_token_source_rejected_even_if_user_metadata_matches(self):
        for source in ("bot", "", None):
            with self.subTest(source=source):
                self.connection.provider_metadata["token_source"] = source
                self.assert_denied()

    def test_identity_team_and_connection_cannot_drift(self):
        for row, field, value in (
            (self.owner, "slack_id", "UOTHER"),
            (self.owner, "slack_id", None),
            (self.connection, "external_account_id", "TOTHER"),
            (self.connection, "user_id", 99),
            (self.grant, "slack_workspace_id", "TOTHER"),
            (self.grant, "slack_user_id", "UOTHER"),
            (self.connection, "organization_id", None),
        ):
            with self.subTest(field=field), patch.object(row, field, value):
                self.assert_denied()

    def test_authorization_requires_explicit_matching_team_and_user_metadata(self):
        for field, value in (("team", {}), ("team", {"id": "TOTHER"}),
                             ("authed_user", None), ("authed_user", {"id": "UOTHER"})):
            with self.subTest(field=field, value=value), patch.dict(self.connection.provider_metadata, {field: value}):
                self.assert_denied()

    def test_invalid_member_or_consent_denied(self):
        for row, field, value in (
            (self.owner, "is_active", False),
            (self.grant, "status", "revoked"),
            (self.grant, "revoked_at", timezone.now()),
            (self.grant, "paused_at", timezone.now()),
            (self.grant, "consent_version", "unknown"),
            (self.connection, "status", "disconnected"),
            (self.connection, "scopes", ["channels:read"]),
            (self.connection, "token_expires_at", timezone.now() - timedelta(seconds=1)),
        ):
            with self.subTest(field=field), patch.object(row, field, value):
                self.assert_denied()

    def test_oauth_generation_change_and_disappearing_connection_deny_access(self):
        self.generation.return_value = 6
        self.assert_denied()
        self.generation.return_value = 5
        self.locked.return_value = None
        self.assert_denied()

    @override_settings(MESSAGE_SYNC_ENABLED=False)
    def test_member_processing_pause_denies_reviews(self):
        self.assert_denied()


@override_settings(AGENT_RUNTIME_HERMES_TASKS_ENABLED=True, AGENT_RUNTIME_SLACK_READ_ENABLED=True,
                   AGENT_RUNTIME_SLACK_WORKSPACES=["TABC"],
                   AGENT_RUNTIME_SLACK_CHANNEL_IDS=["C1", "C2", "C3"])
class HermesChannelPickerTests(SimpleTestCase):
    def setUp(self):
        self.owner = get_user_model()(pk=41, is_active=True, slack_id="UABC")
        self.request = SimpleNamespace(user=self.owner, query_params={})
        self.connection = SimpleNamespace(
            provider_metadata={"team": {"id": "TABC"}, "authed_user": {"id": "UABC"}},
            access_token="synthetic", scopes=["channels:read", "channels:history"], token_expires_at=None,
        )
        self.enterContext(patch.object(sources.transaction, "atomic"))
        users = self.enterContext(patch.object(get_user_model().objects, "select_for_update"))
        users.return_value.get.return_value = self.owner
        self.connections = self.enterContext(patch.object(ExternalServiceConnection.objects, "select_for_update"))
        self.personal = self.connections.return_value.filter.return_value.order_by.return_value.first
        self.personal.return_value = self.connection
        self.linked = self.enterContext(patch.object(hermes_member, "chat_connection"))
        self.enterContext(patch("integrations.services.slack_oauth_authority.current_slack_oauth_generation",
                                return_value=5))
        self.generation = self.enterContext(patch(
            "integrations.services.slack_oauth_authority.connection_slack_oauth_generation", return_value=5))
        self.client_mock = self.enterContext(patch.object(sources, "WebClient")).return_value
        self.provider = self.enterContext(patch.object(sources, "_call"))
        self.identity = {"team_id": "TABC", "user_id": "UABC"}
        self.channel = {"id": "C1", "name": "test", "is_channel": True, "is_private": False}

    def choices(self):
        return hermes_views.Channels().get(self.request).data

    def test_one_identity_check_over_public_pages_with_exact_allowlist(self):
        self.provider.side_effect = [
            self.identity,
            {"channels": [{**self.channel, "id": "C2"}, {**self.channel, "id": "C4"}],
             "response_metadata": {"next_cursor": "next"}},
            {"channels": [self.channel, self.channel, {**self.channel, "id": "C3", "is_member": False}]},
        ]
        self.assertEqual(self.choices(), {"channels": [
            {"id": "C1", "name": "test", "resource": "slack:TABC:C1"},
            {"id": "C2", "name": "test", "resource": "slack:TABC:C2"},
        ], "unavailable_count": 0})
        self.assertTrue(self.connections.return_value.filter.call_args.kwargs["organization__isnull"])
        self.linked.assert_not_called()
        self.assertEqual(self.provider.call_args_list, [
            call(self.client_mock, "TABC", "auth_test"),
            *[call(self.client_mock, "TABC", "users_conversations", types="public_channel",
                   exclude_archived=True, limit=200, cursor=cursor) for cursor in ("", "next")],
        ])

    def test_picker_never_substitutes_for_current_membership(self):
        self.personal.return_value = None
        self.linked.return_value = (self.connection, [])
        self.provider.side_effect = [self.identity, {"channels": [self.channel]}, self.identity,
                                     {"channel": self.channel}]
        resource = self.choices()["channels"][0]["resource"]
        self.linked.assert_called_once_with(self.owner, "TABC")
        self.assertFalse(sources.live_access(self.owner, "messages:read", resource, hermes=True))
        self.provider.assert_called_with(self.client_mock, "TABC", "conversations_info", channel="C1")

    def test_hidden_or_cross_workspace_channels_cannot_be_listed_or_read(self):
        for change in ({"is_private": True}, {"is_archived": True}, {"is_shared": True},
                       {"is_org_shared": True}, {"is_ext_shared": True}, {"is_pending_ext_shared": True},
                       {"team_id": "T2"}, {"context_team_id": "T2"}, {"shared_team_ids": ["TABC", "T2"]},
                       {"is_member": None}, {"is_member": 1}):
            with self.subTest(change=change):
                row = {**self.channel, "is_member": True, **change}
                self.provider.side_effect = [self.identity, {"channels": [row]}, self.identity, {"channel": row}]
                self.assertEqual(self.choices()["channels"], [])
                self.assertFalse(sources.live_access(self.owner, "messages:read", "slack:TABC:C1", hermes=True))

    def test_stale_or_incomplete_personal_authority_never_uses_another_reader(self):
        with patch.object(self.connection, "scopes", ["channels:read"]):
            self.assertEqual(self.choices()["channels"], [])
        self.generation.return_value = 6
        self.assertEqual(self.choices()["channels"], [])
        self.provider.assert_not_called()
        self.generation.return_value = 5
        for change in ({"user_id": "UOTHER"}, {"team_id": "T2"}, {"bot_id": "B1"}):
            self.provider.side_effect = [{**self.identity, **change}]
            self.assertEqual(self.choices()["channels"], [])
        self.linked.assert_not_called()

    def test_bounded_pages_report_truncation_and_repeated_cursor(self):
        pages = [{"channels": [], "response_metadata": {"next_cursor": cursor}} for cursor in ("a", "b", "c")]
        self.provider.side_effect = [self.identity, *pages]
        self.assertEqual(self.choices(), {"channels": [], "unavailable_count": 3})
        self.provider.side_effect = [self.identity, pages[0], pages[0]]
        self.assertEqual(self.choices(), {"channels": [], "unavailable_count": 3})

    @override_settings(AGENT_RUNTIME_SLACK_CHANNEL_IDS=["C1"])
    def test_single_room_keeps_the_direct_check(self):
        self.provider.side_effect = [self.identity, {"channel": {**self.channel, "is_member": True}}]
        self.assertEqual(self.choices()["channels"][0]["id"], "C1")
        self.provider.assert_called_with(self.client_mock, "TABC", "conversations_info", channel="C1")
