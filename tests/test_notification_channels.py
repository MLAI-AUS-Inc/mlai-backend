import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from content_factory.models import (
    AutomationRun,
    NotificationChannel,
    NotificationChannelType,
    NotificationConsentState,
    OrganizationContentConfig,
    ResearchAutomation,
    ResearchAutomationStatus,
)
from core.models import SlackFounderAccountLink
from core.slack_founder_links import ConflictingSlackFounderLinkError
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from integrations.services.notification_channels import (
    ChannelActionError,
    build_email_verification_url,
    ensure_research_automation_for_org,
    initiate_email_channel,
    initiate_whatsapp_channel,
    link_slack_channel,
    normalize_e164,
    send_whatsapp_otp,
    verify_whatsapp_otp,
)
from organizations.models import Organization


User = get_user_model()


class _Response:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


WHATSAPP_SETTINGS = dict(
    TWILIO_ACCOUNT_SID="AC-test",
    TWILIO_AUTH_TOKEN="twilio-auth-token",
    TWILIO_WHATSAPP_FROM="+61480000000",
    TWILIO_WHATSAPP_OTP_CONTENT_SID="HX-otp",
)


class WhatsAppOtpTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="OTP Co", domain="otp.example.com")
        self.user = User.objects.create_user(email="founder@example.com")

    def _channel(self):
        return initiate_whatsapp_channel(
            organization=self.org, user=self.user, phone="+61 400 000 000"
        )

    def test_normalize_e164(self):
        self.assertEqual(normalize_e164("+61 400-000-000"), "+61400000000")
        self.assertEqual(normalize_e164("0061400000000"), "+61400000000")
        with self.assertRaises(ChannelActionError):
            normalize_e164("0400000000")
        with self.assertRaises(ChannelActionError):
            normalize_e164("+12")

    @override_settings(**WHATSAPP_SETTINGS)
    @patch(
        "integrations.services.notification_channels._generate_otp",
        return_value="123456",
    )
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_send_otp_stores_hash_and_sends_auth_template(self, mock_post, _mock_otp):
        mock_post.return_value = _Response(201, {"sid": "SM-1"})
        channel = self._channel()
        send_whatsapp_otp(channel)

        channel.refresh_from_db()
        self.assertTrue(channel.verification_code_hash)
        self.assertNotIn("123456", channel.verification_code_hash)
        self.assertIsNotNone(channel.verification_expires_at)
        self.assertEqual(channel.verification_send_count, 1)

        url = mock_post.call_args.args[0]
        self.assertIn("api.twilio.com", url)
        self.assertIn("AC-test", url)
        self.assertEqual(
            mock_post.call_args.kwargs["auth"], ("AC-test", "twilio-auth-token")
        )
        payload = mock_post.call_args.kwargs["data"]
        self.assertEqual(payload["From"], "whatsapp:+61480000000")
        self.assertEqual(payload["To"], "whatsapp:+61400000000")
        self.assertEqual(payload["ContentSid"], "HX-otp")
        self.assertEqual(json.loads(payload["ContentVariables"]), {"1": "123456"})

    @override_settings(**WHATSAPP_SETTINGS)
    @patch(
        "integrations.services.notification_channels._generate_otp",
        return_value="123456",
    )
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_verify_happy_path_activates_channel(self, mock_post, _mock_otp):
        mock_post.return_value = _Response(201, {"sid": "SM-1"})
        channel = self._channel()
        send_whatsapp_otp(channel)

        verify_whatsapp_otp(channel, "123456")

        channel.refresh_from_db()
        self.assertEqual(channel.consent_state, NotificationConsentState.ACTIVE)
        self.assertIsNotNone(channel.verified_at)
        self.assertEqual(channel.verification_code_hash, "")

    @override_settings(**WHATSAPP_SETTINGS)
    @patch(
        "integrations.services.notification_channels._generate_otp",
        return_value="123456",
    )
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_wrong_code_attempts_then_lockout(self, mock_post, _mock_otp):
        mock_post.return_value = _Response(201, {"sid": "SM-1"})
        channel = self._channel()
        send_whatsapp_otp(channel)

        for attempt in range(1, 5):
            with self.assertRaises(ChannelActionError) as ctx:
                verify_whatsapp_otp(channel, "000000")
            self.assertEqual(ctx.exception.code, "invalid_code")
            self.assertEqual(channel.verification_attempts, attempt)

        with self.assertRaises(ChannelActionError) as ctx:
            verify_whatsapp_otp(channel, "000000")
        self.assertEqual(ctx.exception.code, "too_many_attempts")
        channel.refresh_from_db()
        self.assertEqual(channel.verification_code_hash, "")

        with self.assertRaises(ChannelActionError) as ctx:
            verify_whatsapp_otp(channel, "123456")
        self.assertEqual(ctx.exception.code, "no_pending_code")

    @override_settings(**WHATSAPP_SETTINGS)
    @patch(
        "integrations.services.notification_channels._generate_otp",
        return_value="123456",
    )
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_expired_code_rejected(self, mock_post, _mock_otp):
        mock_post.return_value = _Response(201, {"sid": "SM-1"})
        channel = self._channel()
        send_whatsapp_otp(channel)
        NotificationChannel.objects.filter(pk=channel.pk).update(
            verification_expires_at=timezone.now() - timedelta(minutes=1)
        )
        channel.refresh_from_db()

        with self.assertRaises(ChannelActionError) as ctx:
            verify_whatsapp_otp(channel, "123456")
        self.assertEqual(ctx.exception.code, "expired")

    @override_settings(**WHATSAPP_SETTINGS)
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_resend_cooldown_and_invalidates_previous_code(self, mock_post):
        mock_post.return_value = _Response(201, {"sid": "SM-1"})
        channel = self._channel()
        with patch(
            "integrations.services.notification_channels._generate_otp",
            return_value="111111",
        ):
            send_whatsapp_otp(channel)

        with self.assertRaises(ChannelActionError) as ctx:
            send_whatsapp_otp(channel)
        self.assertEqual(ctx.exception.code, "resend_cooldown")
        self.assertEqual(ctx.exception.http_status, 429)

        NotificationChannel.objects.filter(pk=channel.pk).update(
            verification_last_sent_at=timezone.now() - timedelta(minutes=2)
        )
        channel.refresh_from_db()
        with patch(
            "integrations.services.notification_channels._generate_otp",
            return_value="222222",
        ):
            send_whatsapp_otp(channel)

        with self.assertRaises(ChannelActionError) as ctx:
            verify_whatsapp_otp(channel, "111111")
        self.assertEqual(ctx.exception.code, "invalid_code")
        verify_whatsapp_otp(channel, "222222")
        channel.refresh_from_db()
        self.assertEqual(channel.consent_state, NotificationConsentState.ACTIVE)

    @override_settings(**WHATSAPP_SETTINGS)
    @patch(
        "integrations.services.notification_channels._generate_otp",
        return_value="123456",
    )
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_send_cap_per_rolling_day(self, mock_post, _mock_otp):
        mock_post.return_value = _Response(201, {"sid": "SM-1"})
        channel = self._channel()
        channel.verification_send_count = 8
        channel.verification_last_sent_at = timezone.now() - timedelta(minutes=5)
        channel.save()

        with self.assertRaises(ChannelActionError) as ctx:
            send_whatsapp_otp(channel)
        self.assertEqual(ctx.exception.code, "send_limit_reached")

        # A last send more than 24h ago resets the rolling window.
        NotificationChannel.objects.filter(pk=channel.pk).update(
            verification_last_sent_at=timezone.now() - timedelta(hours=25)
        )
        channel.refresh_from_db()
        send_whatsapp_otp(channel)
        channel.refresh_from_db()
        self.assertEqual(channel.verification_send_count, 1)

    def test_send_otp_without_template_returns_503(self):
        channel = self._channel()
        with self.assertRaises(ChannelActionError) as ctx:
            send_whatsapp_otp(channel)
        self.assertEqual(ctx.exception.code, "whatsapp_not_configured")
        self.assertEqual(ctx.exception.http_status, 503)


@override_settings(
    DEFAULT_BACKEND_URL="https://api.test",
    RESEND_API_KEY="resend-key",
    CUSTOMERIO_API_KEY="",
    FOUNDER_TOOLS_URL="https://app.test",
)
class EmailVerificationTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.org = Organization.objects.create(
            name="Email Co", domain="email.example.com"
        )
        self.user = User.objects.create_user(email="founder@example.com")

    def _legacy_pending_channel(self):
        return NotificationChannel.objects.create(
            organization=self.org,
            user=self.user,
            channel_type=NotificationChannelType.EMAIL,
            route_id=self.user.email,
            display_name=self.user.email,
            consent_state=NotificationConsentState.PENDING,
        )

    @patch("integrations.services.notification_adapters.http_client.post")
    def test_initiate_activates_account_email_without_sending(self, mock_post):
        channel = initiate_email_channel(
            organization=self.org, user=self.user, route_id="Founder@Example.com"
        )
        self.assertEqual(channel.route_id, "founder@example.com")
        self.assertEqual(channel.consent_state, NotificationConsentState.ACTIVE)
        self.assertTrue(channel.delivery_enabled)
        self.assertIsNotNone(channel.verified_at)
        mock_post.assert_not_called()

    def test_initiate_rejects_an_address_other_than_the_account_email(self):
        with self.assertRaises(ChannelActionError) as ctx:
            initiate_email_channel(
                organization=self.org,
                user=self.user,
                route_id="someone-else@example.com",
            )
        self.assertEqual(ctx.exception.code, "email_must_match_account")
        self.assertFalse(
            NotificationChannel.objects.filter(organization=self.org).exists()
        )

    def test_verify_link_activates_and_redirects(self):
        channel = self._legacy_pending_channel()
        url = build_email_verification_url(channel)
        token = parse_qs(urlparse(url).query)["token"][0]

        response = self.client.get(
            reverse("content_factory_notification_channel_verify"), {"token": token}
        )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(
            response["Location"],
            "https://app.test/founder-tools/marketing/settings?emailChannel=verified",
        )
        channel.refresh_from_db()
        self.assertEqual(channel.consent_state, NotificationConsentState.ACTIVE)
        self.assertIsNotNone(channel.verified_at)

    @override_settings(NOTIFICATION_CHANNEL_VERIFY_MAX_AGE_SECONDS=-1)
    def test_expired_link_redirects_expired(self):
        channel = self._legacy_pending_channel()
        token = parse_qs(urlparse(build_email_verification_url(channel)).query)[
            "token"
        ][0]

        response = self.client.get(
            reverse("content_factory_notification_channel_verify"), {"token": token}
        )

        self.assertTrue(response["Location"].endswith("emailChannel=expired"))
        channel.refresh_from_db()
        self.assertEqual(channel.consent_state, NotificationConsentState.PENDING)

    def test_route_mismatch_or_garbage_token_redirects_invalid(self):
        channel = self._legacy_pending_channel()
        token = parse_qs(urlparse(build_email_verification_url(channel)).query)[
            "token"
        ][0]
        channel.route_id = "changed@example.com"
        channel.save(update_fields=["route_id"])

        response = self.client.get(
            reverse("content_factory_notification_channel_verify"), {"token": token}
        )
        self.assertTrue(response["Location"].endswith("emailChannel=invalid"))

        response = self.client.get(
            reverse("content_factory_notification_channel_verify"), {"token": "garbage"}
        )
        self.assertTrue(response["Location"].endswith("emailChannel=invalid"))


class AccountEmailChannelMigrationTests(TestCase):
    def test_backfill_activates_only_pending_channels_matching_the_account_email(self):
        from django.apps import apps as django_apps
        from importlib import import_module

        org = Organization.objects.create(
            name="Migration Co", domain="migration.example.com"
        )
        matching_user = User.objects.create_user(email="matching@example.com")
        alternate_user = User.objects.create_user(email="account@example.com")
        matching = NotificationChannel.objects.create(
            organization=org,
            user=matching_user,
            channel_type=NotificationChannelType.EMAIL,
            route_id="MATCHING@example.com",
            consent_state=NotificationConsentState.PENDING,
            delivery_enabled=False,
            verification_code_hash="old-code",
            verification_expires_at=timezone.now() + timedelta(hours=1),
            verification_attempts=2,
        )
        alternate = NotificationChannel.objects.create(
            organization=org,
            user=alternate_user,
            channel_type=NotificationChannelType.EMAIL,
            route_id="alternate@example.com",
            consent_state=NotificationConsentState.PENDING,
        )

        migration = import_module(
            "content_factory.migrations.0033_activate_account_email_notification_channels"
        )
        migration.activate_account_email_channels(django_apps, None)

        matching.refresh_from_db()
        alternate.refresh_from_db()
        self.assertEqual(matching.consent_state, NotificationConsentState.ACTIVE)
        self.assertTrue(matching.delivery_enabled)
        self.assertIsNotNone(matching.verified_at)
        self.assertEqual(matching.verification_code_hash, "")
        self.assertIsNone(matching.verification_expires_at)
        self.assertEqual(matching.verification_attempts, 0)
        self.assertEqual(alternate.consent_state, NotificationConsentState.PENDING)


class SlackLinkTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name="Slack Co", domain="slack.example.com"
        )
        self.user = User.objects.create_user(email="founder@example.com")
        self.config, _ = OrganizationContentConfig.objects.get_or_create(
            organization=self.org
        )

    @patch(
        "integrations.services.notification_channels.SlackService.send_dm",
        return_value=(True, "1.0"),
    )
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email"
    )
    def test_link_via_user_slack_id(self, mock_lookup, mock_dm):
        self.user.slack_id = "U111"
        self.user.save(update_fields=["slack_id"])

        channel = link_slack_channel(
            organization=self.org, user=self.user, config=self.config
        )

        self.assertEqual(channel.route_id, "U111")
        self.assertEqual(channel.consent_state, NotificationConsentState.ACTIVE)
        mock_lookup.assert_not_called()
        mock_dm.assert_called_once()
        self.config.refresh_from_db()
        self.assertEqual(self.config.connected_slack_user_id, "U111")

    @patch(
        "integrations.services.notification_channels.SlackService.send_dm",
        return_value=(True, "1.0"),
    )
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email"
    )
    def test_link_via_config_connected_slack_user(self, mock_lookup, mock_dm):
        self.config.connected_slack_user_id = "U222"
        self.config.save(update_fields=["connected_slack_user_id"])

        channel = link_slack_channel(
            organization=self.org, user=self.user, config=self.config
        )

        self.assertEqual(channel.route_id, "U222")
        mock_lookup.assert_not_called()

    @patch(
        "integrations.services.notification_channels.SlackService.send_dm",
        return_value=(True, "1.0"),
    )
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email"
    )
    def test_explicit_founder_link_routes_to_linked_slack_account_without_reassigning_identity(
        self,
        mock_lookup,
        mock_dm,
    ):
        slack_user = User.objects.create_user(
            email="roo-account@example.com",
            slack_id="UROOACCOUNT",
        )
        SlackFounderAccountLink.objects.create(
            slack_user=slack_user,
            founder_user=self.user,
        )
        self.config.connected_slack_user_id = "UNOTIFY123"
        self.config.save(update_fields=["connected_slack_user_id"])

        channel = link_slack_channel(
            organization=self.org,
            user=self.user,
            config=self.config,
        )

        self.assertEqual(channel.route_id, "UROOACCOUNT")
        self.user.refresh_from_db()
        self.config.refresh_from_db()
        self.assertIsNone(self.user.slack_id)
        self.assertEqual(self.config.connected_slack_user_id, "UNOTIFY123")
        mock_lookup.assert_not_called()
        mock_dm.assert_called_once_with(
            "UROOACCOUNT",
            "You're set up to receive daily article topic suggestions here. "
            "You can manage notification channels from your marketing dashboard.",
        )

    @patch(
        "integrations.services.notification_channels.SlackService.send_dm",
        return_value=(True, "1.0"),
    )
    @patch("integrations.services.notification_channels.assign_direct_slack_identity")
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email"
    )
    def test_explicit_link_supplies_route_without_rewriting_canonical_owner(
        self,
        mock_lookup,
        mock_assign,
        mock_dm,
    ):
        slack_user = User.objects.create_user(
            email="roo-account@example.com",
            slack_id="UROOACCOUNT",
            first_name="Roo",
            last_name="Founder",
        )
        SlackFounderAccountLink.objects.create(
            slack_user=slack_user,
            founder_user=self.user,
        )
        canonical_owner = f"mlai_user:{self.user.pk}"
        self.config.connected_slack_user_id = canonical_owner
        self.config.save(update_fields=["connected_slack_user_id"])

        channel = link_slack_channel(
            organization=self.org,
            user=self.user,
            config=self.config,
        )

        self.user.refresh_from_db()
        self.config.refresh_from_db()
        self.assertEqual(channel.route_id, "UROOACCOUNT")
        self.assertEqual(channel.display_name, "Roo Founder")
        self.assertIsNone(self.user.slack_id)
        self.assertEqual(self.config.connected_slack_user_id, canonical_owner)
        mock_lookup.assert_not_called()
        mock_assign.assert_not_called()
        mock_dm.assert_called_once_with(
            "UROOACCOUNT",
            "You're set up to receive daily article topic suggestions here. "
            "You can manage notification channels from your marketing dashboard.",
        )

    @patch(
        "integrations.services.notification_channels.SlackService.send_dm",
        return_value=(True, "1.0"),
    )
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email",
        return_value={"slack_id": "U333", "real_name": "Founder"},
    )
    def test_link_via_email_lookup_persists_slack_id(self, mock_lookup, mock_dm):
        channel = link_slack_channel(
            organization=self.org, user=self.user, config=self.config
        )

        self.assertEqual(channel.route_id, "U333")
        self.assertEqual(channel.display_name, "Founder")
        self.user.refresh_from_db()
        self.assertEqual(self.user.slack_id, "U333")

    @patch(
        "integrations.services.notification_channels.SlackService.send_dm",
        return_value=(True, "1.0"),
    )
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email",
        return_value={"slack_id": "UVERIFIED", "real_name": "Founder"},
    )
    def test_internal_actor_id_is_not_used_as_a_slack_route(self, mock_lookup, mock_dm):
        self.config.connected_slack_user_id = f"mlai_user:{self.user.pk}"
        self.config.save(update_fields=["connected_slack_user_id"])

        channel = link_slack_channel(
            organization=self.org,
            user=self.user,
            config=self.config,
        )

        self.assertEqual(channel.route_id, "UVERIFIED")
        self.user.refresh_from_db()
        self.config.refresh_from_db()
        self.assertEqual(self.user.slack_id, "UVERIFIED")
        self.assertEqual(
            self.config.connected_slack_user_id,
            f"mlai_user:{self.user.pk}",
        )
        mock_lookup.assert_called_once_with(self.user.email)
        mock_dm.assert_called_once()

    @patch(
        "integrations.services.notification_channels.SlackService.send_dm",
        return_value=(True, "1.0"),
    )
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email"
    )
    def test_real_slack_route_preserves_migration_attested_owner(
        self,
        mock_lookup,
        mock_dm,
    ):
        preserved_owner = f"web_{self.user.pk}"
        self.user.slack_id = "UVERIFIED"
        self.user.save(update_fields=["slack_id"])
        self.config.connected_slack_user_id = preserved_owner
        self.config.save(update_fields=["connected_slack_user_id"])

        channel = link_slack_channel(
            organization=self.org,
            user=self.user,
            config=self.config,
        )

        self.config.refresh_from_db()
        self.assertEqual(channel.route_id, "UVERIFIED")
        self.assertEqual(self.config.connected_slack_user_id, preserved_owner)
        mock_lookup.assert_not_called()
        mock_dm.assert_called_once()

    @patch("integrations.services.notification_channels.SlackService.send_dm")
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email",
        return_value=None,
    )
    def test_internal_actor_id_requires_verified_slack_lookup(
        self, mock_lookup, mock_dm
    ):
        self.config.connected_slack_user_id = f"web_{self.user.pk}"
        self.config.save(update_fields=["connected_slack_user_id"])

        with self.assertRaisesRegex(
            ChannelActionError, "couldn't find your Slack account"
        ):
            link_slack_channel(
                organization=self.org,
                user=self.user,
                config=self.config,
            )

        self.user.refresh_from_db()
        self.config.refresh_from_db()
        self.assertIsNone(self.user.slack_id)
        self.assertEqual(self.config.connected_slack_user_id, f"web_{self.user.pk}")
        mock_lookup.assert_called_once_with(self.user.email)
        mock_dm.assert_not_called()

    @patch("integrations.services.notification_channels.SlackService.send_dm")
    @patch(
        "integrations.services.notification_channels.assign_direct_slack_identity",
        side_effect=ConflictingSlackFounderLinkError(),
    )
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email",
        return_value={"slack_id": "UOTHER", "real_name": "Other Founder"},
    )
    def test_lookup_identity_conflict_preserves_migration_attested_owner(
        self,
        mock_lookup,
        mock_assign,
        mock_dm,
    ):
        preserved_owner = f"web_{self.user.pk}"
        self.config.connected_slack_user_id = preserved_owner
        self.config.save(update_fields=["connected_slack_user_id"])

        with self.assertRaises(ChannelActionError) as ctx:
            link_slack_channel(
                organization=self.org,
                user=self.user,
                config=self.config,
            )

        self.assertEqual(ctx.exception.code, "slack_identity_conflict")
        self.assertEqual(ctx.exception.http_status, 409)
        self.config.refresh_from_db()
        self.user.refresh_from_db()
        self.assertEqual(self.config.connected_slack_user_id, preserved_owner)
        self.assertIsNone(self.user.slack_id)
        self.assertFalse(
            NotificationChannel.objects.filter(
                organization=self.org,
                channel_type=NotificationChannelType.SLACK,
                route_id="UOTHER",
            ).exists()
        )
        mock_lookup.assert_called_once_with(self.user.email)
        mock_assign.assert_called_once()
        mock_dm.assert_not_called()

    @patch("integrations.services.notification_channels.SlackService.send_dm")
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email",
        return_value=None,
    )
    def test_unresolvable_slack_raises(self, mock_lookup, mock_dm):
        with self.assertRaises(ChannelActionError) as ctx:
            link_slack_channel(
                organization=self.org, user=self.user, config=self.config
            )
        self.assertEqual(ctx.exception.code, "slack_user_not_found")
        mock_dm.assert_not_called()

    @patch(
        "integrations.services.notification_channels.SlackService.send_dm",
        return_value=(False, None),
    )
    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email",
        return_value={"slack_id": "UVERIFIED"},
    )
    def test_failed_verification_dm_does_not_activate_channel(
        self, mock_lookup, mock_dm
    ):
        with self.assertRaises(ChannelActionError) as ctx:
            link_slack_channel(
                organization=self.org,
                user=self.user,
                config=self.config,
            )

        self.assertEqual(ctx.exception.code, "send_failed")
        self.assertEqual(ctx.exception.http_status, 502)
        channel = NotificationChannel.objects.get(
            organization=self.org,
            channel_type=NotificationChannelType.SLACK,
            route_id="UVERIFIED",
        )
        self.assertEqual(channel.consent_state, NotificationConsentState.PENDING)
        mock_lookup.assert_called_once_with(self.user.email)
        mock_dm.assert_called_once()


class EnsureAutomationTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(
            name="Ensure Co", domain="ensure.example.com"
        )
        self.user = User.objects.create_user(email="founder@example.com")
        self.config, _ = OrganizationContentConfig.objects.get_or_create(
            organization=self.org
        )

    @patch(
        "integrations.services.notification_channels.SlackService.send_dm",
        return_value=(True, "1.0"),
    )
    def test_creates_slack_channel_and_automation_when_none_exist(self, _mock_dm):
        self.user.slack_id = "U900"
        self.user.save(update_fields=["slack_id"])

        automation, channels = ensure_research_automation_for_org(
            organization=self.org,
            user=self.user,
            timezone_name="Australia/Sydney",
            enabled=True,
            config=self.config,
        )

        self.assertIsNotNone(automation)
        self.assertEqual(automation.status, ResearchAutomationStatus.ACTIVE)
        self.assertEqual(automation.timezone, "Australia/Sydney")
        self.assertEqual(automation.local_send_times, ["08:00"])
        self.assertEqual(len(channels), 1)
        self.assertEqual(channels[0].channel_type, NotificationChannelType.SLACK)
        self.assertEqual(automation.notification_channel_id, channels[0].id)

    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email",
        return_value=None,
    )
    def test_returns_none_when_no_channel_possible(self, _mock_lookup):
        automation, channels = ensure_research_automation_for_org(
            organization=self.org,
            user=self.user,
            enabled=True,
            config=self.config,
        )
        self.assertIsNone(automation)
        self.assertEqual(channels, [])

    def test_repoints_primary_when_inactive(self):
        slack = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.SLACK,
            route_id="U1",
            consent_state=NotificationConsentState.OPTED_OUT,
        )
        email = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.EMAIL,
            route_id="founder@example.com",
            consent_state=NotificationConsentState.ACTIVE,
        )
        automation = ResearchAutomation.objects.create(
            organization=self.org,
            notification_channel=slack,
            status=ResearchAutomationStatus.PAUSED,
        )

        result, channels = ensure_research_automation_for_org(
            organization=self.org, user=self.user, enabled=True, config=self.config
        )

        self.assertEqual(result.id, automation.id)
        self.assertEqual(result.status, ResearchAutomationStatus.ACTIVE)
        self.assertEqual(result.notification_channel_id, email.id)
        self.assertEqual([channel.id for channel in channels], [email.id])


@override_settings(
    DEFAULT_BACKEND_URL="https://api.test",
    RESEND_API_KEY="",
    CUSTOMERIO_API_KEY="cio-key",
    CUSTOMERIO_FROM_EMAIL="Roo <roo@mlai.au>",
)
class CustomerioEmailVerificationTests(TestCase):
    """Customer.io is the preferred transport when its key is configured."""

    def setUp(self):
        self.org = Organization.objects.create(name="CIO Co", domain="cio.example.com")
        self.user = User.objects.create_user(email="founder@example.com")

    @patch("integrations.services.notification_adapters._customerio_client")
    def test_verification_email_sends_via_customerio(self, mock_cio):
        from unittest.mock import MagicMock

        client = MagicMock()
        client.send_email.return_value = {"delivery_id": "dl-1"}
        mock_cio.return_value = client
        channel = initiate_email_channel(organization=self.org, user=self.user)

        from integrations.services.notification_channels import send_email_verification

        send_email_verification(channel)

        request_body = client.send_email.call_args.args[0]
        self.assertEqual(request_body["to"], "founder@example.com")
        self.assertEqual(request_body["identifiers"], {"id": str(self.user.id)})
        self.assertEqual(request_body["from"], "Roo <roo@mlai.au>")
        self.assertIn(
            "/api/content-factory/notification-channels/verify-email",
            request_body["body_plain"],
        )
        self.assertIn("token=", request_body["body_plain"])
        self.assertIn("Confirm this email", request_body["body"])

    @patch("integrations.services.notification_adapters._customerio_client")
    def test_customerio_failure_maps_to_send_failed(self, mock_cio):
        from unittest.mock import MagicMock

        client = MagicMock()
        client.send_email.side_effect = RuntimeError("workspace rejected the send")
        mock_cio.return_value = client
        channel = initiate_email_channel(organization=self.org, user=self.user)

        from integrations.services.notification_channels import send_email_verification

        with self.assertRaises(ChannelActionError) as ctx:
            send_email_verification(channel)
        self.assertEqual(ctx.exception.code, "send_failed")

    @override_settings(CUSTOMERIO_API_KEY="", RESEND_API_KEY="")
    def test_no_provider_configured_returns_503(self):
        channel = initiate_email_channel(organization=self.org, user=self.user)

        from integrations.services.notification_channels import send_email_verification

        with self.assertRaises(ChannelActionError) as ctx:
            send_email_verification(channel)
        self.assertEqual(ctx.exception.code, "email_not_configured")
        self.assertEqual(ctx.exception.http_status, 503)


@override_settings(
    RESEND_API_KEY="resend-key",
    CUSTOMERIO_API_KEY="",
    DEFAULT_BACKEND_URL="https://api.test",
)
class NotificationChannelEndpointTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="founder@example.com",
            password="password",
            first_name="Founder",
            last_name="One",
            role="participant",
        )
        self.profile = VibeRaisingProfile.objects.create(
            user=self.user, role=VibeRaisingProfile.ROLE_FOUNDER
        )
        self.org = Organization.objects.create(name="Acme", domain="acme.com")
        self.company = VibeRaisingCompany.objects.create(
            profile=self.profile,
            organization=self.org,
            name="Acme",
            domain="acme.com",
            registered=True,
        )
        self.profile.active_company = self.company
        self.profile.save(update_fields=["active_company", "updated_at"])
        self.client.force_authenticate(user=self.user)

    def test_list_channels_empty(self):
        response = self.client.get(reverse("vibe-marketing-notification-channels"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["channels"], [])
        self.assertIsNone(response.data["automation"])

    @patch("integrations.services.notification_adapters.http_client.post")
    def test_create_email_channel_activates_account_email_without_sending(
        self, mock_post
    ):
        response = self.client.post(
            reverse("vibe-marketing-notification-channels"),
            {"channelType": "email"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "active")
        channel = response.data["channel"]
        self.assertEqual(channel["routeId"], "founder@example.com")
        self.assertEqual(channel["consentState"], "active")
        self.assertIsNone(channel["pendingVerification"])
        mock_post.assert_not_called()

    def test_create_whatsapp_channel_without_template_returns_503(self):
        response = self.client.post(
            reverse("vibe-marketing-notification-channels"),
            {"channelType": "whatsapp", "routeId": "+61400000000"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["code"], "whatsapp_not_configured")

    @override_settings(**WHATSAPP_SETTINGS)
    @patch(
        "integrations.services.notification_channels._generate_otp",
        return_value="654321",
    )
    @patch("integrations.services.notification_adapters.http_client.post")
    def test_whatsapp_create_then_verify_endpoint(self, mock_post, _mock_otp):
        mock_post.return_value = _Response(201, {"sid": "SM-1"})
        create = self.client.post(
            reverse("vibe-marketing-notification-channels"),
            {"channelType": "whatsapp", "routeId": "+61 400 111 222"},
            format="json",
        )
        self.assertEqual(create.status_code, status.HTTP_200_OK)
        self.assertEqual(create.data["status"], "otp_sent")
        channel_id = create.data["channel"]["id"]

        bad = self.client.post(
            reverse(
                "vibe-marketing-notification-channel-verify",
                kwargs={"channel_id": channel_id},
            ),
            {"code": "000000"},
            format="json",
        )
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(bad.data["code"], "invalid_code")

        good = self.client.post(
            reverse(
                "vibe-marketing-notification-channel-verify",
                kwargs={"channel_id": channel_id},
            ),
            {"code": "654321"},
            format="json",
        )
        self.assertEqual(good.status_code, status.HTTP_200_OK)
        self.assertEqual(good.data["channel"]["consentState"], "active")

    def test_channel_scoped_to_org(self):
        other_org = Organization.objects.create(
            name="Other", domain="other.example.com"
        )
        foreign = NotificationChannel.objects.create(
            organization=other_org,
            channel_type=NotificationChannelType.EMAIL,
            route_id="other@example.com",
            consent_state=NotificationConsentState.ACTIVE,
        )
        response = self.client.delete(
            reverse(
                "vibe-marketing-notification-channel-detail",
                kwargs={"channel_id": foreign.id},
            )
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_delete_last_channel_pauses_automation_and_legacy_flag(self):
        channel = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.EMAIL,
            route_id="founder@example.com",
            consent_state=NotificationConsentState.ACTIVE,
        )
        ResearchAutomation.objects.create(
            organization=self.org,
            notification_channel=channel,
            status=ResearchAutomationStatus.ACTIVE,
        )
        config, _ = OrganizationContentConfig.objects.get_or_create(
            organization=self.org
        )
        config.daily_discovery_enabled = True
        config.save(update_fields=["daily_discovery_enabled"])

        response = self.client.delete(
            reverse(
                "vibe-marketing-notification-channel-detail",
                kwargs={"channel_id": channel.id},
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["automationPaused"])
        self.assertEqual(response.data["channel"]["consentState"], "revoked")
        automation = ResearchAutomation.objects.get(organization=self.org)
        self.assertEqual(automation.status, ResearchAutomationStatus.PAUSED)
        config.refresh_from_db()
        self.assertFalse(config.daily_discovery_enabled)

    def _daily_research(self, enabled):
        return self.client.put(
            reverse("vibe-marketing-settings"),
            {"dailyDiscoveryEnabled": enabled, "defaultTimezone": "Australia/Melbourne"},
            format="json",
        )

    @patch(
        "integrations.services.notification_channels.SlackService.lookup_user_by_email",
        return_value=None,
    )
    def test_daily_research_needs_somewhere_to_send_its_topics(self, _mock_lookup):
        response = self._daily_research(True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["detail"],
            "Connect email, Slack or WhatsApp under Content notifications to turn on daily research.",
        )
        self.assertFalse(ResearchAutomation.objects.filter(organization=self.org).exists())
        self.assertFalse(
            OrganizationContentConfig.objects.filter(
                organization=self.org, daily_discovery_enabled=True
            ).exists()
        )

    def test_daily_research_is_turned_on_and_off_in_the_settings(self):
        self._active_channel()

        on = self._daily_research(True)
        self.assertEqual(on.status_code, status.HTTP_200_OK)
        self.assertTrue(on.data["settings"]["dailyDiscoveryEnabled"])
        automation = ResearchAutomation.objects.get(organization=self.org)
        self.assertEqual(automation.status, ResearchAutomationStatus.ACTIVE)
        self.assertEqual(automation.timezone, "Australia/Melbourne")

        off = self._daily_research(False)
        self.assertEqual(off.status_code, status.HTTP_200_OK)
        self.assertFalse(off.data["settings"]["dailyDiscoveryEnabled"])
        automation.refresh_from_db()
        self.assertEqual(automation.status, ResearchAutomationStatus.PAUSED)

    def test_a_saved_switch_without_a_daily_research_reads_as_off(self):
        self._active_channel()
        OrganizationContentConfig.objects.update_or_create(
            organization=self.org, defaults={"daily_discovery_enabled": True}
        )
        channels = self.client.get(reverse("vibe-marketing-notification-channels"))
        self.assertFalse(channels.data["dailyDiscoveryEnabled"])
        page = self.client.get(reverse("vibe-marketing-bootstrap"))
        self.assertFalse(page.data["settings"]["dailyDiscoveryEnabled"])

    def _active_channel(
        self, channel_type=NotificationChannelType.EMAIL, route_id="founder@example.com"
    ):
        return NotificationChannel.objects.create(
            organization=self.org,
            channel_type=channel_type,
            route_id=route_id,
            consent_state=NotificationConsentState.ACTIVE,
        )

    def _detail_url(self, channel):
        return reverse(
            "vibe-marketing-notification-channel-detail",
            kwargs={"channel_id": channel.id},
        )

    def test_channels_serialize_delivery_enabled_default_true(self):
        self._active_channel()
        response = self.client.get(reverse("vibe-marketing-notification-channels"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["channels"][0]["deliveryEnabled"])

    def test_toggle_delivery_off_then_on_preserves_consent(self):
        # Two active channels so the guard permits turning one off.
        self._active_channel()
        whatsapp = self._active_channel(
            NotificationChannelType.WHATSAPP, "+61400000000"
        )
        url = self._detail_url(whatsapp)

        off = self.client.patch(url, {"deliveryEnabled": False}, format="json")
        self.assertEqual(off.status_code, status.HTTP_200_OK)
        wa = next(c for c in off.data["channels"] if c["id"] == str(whatsapp.id))
        self.assertFalse(wa["deliveryEnabled"])
        whatsapp.refresh_from_db()
        self.assertFalse(whatsapp.delivery_enabled)
        # Consent is untouched, so re-enabling needs no re-verification.
        self.assertEqual(whatsapp.consent_state, NotificationConsentState.ACTIVE)

        on = self.client.patch(url, {"deliveryEnabled": True}, format="json")
        self.assertEqual(on.status_code, status.HTTP_200_OK)
        wa = next(c for c in on.data["channels"] if c["id"] == str(whatsapp.id))
        self.assertTrue(wa["deliveryEnabled"])

    def test_toggle_pending_channel_rejected(self):
        pending = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61400000000",
            consent_state=NotificationConsentState.PENDING,
        )
        response = self.client.patch(
            self._detail_url(pending), {"deliveryEnabled": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["code"], "channel_not_active")

    def test_toggle_last_delivery_channel_blocked(self):
        email = self._active_channel()
        response = self.client.patch(
            self._detail_url(email), {"deliveryEnabled": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "last_delivery_channel")
        email.refresh_from_db()
        self.assertTrue(email.delivery_enabled)  # left unchanged

    def test_toggle_missing_field_returns_400(self):
        email = self._active_channel()
        response = self.client.patch(self._detail_url(email), {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["code"], "missing_delivery_enabled")

    def test_toggle_scoped_to_org(self):
        other_org = Organization.objects.create(
            name="Other", domain="other.example.com"
        )
        foreign = NotificationChannel.objects.create(
            organization=other_org,
            channel_type=NotificationChannelType.EMAIL,
            route_id="other@example.com",
            consent_state=NotificationConsentState.ACTIVE,
        )
        response = self.client.patch(
            self._detail_url(foreign), {"deliveryEnabled": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class ActiveChannelsForRunTests(TestCase):
    """Fan-out targeting honours delivery_enabled (the single delivery seam)."""

    def setUp(self):
        self.org = Organization.objects.create(
            name="Fanout Co", domain="fanout.example.com"
        )
        self.primary = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.EMAIL,
            route_id="founder@example.com",
            consent_state=NotificationConsentState.ACTIVE,
        )
        self.automation = ResearchAutomation.objects.create(
            organization=self.org,
            notification_channel=self.primary,
            status=ResearchAutomationStatus.ACTIVE,
        )

    def _run(self):

        return AutomationRun.objects.create(
            automation=self.automation,
            scheduled_for_at=timezone.now(),
            local_date=timezone.now().date(),
            idempotency_key="fanout-run",
        )

    def test_excludes_delivery_disabled_channel(self):
        from integrations.services.notification_adapters import _active_channels_for_run

        muted = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61400000000",
            consent_state=NotificationConsentState.ACTIVE,
            delivery_enabled=False,
        )
        ids = {channel.id for channel in _active_channels_for_run(self._run())}
        self.assertIn(self.primary.id, ids)
        self.assertNotIn(muted.id, ids)

    def test_includes_delivery_enabled_channel(self):
        from integrations.services.notification_adapters import _active_channels_for_run

        whatsapp = NotificationChannel.objects.create(
            organization=self.org,
            channel_type=NotificationChannelType.WHATSAPP,
            route_id="+61400000000",
            consent_state=NotificationConsentState.ACTIVE,
            delivery_enabled=True,
        )
        ids = {channel.id for channel in _active_channels_for_run(self._run())}
        self.assertIn(self.primary.id, ids)
        self.assertIn(whatsapp.id, ids)
