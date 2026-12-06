"""POST /api/v1/community-chat/desktop/heartbeat/ and the admin build summary."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from community_chat.account_sessions import issue_account_session
from community_chat.desktop_install_models import DesktopInstall
from community_chat.desktop_installs import active_build_summary


LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
ORIGIN = "https://chat.mlai.au"


def heartbeat(**overrides):
    return {"os": "macos", "arch": "aarch64", "app_version": "0.5.80", **overrides}


@override_settings(
    CACHES=LOCMEM,
    TRUSTED_PROXY_HOPS=1,
    COMMUNITY_CHAT_ALLOWED_ORIGINS=[ORIGIN, "mlaichat://callback"],
)
class DesktopHeartbeatTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient()
        self.url = reverse("community_chat_desktop_heartbeat")

    def sign_in(self, email="member@example.com", installation_id=None):
        user = get_user_model().objects.create_user(email=email)
        installation_id = installation_id or uuid.uuid4()
        credentials = issue_account_session(
            user,
            SimpleNamespace(
                client_id="mlai-chat-desktop",
                installation_id=installation_id,
                origin="mlaichat://callback",
                platform="macos",
                device_name="Desktop heartbeat test",
                public_key="b" * 64,
            ),
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {credentials.access_token}")
        return user, installation_id

    def post(self, body):
        return self.client.post(self.url, body, format="json", HTTP_X_FORWARDED_FOR="198.51.100.7")

    def test_signed_out_is_rejected(self):
        response = self.post(heartbeat())
        self.assertIn(response.status_code, {status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN})
        self.assertFalse(DesktopInstall.objects.exists())

    def test_heartbeat_records_one_row_per_installation(self):
        user, installation_id = self.sign_in()

        self.assertEqual(self.post(heartbeat()).status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(self.post(heartbeat(app_version="0.5.81")).status_code, status.HTTP_204_NO_CONTENT)

        install = DesktopInstall.objects.get()
        self.assertEqual(install.installation_id, installation_id)
        self.assertEqual(install.user, user)
        self.assertEqual((install.os, install.arch, install.app_version), ("macos", "aarch64", "0.5.81"))
        self.assertIsNotNone(install.last_seen_at)

    def test_rejects_values_outside_the_vocabulary(self):
        self.sign_in()
        for body in (
            heartbeat(os="ios"),
            heartbeat(arch="arm"),
            heartbeat(app_version="0.5 beta"),
            heartbeat(app_version=""),
            {**heartbeat(), "device": "Sam's MacBook"},
            {"os": "macos", "arch": "aarch64"},
            [heartbeat()],
        ):
            response = self.post(body)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, body)
            self.assertEqual(response.json(), {"error": "invalid_desktop_heartbeat"})
        self.assertFalse(DesktopInstall.objects.exists())


class ActiveBuildSummaryTests(TestCase):
    def install(self, user, *, os="macos", arch="aarch64", version="0.5.80", days_ago=0):
        return DesktopInstall.objects.create(
            installation_id=uuid.uuid4(),
            user=user,
            os=os,
            arch=arch,
            app_version=version,
            last_seen_at=timezone.now() - timedelta(days=days_ago),
        )

    def test_counts_distinct_active_members_per_build(self):
        users = get_user_model().objects
        alice = users.create_user(email="alice@example.com")
        bob = users.create_user(email="bob@example.com")
        carol = users.create_user(email="carol@example.com")
        self.install(alice)
        self.install(alice)  # second Mac, same member
        self.install(bob)
        self.install(carol, os="linux", arch="x86_64", version="0.5.70", days_ago=3)
        self.install(carol, version="0.5.60", days_ago=45)  # no longer active

        summary = active_build_summary()

        self.assertEqual(summary, [
            {"os": "macos", "arch": "aarch64", "app_version": "0.5.80", "members": 2, "installs": 3},
            {"os": "linux", "arch": "x86_64", "app_version": "0.5.70", "members": 1, "installs": 1},
        ])

    def test_admin_changelist_shows_summary(self):
        staff = get_user_model().objects.create_superuser(email="staff@example.com", password="x")
        self.install(staff)
        client = APIClient()
        client.force_login(staff)

        response = client.get(reverse("admin:community_chat_desktopinstall_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Active in the last 30 days, by build")
        self.assertContains(response, "0.5.80")
