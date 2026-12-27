"""Where a founder stands, on Home: one stage, one of three states, and one next button.

29 Oct 2026 funnel: 0 of 80 new users reached an article, and the dashboard asked them up to 9 different things at
once. These tests hold the founder journey to one ask or one next step, never both, and to its words. How an article
stands while it is written, read and published is tested beside the articles (``founder_articles/tests``), and what
Home says about each state of a website beside the websites (``website_adapter/tests/test_home.py``).
"""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone

from roo.models import Ledger
from startup_updates.models import StartupProfile
from website_adapter.models import WebsiteSetup
from workflow_runs.models import ContentFactoryRun

from . import first_article_entitlement as first_article
from . import founder_journey as journeys
from . import founder_notification_outbox as outbox
from . import vibe_marketing_views as views
from .founder_journey_testing import ALL_P1_FLAGS_ON, make_history_free_org, make_new_journey_org
from .models import ArticlePublishStatus, WrittenArticle
from .website_models import WebsiteConnection

FREE = {"ARTICLES_FREE_FIRST_ARTICLE_ENABLED": True,
        "ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP": 0, "ARTICLES_FREE_FIRST_ARTICLE_SPIKE_THRESHOLD": 0}
FLAGS = {**ALL_P1_FLAGS_ON, **FREE}
READING = "Reading what others wrote about this topic"


def make_run(org, *, status="running", step="research_topic", request=None, result=None, workflow="article_generation",
             created_at=None, marked=True):
    """A run of ours. An article's run is marked as one that is kept here; without the mark it is history."""
    run = ContentFactoryRun.objects.create(
        run_id=f"run-{uuid4().hex[:12]}", workflow=workflow, domain=org.domain, organization=org, status=status,
        current_step=step, result=result if result is not None else {},
        run_request={**({"saved_article": True} if marked else {}),
                     **(request if request is not None else {"delivery_mode": "content_only"})})
    if created_at is not None:
        ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=created_at)
        run.refresh_from_db()
    return run


def entitled(org, user, *, attempt=1, company=None):
    """The request a reserved free first-article attempt carries."""
    row = first_article._write(organization_id=org.pk, suffix=f"attempt:{attempt}", user=user,
                               reference_id=first_article._reference(f"first-article:{company}:{attempt}"))
    return {"delivery_mode": "content_only", "client_request_id": f"first-article:{company}:{attempt}",
            "roo_points_billing_status": "entitled", "roo_points_entitlement": first_article.ENTITLEMENT,
            "roo_points_ledger_id": str(row.pk), "roo_points_cost": 0}


class JourneyFixture:
    """A new startup with a one-line description. The writer has no draft for anybody, and prices are made up."""

    domain = None
    one_liner = "Booking software for physiotherapy clinics"

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(**FLAGS))
        self.balance = 0
        self.enterContext(patch.object(views, "get_content_factory_article_cost_points", return_value=12))
        self.enterContext(patch.object(views, "_roo_points_balance_for_user", side_effect=lambda user: self.balance))
        self.pool = self.enterContext(patch.object(views, "_topic_selection_candidate_pool", return_value=[]))
        self.finished = self.enterContext(patch("founder_articles.writer.finished_article", return_value=None))
        self.enterContext(patch.object(first_article, "_queue_alert"))
        self.built = make_new_journey_org(self.domain)
        self.org, self.owner, self.company = self.built.organization, self.built.owner, self.built.company
        if self.one_liner:
            self.describe(self.one_liner)

    def describe(self, one_liner, *, target_audience=""):
        StartupProfile.objects.update_or_create(organization=self.org, defaults={
            "short_description": one_liner, "target_audience": target_audience})

    def journey(self, **kwargs):
        return journeys.project_founder_journey(self.org, user=self.owner, company=self.company, **kwargs)

    def assertStep(self, body, stage, state, *, ask=None, next_kind=None):
        """Exactly one ask or none: ``action`` and ``next`` are never both set."""
        self.assertEqual((body["stage"], body["state"]), (stage, state), body)
        self.assertEqual((body["action"] or {}).get("id"), ask, body)
        self.assertEqual((body["next"] or {}).get("kind"), next_kind, body)
        self.assertFalse(body["action"] and body["next"], body)
        if body["action"]:
            self.assertIn(body["action"]["id"], journeys.FOUNDER_ASKS)
        if body["next"]:
            self.assertIn(body["next"]["kind"], journeys.NEXT_KINDS)
        for text in (body["headline"], body["body"], (body["action"] or body["next"] or {}).get("label")):
            if text:
                self.assertNotIn("—", text)
                self.assertNotIn("–", text)
                self.assertNotIn("Roo", text)

    def older_setup(self, status="running", result=None):
        """A run of the website setup from before, as it still stands in the database."""
        return make_run(self.org, workflow="article_system_setup", status=status, step="setup", marked=False,
                        request={"github_repo": "example/site"}, result=result or {})

    def connection(self, state=WebsiteConnection.State.CONNECTED):
        connection = WebsiteConnection.objects.create(
            organization=self.org, github_repo="example/site", installation_id="1000001", branch="main",
            site_url=f"https://{self.org.domain}", state=state, last_verified_at=timezone.now())
        self.built.config.website_connection = connection
        self.built.config.save(update_fields=["website_connection", "updated_at"])
        return connection

    def ready_website(self):
        """A website that is ready for articles, about which Home has nothing to say."""
        connection = self.connection()
        WebsiteSetup.objects.create(connection=connection, method={"format": "mlai-method-1"}, method_version=1)
        return connection

    def remember(self, key, value):
        """Keep something in the startup's strategy, beside what is there."""
        self.built.config.refresh_from_db()
        self.built.config.pillar_strategy = {**self.built.config.pillar_strategy, key: value}
        self.built.config.save(update_fields=["pillar_strategy", "updated_at"])


class FirstArticleTests(JourneyFixture, TestCase):
    def test_no_website_with_a_description_gets_the_free_first_article(self):
        self.org.domain = f"banksia-{uuid4().hex[:6]}.invalid"
        self.org.save(update_fields=["domain"])
        body = self.journey()
        self.assertStep(body, "first_article", None, next_kind="write_first_article")
        self.assertEqual(body["headline"], "Your first article is on us")
        self.assertTrue(body["body"].startswith("Here's your first article: "))
        self.assertEqual(body["next"]["label"], "Write my first article · free")
        self.assertEqual(body["website"], {"hasWebsite": False, "domain": None, "platform": None, "blogUrl": None,
                                           "publishAutomatically": "unavailable"})
        self.assertEqual(body["pollAfterMs"], 30000)

    def test_a_website_that_nobody_connected_yet(self):
        body = self.journey()
        self.assertStep(body, "first_article", None, next_kind="write_first_article")
        self.assertEqual((body["website"]["publishAutomatically"], body["website"]["domain"]), ("available", self.org.domain))

    def test_what_an_older_setup_left_behind_says_and_asks_nothing(self):
        """Its website begins afresh with one press on its own page, and Home leads there."""
        self.connection()
        pull = "https://github.com/example/site/pull/7"
        needs = lambda ask: {"failure_class": "needs_user", "pr_html_url": pull, "failure": {"action": {"id": ask}}}  # noqa: E731
        for name, (status, result) in {"still at work": ("running", {}),
                                       "its owner's yes": ("awaiting_approval", {}),
                                       "access on GitHub": ("blocked", needs("review_github_permissions")),
                                       "a merge on GitHub": ("blocked", needs("merge_pr")),
                                       "our repair": ("failed", {"error_code": "SETUP_ROUTE_GENERATION_FAILED"})}.items():
            with self.subTest(name):
                self.older_setup(status, result=result)
                body = self.journey()
                self.assertStep(body, "setup", "your_turn", ask="authorize_github")
                self.assertEqual((body["headline"], body["action"]["label"]), ("Let's get your website ready", "Get it ready"))

    def test_an_article_run_from_before_is_history(self):
        """What it wrote is a row of its own when it went online. The run itself says nothing any more."""
        for status in ("queued", "running", "awaiting_delivery_mode", "awaiting_approval", "failed", "blocked"):
            with self.subTest(status):
                make_run(self.org, status=status, marked=False, request={"delivery_mode": "review_draft"})
                self.assertIsNone(journeys.latest_article_run(self.org))
                self.assertStep(self.journey(), "first_article", None, next_kind="write_first_article")
        # A finished one says only that they had an article before: the next one has its price.
        self.balance = 20
        make_run(self.org, status="completed", marked=False, request={"delivery_mode": "review_draft"},
                 result={"content_package": {"title": "From before", "markdown": "Words"}})
        self.assertIsNone(journeys.latest_article_run(self.org))
        body = self.journey()
        self.assertStep(body, "first_article", None, next_kind="write_article")
        self.assertEqual((body["runId"], body["next"]["label"]), (None, "Write an article · 12 points"))

    def test_an_article_that_is_online_from_before_is_the_last_word_until_the_next_one(self):
        self.ready_website()
        link = f"https://{self.org.domain}/blog/live"
        WrittenArticle.objects.create(
            organization=self.org, title="Live", slug="live", category="guides", primary_keyword="live",
            publish_status=ArticlePublishStatus.LIVE, live_url=link, published_at=timezone.now(), live_verified_at=timezone.now())
        body = self.journey()
        self.assertStep(body, "done", "done", next_kind="view_article")
        self.assertEqual((body["headline"], body["next"]["label"], body["next"]["url"], body["pollAfterMs"]),
                         ("Your article is live!", "View article", link, 60000))
        run = make_run(self.org)
        self.assertEqual((self.journey()["stage"], self.journey()["runId"]), ("writing", run.run_id))

    def test_a_ready_website_without_an_article_keeps_the_free_first_article(self):
        self.ready_website()
        body = self.journey()
        self.assertStep(body, "first_article", None, next_kind="write_first_article")
        self.assertEqual(body["next"]["label"], "Write my first article · free")
        self.assertEqual((body["firstArticle"]["status"], body["firstArticle"]["limit"]), ("available", None))
        # A written article still makes the startup established.
        WrittenArticle.objects.create(organization=self.org, title="Older post", slug="older-post", category="guides",
                                      primary_keyword="older post")
        self.assertEqual(first_article.entitlement_state(self.org, self.owner)["limit"], "established")

    def test_a_startup_from_before_gets_the_journey_of_a_new_one(self):
        older = make_history_free_org()
        StartupProfile.objects.update_or_create(organization=older.organization,
                                                defaults={"short_description": self.one_liner})
        theirs = journeys.project_founder_journey(older.organization, user=older.owner, company=older.company)
        new = self.journey()
        self.assertStep(theirs, "first_article", None, next_kind="write_first_article")
        self.assertEqual(set(theirs), set(new))
        for key in ("version", "contractVersion", "cohort", "headline", "body", "next", "firstArticle", "steps",
                    "capabilities", "pollAfterMs"):
            with self.subTest(key):
                self.assertEqual(theirs[key], new[key])

    def test_an_invalid_org_with_a_description_never_asks_for_the_customer(self):
        self.org.domain = f"banksia-{uuid4().hex[:6]}.invalid"
        self.org.save(update_fields=["domain"])
        self.assertNotEqual((self.journey()["action"] or {}).get("id"), "describe_customer")

    def test_buy_points_when_the_free_article_is_used_and_the_balance_is_short(self):
        with patch.object(first_article, "entitlement_state", return_value={
                "version": 1, "status": "used", "free": False, "attempts_used": 1, "attempts_allowed": 2,
                "topic_batch_free": False, "run_id": None, "limit": None}):
            self.balance = 5
            short = self.journey()
            self.balance = 12
            enough = self.journey()
        self.assertStep(short, "first_article", "your_turn", ask="buy_points")
        self.assertEqual((short["headline"], short["body"], short["action"]["label"], short["copyId"]),
                         ("This article uses 12 points. You have 5.", None, "Get 7 more points", "ask_buy_points"))
        self.assertStep(enough, "first_article", None, next_kind="write_article")
        self.assertEqual((enough["headline"], enough["next"]["label"]), ("Your articles", "Write an article · 12 points"))

    def test_daily_cap_is_busy_today(self):
        with override_settings(ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP=1):
            other = make_new_journey_org()
            first_article._write(organization_id=other.organization.pk, suffix="attempt:1", user=other.owner,
                                 reference_id="other")
            body = self.journey()
        self.assertStep(body, "first_article", None)
        self.assertEqual((body["holdingReason"], body["body"], body["next"]),
                         ("busy_today", "Free first articles are busy today. Please try again tomorrow.", None))


class NoDescriptionTests(JourneyFixture, TestCase):
    one_liner = ""

    def test_no_domain_and_no_description_asks_for_a_website(self):
        self.org.domain = f"nothing-{uuid4().hex[:6]}.invalid"
        self.org.save(update_fields=["domain"])
        body = self.journey()
        self.assertStep(body, "website", None, next_kind="add_website")
        self.assertEqual((body["headline"], body["body"], body["next"]["label"]),
                         ("What's your startup's website?", "We'll read it and fill in the rest.", "Add your website"))

    def test_describe_customer_without_a_description_or_audience(self):
        body = self.journey()
        self.assertStep(body, "writing", "your_turn", ask="describe_customer")
        self.assertEqual((body["headline"], body["body"], body["action"]["label"]),
                         ("Who is your typical customer?", "One short answer and we'll start your article.",
                          "Describe your customer"))

    def test_a_target_audience_is_enough(self):
        self.describe("", target_audience="Clinic owners in regional towns")
        self.assertStep(self.journey(), "first_article", None, next_kind="write_first_article")


class WritingTests(JourneyFixture, TestCase):
    """Home while an article is written."""

    def setUp(self):
        super().setUp()
        self.ready_website()

    def test_queued(self):
        run = make_run(self.org, status="queued", step="queued")
        with patch("content_factory.run_queue_position.queue_position_payload",
                   return_value={"queuePosition": 3, "queueEtaSeconds": 610}):
            body = self.journey()
        self.assertStep(body, "writing", "working", next_kind="view_progress")
        self.assertEqual((body["queuePosition"], body["etaSeconds"], body["runId"]), (3, 660, run.run_id))
        self.assertEqual((body["headline"], body["body"], body["pollAfterMs"]),
                         ("Your article is on its way", "You're 3rd in line.", 5000))

    def test_writing(self):
        run = make_run(self.org)
        body = self.journey()
        self.assertStep(body, "writing", "working", next_kind="view_progress")
        self.assertEqual((body["headline"], body["body"], body["next"]["label"], body["next"]["runId"]),
                         ("We're writing your article", f"{READING}.", "See progress", run.run_id))
        self.assertIsNone(body["holdingReason"])

    def test_a_superseded_run_is_skipped(self):
        first = make_run(self.org, created_at=timezone.now() - timedelta(minutes=5))
        make_run(self.org, status="cancelled", result={"cancellation_reason": "superseded", "cancelled_by": "system"})
        body = self.journey()
        self.assertEqual((body["stage"], body["runId"]), ("writing", first.run_id))

    def test_slow_says_so_and_offers_a_new_topic_on_the_free_run(self):
        request = entitled(self.org, self.owner, company=self.company.pk)
        make_run(self.org, request=request, created_at=timezone.now() - timedelta(minutes=40))
        body = self.journey()
        self.assertStep(body, "writing", "working", next_kind="view_progress")
        self.assertEqual((body["body"], body["switchTopicAvailable"]),
                         (f"{READING}. This one takes a little longer than usual.", True))

    def test_a_free_run_started_outside_the_card_never_offers_a_new_topic(self):
        request = {**entitled(self.org, self.owner, company=self.company.pk), "client_request_id": "articles-page-1"}
        Ledger.objects.filter(reference_type=first_article.REFERENCE_TYPE).update(
            reference_id=first_article._reference("articles-page-1"))
        make_run(self.org, request=request, created_at=timezone.now() - timedelta(minutes=40))
        self.assertFalse(self.journey()["switchTopicAvailable"])

    def test_no_new_topic_when_the_daily_cap_would_refuse_attempt_two(self):
        request = entitled(self.org, self.owner, company=self.company.pk)
        make_run(self.org, request=request, created_at=timezone.now() - timedelta(minutes=40))
        self.assertTrue(self.journey()["switchTopicAvailable"])
        # This founder's own attempt fills a cap of 1; a released attempt still counts.
        with override_settings(ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP=1):
            self.assertFalse(self.journey()["switchTopicAvailable"])
        with override_settings(ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP=2):
            self.assertTrue(self.journey()["switchTopicAvailable"])

    def test_a_paid_slow_run_never_offers_a_new_topic(self):
        make_run(self.org, created_at=timezone.now() - timedelta(minutes=40))
        self.assertFalse(self.journey()["switchTopicAvailable"])

    def test_no_text_of_the_writer_and_no_code_of_a_failure_stands_outside_the_failure_itself(self):
        run = make_run(self.org, status="failed", result={
            "error_code": "SOMETHING_NEW", "failure_fingerprint": "fp", "error": "raw words of the writer",
            "article_terminal_refund": {"status": "not_required", "settlement_reason": "not_written"}})
        body = self.journey()
        self.assertEqual((body["headline"], body["article"]["runId"]), ("We couldn't write this one", run.run_id))
        scanned = {"code", "error_code", "errorCode", "blocking_code", "blockingCode", "reasonCode", "reason_code",
                   "failure_code", "model_adapter_blocking_code"}

        def keys(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    yield key
                    yield from keys(item)
            elif isinstance(value, list):
                for item in value:
                    yield from keys(item)
        self.assertEqual(body["failure"]["code"], "UNREGISTERED_FAILURE_CODE")
        self.assertEqual(body["article"]["failure"], body["failure"])
        self.assertNotIn("raw words", str(body))
        without_failure = {**body, "failure": None, "article": {**body["article"], "failure": None}}
        self.assertFalse(scanned & set(keys(without_failure)))


class AroundTheArticleTests(JourneyFixture, TestCase):
    def test_github_return_lasts_fifteen_minutes(self):
        at = timezone.now() - timedelta(minutes=5)
        self.remember("founder_journey", {**self.built.config.pillar_strategy["founder_journey"],
                                          "githubReturn": {"reason": "installed", "at": at.isoformat()}})
        self.assertEqual(self.journey()["githubReturn"], {"reason": "connected", "at": at.isoformat()})
        self.assertIsNone(self.journey(now=timezone.now() + timedelta(minutes=11))["githubReturn"])

    def test_platform_and_blog_url_come_from_the_site_profile(self):
        self.remember("founder_first_profile", {"siteProfile": {"platform": "wix", "blogUrl": "https://x.example/blog",
                                                                "existingPosts": []}})
        website = self.journey()["website"]
        self.assertEqual((website["platform"], website["blogUrl"]), ("wix", "https://x.example/blog"))

    def test_access_that_ended_on_github_is_asked_for_again(self):
        self.connection(state=WebsiteConnection.State.REVOKED)
        body = self.journey()
        self.assertStep(body, "setup", "your_turn", ask="authorize_github")
        self.assertEqual((body["headline"], body["action"]["label"]),
                         ("MLAI can't read your website on GitHub any more", "Give access on GitHub"))
        # An article is written without the website, so it comes first.
        make_run(self.org)
        self.assertEqual(self.journey()["stage"], "writing")

    @override_settings(COMMUNITY_CHAT_MEMBERSHIP_POLICY_VERSION="2026-10-30")
    def test_out_of_date_terms_ask_the_member_to_agree_again(self):
        from community_chat.models import CommunityMemberProfile
        # A member who never accepted any version is not asked here.
        self.assertNotEqual((self.journey()["action"] or {}).get("id"), "agree_terms")
        profile = CommunityMemberProfile.objects.create(user=self.owner, status="approved", first_name="Jo",
                                                        adult_confirmed_at=timezone.now(), policy_version="2026-10-30")
        self.assertNotEqual((self.journey()["action"] or {}).get("id"), "agree_terms")
        profile.policy_version = "2026-01-01"
        profile.save(update_fields=["policy_version"])
        body = self.journey()
        self.assertStep(body, "writing", "your_turn", ask="agree_terms")
        self.assertEqual((body["headline"], body["body"], body["action"]["label"]),
                         ("Our terms were just updated", "Please tick to agree again.", "Agree to the terms"))


class EmailClauseTests(JourneyFixture, TestCase):
    """The email clause appears only when an email about the finished draft can be sent."""

    def setUp(self):
        super().setUp()
        self.ready_website()

    def test_running_copy_gains_the_clause_only_when_email_can_be_sent(self):
        make_run(self.org)
        self.assertEqual(self.journey()["body"], f"{READING}.")
        with patch.object(journeys, "draft_ready_notifications", return_value=True):
            body = self.journey()
        self.assertEqual(body["body"], f"{READING}. {journeys.EMAIL_CLAUSE}")
        self.assertTrue(body["draftReadyNotifications"])

    def test_an_article_that_can_not_be_written_never_carries_the_clause(self):
        make_run(self.org, status="failed", result={
            "article_terminal_refund": {"status": "not_required", "settlement_reason": "not_written"}})
        with patch.object(journeys, "draft_ready_notifications", return_value=True):
            body = self.journey()
        self.assertEqual(body["body"], "Something went wrong on our side. No charge.")

    def test_the_clause_follows_the_real_outbox(self):
        make_run(self.org)
        for key, promised in (("", False), ("re_test", True)):
            with self.subTest(key=key), override_settings(RESEND_API_KEY=key):
                self.assertIs(outbox.can_notify(self.org, self.owner), promised)
                body = self.journey()
                self.assertIs(body["draftReadyNotifications"], promised)
                self.assertEqual(body["body"], f"{READING}. {journeys.EMAIL_CLAUSE}" if promised else f"{READING}.")


@override_settings(**FLAGS)
class HelperTests(TestCase):
    def test_ordinals(self):
        self.assertEqual([journeys.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 101)],
                         ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "101st"])

    def test_if_none_match(self):
        self.assertTrue(journeys.matches_if_none_match('"abc"', "abc"))
        self.assertTrue(journeys.matches_if_none_match('W/"abc"', "abc"))
        self.assertTrue(journeys.matches_if_none_match('"x", W/"abc"', "abc"))
        self.assertFalse(journeys.matches_if_none_match('"abd"', "abc"))
        self.assertFalse(journeys.matches_if_none_match("", "abc"))

    def test_copy_has_no_dashes_and_no_roo(self):
        from .founder_journey_p2 import _ASKS
        for case, texts in {**journeys.COPY, **{name: words[2:] for name, words in _ASKS.items()}}.items():
            for text in texts:
                if text:
                    with self.subTest(case=case):
                        self.assertNotIn("—", text)
                        self.assertNotIn("–", text)
                        self.assertNotIn("Roo", text)

    def test_every_ask_that_has_words_of_its_own_is_one_a_founder_can_get(self):
        from .founder_journey_p2 import _ASKS
        self.assertLessEqual({ask for ask, *_ in _ASKS.values()}, set(journeys.FOUNDER_ASKS))
