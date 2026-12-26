"""An app that was installed before December 2026 still asks for pages that are gone. It is told to update."""
from django.test import SimpleTestCase
from django.urls import resolve
from rest_framework.test import APIRequestFactory

from .older_pages import WORDS, OlderPageView

GONE = ("website-metrics", "scan/", "article-system-setup", "article-setup/verify", "daily/replay", "github/repositories/",
        "notifications/automation", "notifications/automation/pause/", "notifications/channels/delivery", "website-connection",
        "website-connection/prepare/", "runs/a-run/resume", "runs/a-run/deny/", "runs/a-run/publish-pr", "runs/a-run/comments/3/")
STILL_THERE = ("runs/a-run", "runs/a-run/cancel", "article", "discovery/", "settings", "bootstrap/", "notifications/channels/")


class OlderPagesTests(SimpleTestCase):
    def view(self, address):
        return resolve(address).func.view_class

    def test_every_older_address_answers_with_the_same_words(self):
        addresses = [door + page for door in ("/api/v1/vibe-marketing/", "/api/v1/my-startup/vibe-marketing/") for page in GONE]
        addresses += ["/api/v1/my-startup/runs/a-run/article-review", "/api/v1/my-startup/runs/a-run/article-review/comments/"]
        for address in addresses:
            with self.subTest(address):
                self.assertTrue(issubclass(self.view(address), OlderPageView))
        answer = OlderPageView.as_view(authentication_classes=[], permission_classes=[])
        for method in ("get", "post", "put", "patch", "delete"):
            with self.subTest(method):
                told = answer(getattr(APIRequestFactory(), method)("/", {}, format="json"), run_id="a-run", rest="resume")
                self.assertEqual((told.status_code, told.data), (409, {"detail": WORDS, "code": "update_app"}))

    def test_what_the_apps_use_today_is_not_caught(self):
        for door in ("/api/v1/vibe-marketing/", "/api/v1/my-startup/vibe-marketing/"):
            for page in STILL_THERE:
                with self.subTest(door + page):
                    self.assertFalse(issubclass(self.view(door + page), OlderPageView))
