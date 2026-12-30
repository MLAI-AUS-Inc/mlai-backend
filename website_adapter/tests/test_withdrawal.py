"""Changing a page, company, action or authority invalidates the review. A pause does not prevent leaving."""
from unittest.mock import patch

from django.test import TestCase, override_settings

from content_factory.models import NotificationChannel, OrganizationContentConfig, ResearchAutomation

from .. import authority, leaving, publishing, queue
from ..models import WebsiteChange, WebsiteJob
from .support import KEY
from .test_leaving import _OnTheirWebsite


@override_settings(ROO_API_KEY=KEY)
class Consent(_OnTheirWebsite, TestCase):
    def setUp(self):
        self.begin()
        self.enterContext(override_settings(WEBSITE_GITHUB_CONNECTION_V1=True))

    def press(self, way, **changes):
        return self.app.http.post("/api/v1/my-startup/leaving", {"company_id": str(self.company.pk),
            **{key: way[key] for key in ("scope", "does", "pages")}, **changes}, format="json")

    def claim(self):
        self.assertIsNone(self.worker.claim(), "an older worker cannot take all current pages")
        return queue.claim(self.worker.name, ["remove", "disconnect"], capabilities=["withdrawal_v1"])

    def swap(self):
        row = WebsiteChange.objects.get(article_id=str(self.one.pk))
        row.made = {**row.made, "addresses": ["/blog/replacement"]}
        row.save(update_fields=["made"])

    def test_every_choice_binds_the_exact_list_and_action(self):
        ways = self.app.leaving()["ways"]
        self.assertEqual(len({way["scope"] for way in ways}), 3)
        for way in ways:
            self.assertEqual(len(way["list"]), way["pages"])
            for fields in ({"scope": ""}, {"pages": way["pages"] + 1}, {"scope": "invalid"}):
                self.assertEqual(self.press(way, **fields).status_code, 409)
        self.assertEqual(self.press(ways[0], scope=ways[-1]["scope"]).status_code, 409)
        self.swap()
        for way in ways:
            self.assertEqual(self.press(way).status_code, 409)
        self.assertFalse(WebsiteJob.objects.exists())

    def test_membership_changed_after_press_cancels_before_claim(self):
        way = self.way("disconnect_take_out")
        for _ in range(2):
            self.assertEqual(self.press(way).status_code, 202)
        self.assertEqual(WebsiteJob.objects.count(), 1)
        self.swap()
        self.assertIsNone(self.claim())
        self.assertEqual(WebsiteJob.objects.get().result, {"scope_changed": True})
        self.assertIn("again", self.app.leaving()["last"]["title"])

    def test_no_write_after_scope_changes_during_delivery(self):
        way = self.way("remove_all")
        self.assertEqual(self.press(way).status_code, 202)
        job = self.claim()
        self.assertNotIn("_withdrawal_receipt", job["request"])
        held = queue.held(job["id"], self.worker.name, write=True)
        self.assertFalse(queue.may_write(held))
        self.assertTrue(queue.may_write(held, withdrawal_revision=way["scope"]))
        self.swap()
        self.assertFalse(queue.may_write(held, withdrawal_revision=way["scope"]))

    def test_new_automation_after_consent_requires_a_new_decision(self):
        way = self.way("disconnect_keep")
        self.assertNotIn("Daily topic discovery", way["words"])
        self.assertEqual(self.press(way).status_code, 202)
        OrganizationContentConfig.objects.update(daily_discovery_enabled=True)
        self.assertIsNone(self.claim())
        self.assertTrue(OrganizationContentConfig.objects.get().daily_discovery_enabled)
        self.assertIn("Daily topic discovery", self.way("disconnect_keep")["words"])

    def test_article_publisher_cannot_retry_a_whole_website_removal(self):
        one = self.app.leaving(self.one)["article"]
        self.assertEqual(self.press(self.way("remove_all")).status_code, 202)
        WebsiteJob.objects.update(state="needs_founder", problem="reconnect_github")
        with patch.object(authority, "may_manage", return_value=False):
            shown = self.app.leaving(self.one)
            self.assertFalse(shown["now"] or shown["ways"] or shown["article"] or shown["last"])
            self.assertEqual(self.press(one, article=str(self.one.pk)).status_code, 409)
            self.assertEqual(self.press(one, does="stay", article=str(self.one.pk)).status_code, 403)
            self.assertRaises(leaving.CantLeave, leaving.by_hand, self.website.organization, self.founder)
        self.assertEqual(WebsiteJob.objects.get().state, "needs_founder")

    def test_job_without_consent_is_not_grafted_into_a_protected_site(self):
        way = self.way("remove_all")
        self.assertEqual(self.press(way).status_code, 202)
        WebsiteJob.objects.update(request={"all": True})
        self.assertIsNone(queue.claim(self.worker.name, ["remove"], capabilities=["withdrawal_v1"]))
        self.assertEqual(WebsiteJob.objects.get().result, {"scope_changed": True})

    def test_paused_keep_discloses_and_records_actual_research_effects(self):
        OrganizationContentConfig.objects.update(daily_discovery_enabled=True)
        channel = NotificationChannel.objects.create(organization=self.website.organization, user=self.founder, channel_type="email",
                                                     route_id="ada@example.test", consent_state="active")
        schedule = ResearchAutomation.objects.create(organization=self.website.organization, user=self.founder, notification_channel=channel)
        self.website.capabilities = {"github_v1": True}
        self.website.save(update_fields=["capabilities"])
        with override_settings(WEBSITE_GITHUB_CONNECTION_V1=False):
            way = self.way("disconnect_keep")
            self.assertEqual(len(way["retained"]), 3)
            self.assertIn("Daily topic discovery", way["words"])
            self.assertIn("research schedules", way["words"])
            self.assertIn("GitHub app", way["words"])
            self.assertEqual(self.press(way).status_code, 202)
            job = self.claim()
            self.assertEqual(self.worker.finish(job, "done", result={"kept": 2}).status_code, 200)
            last = self.app.leaving()["last"]
            self.assertEqual(last["retained"], way["retained"])
            self.assertIn("Pages kept", last["title"])
            self.assertIn("Daily topic discovery stopped", last["words"])
            self.assertIn("research schedules were paused", last["words"])
            schedule.refresh_from_db()
            self.assertEqual(schedule.status, "paused")

    def test_article_publisher_gets_only_the_requested_item(self):
        with patch.object(authority, "may_manage", return_value=False):
            seen = self.app.leaving(self.one)
            self.assertEqual(seen["ways"], [])
            self.assertNotIn("How to hire", str(seen))
            self.assertEqual(self.press(seen["article"], article=str(self.two.pk)).status_code, 409)
            self.assertEqual(self.press(seen["article"], does="disconnect_keep").status_code, 403)
            self.assertEqual(self.press(seen["article"], article=str(self.one.pk)).status_code, 202)
            self.assertIsNone(self.app.leaving(self.two)["now"])
            with patch.object(publishing, "may_publish", return_value=False), patch.object(leaving, "may_publish", return_value=False):
                self.assertIsNone(self.app.leaving(self.one)["now"])
                self.assertIsNone(self.claim())

    def test_merged_is_not_verified_when_the_host_is_delayed(self):
        way = self.way("disconnect_take_out")
        self.assertEqual(self.press(way).status_code, 202)
        job = self.claim()
        removal = self.gone(self.one, self.two, page=True)
        removal["approved"] = job["request"]["pressed"]
        self.worker.beat(job, changes=[removal])
        self.assertEqual(self.worker.finish(job, "done", result={**self.told(self.one, self.two),
                              "opened": False, "still_shown": "not_seen_live"}).status_code, 200)
        last = self.app.leaving()["last"]
        self.assertIn("updating", last["title"])
        self.assertIn("Visitors may still", last["words"])
        self.assertEqual(last["list"], way["list"])
