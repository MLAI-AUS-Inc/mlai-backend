"""P1.6 and P1.7: the "Your first article" card and its one press (IF-P1-09).

29 Oct 2026 funnel: 0 of 80 new users reached an article. The card always has
a topic and, with a one-line description, an audience, and one press starts a
running copy-ready article. Real ORM, the real editorial catalogue and the real
charge path; Content Factory, prices and provider admission are mocked and no
network IO is allowed.
"""
from copy import deepcopy
from datetime import timedelta
import json as json_module
from hashlib import sha256
from unittest.mock import patch
from uuid import uuid4

import requests

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import my_startup_journey_views as journey_views
from community_chat.throttles import StartupScopedThrottle
from founder_articles import deletion
from founder_articles.models import Article
from founder_articles.tests.sample import article
from roo.models import Ledger
from startup_updates.models import StartupProfile
from workflow_runs.models import ContentFactoryRun

from . import content_first_article as cards
from . import first_article_entitlement as first_article
from . import founder_journey as journeys
from . import founder_journey_alerts as alerts
from . import vibe_marketing_views as views
from .dispatch_models import ContentFactoryDispatchOutbox
from .editorial_catalog import review_payload
from .founder_journey_testing import ALL_P1_FLAGS_ON, NAMED_LEGACY_ORGS, make_named_legacy_org, make_new_journey_org
from .models import OrganizationContentConfig, WrittenArticle

FREE = {"ARTICLES_FREE_FIRST_ARTICLE_ENABLED": True, "ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP": 0,
        "ARTICLES_FREE_FIRST_ARTICLE_SPIKE_THRESHOLD": 0}
FLAGS = {**ALL_P1_FLAGS_ON, **FREE}
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "first-article"},
          "watt_session": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "first-article-w"}}
ONE_LINER = "Booking software for physiotherapy clinics"


def free_rows(org):
    return Ledger.objects.filter(reference_type=first_article.REFERENCE_TYPE,
                                 idempotency_key__startswith=f"content_factory:first_article:org:{org.pk}:")


class CardFixture:
    """A new-journey startup with a one-line description; every outbound call is mocked."""

    one_liner = ONE_LINER
    domain = None

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(CACHES=LOCMEM, **FLAGS,
            CONTENT_FACTORY_URL="https://first-card.fixture.invalid",
            CONTENT_FACTORY_API_KEY="synthetic-first-card-key", CONTENT_FACTORY_READ_ONLY=False))
        cache.clear()
        self.addCleanup(cache.clear)
        self.factory = APIRequestFactory()
        self.enterContext(patch("requests.sessions.Session.request",
                                side_effect=AssertionError("Unexpected external HTTP request")))
        self.card_submissions = []
        # Stub only the remote submit leaf. Keep the real editorial approval,
        # entitlement, Run identity and outbox path used by every CardFixture.
        # Partner fixtures may replace this with their own owned protocol reply.
        self.remote_submit = self.enterContext(patch("integrations.http_client.post", side_effect=self.submit_card_run))
        self.enterContext(patch("founder_tools.services.reconcile_user_slack_id_from_email"))
        self.enterContext(patch.object(views, "get_content_factory_article_cost_points", return_value=12))
        self.balance = 0
        self.enterContext(patch.object(views, "_roo_points_balance_for_user", side_effect=lambda user: self.balance))
        self.pool = self.enterContext(patch.object(views, "_topic_selection_candidate_pool", return_value=[]))
        self.admission = self.enterContext(patch.object(views, "_validate_article_start_admission"))
        self.debits = []
        self.enterContext(patch.object(views, "charge_content_factory_request_for_user", side_effect=self.debit))
        self.enterContext(patch.object(first_article, "_queue_alert"))
        self.enterContext(patch.object(StartupScopedThrottle, "allow_request", return_value=True))
        self.built = self.make_org(self.domain)
        self.org, self.owner, self.company, self.config = (self.built.organization, self.built.owner,
                                                           self.built.company, self.built.config)

    def submit_card_run(self, url, *, json, **kwargs):
        self.assertEqual(url, "https://first-card.fixture.invalid/api/runs/article")
        self.assertIsInstance(json.get("client_request_id"), str)
        self.assertTrue(json["client_request_id"])
        self.assertEqual(json.get("delivery_mode"), "content_only")
        self.card_submissions.append(deepcopy(json))
        response = requests.Response()
        response.status_code = 202
        response._content = json_module.dumps({
            "run_id": "first-card-" + sha256(json["client_request_id"].encode()).hexdigest()[:24],
            "status": "queued", "client_request_id": json["client_request_id"],
        }).encode()
        response._content_consumed = True
        return response

    def make_org(self, domain=None, *, email=None):
        built = make_new_journey_org(domain, owner_email=email)
        if self.one_liner:
            StartupProfile.objects.update_or_create(organization=built.organization,
                                                    defaults={"short_description": self.one_liner})
        return built

    def debit(self, **kwargs):
        from integrations.services.article_generation import InsufficientRooPointsError
        self.debits.append(kwargs)
        raise InsufficientRooPointsError({"code": "roo_points_required", "requiredPoints": 12,
                                          "currentBalance": self.balance})

    def strategy(self, org=None):
        config = OrganizationContentConfig.objects.get(organization=org or self.org)
        return config.pillar_strategy or {}

    def store(self, **keys):
        config = OrganizationContentConfig.objects.get(organization=self.org)
        config.pillar_strategy = {**(config.pillar_strategy or {}), **keys}
        config.save(update_fields=["pillar_strategy", "updated_at"])

    def site_profile(self, **values):
        self.store(founder_first_profile={"version": 1, "siteProfile": values})

    def call(self, view, *, method="get", data=None, built=None, user=None):
        built = built or self.built
        request = getattr(self.factory, method)(f"/?company_id={built.company.pk}", data=data or {}, format="json")
        force_authenticate(request, user=user or built.owner, token=None)
        response = view.as_view()(request)
        if hasattr(response, "render"):
            response.render()
        return response

    def card(self, built=None):
        response = self.call(journey_views.FirstArticleCardView, built=built)
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        return response.data

    def press(self, data=None, built=None, user=None):
        card = self.card(built)
        body = {"topicId": card["topic"]["id"], "expectedCostPoints": 0}
        body.update(data or {})
        return self.call(journey_views.FirstArticleStartView, method="post", data=body, built=built, user=user)

    def runs(self, org=None):
        return ContentFactoryRun.objects.filter(organization=org or self.org)


class CardTests(CardFixture, TestCase):
    def test_reading_the_card_never_creates_a_run_or_calls_content_factory(self):
        with patch.object(views, "_call_content_factory_run_action") as action, \
                patch.object(views, "start_article_generation") as start:
            card = self.card()
            self.card()
        self.assertFalse(self.runs().exists())
        self.assertFalse(ContentFactoryDispatchOutbox.objects.exists())
        self.assertFalse(free_rows(self.org).exists())
        action.assert_not_called()
        start.assert_not_called()
        self.assertEqual((card["version"], card["available"], card["free"], card["pricePoints"]), (1, True, True, 0))
        self.assertEqual(card["label"], "Write my first article · free")
        self.assertEqual(card["profile"]["oneLiner"], ONE_LINER)
        self.assertEqual(card["firstArticle"]["status"], "available")

    def test_with_discovery_off_the_topic_comes_from_the_description_with_stable_ids(self):
        first, second = self.card(), self.card()
        self.assertEqual(first["topic"]["source"], "description")
        self.assertTrue(first["topic"]["title"])
        self.assertEqual(len(first["alternatives"]), 2)
        self.assertEqual([first["topic"], *first["alternatives"]], [second["topic"], *second["alternatives"]])
        ids = [item["id"] for item in [first["topic"], *first["alternatives"]]]
        self.assertEqual(len(set(ids)), 3)
        self.assertIn("booking software for physiotherapy clinics", first["topic"]["title"])

    def test_description_titles_read_well_for_every_one_liner_shape(self):
        cases = {
            "Helps tradies get paid faster": "How tradies can get paid faster",
            "Helping tradies get paid faster": "How tradies can get paid faster",
            "We help clinics fill empty slots": "How clinics can fill empty slots",
            "Helps children learn to read": "How to help children learn to read",
            "The easiest way to book a physio": "How to book a physio",
            "Acme helps tradies get paid": "How tradies can get paid",
            "Simplifies invoicing for tradies": "How to simplify invoicing for tradies",
            "Booking software for physiotherapy clinics":
                "A beginner's guide to booking software for physiotherapy clinics",
            "Acme is a booking platform for physios": "A beginner's guide to a booking platform for physios",
            "AI rostering for aged care": "A beginner's guide to AI rostering for aged care",
        }
        for one_liner, title in cases.items():
            with self.subTest(one_liner=one_liner):
                facts = {"name": "Acme", "oneLiner": one_liner}
                topics = cards.description_topics(facts, {"description": cards.infer_audience(one_liner)})
                self.assertEqual(topics[0]["title"], title)
                for topic in topics:
                    self.assertNotIn("People who need", topic["title"])
                    self.assertNotIn("guide to helps", topic["title"])
                    self.assertNotIn("choosing the easiest", topic["title"])
        self.assertEqual([topic["title"] for topic in cards.description_topics(
            {"name": "Acme", "oneLiner": "Helps students put their portfolio online"}, {})],
            ["How students can put their portfolio online", "Common mistakes students make when they try to put their portfolio online",
             "Common questions from students about how to put their portfolio online, answered"])

    def test_a_first_person_one_liner_falls_back_to_the_audience_or_the_name(self):
        facts = {"name": "Acme", "oneLiner": "Our platform for physios"}
        self.assertEqual([item["title"] for item in cards.description_topics(
            facts, {"description": cards.infer_audience(facts["oneLiner"])})],
            ["A practical guide for physios", "Common questions from physios, answered",
             "What physios should know about Acme"])
        facts = {"name": "Acme", "oneLiner": "We're building the future of care"}
        inferred = {"description": cards.infer_audience(facts["oneLiner"])}
        self.assertTrue(inferred["description"].startswith("People who need"))
        self.assertEqual([item["title"] for item in cards.description_topics(facts, inferred)],
                         ["Acme: a beginner's guide", "Common questions about Acme, answered", "How Acme works"])

    def test_two_plain_sentences_become_titles_and_an_audience_that_read_well(self):
        facts = {"name": "Harbour Kayaks", "oneLiner": (
            "Runs guided kayak tours of the harbour. Tours leave at nine every morning from Pier 4, "
            "and beginners are welcome")}
        audience = cards.audience_for(self.org, self.config, facts)
        whom = "People who need guided kayak tours of the harbour"
        self.assertEqual((audience["name"], audience["description"], audience["status"]), (whom, whom, "inferred"))
        self.assertEqual([item["title"] for item in cards.description_topics(facts, audience)],
                         ["A beginner's guide to guided kayak tours of the harbour",
                          "Common mistakes to avoid with guided kayak tours of the harbour",
                          "Questions to ask before choosing guided kayak tours of the harbour"])

    def test_researched_candidates_come_first(self):
        self.pool.return_value = [
            {"id": "cand-low", "title": "Clinic waitlists explained", "keyword": "clinic waitlist", "volume": 10,
             "opportunityScore": 1},
            {"id": "cand-high", "title": "How to cut physio no-shows", "keyword": "physio no shows", "volume": 900,
             "opportunityScore": 9},
            {"id": "cand-written", "title": "Already done", "alreadyWritten": True, "volume": 9000}]
        card = self.card()
        self.assertEqual((card["topic"]["id"], card["topic"]["source"]), ("cand-high", "research"))
        self.assertEqual(card["alternatives"][0]["id"], "cand-low")
        self.assertEqual(card["alternatives"][1]["source"], "description")

    def test_a_candidate_repeating_an_existing_post_is_dropped(self):
        self.pool.return_value = [
            {"id": "same-title", "title": "How to Cut Physio No-Shows!", "volume": 900, "opportunityScore": 9},
            {"id": "same-slug", "title": "Clinic waitlists explained", "volume": 500, "opportunityScore": 5},
            {"id": "fresh", "title": "Choosing physio booking software", "volume": 100, "opportunityScore": 1}]
        self.site_profile(existingPosts=[
            {"url": f"https://{self.org.domain}/blog/older", "title": "How to cut physio no shows"},
            {"url": f"https://{self.org.domain}/blog/clinic-waitlists-explained/", "title": "Waitlists"}])
        card = self.card()
        ids = [item["id"] for item in [card["topic"], *card["alternatives"]]]
        self.assertEqual(ids[0], "fresh")
        self.assertNotIn("same-title", ids)
        self.assertNotIn("same-slug", ids)

    def ordered(self, topic, status="completed", **result):
        """The run of an article that a founder asked for with this topic. The worker cuts the search words of a long one."""
        return ContentFactoryRun.objects.create(
            run_id=f"ordered-{uuid4().hex[:12]}", workflow="direct_generate", domain=self.org.domain, organization=self.org, status=status,
            run_request={"saved_article": True, "topic": topic, "target_keyword": " ".join(topic.lower().split()[:10])}, result=result)

    def titles(self):
        card = self.card()
        return [topic["title"] for topic in (card["topic"], *card["alternatives"]) if topic]

    def test_a_topic_with_an_article_is_not_offered_again(self):
        """Its writer gave the article another title and other search words. The page offered its topic again, first of all."""
        for one_liner in (ONE_LINER, "We help apartment gardeners grow native plants in small spaces", "The easiest way to book a physio near you"):
            with self.subTest(one_liner):
                StartupProfile.objects.filter(organization=self.org).update(short_description=one_liner)
                first, second, third = self.titles()
                topic, run = self.card()["topic"]["id"], self.ordered(first)
                WrittenArticle.objects.create(organization=self.org, slug="a-summer-of-pots", title="What nobody tells you about summer",
                                              primary_keyword="summer pots", source_run_id=run.run_id)
                saved = Article.objects.create(organization=self.org, run=run, document=article(title="What nobody tells you about summer"))
                self.assertEqual(self.titles(), [second, third])
                refused = self.press({"topicId": topic})
                self.assertEqual((refused.status_code, refused.data["reason"], self.card_submissions), (400, "invalid_topic", []), refused.data)
                deletion.delete(saved)
                self.assertEqual(self.titles(), [first, second, third])

    def test_nor_is_one_whose_draft_came_from_a_run_that_stopped(self):
        """The older table has no row of such an article before it is published."""
        first, second, third = self.titles()
        run = self.ordered(first, status="failed")
        saved = Article.objects.create(organization=self.org, run=run, document=article(title="What nobody tells you about summer"))
        self.assertEqual(self.titles(), [second, third])
        deletion.delete(saved)
        self.assertEqual(self.titles(), [first, second, third])

    def test_a_topic_that_somebody_types_and_has_an_article_about_says_so(self):
        """"Describe the article you want" is no answer to somebody who just did."""
        mine = {"topicId": None, "customTopic": "Summer pots on a balcony"}
        WrittenArticle.objects.create(organization=self.org, slug="summer-pots", title=mine["customTopic"], primary_keyword="summer pots on a balcony")
        refused = self.press(mine)
        self.assertEqual((refused.status_code, refused.data["reason"], self.card_submissions), (400, "invalid_topic", []), refused.data)
        self.assertEqual(refused.data["articleError"]["failure"]["copy"], {"headline": "You have an article about this",
            "body": "Choose another topic, or describe a different idea.", "button": "Choose a topic"})

    def test_while_an_article_is_written_the_card_has_its_topic_and_the_others_to_change_to(self):
        first, second, third = self.titles()
        run = self.ordered(second, status="running")
        self.assertEqual((self.card()["available"], self.titles()), (False, [second, first, third]))
        for status, result, offered in (
                ("failed", {}, [first, third]),                    # It is tried again by itself.
                # There is no article: the topic that they wanted leads the card again, unless it was at fault.
                ("failed", {"article_terminal_refund": {"settlement_reason": "not_written"}}, [second, first, third]),
                ("failed", {"error_code": "INSUFFICIENT_SOURCE_SUPPORT", "article_terminal_refund": {"settlement_reason": "not_written"}},
                 [first, third, second]),
                ("cancelled", {"cancellation_reason": "owner_cancelled"}, [first, second, third])):
            with self.subTest(status=status, result=result):
                run.status, run.result = status, result
                run.save()
                self.assertEqual((self.card()["available"], self.titles()), (True, offered))

    def test_an_idea_of_their_own_is_not_forgotten_when_its_article_failed(self):
        titles, mine = self.titles(), "Summer pots that survive a balcony in February"
        run = self.ordered(mine, status="failed", article_terminal_refund={"settlement_reason": "not_written"})
        self.assertEqual(self.titles(), [mine, *titles[:2]])
        again = self.press()
        self.assertEqual(again.status_code, 201, again.data)
        self.assertEqual((self.card_submissions[-1]["custom_title"], self.card_submissions[-1].get("topic_candidate_id")), (mine, None))
        run.result["error_code"] = "invalid_prompt"
        run.save()
        self.assertNotIn(mine, self.titles())

    def test_audience_order_approved_then_draft_then_target_audience_then_inferred(self):
        facts = {"oneLiner": ONE_LINER, "targetAudience": None}
        self.assertEqual(cards.audience_for(self.org, self.config, facts)["status"], "inferred")
        self.assertEqual(cards.audience_for(self.org, self.config, facts)["description"], "physiotherapy clinics")
        target = cards.audience_for(self.org, self.config, {**facts, "targetAudience": "Clinic owners in towns"})
        self.assertEqual((target["status"], target["description"]), ("draft", "Clinic owners in towns"))
        draft = {"catalog_schema_version": 2, "id": "clinic-managers", "name": "Clinic managers",
                 "description": "Managers of busy physio clinics", "reader_task": "Fill the diary", "status": "draft",
                 "allow_no_offer": True, "version": 1, "approved_by": None, "approved_at": None}
        self.store(editorial_catalog={"version": 1, "audience_options": [draft], "cta_options": []})
        config = OrganizationContentConfig.objects.get(organization=self.org)
        chosen = cards.audience_for(self.org, config, facts)
        self.assertEqual((chosen["id"], chosen["status"]), ("clinic-managers", "draft"))

    def test_the_inferred_audience_without_for_reads_people_who_need(self):
        self.assertEqual(cards.infer_audience("Fast invoices"), "People who need fast invoices")
        self.assertEqual(cards.infer_audience("Rostering for aged care homes in regional towns."),
                         "aged care homes in regional towns")
        long_tail = "Software for " + " ".join(["clinic"] * 30)
        inferred = cards.infer_audience(long_tail)
        self.assertLessEqual(len(inferred), 80)
        self.assertFalse(inferred.endswith(" "))
        self.assertIsNone(cards.infer_audience(""))

    def test_an_invalid_org_with_a_description_always_has_an_audience_and_no_customer_ask(self):
        self.org.domain = f"banksia-{uuid4().hex[:6]}.invalid"
        self.org.save(update_fields=["domain"])
        card = self.card()
        self.assertEqual(card["audience"]["status"], "inferred")
        self.assertIsNone(card["callToAction"])
        journey = journeys.project_founder_journey(self.org, user=self.owner, company=self.company)
        self.assertNotEqual((journey["action"] or {}).get("id"), "describe_customer")

    def test_call_to_action_only_on_the_startups_own_https_domain(self):
        for url, expected in ((f"https://{self.org.domain}/book", True), (f"https://app.{self.org.domain}/start", True),
                              (f"http://{self.org.domain}/book", False), ("https://elsewhere.example/book", False),
                              (f"https://{self.org.domain}.evil.example/book", False)):
            with self.subTest(url=url):
                self.site_profile(primaryCallToAction={"label": "Book a demo", "url": url})
                cta = self.card()["callToAction"]
                self.assertEqual(cta, {"label": "Book a demo", "url": url} if expected else None)


class StartTests(CardFixture, TestCase):
    def assertStarted(self, response):
        self.assertEqual(response.status_code, 201, response.data)
        run = ContentFactoryRun.objects.get(organization=self.org, run_id=response.data["runId"])
        self.assertEqual(response.data["redirect"],
                         f"/my-startup/runs/{run.run_id}/writing?company_id={self.company.pk}")
        return run

    def test_one_press_starts_a_running_copy_ready_article(self):
        self.assertFalse(self.runs().exists())
        with self.assertLogs("content_factory.content_first_article", level="INFO") as logs:
            response = self.press({"profile": {"name": "Banksia Physio", "oneLiner": "Booking for physio clinics"},
                                   "client_request_id": "client-chosen"})
        run = self.assertStarted(response)
        # Profile edits saved first.
        self.company.refresh_from_db()
        self.assertEqual(self.company.name, "Banksia Physio")
        self.assertEqual(StartupProfile.objects.get(organization=self.org).short_description,
                         "Booking for physio clinics")
        # The press approved the audience and wrote the IF-08 receipt.
        catalog = self.strategy()["editorial_catalog"]
        [audience] = catalog["audience_options"]
        self.assertEqual(audience["status"], "approved")
        self.assertIn(audience["id"], catalog["approval_receipts"]["audience"])
        # The request id is derived server-side, never from the client.
        request = run.run_request
        self.assertEqual(request["client_request_id"], f"first-article:{self.company.pk}:1")
        self.assertEqual(request["delivery_mode"], "content_only")
        self.assertEqual((request["roo_points_billing_status"], request["roo_points_cost"]), ("entitled", 0))
        self.assertEqual(request["editorial_brief"]["audience_id"], audience["id"])
        self.assertEqual(request["editorial_brief"]["conversion_intent"], "none")
        self.assertEqual([row.idempotency_key.rsplit(":", 2)[-2:] for row in free_rows(self.org)], [["attempt", "1"]])
        self.assertEqual(ContentFactoryDispatchOutbox.objects.count(), 1)
        self.assertEqual(self.debits, [])
        self.admission.assert_called_once()
        self.assertEqual(len(self.card_submissions), 1)
        self.assertEqual(self.card_submissions[0]["client_request_id"], request["client_request_id"])
        self.assertEqual(self.card_submissions[0]["editorial_brief"], request["editorial_brief"])
        self.assertTrue(any(f"founder_first_article_started org={self.org.pk} run={run.run_id} attempt=1 free=True"
                            in line for line in logs.output))
        self.assertEqual(first_article.entitlement_state(self.org, self.owner)["status"], "in_progress")

    def test_replaying_the_same_attempt_starts_nothing(self):
        first = self.assertStarted(self.press())
        replay = self.call(journey_views.FirstArticleStartView, method="post",
                           data={"customTopic": "Something else", "expectedCostPoints": 0})
        self.assertEqual((replay.status_code, replay.data["runId"]), (200, first.run_id))
        self.assertEqual(self.runs().count(), 1)
        self.assertEqual(ContentFactoryDispatchOutbox.objects.count(), 1)
        self.assertEqual(free_rows(self.org).count(), 1)
        self.assertEqual(len(self.card_submissions), 1)

    def test_an_article_already_in_flight_that_is_not_ours_is_in_progress(self):
        running = ContentFactoryRun.objects.create(
            run_id=f"run-{uuid4().hex[:8]}", workflow="article_generation",
            domain=self.org.domain, organization=self.org, status="running",
            run_request={"client_request_id": "other", "delivery_mode": "content_only", "saved_article": True})
        card = self.card()
        self.assertFalse(card["available"])
        # "See progress" opens the article that is being written.
        self.assertEqual(card["firstArticle"]["runId"], running.run_id)
        response = self.press()
        self.assertEqual((response.status_code, response.data["reason"]), (409, "in_progress"))

    def test_empty_catalog_proposes_a_reader_and_owner_press_approves_no_offer(self):
        from .editorial_catalog import CATALOG_KEY
        self.store(**{CATALOG_KEY: {}})
        card = self.card()
        self.assertIsNone(card["callToAction"])
        proposed = card["audience"]["description"]
        self.assertTrue(proposed)
        self.assertFalse(self.strategy().get(CATALOG_KEY))
        run = self.assertStarted(self.press({"customTopic": "A founder's guide", "topicId": None,
            "audience": {"description": proposed}}))
        brief = run.run_request["editorial_brief"]
        self.assertEqual((brief["conversion_intent"], brief["offer_id"]), ("none", None))
        catalog = self.strategy()[CATALOG_KEY]
        self.assertEqual(catalog["cta_options"], [])
        self.assertEqual(catalog["audience_options"][0]["status"], "approved")
        self.assertTrue(catalog["approval_receipts"]["audience"])

    def test_with_an_on_domain_call_to_action_the_press_approves_the_audience_then_the_offer(self):
        url = f"https://{self.org.domain}/book"
        self.site_profile(primaryCallToAction={"label": "Book a demo", "url": url})
        run = self.assertStarted(self.press())
        catalog = review_payload(self.strategy())
        [audience] = catalog["audience_options"]
        [offer] = catalog["cta_options"]
        self.assertEqual((audience["status"], offer["status"]), ("approved", "approved"))
        self.assertEqual((offer["button_href"], offer["audience_ids"], offer["countries"]), (url, [audience["id"]], ["AU"]))
        brief = run.run_request["editorial_brief"]
        self.assertEqual((brief["conversion_intent"], brief["offer_id"], brief["audience_id"]),
                         ("offer", offer["id"], audience["id"]))

    def test_an_off_domain_or_plain_http_call_to_action_gives_no_offer(self):
        for url in ("https://elsewhere.example/book", f"http://{self.org.domain}/book"):
            with self.subTest(url=url):
                built = self.make_org()
                self.org, self.company, self.built = built.organization, built.company, built
                self.site_profile(primaryCallToAction={"label": "Book a demo", "url": url})
                run = self.assertStarted(self.press(built=built))
                self.assertEqual(run.run_request["editorial_brief"]["conversion_intent"], "none")
                self.assertEqual(review_payload(self.strategy())["cta_options"], [])

    def test_a_refused_offer_mutation_falls_back_and_the_press_still_starts(self):
        self.site_profile(primaryCallToAction={"label": "Book a demo", "url": f"https://{self.org.domain}/book"})
        from . import editorial_views
        real = editorial_views.mutate_catalog_response

        def refuse_offers(*args, **kwargs):
            body = args[1] if len(args) > 1 else kwargs.get("data")
            if any(item.get("kind") == "offer" for item in (body or {}).get("activate_entries") or []):
                return Response({"detail": "Refused."}, status=409)
            return real(*args, **kwargs)

        with patch.object(editorial_views, "mutate_catalog_response", side_effect=refuse_offers):
            run = self.assertStarted(self.press())
        self.assertEqual(run.run_request["editorial_brief"]["conversion_intent"], "none")
        catalog = review_payload(self.strategy())
        self.assertEqual(catalog["cta_options"], [])
        self.assertEqual(catalog["audience_options"][0]["status"], "approved")

    def test_a_description_topic_still_starts_after_research_lands(self):
        card = self.card()
        self.assertEqual(card["topic"]["source"], "description")
        self.pool.return_value = [
            {"id": f"cand-{index}", "title": f"Researched topic {index}", "volume": 100 - index,
             "opportunityScore": 5} for index in range(3)]
        self.assertEqual(self.card()["topic"]["source"], "research")
        response = self.call(journey_views.FirstArticleStartView, method="post",
                             data={"topicId": card["topic"]["id"], "expectedCostPoints": 0})
        run = self.assertStarted(response)
        self.assertEqual(run.run_request["custom_title"], card["topic"]["title"])

    def approve_first(self, description="Physiotherapy clinic owners in Australia"):
        from founder_tools.services import FounderCompanyContext
        from .editorial_first_audience import first_audience_response
        context = FounderCompanyContext(profile=self.company.profile, company=self.company, organization=self.org)
        current = review_payload(self.strategy())
        response = first_audience_response(context, self.owner.pk, {
            "description": description, "expected_editorial_catalog_version": current["editorial_catalog_version"]})
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["audience_id"]

    def test_an_edited_audience_after_one_was_approved_is_the_one_written_for(self):
        old = self.approve_first()
        run = self.assertStarted(self.press({"audience": {"id": None,
                                                          "description": "Dentists running small practices"}}))
        catalog = review_payload(self.strategy())
        brief = run.run_request["editorial_brief"]
        chosen = next(item for item in catalog["audience_options"] if item["id"] == brief["audience_id"])
        self.assertNotEqual(chosen["id"], old)
        self.assertEqual((chosen["description"], chosen["status"]), ("Dentists running small practices", "approved"))
        self.assertIn(chosen["id"], self.strategy()["editorial_catalog"]["approval_receipts"]["audience"])

    def test_an_unchanged_audience_description_reuses_the_approved_audience(self):
        old = self.approve_first()
        run = self.assertStarted(self.press({"audience": {"id": None,
                                                          "description": "physiotherapy clinic owners in australia"}}))
        self.assertEqual(run.run_request["editorial_brief"]["audience_id"], old)
        self.assertEqual(len(review_payload(self.strategy())["audience_options"]), 1)

    def test_an_audience_that_needs_a_next_step_and_has_none_still_gets_its_article(self):
        """One that the founder saved in the editor, without the tick that helpful advice is enough."""
        from founder_tools.services import FounderCompanyContext
        from .editorial_views import mutate_catalog_response
        chosen = self.approve_first()
        current = review_payload(self.strategy())
        [saved] = current["audience_options"]
        edited = {**saved, "allow_no_offer": False, "version": 2, "status": "draft", "approved_by": None, "approved_at": None}
        response = mutate_catalog_response({"pk": self.org.pk}, {
            "audience_options": [edited], "expected_editorial_catalog_version": current["editorial_catalog_version"],
            "activate_entries": [{"kind": "audience", "id": chosen, "version": 2}]}, owner_user_id=self.owner.pk,
            owner_context=FounderCompanyContext(profile=self.company.profile, company=self.company, organization=self.org))
        self.assertEqual(response.status_code, 200, response.data)
        run = self.assertStarted(self.press())
        brief = run.run_request["editorial_brief"]
        self.assertEqual((brief["audience_id"], brief["audience_version"], brief["conversion_intent"]), (chosen, 3, "none"))
        [now] = review_payload(self.strategy())["audience_options"]
        self.assertEqual((now["status"], now["allow_no_offer"], now["description"]), ("approved", True, saved["description"]))

    def test_paid_presses_share_a_server_side_id_until_one_reaches_the_outbox(self):
        seen = []

        def spy(**kwargs):
            seen.append(kwargs["data"]["client_request_id"])
            return Response({"runId": "run-x", "status": "queued"}, status=202)

        with override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=False), \
                patch.object(views, "start_article_generation", side_effect=spy):
            self.press({"expectedCostPoints": 12})
            # A second press racing the first (nothing committed yet) gets the same id,
            # so it collides on the charge idempotency key and the dispatch row.
            self.press({"expectedCostPoints": 12})
            ContentFactoryDispatchOutbox.objects.create(client_request_id=seen[0], organization=self.org, payload={})
            self.press({"expectedCostPoints": 12})
        prefix = f"first-article:{self.company.pk}:paid:"
        self.assertEqual(seen, [f"{prefix}1", f"{prefix}1", f"{prefix}2"])

    def test_a_second_press_while_one_is_in_flight_is_refused_and_starts_nothing(self):
        with cards.press_lock(self.org), patch.object(views, "start_article_generation") as start:
            response = self.press()
        self.assertEqual((response.status_code, response.data["reason"]), (409, "in_progress"))
        start.assert_not_called()
        self.assertFalse(self.runs().exists())
        # The lock is released after a press, so the next one starts.
        self.assertStarted(self.press())

    def test_existing_posts_are_named_in_the_brief(self):
        self.site_profile(existingPosts=[{"url": f"https://{self.org.domain}/blog/a", "title": "Physio pricing"}])
        run = self.assertStarted(self.press())
        self.assertIn("Does not repeat these existing posts: Physio pricing",
                      run.run_request["editorial_brief"]["acceptance_criteria"])

    def test_a_custom_topic_starts_too(self):
        run = self.assertStarted(self.press({"topicId": None, "customTopic": "Why physio clinics lose bookings"}))
        self.assertIn("Why physio clinics lose bookings", run.run_request["topic"])

    def test_bad_topic_or_audience_is_a_400_and_starts_nothing(self):
        cases = (({"topicId": "missing"}, "invalid_topic"),
                 ({"topicId": None, "customTopic": "ab"}, "invalid_topic"),
                 ({"customTopic": "Both topic kinds at once"}, "invalid_topic"),
                 ({"audience": {"description": "x"}}, "invalid_audience"),
                 ({"audience": {"id": "not-in-catalogue"}}, "invalid_audience"))
        for data, reason in cases:
            with self.subTest(data=data):
                response = self.press(data)
                self.assertEqual((response.status_code, response.data["reason"]), (400, reason))
                self.assertEqual(set(response.data), {"detail", "reason", "articleError"})
                from .founder_article_errors import article_error_envelope
                self.assertEqual(response.data["articleError"], article_error_envelope({"reason": reason}))
        self.assertFalse(self.runs().exists())
        self.assertFalse(free_rows(self.org).exists())

    def test_daily_cap_is_a_409(self):
        other = make_new_journey_org()
        first_article._write(organization_id=other.organization.pk, suffix="attempt:1", user=other.owner,
                             reference_id="other")
        with override_settings(ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP=1):
            response = self.press()
        self.assertEqual((response.status_code, response.data["reason"]), (409, "daily_cap"))
        self.assertFalse(self.runs().exists())

    def test_the_charge_paths_402_and_quote_changed_bodies_pass_through(self):
        quote = Response({"code": "roo_points_quote_changed", "detail": "The price changed.", "costPoints": 12},
                         status=409)
        short = Response({"code": "INSUFFICIENT_ROO_POINTS", "requiredPoints": 12, "currentBalance": 0}, status=402)
        for upstream in (quote, short):
            with self.subTest(status=upstream.status_code), \
                    patch.object(views, "start_article_generation", return_value=upstream):
                response = self.press()
                from .founder_article_errors import article_error_envelope
                self.assertEqual((response.status_code, response.data), (upstream.status_code,
                    {**upstream.data, "articleError": article_error_envelope(upstream.data)}))

    def test_a_non_owner_is_refused(self):
        with patch("community_chat.my_startup_views.user_may_use_organization", return_value=True), \
                patch("founder_tools.services.organization_owner_user_id", return_value=self.owner.pk + 1000):
            response = self.call(journey_views.FirstArticleStartView, method="post",
                                 data={"customTopic": "A topic", "expectedCostPoints": 0})
        self.assertEqual((response.status_code, response.data["reason"]), (403, "owner_only"))
        self.assertFalse(self.runs().exists())


class ConnectedWebsiteGateTests(CardFixture, TestCase):
    """GitHub-first onboarding: no first article until the website is connected."""

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=True))

    def connected(self, value):
        return patch("content_factory.founder_journey_cohort.has_connected_website", return_value=value)

    def test_without_a_connected_website_the_press_is_refused_and_starts_nothing(self):
        with self.connected(False):
            response = self.press()
        self.assertEqual((response.status_code, response.data["reason"]), (409, "website_not_connected"))
        self.assertIn("GitHub", response.data["detail"])
        self.assertFalse(self.runs().exists())
        self.assertFalse(free_rows(self.org).exists())

    def test_once_the_website_is_connected_the_press_starts(self):
        with self.connected(True):
            response = self.press()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(self.runs().exists())

    def test_the_journey_asks_for_the_website_before_the_first_article(self):
        with self.connected(False):
            journey = journeys.project_founder_journey(self.org, user=self.owner, company=self.company)
        self.assertEqual((journey["stage"], journey["headline"]), ("website", "Connect your website on GitHub"))
        self.assertEqual(journey["next"]["kind"], "add_website")
        self.assertIn("first article is on us", journey["body"])
        website = next(step for step in journey["steps"] if step["id"] == "website")
        self.assertNotEqual(website["state"], "done")
        with self.connected(True):
            journey = journeys.project_founder_journey(self.org, user=self.owner, company=self.company)
        self.assertEqual(journey["stage"], "first_article")

    def test_with_the_gate_off_nothing_changes(self):
        with override_settings(ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=False), self.connected(False):
            journey = journeys.project_founder_journey(self.org, user=self.owner, company=self.company)
            response = self.press()
        self.assertEqual(journey["stage"], "first_article")
        self.assertEqual(response.status_code, 201, response.data)


@override_settings(ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=True, ARTICLES_REQUIRE_CONNECTED_WEBSITE=True)
class CombinedWebsiteGateTests(SimpleTestCase):
    """A website from before the adapter must pass the same writing check for first and later articles."""

    def setUp(self):
        from organizations.models import Organization
        from .website_models import WebsiteConnection

        self.org = Organization(pk=31)
        self.connection = WebsiteConnection(organization=self.org, state=WebsiteConnection.State.CONNECTED)
        self.config = OrganizationContentConfig(organization=self.org, website_connection=self.connection)
        self.enterContext(patch.object(cards, "_config", return_value=self.config))
        self.enterContext(patch.object(cards.cohorts, "has_connected_website", return_value=False))
        self.enterContext(patch("founder_articles.website.connection_of", side_effect=lambda org: self.config.website_connection))
        self.on_new_path = self.enterContext(patch("website_adapter.on_new_path", return_value=False))
        self.enterContext(patch("website_adapter.shown_home.standing", return_value=({"state": "not_connected", "words": ""}, None)))
        self.leaving = self.enterContext(patch("website_adapter.is_leaving", return_value=False))

    def test_connected_older_site_can_write_without_claiming_a_built_preview(self):
        from founder_articles import website

        self.assertIsNone(cards.website_first(self.config))
        self.assertTrue(cards.website_gate_open(self.org))
        cards.require_connected_website(self.org)
        self.assertFalse(website.connected(self.org))

    def test_a_new_site_still_counts_while_it_is_being_prepared(self):
        self.on_new_path.return_value = True
        cards.require_connected_website(self.org)

    @override_settings(ARTICLES_REQUIRE_CONNECTED_WEBSITE=False)
    def test_first_only_policy_keeps_its_existing_setup_step(self):
        self.assertFalse(cards.website_gate_open(self.org))
        with self.assertRaises(cards.FirstArticleRefusal):
            cards.require_connected_website(self.org)

    def test_stale_or_unrelated_connections_are_not_admitted(self):
        for state in ("disconnected", "revoked", "paused"):
            with self.subTest(state=state):
                self.connection.state = state
                with self.assertRaises(cards.FirstArticleRefusal):
                    cards.require_connected_website(self.org)
        self.connection.state = "connected"
        self.connection.organization_id = self.org.pk + 1
        with self.assertRaises(cards.FirstArticleRefusal):
            cards.require_connected_website(self.org)
        self.config.website_connection = None
        with self.assertRaises(cards.FirstArticleRefusal):
            cards.require_connected_website(self.org)

    def test_a_pending_disconnect_still_blocks_writing(self):
        self.leaving.return_value = True
        self.assertFalse(cards.website_gate_open(self.org))
        with self.assertRaises(cards.FirstArticleRefusal):
            cards.require_connected_website(self.org)


class EveryArticleNeedsAWebsiteTests(CardFixture, TestCase):
    """The same rule once it is on for every article: ARTICLES_REQUIRE_CONNECTED_WEBSITE."""

    def test_a_first_article_hears_what_comes_first_and_takes_nothing(self):
        with override_settings(ARTICLES_REQUIRE_CONNECTED_WEBSITE=True):
            response = self.press()
            self.assertEqual((response.status_code, response.data["reason"], response.data["detail"]),
                             (409, "website_not_connected", "Connect your website first, so that your article has a place to go."))
            self.assertFalse(self.runs().exists() or free_rows(self.org).exists())
            with patch("founder_articles.website.before_writing", return_value=None):
                self.assertEqual(self.press().status_code, 201)


class EmailNormalisationTests(CardFixture, TestCase):
    """One free article per person: plus tags and Gmail dots do not make a new account."""

    def two_accounts(self, first, second):
        a = self.make_org(email=first)
        b = self.make_org(email=second)
        self.assertStarted_for(a)
        return first_article.entitlement_state(b.organization, b.owner)

    def assertStarted_for(self, built):
        response = self.press(built=built)
        self.assertEqual(response.status_code, 201, response.data)

    def test_plus_tags_share_one_entitlement(self):
        self.assertEqual(self.two_accounts(f"jo+a@{uuid4().hex[:6]}.example", "x@x.example")["status"], "available")
        domain = f"{uuid4().hex[:6]}.example"
        self.assertEqual(self.two_accounts(f"jo+a@{domain}", f"jo+b@{domain}")["limit"], "account")

    def test_gmail_dots_and_googlemail_share_one_entitlement(self):
        self.assertEqual(self.two_accounts("j.o@gmail.com", "jo@googlemail.com")["limit"], "account")

    def test_the_normalised_email(self):
        self.assertEqual(first_article.normalised_email(" J.O+news@GoogleMail.com "), "jo@gmail.com")
        self.assertEqual(first_article.normalised_email("j.o+x@example.com"), "j.o@example.com")
        self.assertEqual(first_article.normalised_email("+x@example.com"), "")
        self.assertEqual(first_article.normalised_email("not-an-email"), "")

    def test_accounts_sharing_a_normalised_email_queue_behind_one_lock(self):
        from unittest.mock import MagicMock
        domain = f"{uuid4().hex[:6]}.example"
        built = self.make_org(email=f"jo+a@{domain}")
        fake = MagicMock(vendor="postgresql")
        cursor = fake.cursor.return_value.__enter__.return_value
        with patch.object(first_article, "connection", fake):
            first_article._lock_normalised_email(built.organization.pk, built.owner)
        cursor.execute.assert_called_once_with("SELECT pg_advisory_xact_lock(%s)",
                                               [first_article._email_lock_key(f"jo@{domain}")])
        cursor.execute.reset_mock()
        with patch.object(first_article, "connection", fake), override_settings(MY_STARTUP_NO_WEBSITE_ARTICLES_ENABLED=False):
            first_article._lock_normalised_email(built.organization.pk, built.owner)
        cursor.execute.assert_not_called()

    def test_with_the_flag_off_todays_exact_match_applies(self):
        domain = f"{uuid4().hex[:6]}.example"
        a = self.make_org(email=f"jo+a@{domain}")
        b = self.make_org(email=f"jo+b@{domain}")
        self.assertStarted_for(a)
        with override_settings(MY_STARTUP_NO_WEBSITE_ARTICLES_ENABLED=False):
            self.assertEqual(first_article.entitlement_state(b.organization, b.owner)["status"], "available")
        self.assertEqual(first_article.entitlement_state(b.organization, b.owner)["limit"], "account")


class SwitchTopicTests(CardFixture, TestCase):
    def slow_free_run(self):
        response = self.press()
        self.assertEqual(response.status_code, 201, response.data)
        run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        ContentFactoryRun.objects.filter(pk=run.pk).update(
            status="running", created_at=run.created_at - timedelta(minutes=40))
        run.refresh_from_db()
        return run

    def remote_stop(self, run_id, action, payload, workflow):
        run = ContentFactoryRun.objects.get(run_id=run_id)
        self.stops.append((run_id, action, payload))
        from .website_failure_contract import canonical_bytes
        receipt = {"version": 1, "purpose": "article_cancellation", "run_id": run.run_id, "goal_id": None,
                   "scope": {"github_repo": None, "client_request_id": run.run_request["client_request_id"]},
                   "generation": 0, "state_version": 5, "outcome": "no_article_effect", "cancelled": True,
                   "delivered_value": False, "watermark": {"operation_id": None, "attempt": None, "cancelled": True}}
        receipt["receipt_id"] = sha256(canonical_bytes(receipt)).hexdigest()
        return {"status": "cancelled", "article_cancellation_v1": receipt}

    def switch(self, run, data=None):
        body = {"runId": run.run_id, "customTopic": "A different angle on clinic bookings"}
        body.update(data or {})
        return self.call(journey_views.FirstArticleSwitchTopicView, method="post", data=body)

    def setUp(self):
        super().setUp()
        self.stops = []
        self.enterContext(patch.object(views, "_call_content_factory_run_action", side_effect=self.remote_stop))

    def test_not_available_while_the_run_is_not_slow(self):
        response = self.press()
        run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="running")
        refused = self.switch(run)
        from .founder_article_errors import article_error_envelope
        original = {"detail": "You can't switch topics right now.", "reason": "not_available"}
        self.assertEqual((refused.status_code, refused.data),
            (409, {**original, "articleError": article_error_envelope(original)}))
        self.assertEqual(self.stops, [])

    def test_an_article_that_is_being_written_isn_t_stopped_for_one_that_can_t_start(self):
        run = self.slow_free_run()
        with override_settings(ARTICLES_REQUIRE_CONNECTED_WEBSITE=True):
            refused = self.switch(run)
        self.assertEqual((refused.status_code, refused.data["reason"], self.stops), (409, "website_not_connected", []))

    def test_unknown_stop_does_not_give_back_the_original_grant(self):
        run = self.slow_free_run()
        with patch.object(views, "_call_content_factory_run_action", return_value={"status": "cancelled"}):
            self.assertEqual(self.switch(run).status_code, 409)
        self.assertUntouched(run)

    def test_matching_topic_never_sends_a_stop(self):
        run = self.slow_free_run()
        same = run.run_request["topic"].upper() + "!"
        self.assertEqual(self.switch(run, {"customTopic": same}).status_code, 409)
        self.assertUntouched(run)

    def test_delivery_during_remote_cancel_wins_over_a_stale_stop(self):
        run = self.slow_free_run()

        def delivered(**kwargs):
            ContentFactoryRun.objects.filter(pk=run.pk).update(status="completed")
            return self.remote_stop(**kwargs)

        with patch.object(views, "_call_content_factory_run_action", side_effect=delivered):
            self.assertEqual(self.switch(run).status_code, 409)
        run.refresh_from_db()
        self.assertEqual(run.status, "completed")
        self.assertFalse(free_rows(self.org).filter(idempotency_key__endswith=":released").exists())
        self.assertEqual(self.runs().count(), 1)

    def test_a_slow_free_run_is_superseded_and_attempt_two_starts_free(self):
        run = self.slow_free_run()
        journey = journeys.project_founder_journey(self.org, user=self.owner, company=self.company)
        self.assertTrue(journey["switchTopicAvailable"])
        response = self.switch(run)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.stops[0][1], "cancel")
        self.assertEqual((self.stops[0][2]["cancellation_reason"], self.stops[0][2]["cancelled_by"]),
                         ("superseded", "system"))
        run.refresh_from_db()
        self.assertEqual((run.status, run.result["cancellation_reason"], run.result["cancelled_by"]),
                         ("cancelled", "superseded", "system"))
        second = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        self.assertEqual(second.run_request["client_request_id"], f"first-article:{self.company.pk}:2")
        self.assertEqual(second.run_request["roo_points_billing_status"], "entitled")
        self.assertEqual(self.debits, [])
        # Not an incident: no run_terminal founder alert for the superseded run.
        self.assertNotIn("run_terminal", alerts.run_alert_reasons(run, now=timezone.now()))
        # The journey skips the superseded run and follows attempt 2.
        journey = journeys.project_founder_journey(self.org, user=self.owner, company=self.company)
        self.assertEqual(journey["runId"], second.run_id)

    def assertUntouched(self, run):
        run.refresh_from_db()
        self.assertEqual(run.status, "running")
        self.assertNotIn("cancellation_reason", run.result or {})
        self.assertEqual(self.stops, [])
        self.assertEqual(first_article.entitlement_state(self.org, self.owner)["status"], "in_progress")
        self.assertEqual(self.runs().count(), 1)

    def test_under_the_daily_cap_the_switch_is_refused_before_anything_stops(self):
        run = self.slow_free_run()
        with override_settings(ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP=1):
            journey = journeys.project_founder_journey(self.org, user=self.owner, company=self.company)
            self.assertFalse(journey["switchTopicAvailable"])
            response = self.switch(run)
        self.assertEqual((response.status_code, response.data["reason"]), (409, "not_available"))
        self.assertUntouched(run)

    def test_a_refused_topic_leaves_the_running_article_alone(self):
        run = self.slow_free_run()
        response = self.switch(run, {"customTopic": None, "topicId": "missing"})
        self.assertEqual((response.status_code, response.data["reason"]), (400, "invalid_topic"))
        self.assertUntouched(run)

    def test_a_refused_audience_leaves_the_running_article_alone(self):
        run = self.slow_free_run()
        with patch.object(cards, "_approve", side_effect=cards.FirstArticleRefusal(
                400, cards.DETAIL_INVALID_AUDIENCE, "invalid_audience")):
            response = self.switch(run)
        self.assertEqual((response.status_code, response.data["reason"]), (400, "invalid_audience"))
        self.assertUntouched(run)

    def test_a_draft_delivered_as_the_switch_lands_is_never_hidden(self):
        run = self.slow_free_run()
        real = self.remote_stop

        def delivered(run_id, action, payload, workflow):
            body = real(run_id, action, payload, workflow)
            from .website_failure_contract import canonical_bytes
            receipt = {key: value for key, value in body["article_cancellation_v1"].items() if key != "receipt_id"}
            receipt.update(delivered_value=True)
            receipt["receipt_id"] = sha256(canonical_bytes(receipt)).hexdigest()
            return {**body, "article_cancellation_v1": receipt}

        with patch.object(views, "_call_content_factory_run_action", side_effect=delivered):
            response = self.switch(run)
        self.assertEqual((response.status_code, response.data["reason"]), (409, "not_available"))
        run.refresh_from_db()
        self.assertNotEqual(run.result.get("cancellation_reason"), "superseded")
        self.assertFalse(journeys.is_hidden_run(run))
        self.assertFalse(free_rows(self.org).filter(idempotency_key__endswith=":released").exists())
        self.assertEqual(self.runs().count(), 1)

    def test_a_third_attempt_is_refused(self):
        run = self.slow_free_run()
        response = self.switch(run)
        self.assertEqual(response.status_code, 201, response.data)
        second = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        ContentFactoryRun.objects.filter(pk=second.pk).update(
            status="running", created_at=second.created_at - timedelta(minutes=40))
        second.refresh_from_db()
        journey = journeys.project_founder_journey(self.org, user=self.owner, company=self.company)
        self.assertFalse(journey["switchTopicAvailable"])
        refused = self.switch(second)
        self.assertEqual((refused.status_code, refused.data["reason"]), (409, "not_available"))
        self.assertEqual(len(self.stops), 1)

    def test_a_superseded_stop_outside_the_card_still_alerts(self):
        run = ContentFactoryRun.objects.create(
            run_id=f"run-{uuid4().hex[:8]}", workflow="article_generation", domain=self.org.domain,
            organization=self.org, status="cancelled", run_request={"client_request_id": "website-reconcile", "saved_article": True},
            result={"cancellation_reason": "superseded", "cancelled_by": "system"})
        self.assertIn("run_terminal", alerts.run_alert_reasons(run, now=run.created_at))
        with override_settings(ARTICLES_FIRST_ARTICLE_CARD_ENABLED=False):
            run.run_request = {"client_request_id": f"first-article:{self.company.pk}:1", "saved_article": True}
            self.assertIn("run_terminal", alerts.run_alert_reasons(run, now=run.created_at))


class FlagAndOlderStartupTests(CardFixture, TestCase):
    """G4: every first-article endpoint is 404 with its flag off, and answers a startup from before as any other."""

    def endpoints(self, built):
        return [self.call(journey_views.FirstArticleCardView, built=built),
                self.call(journey_views.FirstArticleStartView, method="post", built=built,
                          data={"customTopic": "A topic", "expectedCostPoints": 0}),
                self.call(journey_views.FirstArticleSwitchTopicView, method="post", built=built,
                          data={"runId": "run-x", "customTopic": "A topic"})]

    def test_a_startup_from_before_gets_the_card(self):
        for name in NAMED_LEGACY_ORGS:
            with self.subTest(name=name):
                response = self.call(journey_views.FirstArticleCardView, built=make_named_legacy_org(name))
                self.assertEqual(response.status_code, 200, response.data)
                # It has written articles before, so its next one costs points.
                first = response.data["firstArticle"]
                self.assertEqual((first["status"], first["limit"], first["free"]), ("unavailable", "established", False))

    def test_flag_off_is_404(self):
        with override_settings(ARTICLES_FIRST_ARTICLE_CARD_ENABLED=False):
            statuses = [response.status_code for response in self.endpoints(self.built)]
        self.assertEqual(statuses, [404, 404, 404])
        self.assertFalse(self.runs().exists())

    def test_routes_resolve_with_and_without_a_slash(self):
        from django.urls import resolve
        for path, view in (("first-article", journey_views.FirstArticleCardView),
                           ("first-article/start", journey_views.FirstArticleStartView),
                           ("first-article/switch-topic", journey_views.FirstArticleSwitchTopicView)):
            for suffix in ("", "/"):
                self.assertIs(resolve(f"/api/v1/my-startup/{path}{suffix}").func.view_class, view)

    def test_the_card_body_carries_no_registry_key(self):
        scanned = {"code", "error_code", "errorCode", "blocking_code", "reasonCode", "reason_code"}

        def keys(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    yield key
                    yield from keys(item)
            elif isinstance(value, list):
                for item in value:
                    yield from keys(item)
        self.assertFalse(scanned & set(keys(self.card())))

    def test_new_strings_have_no_dashes(self):
        for name in dir(cards):
            if name.startswith(("DETAIL_", "FREE_LABEL", "PAID_LABEL")):
                text = getattr(cards, name)
                self.assertNotIn("—", text)
                self.assertNotIn("–", text)
