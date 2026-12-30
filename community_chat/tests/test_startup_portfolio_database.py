from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.account_sessions import issue_account_session
from community_chat.models import CommunityChatDevice, CommunityChatEmailCodeChallenge
from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from founder_tools.portfolio import local_day
from founder_tools.portfolio_models import PortfolioInteraction
from organizations.models import Organization
from startup_updates.models import MonthlyUpdateDraft
from website_adapter.models import WebsiteJob

BASE = "/api/v1/community-chat/admin/startups/"
ORIGIN = "https://chat.example"


def client_for(user, char):
    device = CommunityChatDevice.objects.create(user=user, public_key=char * 64, status="verified", verified_at=timezone.now())
    challenge = CommunityChatEmailCodeChallenge.objects.create(
        user=user, email_digest=char * 64, code_digest=char * 64,
        client_id="mlai-chat-web", installation_id=device.installation_id, origin=ORIGIN,
        platform="web", device_name="Test browser", public_key=char * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    session = issue_account_session(user, challenge)
    client = APIClient()
    client.cookies["mlai_chat_access"] = session.access_token
    client.credentials(HTTP_ORIGIN=ORIGIN, HTTP_X_MLAI_PUBLIC_KEY=char * 64)
    return client


@override_settings(MY_STARTUP_STAFF_CONSOLE_ENABLED=True, COMMUNITY_CHAT_ALLOWED_ORIGINS=[ORIGIN])
class StartupPortfolioTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_user(email="staff@example.test", is_staff=True, is_superuser=True)
        self.member = users.create_user(email="member@example.test", email_verified_at=timezone.now())
        self.admin_client = client_for(self.admin, "1")
        self.member_client = client_for(self.member, "2")
        now = timezone.now()
        self.org = Organization.objects.create(name="Early Startup", domain=f"startup-{uuid4()}.invalid")
        old = now - timedelta(days=280)
        Organization.objects.filter(pk=self.org.pk).update(created_at=old)
        profile = VibeRaisingProfile.objects.create(user=self.member)
        self.company = VibeRaisingCompany.objects.create(
            organization=self.org, profile=profile, name=self.org.name, avatar_url="https://example.test/logo.png",
        )
        VibeRaisingCompany.objects.filter(pk=self.company.pk).update(created_at=old)
        self.fixture = Organization.objects.create(name="Staff fixture", domain="fixture.example.test")
        OrganizationContentConfig.objects.create(
            organization=self.fixture, pillar_strategy={"test_organization": {"marked": True, "version": 1}},
        )
        self.unmapped = Organization.objects.create(name="Orphan", domain="orphan.example.test")
        self.pulse = MonthlyUpdateDraft.objects.create(
            organization=self.org, month=local_day(now).replace(day=1), first_published_at=now,
            published_at=now, status="ready",
        )

    def test_all_organizations_visible_only_to_verified_staff(self):
        closed = Organization.objects.create(name="Closed Startup", domain="closed.example.test")
        VibeRaisingCompany.objects.create(
            organization=closed, profile=self.company.profile, name=closed.name,
            closed_at=timezone.now(),
        )
        response = self.admin_client.get(BASE + "portfolio/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        rows = {row["organizationId"]: row for row in response.data["results"]}
        self.assertEqual(set(rows), {self.org.pk, self.fixture.pk, self.unmapped.pk, closed.pk})
        self.assertEqual(rows[closed.pk]["classification"], "closed")
        self.assertEqual(response.data["total"], Organization.objects.count())
        self.assertEqual(rows[self.fixture.pk]["classification"], "test")
        self.assertEqual(rows[self.unmapped.pk]["classification"], "unmapped")
        self.assertIsNone(rows[self.org.pk]["domain"])
        self.assertEqual(rows[self.org.pk]["logoUrl"], "https://example.test/logo.png")
        self.assertEqual(rows[self.org.pk]["milestones"]["pulse"]["state"], "reached")
        self.assertEqual(self.admin_client.get(BASE + "portfolio/?classification=test").data["total"], 1)
        with patch("founder_tools.portfolio.PAGE_SIZE", 2):
            first = self.admin_client.get(BASE + "portfolio/", {"sort": "name"})
            second = self.admin_client.get(BASE + "portfolio/", {"sort": "name", "cursor": first.data["next"]})
            ids = [row["organizationId"] for result in (first, second) for row in result.data["results"]]
            self.assertEqual(ids, list(Organization.objects.order_by("name").values_list("pk", flat=True)))
            self.assertIsNone(second.data["next"])
        for path in ("portfolio/", "portfolio/trends/", f"{self.org.pk}/portfolio/", f"{self.org.pk}/timeline/"):
            self.assertEqual(self.member_client.get(BASE + path).status_code, 403)
            self.assertEqual(APIClient().get(BASE + path).status_code, 403)
        for path in ("preview/", "confirm/"):
            self.assertEqual(self.member_client.post(BASE + "portfolio/reminders/" + path, {}, format="json").status_code, 403)
        self.assertEqual(self.member_client.get(BASE + f"portfolio/reminders/{uuid4()}/").status_code, 403)
        self.assertEqual(self.member_client.patch(BASE + f"{self.org.pk}/follow-up/", {}, format="json").status_code, 403)

    def test_a_website_counts_once_from_the_day_it_was_ready(self):
        def seen():
            page = self.admin_client.get(BASE + f"{self.org.pk}/portfolio/")
            told = self.admin_client.get(BASE + f"{self.org.pk}/timeline/", {"kind": "website"})
            return page.data["milestones"]["website"], [item["at"] for item in told.data["results"]]

        day = timezone.now() - timedelta(days=5)
        website = WebsiteConnection.objects.create(organization=self.org, github_repo="synthetic/website")
        job = WebsiteJob.objects.create(connection=website, kind=WebsiteJob.CONNECT, state=WebsiteJob.WORKING)
        self.assertEqual((seen()[0]["state"], seen()[1]), ("pending", []))
        WebsiteJob.objects.filter(pk=job.pk).update(state=WebsiteJob.DONE, ended_at=day)
        # Connected once more later. It is the same website.
        WebsiteJob.objects.create(connection=website, kind=WebsiteJob.CONNECT, state=WebsiteJob.DONE, ended_at=day + timedelta(days=2))
        self.assertEqual(seen(), ({"state": "reached", "at": day.isoformat()}, [day.isoformat()]))
        # One from before the new setup keeps the day it was verified then.
        WebsiteConnection.objects.filter(pk=website.pk).update(last_verified_at=day - timedelta(days=30))
        self.assertEqual(seen()[1], [(day - timedelta(days=30)).isoformat()])

    def test_week_and_cohort_drill_down_match_admin_counts(self):
        from founder_tools.portfolio import PAGE_SIZE

        report = self.admin_client.get(BASE + "portfolio/trends/")
        self.assertEqual(report.status_code, 200, report.data)
        for week in report.data["weekly"]:
            for status, count in week["counts"].items():
                rows = self.admin_client.get(BASE + "portfolio/", {"week": week["week"], "engagement": status})
                self.assertEqual(rows.data["total"], count)
                self.assertGreaterEqual(PAGE_SIZE, count)
                self.assertTrue(all(row["engagement"]["status"] == status for row in rows.data["results"]))
        for cohort in report.data["cohorts"]:
            for outcome in ("reached", "missed", "unknown", "immature"):
                rows = self.admin_client.get(BASE + "portfolio/", {
                    "cohort": cohort["month"], "milestone": "pulse", "outcome": outcome,
                })
                self.assertEqual(rows.data["total"], cohort.get(outcome, 0))

    def test_staff_notes_are_private_and_replayed_once(self):
        payload = {"kind": "note", "text": "Internal operational note", "idempotencyKey": str(uuid4())}
        target = BASE + f"{self.org.pk}/interactions/"
        self.assertEqual(self.member_client.post(target, payload, format="json").status_code, 403)
        for _ in range(2):
            result = self.admin_client.post(target, payload, format="json")
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(PortfolioInteraction.objects.count(), 1)
        timeline = self.admin_client.get(BASE + f"{self.org.pk}/timeline/")
        self.assertTrue(any(item.get("text") == payload["text"] for item in timeline.data["results"]))
        only_notes = self.admin_client.get(BASE + f"{self.org.pk}/timeline/", {"kind": "note"})
        self.assertEqual([item["text"] for item in only_notes.data["results"]], [payload["text"]])

    def test_reminder_preview_excludes_test_and_published_startups(self):
        with patch("startup_updates.portfolio_reminders.company_is_verified", return_value=True):
            response = self.admin_client.post(BASE + "portfolio/reminders/preview/", {
                "organizationIds": [self.fixture.pk, self.org.pk],
                "month": self.pulse.month.strftime("%Y-%m"),
            }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data["token"])
        self.assertEqual({row["reason"] for row in response.data["results"]}, {"test", "published"})

    @override_settings(SYSTEM_EMAIL_RESEND_MESSAGES="startup_portfolio_pulse")
    def test_confirm_rechecks_publication_without_contacting_the_provider(self):
        from crm.models import Contact
        from founder_tools.portfolio_models import PortfolioReminder
        from startup_updates.portfolio_reminders import dispatch_queued

        Contact.objects.create(email=self.member.email, user=self.member, marketing_consent="granted")
        month = self.pulse.month
        self.pulse.delete()
        with patch("startup_updates.portfolio_reminders.company_is_verified", return_value=True):
            result = self.admin_client.post(BASE + "portfolio/reminders/preview/", {
                "organizationIds": [self.org.pk], "month": month.strftime("%Y-%m"),
            }, format="json")
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data["recipients"], 1)
            for _ in range(2):
                confirmation = self.admin_client.post(
                    BASE + "portfolio/reminders/confirm/", {"token": result.data["token"]}, format="json",
                )
                self.assertEqual(confirmation.status_code, 200, confirmation.data)
            self.assertEqual(PortfolioReminder.objects.count(), 1)
            MonthlyUpdateDraft.objects.create(organization=self.org, month=month, published_at=timezone.now())
            with patch("startup_updates.portfolio_reminders.email.send") as send:
                dispatch_queued()
                send.assert_not_called()
        reminder = PortfolioReminder.objects.get()
        self.assertEqual((reminder.state, reminder.reason), ("skipped", "published"))

    @override_settings(COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED=True)
    def test_blocker_is_company_scoped_and_absent_from_publication(self):
        from founder_tools.portfolio_models import PortfolioBlocker

        path = (f"/api/v1/community-chat/startups/blocker/?company_id={self.company.pk}"
                f"&month={self.pulse.month:%Y-%m}")
        self.assertEqual(self.admin_client.get(path).status_code, 404)
        answer = self.member_client.post(path, {"category": "customers", "text": "Private support request"}, format="json")
        self.assertEqual(answer.status_code, 200, answer.data)
        self.assertEqual(PortfolioBlocker.objects.get().organization_id, self.org.pk)
        self.pulse.refresh_from_db()
        self.assertNotIn("Private support request", str(self.pulse.structured_memo))
        self.assertNotIn("Private support request", self.pulse.rendered_markdown)
        report = self.admin_client.get(BASE + "portfolio/trends/")
        self.assertEqual(report.status_code, 200, report.data)
        self.assertEqual(report.data["pulse"]["published"], 1)
        self.assertNotIn("Private support request", str(report.data))
