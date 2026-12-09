"""Grants scan end to end with a fake OpenAI client and a fake Slack post."""
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from founder_tools.models import StartupMembership, VibeRaisingCompany
from organizations.models import Organization
from startup_updates.models import StartupProfile
from startup_grants import services
from startup_grants.models import GrantScanRun

MELBOURNE = ZoneInfo("Australia/Melbourne")
TEN_AM = datetime(2026, 12, 9, 10, 5, tzinfo=MELBOURNE)


class FakeResponses:
    def __init__(self):
        self.created, self.results = [], {}

    def create(self, **kwargs):
        response_id = f"resp_{len(self.created)}"
        self.created.append({"id": response_id, **kwargs})
        self.results[response_id] = ("in_progress", "")
        return SimpleNamespace(id=response_id)

    def retrieve(self, response_id):
        status, text = self.results[response_id]
        return SimpleNamespace(status=status, output_text=text)

    def finish(self, response_id, payload):
        self.results[response_id] = ("completed", json.dumps(payload))


def grant(url, fit=0.9, **extra):
    return {
        "title": "AI Commercialisation Grant", "provider": "LaunchVic", "url": url, "kind": "grant",
        "amount": "Up to $50k", "deadline": "2027-03-01", "rolling": False, "open_now": True,
        "summary": "Funding for early AI products.", "eligibility": "Victorian startups.",
        "why_fit": "Victorian AI startup", "fit": fit, **extra,
    }


@override_settings(
    STARTUP_GRANTS_ENABLED=True, STARTUP_GRANTS_SLACK_POST_ENABLED=True, STARTUP_GRANTS_PICKS_PER_DAY=1,
    STARTUP_GRANTS_SCHEDULE_HOUR=10, STARTUP_GRANTS_SCHEDULE_MINUTE=0, STARTUP_GRANTS_EXCLUDED_COMPANY_IDS="",
)
class GrantScanTests(TestCase):
    def setUp(self):
        self.fake = FakeResponses()
        self.client_stub = SimpleNamespace(responses=self.fake)
        self.posts = []
        self.alpha = self.startup("Alpha", "alpha.example", "U_ALPHA", "AI for Victorian farms")
        self.beta = self.startup("Beta", "beta.example", "U_BETA", "AI triage for clinics in Melbourne")
        self.empty = self.startup("Gamma", "gamma.example", "U_GAMMA", "")
        self.patch(services, "_openai_client", lambda: self.client_stub)
        self.patch(services, "_url_alive", lambda url: True)
        self.patch(services, "_post_to_slack", self.fake_post)

    def patch(self, target, name, value):
        original = getattr(target, name)
        setattr(target, name, value)
        self.addCleanup(setattr, target, name, original)

    def fake_post(self, channel, message):
        self.posts.append((channel, message))
        return True, "123.456"

    def startup(self, name, domain, slack_id, description):
        user = get_user_model().objects.create(email=f"{name.lower()}@example.com", slack_id=slack_id, is_active=True)
        organization = Organization.objects.create(name=name, domain=domain)
        StartupProfile.objects.create(organization=organization, short_description=description)
        company = VibeRaisingCompany.objects.create(
            name=name, domain=domain, organization=organization, membership_policy=VibeRaisingCompany.SHARED_ACCESS,
        )
        StartupMembership.objects.create(company=company, user=user, joined_at=timezone.now(), source="test")
        return company

    def tick(self, now=TEN_AM):
        return services.run_startup_grants_scheduler(now=now)

    def test_off_by_default_does_nothing(self):
        with override_settings(STARTUP_GRANTS_ENABLED=False):
            self.assertEqual(self.tick()["reason"], "disabled")
        self.assertFalse(GrantScanRun.objects.exists())

    def test_waits_for_the_schedule_window(self):
        self.assertEqual(self.tick(TEN_AM.replace(hour=9))["reason"], "before_schedule_window")

    def test_full_run_posts_once_and_tags_other_matching_founders(self):
        self.tick()
        run = GrantScanRun.objects.get()
        self.assertEqual([p["name"] for p in run.picked], ["Alpha"])  # Gamma has no description
        research = self.fake.created[0]
        self.assertTrue(research["background"])
        self.assertEqual(research["tools"][0]["type"], "web_search")

        self.tick()  # still researching
        self.assertEqual(GrantScanRun.objects.get().status, GrantScanRun.RESEARCHING)

        self.fake.finish("resp_0", {"opportunities": [grant("https://launchvic.org/ai"), grant("https://x.example/weak", fit=0.5)]})
        self.tick()
        run.refresh_from_db()
        self.assertEqual(run.status, GrantScanRun.MATCHING)
        self.assertEqual(len(run.opportunities), 1)
        match_request = self.fake.created[1]
        self.assertNotIn("tools", match_request)
        self.assertIn(str(self.beta.pk), match_request["input"])
        self.assertNotIn(str(self.alpha.pk), match_request["input"])

        self.fake.finish("resp_1", {"matches": [
            {"opportunity_index": 0, "company_id": str(self.beta.pk), "fit": 0.9, "reason": "Melbourne health AI"},
        ]})
        self.tick()
        run.refresh_from_db()
        self.assertEqual(run.status, GrantScanRun.POSTED)
        self.assertEqual(run.slack_ts, "123.456")
        [(channel, message)] = self.posts
        self.assertEqual(channel, "C0BER6QSLDN")
        self.assertIn("<@U_ALPHA> (*Alpha*)", message["text"])
        self.assertIn("<@U_BETA> (*Beta*): Melbourne health AI", message["text"])

        self.assertEqual(self.tick()["reason"], "run_already_exists")
        self.assertEqual(len(self.posts), 1)

    def test_nothing_strong_means_no_post(self):
        self.tick()
        self.fake.finish("resp_0", {"opportunities": [grant("https://x.example/weak", fit=0.4)]})
        self.tick()
        self.assertEqual(GrantScanRun.objects.get().status, GrantScanRun.NO_MATCHES)
        self.assertEqual(self.posts, [])

    def test_posting_off_keeps_a_preview(self):
        with override_settings(STARTUP_GRANTS_SLACK_POST_ENABLED=False):
            self.tick()
        self.fake.finish("resp_0", {"opportunities": [grant("https://launchvic.org/ai")]})
        self.tick()
        self.fake.finish("resp_1", {"matches": []})
        self.tick()
        run = GrantScanRun.objects.get()
        self.assertEqual(run.status, GrantScanRun.READY)
        self.assertIn("AI Commercialisation Grant", run.message_text)
        self.assertEqual(self.posts, [])

    def test_recently_posted_opportunity_is_not_posted_again(self):
        GrantScanRun.objects.create(
            run_date=date(2026, 11, 20), status=GrantScanRun.POSTED,
            picked=[{"company_id": str(self.beta.pk), "name": "Beta", "response_id": "old"}],
            matches=[{"key": "https://launchvic.org/ai"}],
        )
        self.tick()
        run = GrantScanRun.objects.filter(run_date=date(2026, 12, 9)).get()
        self.assertEqual([p["name"] for p in run.picked], ["Alpha"])
        self.fake.finish("resp_0", {"opportunities": [grant("https://www.launchvic.org/ai/?utm_source=a")]})
        self.tick()
        run.refresh_from_db()
        self.assertEqual(run.status, GrantScanRun.NO_MATCHES)

    def test_research_that_never_finishes_fails_without_posting(self):
        self.tick()
        GrantScanRun.objects.update(created_at=timezone.now() - timedelta(hours=3))
        self.tick()
        self.assertEqual(GrantScanRun.objects.get().status, GrantScanRun.FAILED)
        self.assertEqual(self.posts, [])

    def test_excluded_startups_are_never_picked_or_offered(self):
        with override_settings(STARTUP_GRANTS_EXCLUDED_COMPANY_IDS=str(self.alpha.pk)):
            names = [row["name"] for row in services.eligible_startups()]
        self.assertEqual(names, ["Beta"])

    def test_a_run_claimed_elsewhere_is_not_posted_twice(self):
        self.tick()
        self.fake.finish("resp_0", {"opportunities": [grant("https://launchvic.org/ai")]})
        self.tick()
        run = GrantScanRun.objects.get()
        GrantScanRun.objects.filter(pk=run.pk).update(status=GrantScanRun.POSTED)  # another process posted
        self.fake.finish("resp_1", {"matches": []})
        services.advance_run(run)
        self.assertEqual(self.posts, [])

    def test_founders_outside_the_channel_get_one_dm(self):
        dms = []
        slack = SimpleNamespace(
            get_client=lambda: SimpleNamespace(
                conversations_members=lambda **kw: {"members": ["U_ALPHA"], "response_metadata": {"next_cursor": ""}},
                chat_getPermalink=lambda **kw: {"permalink": "https://mlai-aus.slack.com/archives/C0BER6QSLDN/p1"},
            ),
            send_dm=lambda slack_id, text: (dms.append((slack_id, text)) or True, "1"),
        )
        run = GrantScanRun.objects.create(run_date=date(2026, 12, 9), slack_channel="C0BER6QSLDN", slack_ts="1.2")
        items = [{"url": "https://launchvic.org/ai", "title": "AI Grant", "startups": [
            {"company_id": "a", "name": "Alpha", "mentions": ["U_ALPHA"]},
            {"company_id": "b", "name": "Beta", "mentions": ["U_BETA"]},
        ]}]
        self.assertEqual(services._dm_founders_outside_channel(run, items, slack=slack), ["U_BETA"])
        [(slack_id, text)] = dms
        self.assertIn("strong fit for Beta: <https://launchvic.org/ai|AI Grant>", text)
        self.assertIn("p1|#help-and-startup-support", text)
