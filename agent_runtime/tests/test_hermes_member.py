"""Exercise the real Slack reader and consent checks with synthetic, in-memory rows."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from agent_runtime import hermes_member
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
