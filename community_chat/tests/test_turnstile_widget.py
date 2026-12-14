from django.test import SimpleTestCase, override_settings
from django.urls import reverse


@override_settings(
    COMMUNITY_CHAT_EMAIL_CODE_AUTH_ENABLED=True,
    COMMUNITY_CHAT_TURNSTILE_ENABLED=True,
    COMMUNITY_CHAT_ALLOWED_ORIGINS=[
        "https://chat.mlai.au", "tauri://localhost", "http://tauri.localhost",
        "http://localhost:5173", "mlaichat://callback", "https://*.invalid",
    ],
    TURNSTILE_SITE_KEY="public-test-site",
    TURNSTILE_SECRET="server-test-value",
    TURNSTILE_HOSTNAMES=["api.mlai.au"],
    ALLOWED_HOSTS=["api.mlai.au", "alternate.mlai.au"],
    DEBUG=False,
)
class WidgetTests(SimpleTestCase):
    def get_widget(self, host="api.mlai.au"):
        return self.client.get(
            reverse("community_chat_email_code_turnstile"), HTTP_HOST=host, secure=True,
        )

    def test_only_the_widget_can_be_framed_and_only_by_chat(self):
        page = self.get_widget()
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("X-Frame-Options", page)
        self.assertIn("no-store", page["Cache-Control"])
        policy = page["Content-Security-Policy"]
        self.assertIn("frame-ancestors https://chat.mlai.au tauri://localhost http://tauri.localhost;", policy)
        self.assertIn("frame-src https://challenges.cloudflare.com;", policy)
        self.assertNotIn("unsafe-eval", policy)
        self.assertNotEqual(policy, self.get_widget()["Content-Security-Policy"])
        self.assertContains(page, 'data-key="public-test-site"')
        self.assertContains(page, 'data-action="chat_email_code"')
        self.assertNotContains(page, "server-test-value")
        self.assertNotContains(page, "http://localhost:5173")
        self.assertNotContains(page, "mlaichat://callback")

    def test_fail_closed(self):
        self.assertEqual(self.get_widget("alternate.mlai.au").status_code, 404)
        for change in (
            {"COMMUNITY_CHAT_TURNSTILE_ENABLED": False},
            {"COMMUNITY_CHAT_EMAIL_CODE_AUTH_ENABLED": False},
            {"TURNSTILE_SECRET": ""},
            {"TURNSTILE_HOSTNAMES": ["*"]},
        ):
            with self.settings(**change):
                self.assertEqual(self.get_widget().status_code, 404)

    @override_settings(DEBUG=True, IS_PRODUCTION_ENV=False)
    def test_debug_origin(self):
        self.assertContains(self.get_widget(), "http://localhost:5173")
