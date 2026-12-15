"""Old clients must stop syncing without affecting ordinary token reporting."""

from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    TOKEN_USAGE_LEADERBOARD_TIME_ZONE="Australia/Melbourne",
    CACHES={**settings.CACHES, "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class RetiredTokenTipsTests(SimpleTestCase):
    def setUp(self):
        self.client = APIClient()
        self.owner = SimpleNamespace(is_authenticated=True, pk=11)
        self.client.force_authenticate(self.owner)
        self.url = reverse("community_chat_token_insights")

    def test_installed_client_sees_disabled_without_reading_an_account(self):
        for window in ("today", "7d", "30d", "all"):
            with self.subTest(window=window):
                response = self.client.get(self.url, {"window": window})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, {
                    "enabled": False, "timezone": "Australia/Melbourne", "report": None,
                })
                self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_no_new_uploads_or_opt_ins(self):
        self.assertEqual(self.client.post(self.url, {"report": {}}, format="json").status_code, 410)
        for data in ({"enabled": True}, {"enabled": 0}, {"enabled": False, "extra": 1}, []):
            with self.subTest(data=data):
                self.assertEqual(self.client.patch(self.url, data, format="json").status_code, 410)

    @patch("community_chat.insight_views.TokenUsageAccount.objects.filter")
    def test_legacy_opt_out_only_clears_requesting_owners_tips(self, accounts):
        response = self.client.patch(self.url, {"enabled": False}, format="json")
        self.assertEqual(response.data, {"enabled": False})
        accounts.assert_called_once_with(user=self.owner)
        accounts.return_value.update.assert_called_once()
        changes = accounts.return_value.update.call_args.kwargs
        self.assertEqual(set(changes), {"insights_enabled", "insights_reports", "updated_at"})
        self.assertIs(changes["insights_enabled"], False)
        self.assertEqual(changes["insights_reports"], {})

    def test_still_requires_an_account(self):
        self.client = APIClient()
        for method in (self.client.get, self.client.post, self.client.patch):
            self.assertIn(method(self.url).status_code, (401, 403))
