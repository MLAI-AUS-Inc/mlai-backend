"""Who can have an article written, and for whom: from the press to the writer's own question.

Two kinds of team exist. In a shared startup everybody has the same rights, whoever made it. In an older one the
founder who made it invites people, and says who may spend the startup's points.
"""
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from itertools import count
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

import requests
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from content_factory import editorial_views, first_article_entitlement as first_article, vibe_marketing_views as views
from content_factory.billing import get_content_factory_article_cost_points
from content_factory.dispatch_models import ContentFactoryDispatchOutbox
from content_factory.dispatch_outbox import process_dispatch_outbox
from content_factory.editorial_catalog import CATALOG_KEY, review_payload
from content_factory.founder_article_errors import GENERIC_COPY
from content_factory.models import WrittenArticle
from content_factory.portable_drafts import explicit_portable_request
from content_factory.self_heal_testing import ALL_FLAGS_ON
from content_factory.service_views import ContentFactoryOrgConfigView
from core.models import User
from founder_articles import runs
from founder_articles.tests.test_runs import _OnNewPath
from founder_tools import membership, startup_team
from founder_tools.models import StartupMembership
from founder_tools.services import FounderCompanyContext
from integrations import http_client
from integrations.services.article_generation import quote_content_factory_article
from roo.models import Ledger
from roo.services import PointsService
from workflow_runs.models import ContentFactoryRun

GROUPS = {"a startup from before": False, "a new founder": True}


@override_settings(**ALL_FLAGS_ON, ARTICLES_FREE_FIRST_ARTICLE_ENABLED=False, CONTENT_FACTORY_URL="https://writer.invalid",
                   CONTENT_FACTORY_API_KEY="a-key", ROO_API_KEY="a-key", INTERNAL_API_KEY="a-key")
class _Pressed(_OnNewPath):
    def setUp(self):
        super().setUp()
        self.replace(requests.sessions.Session, "request", side_effect=requests.ConnectionError("Nothing outside is reached."))
        self.sent, self.answer, self.streets = [], 202, count(1)
        self.replace(http_client, "post", side_effect=self.writer)
        self.guest = User.objects.create_user(email=f"{uuid4().hex}@guest.example", first_name="Guest", email_verified_at=timezone.now())
        self.price = get_content_factory_article_cost_points(self.organization.domain, user=self.guest)

    def writer(self, address, *, json, **_):
        self.sent.append(json)
        answer = requests.Response()
        answer.status_code = self.answer
        answer._content = b'{"run_id": "%s", "status": "queued"}' % json["client_request_id"].encode() if answer.status_code == 202 else b"{}"
        answer._content_consumed = True
        return answer

    def points(self, user, number=50):
        PointsService.credit_purchased_topup(user=user, delta=number, description="Points for a test", idempotency_key=uuid4().hex)

    def shared(self):
        membership.activate_new_company(self.company, self.user)
        self.company.refresh_from_db()
        membership.admit(self.company, self.guest, source="invite_link")
        self.points(self.guest)

    def invited(self, *, spends=True):
        self.made.config.refresh_from_db()
        roster = {"version": 1, "owner_user_id": self.user.pk, "frozen": False, "requests": [], "invite": None, "history": [],
                  "company": {"id": str(self.company.pk), "name": self.company.name, "domain": self.organization.domain}, "members": [
            {"memberId": uuid4().hex, "user_id": self.guest.pk, "state": "active", "rights": {"billing": spends, "publish": False}}]}
        self.made.config.pillar_strategy = {**self.made.config.pillar_strategy, startup_team.KEY: roster}
        self.made.config.save(update_fields=["pillar_strategy"])
        self.organization.billing_user = self.user
        self.organization.save(update_fields=["billing_user"])
        self.points(self.user)

    def press(self, user=None, **data):
        self.client_.force_authenticate(user or self.guest)
        # Nobody orders an article twice while it is being written.
        return self.post("vibe-marketing/article", {"customTitle": f"How to pick a tree for {next(self.streets)} Banksia Street",
                                                    "expectedCostPoints": self.price, "costConfirmed": True,
                                                    "client_request_id": f"press-{uuid4().hex}", **data})

    @contextmanager
    def group(self, name):
        with self.subTest(name), override_settings(MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED=GROUPS[name]):
            yield


class TeamArticleTests(_Pressed):
    def writer_asks(self, request):
        """What the writer asks before its first step, with what it was sent."""
        self.assertTrue(explicit_portable_request(request))
        asked = APIRequestFactory().get("/", {"article_admission": "1", "domain": request["domain"], "delivery_mode": "content_only",
                                              "requested_by_slack_user_id": request["slack_user_id"], "delivery_mode_confirmed": "true"},
                                        HTTP_X_API_KEY="a-key")
        return ContentFactoryOrgConfigView.as_view()(asked)

    def written(self, **data):
        answer = self.press(**data)
        self.assertEqual(answer.status_code, 202, answer.data)
        request = self.sent[-1]
        self.assertEqual((request["roo_points_requested_by_user_id"], request[runs.MARK]), (self.guest.pk, True))
        may = self.writer_asks(request)
        self.assertEqual(may.status_code, 200, may.data)
        self.assertIs(may.data["articleCapabilities"]["canGeneratePortableDraft"], True)
        return request

    def costs(self):
        """What an article costs the founder. The apps take it from two answers."""
        self.client_.force_authenticate(self.user)
        page, billing = (self.client_.get(f"/api/v1/my-startup/vibe-marketing/{path}/", {"companyId": str(self.company.pk)})
                         for path in ("bootstrap", "company-billing"))
        [price] = {page.data["articleCapabilities"]["prices"]["article"], billing.data["companyBilling"]["articlePoints"]}
        return price

    def written_later(self):
        """The writer couldn't take it at once. It gets there with the next minute's work, when nobody is signed in."""
        self.answer = 503
        self.assertEqual(self.press().status_code, 202)
        number, self.answer = len(self.sent), 202
        process_dispatch_outbox(now=timezone.now() + timedelta(hours=1))
        self.assertEqual(len(self.sent), number + 1)
        self.assertEqual(ContentFactoryDispatchOutbox.objects.latest("created_at").state, "delivered")

    def test_everybody_in_a_shared_startup_writes_whoever_made_it(self):
        self.shared()
        for name in GROUPS:
            with self.group(name):
                self.assertEqual(self.written()["roo_points_billing_user_id"], self.guest.pk)
                self.assertEqual(quote_content_factory_article(actor_id=f"mlai_user:{self.guest.pk}", domain=self.organization.domain), self.price)
                self.written_later()
        last = self.sent[-1]
        StartupMembership.objects.filter(user=self.guest).update(removed_at=timezone.now())
        self.assertEqual(self.writer_asks(last).status_code, 403, "who left the startup has nothing written for it any more")
        self.assertEqual(self.press().status_code, 404)

    def test_the_apps_hear_that_a_startup_of_the_team_is_on_the_new_way(self):
        """The apps choose the page of an article by this list. Without the startup in it they sent a member of the team
        back and forth between two pages."""
        own = {str(self.company.pk): "new_journey"}
        self.client_.force_authenticate(self.guest)
        profile = lambda: self.client_.get("/api/v1/my-startup/founder-tools/profile/").data["founderJourney"]
        with self.group("a new founder"):
            self.assertEqual(profile()["companies"], {}, "not on the team yet")
            self.invited(spends=False)
            self.assertEqual((profile()["companies"], profile()["contractVersion"]), (own, 2))
            self.shared()
            self.assertEqual((profile()["companies"], profile()["contractVersion"]), (own, 2))
            StartupMembership.objects.filter(user=self.guest).update(removed_at=timezone.now())
            self.assertEqual(profile()["companies"], {})

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_the_free_first_article_of_a_shared_startup_is_for_whoever_presses(self):
        self.shared()
        self.assertEqual(self.written(expectedCostPoints=0)["roo_points_billing_status"], "entitled")

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_the_first_article_is_free_whatever_price_an_app_had_confirmed(self):
        """The phone app shows the full price of an idea and sends it. The article was neither paid nor the free one then,
        and ended a minute later."""
        for name in GROUPS:
            with self.group(name):
                self.assertEqual(self.costs(), 0)
                answer = self.press(self.user)
                self.assertEqual(answer.status_code, 202, answer.data)
                sent = self.sent[-1]
                self.assertEqual((sent["roo_points_billing_status"], sent["roo_points_billing_user_id"]), ("entitled", self.user.pk))
                self.assertEqual(first_article.entitlement_state(self.organization, self.user)["status"], "in_progress")
                self.assertEqual(self.costs(), self.price, "the next one has its price")
                self.assertEqual(self.press(self.user).status_code, 402)
                first_article.release_entitlement_for_request(organization=self.organization, request=sent, reason="It stopped.")
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_a_free_article_that_went_elsewhere_is_never_started_without_a_payment(self):
        self.points(self.user)
        for name in GROUPS:
            with self.group(name), mock.patch.object(first_article, "reserve_entitlement", return_value=None):
                for price in (0, self.price):
                    refused = self.press(self.user, expectedCostPoints=price)
                    self.assertEqual((refused.status_code, refused.data["code"], refused.data["costPoints"]), (409, "roo_points_quote_changed", self.price))
        self.assertEqual((self.sent, ContentFactoryDispatchOutbox.objects.count()), ([], 0))

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def not_for_who_was_invited(self, name):
        self.invited()
        with self.group(name):
            self.assertIs(first_article.entitlement_state(self.organization, self.guest)["free"], False)
            self.assertEqual(self.costs(), 0)
            self.assertEqual(self.written()["roo_points_billing_status"], "charged")
            self.assertEqual(self.sent[-1]["roo_points_billing_user_id"], self.user.pk)
            self.assertEqual(self.costs(), self.price, "a startup that has paid for an article is no new one")

    def test_the_free_first_article_of_a_startup_from_before_is_not_for_who_was_invited(self):
        self.not_for_who_was_invited("a startup from before")

    def test_the_free_first_article_of_a_new_founder_is_not_for_who_was_invited(self):
        self.not_for_who_was_invited("a new founder")

    def test_someone_who_was_invited_to_an_older_startup_writes_from_its_points(self):
        self.invited()
        for name in GROUPS:
            with self.group(name):
                self.assertEqual(self.written()["roo_points_billing_user_id"], self.user.pk)
                self.written_later()
        self.assertEqual(set(Ledger.objects.filter(kind="SPEND").values_list("user_id", flat=True)), {self.user.pk})
        self.invited(spends=False)
        for name in GROUPS:
            with self.group(name):
                refused = self.press()
                self.assertEqual(refused.status_code, 403, "only who may spend the startup's points starts an article")
        self.assertIn("The founder can let you use them", refused.data["articleError"]["failure"]["copy"]["body"])
        self.assertEqual(self.writer_asks(self.sent[-1]).status_code, 200, "what was paid for is still written")
        self.made.config.refresh_from_db()
        self.made.config.pillar_strategy[startup_team.KEY]["members"] = []
        self.made.config.save(update_fields=["pillar_strategy"])
        self.assertEqual(self.writer_asks(self.sent[-1]).status_code, 403)


class DescribedCustomerTests(_Pressed):
    """A press can say in one sentence whom the article is for. It is one request: a founder who leaves right after it
    has the article too, not only a customer."""
    def setUp(self):
        super().setUp()
        self.points(self.user, 500)

    def customers(self):
        self.made.config.refresh_from_db()
        found = (self.made.config.pillar_strategy or {}).get(CATALOG_KEY, {}).get("audience_options", [])
        return [(each["description"], each["status"]) for each in found]

    def press(self, sentence, user=None, **data):
        return super().press(user or self.user, firstAudience={"description": sentence}, **data)

    def written_for(self):
        """The customer whom the writer was told to write for."""
        self.made.config.refresh_from_db()
        brief = self.sent[-1]["editorial_brief"]
        self.assertNotIn("firstAudience", self.sent[-1])
        return next(each["description"] for each in self.made.config.pillar_strategy[CATALOG_KEY]["audience_options"] if each["id"] == brief["audience_id"])

    def test_one_press_saves_the_customer_and_has_the_article_written(self):
        for name in GROUPS:
            with self.group(name):
                self.made.config.pillar_strategy = {key: value for key, value in self.made.config.pillar_strategy.items() if key != CATALOG_KEY}
                self.made.config.save(update_fields=["pillar_strategy"])
                planners = [("People who plan streets", "approved")]
                press = {"client_request_id": f"press-{uuid4().hex}", "customTitle": f"How to water {name}"}
                before = PointsService.get_balance(self.user)["balance"]
                for again in range(2):
                    answer = self.press("People who plan streets", **press)
                    self.assertEqual(answer.status_code, 202, answer.data)
                    # The writer starts one run for one press, however often it hears of it.
                    self.assertEqual(self.sent[-1]["client_request_id"], press["client_request_id"])
                    self.assertEqual((PointsService.get_balance(self.user)["balance"], self.customers()), (before - self.price, planners))
                self.assertEqual(self.written_for(), "People who plan streets")
                self.assertEqual(self.press("  people who plan streets.  ").status_code, 202)
                self.assertEqual((self.written_for(), self.customers()), ("People who plan streets", planners), "somebody we know already")
                self.assertEqual(self.press("Schools with a garden").status_code, 202)
                self.assertEqual(self.customers(), [*planners, ("Schools with a garden", "approved")])
                self.assertEqual(self.written_for(), "Schools with a garden", "the one who was typed, not the first one")

    def test_a_sentence_that_says_nothing_is_asked_for_again(self):
        for name in GROUPS:
            with self.group(name):
                for sentence in ("x", "  ", "a" * 281, None, 7):
                    refused = self.press(sentence)
                    self.assertEqual((refused.status_code, refused.data["reason"]), (400, "invalid_audience"))
                self.assertEqual((self.sent, self.customers()), ([], []))
        self.assertEqual(refused.data["articleError"]["failure"]["copy"]["headline"], "Check your audience")

    def test_two_people_who_add_a_customer_at_the_same_moment_both_get_their_article(self):
        real, busy = editorial_views.mutate_catalog_response, [True]

        def somebody_was_faster(*args, **more):
            if busy and busy.pop():
                self.assertEqual(self.press("Schools with a garden").status_code, 202)
            return real(*args, **more)

        with mock.patch.object(editorial_views, "mutate_catalog_response", side_effect=somebody_was_faster):
            self.assertEqual(self.press("People who plan streets").status_code, 202)
        self.assertEqual((self.written_for(), len(self.sent)), ("People who plan streets", 2))
        self.assertEqual(self.customers(), [("Schools with a garden", "approved"), ("People who plan streets", "approved")])

    def test_everybody_in_a_shared_startup_names_a_customer_and_in_an_older_one_its_founder(self):
        self.shared()
        self.assertEqual(self.press("People who plan streets", self.guest).status_code, 202)
        self.assertEqual(self.written_for(), "People who plan streets")

    def test_who_was_invited_to_an_older_startup_writes_for_the_customers_it_has(self):
        self.invited()
        for name in GROUPS:
            with self.group(name):
                self.assertEqual(self.press("People who plan streets").status_code, 202)
                number = len(self.sent)
                refused = self.press("Schools with a garden", self.guest)
                self.assertEqual((refused.status_code, refused.data["reason"], len(self.sent)), (403, "audience_by_owner", number))
                self.assertEqual(self.press("People who plan streets", self.guest).status_code, 202)
        self.assertEqual(self.customers(), [("People who plan streets", "approved")])
        self.assertIn("Choose one of the saved ones", refused.data["articleError"]["failure"]["copy"]["body"])


class SavedCustomerTests(_Pressed):
    """A press for a customer from the editor. The apps make the plan by themselves, from the customers as they read them."""
    def setUp(self):
        super().setUp()
        self.points(self.user, 500)
        self.made.config.pillar_strategy = {key: value for key, value in self.made.config.pillar_strategy.items() if key != CATALOG_KEY}
        self.made.config.save(update_fields=["pillar_strategy"])
        self.context = FounderCompanyContext(profile=self.company.profile, company=self.company, organization=self.organization)

    def catalog(self):
        self.made.config.refresh_from_db()
        return review_payload(self.made.config.pillar_strategy)

    def customer(self, **changes):
        """Save a customer in the editor, new or changed. The founder leaves "helpful advice is enough" as it is: not ticked."""
        now = self.catalog()
        before = next((each for each in now["audience_options"] if each["id"] == "planners"), None)
        entry = {"catalog_schema_version": 2, "id": "planners", "name": "People who plan streets", "description": "People who plan streets",
                 "reader_task": "Choose trees", "allow_no_offer": False, **(before or {}), "version": before["version"] + 1 if before else 1,
                 "status": "draft", "approved_by": None, "approved_at": None, **changes}
        return self.saved(now, "audience", entry)

    def offer(self, name, *countries, **changes):
        entry = {"id": name, "title": name, "body": "Talk to us.", "button_text": "Book", "button_href": "/book", "status": "draft",
                 "audience_ids": ["planners"], "countries": list(countries), "version": 1, **changes}
        return self.saved(self.catalog(), "offer", entry)

    def saved(self, now, kind, entry):
        field = {"audience": "audience_options", "offer": "cta_options"}[kind]
        rebound = [{**each, "version": each["version"] + 1, "status": "draft", "approved_by": None, "approved_at": None}
                   if kind == "audience" else each for each in now["cta_options"]]
        entries = [*[each for each in (now[field] if field == "audience_options" else rebound) if each["id"] != entry["id"]], entry]
        answer = editorial_views.mutate_catalog_response(
            {"pk": self.organization.pk}, {"cta_options": rebound, field: entries, "expected_editorial_catalog_version": now["editorial_catalog_version"],
                                           "activate_entries": [{"kind": kind, "id": entry["id"], "version": entry["version"]}]},
            owner_context=self.context, owner_user_id=self.user.pk)
        self.assertEqual(answer.status_code, 200, answer.data)
        return next(each for each in self.catalog()[field] if each["id"] == entry["id"])

    def plan(self, customer, **changes):
        return {"audience_id": customer["id"], "audience_version": customer["version"], "conversion_intent": "none", "offer_id": None,
                "offer_version": None, "no_offer_reason": "Helpful information only.", "country": "AU", "reader_task": "Choose trees",
                "distinct_contribution": "What we learnt", "acceptance_criteria": ["Says what to do first"], **changes}

    def press(self, plan, user=None, **data):
        return super().press(user or self.user, editorialBrief=plan, **data)

    def refused(self, answer, status, reason, *words):
        self.assertEqual((answer.status_code, answer.data["reason"], self.sent), (status, reason, []), answer.data)
        said = answer.data["articleError"]["failure"]["copy"]
        for each in words:
            self.assertIn(each, f"{said['headline']} {said['body']}")

    def test_a_customer_without_a_next_step_gets_helpful_advice(self):
        """The page says so, and the press is the founder's word for it. It used to end in a refusal with no way on."""
        for name in GROUPS:
            with self.group(name):
                customer = self.customer(allow_no_offer=False)
                plan = self.plan(customer)
                for number in range(1, 3):  # The second press comes from a page that was opened before the first one.
                    self.assertEqual(self.press(plan).status_code, 202)
                    self.assertEqual(self.sent[-1]["editorial_brief"], {**plan, "audience_version": customer["version"] + 1})
                now = self.catalog()["audience_options"]
                self.assertEqual([(each["status"], each["allow_no_offer"], each["version"], each["description"]) for each in now],
                                 [("approved", True, customer["version"] + 1, "People who plan streets")])

    def test_what_is_offered_elsewhere_stays_as_it_is(self):
        customer = self.customer()
        self.offer("nz-call", "NZ")
        self.assertEqual(self.press(self.plan(customer)).status_code, 202)
        [offer] = self.catalog()["cta_options"]
        self.assertEqual((offer["status"], offer["countries"], offer["audience_ids"], offer["title"]), ("approved", ["NZ"], ["planners"], "nz-call"))
        now = next(iter(self.catalog()["audience_options"]))
        there = self.plan(now, conversion_intent="offer", offer_id="nz-call", offer_version=offer["version"], no_offer_reason=None, country="NZ")
        self.assertEqual(self.press(there, customTitle="How to water a street tree").status_code, 202)
        self.assertEqual(self.sent[-1]["editorial_brief"], there)

    def test_a_next_step_that_the_page_did_not_know_yet_is_not_left_out(self):
        customer = self.customer()
        self.offer("call", "AU")
        before = self.catalog()
        self.refused(self.press(self.plan(customer)), 400, "plan_changed", "Look at them again")
        self.assertEqual(self.catalog(), before)

    def test_a_customer_who_was_changed_since_is_taken_as_they_are_now(self):
        old = self.customer(allow_no_offer=True)
        new = self.customer(description="People who plan parks")
        self.assertEqual(self.press(self.plan(old)).status_code, 202)
        self.assertEqual(self.sent[-1]["editorial_brief"]["audience_version"], new["version"])
        self.assertEqual(len(self.catalog()["audience_options"]), 1)

    def test_a_customer_who_is_gone_is_asked_for_again(self):
        customer = self.customer()
        self.refused(self.press({**self.plan(customer), "audience_id": "nobody"}), 400, "plan_changed", "Check who this article is for")
        self.refused(self.press({**self.plan(customer), "country": "Australia"}), 400, "plan_changed")
        self.assertIs(self.catalog()["audience_options"][0]["allow_no_offer"], False, "a plan of no use changes nothing")

    def test_two_people_who_change_the_customers_at_the_same_moment(self):
        customer, real, busy = self.customer(), editorial_views.mutate_catalog_response, [True]

        def somebody_was_faster(*args, **more):
            if busy and busy.pop():
                self.assertEqual(self.press(self.plan(customer)).status_code, 202)
            return real(*args, **more)

        with mock.patch.object(editorial_views, "mutate_catalog_response", side_effect=somebody_was_faster):
            self.assertEqual(self.press(self.plan(customer)).status_code, 202)
        self.assertEqual([each["editorial_brief"]["audience_version"] for each in self.sent], [2, 2])

    def test_a_team_writes_too_and_whoever_was_only_invited_asks_the_founder(self):
        customer = self.customer()
        self.invited()
        self.refused(self.press(self.plan(customer), self.guest), 403, "next_step_by_owner", "needs a next step", "ask the owner")
        self.assertIs(self.catalog()["audience_options"][0]["allow_no_offer"], False)
        self.made.config.pillar_strategy = {key: value for key, value in self.made.config.pillar_strategy.items() if key != startup_team.KEY}
        self.made.config.save(update_fields=["pillar_strategy"])
        self.shared()
        self.assertEqual(self.press(self.plan(customer), self.guest).status_code, 202)

    def test_an_ai_app_changes_no_customer(self):
        customer = self.customer()
        with self.captureOnCommitCallbacks(execute=True):
            answer = views.start_article_generation(user=self.user, context=self.context, request_hash="a" * 64, data={
                "customTitle": "How to pick a street tree", "editorialBrief": self.plan(customer), "clientRequestId": "from-an-app",
                "expectedCostPoints": self.price, "costConfirmed": True})
        self.assertEqual((answer.status_code, answer.data["field"], self.sent), (400, "editorialBrief", []))
        self.assertIn("no-offer", answer.data["detail"], "an AI app reads what is wrong with its plan")
        self.assertIs(self.catalog()["audience_options"][0]["allow_no_offer"], False)


class RefusedPressTests(_Pressed):
    """What people read when an article doesn't start. Everybody on the team reads it, not only who made the startup."""
    def setUp(self):
        super().setUp()
        self.points(self.user, 500)
        self.shared()

    def said(self, answer, status, reason):
        self.assertEqual((answer.status_code, answer.data.get("reason")), (status, reason), answer.data)
        copy = answer.data["articleError"]["failure"]["copy"]
        self.assertNotEqual(copy["headline"], GENERIC_COPY[0], "says what to do")
        return f"{copy['headline']} {copy['body']}"

    def test_a_topic_that_can_not_be_written(self):
        for user in (self.user, self.guest):
            with self.subTest(user.email):
                gone = self.press(user, topicCandidateId="a-topic-from-yesterday")
                self.assertIn("no longer on your list", self.said(gone, 409, "topic_gone"))
                topic = {"id": "a-topic", "title": "How to water a tree", "keyword": "water a tree", "sourceRunId": "a-run"}
                with mock.patch.object(views, "_resolve_topic_selection_candidate", return_value=topic):
                    changed = self.press(user, topicCandidateId="a-topic", selectedTitle="How to cut a tree")
                self.assertIn("Choose it again", self.said(changed, 409, "topic_changed"))
                self.assertIn("Choose a suggested topic", self.said(self.press(user, customTitle=""), 400, "invalid_topic"))

    def test_a_topic_that_has_its_article_already(self):
        written = WrittenArticle.objects.create(organization=self.organization, title="How to pick a street tree", slug="street-tree",
                                                primary_keyword="How to pick a street tree")
        press = partial(self.press, self.guest, customTitle="How to pick a street tree")
        self.assertIn("You have an article about this", self.said(press(), 400, "topic_written"))
        with mock.patch.object(views, "match_covered_topic", return_value=SimpleNamespace(article=None, reason="skipped")), \
                mock.patch.object(views, "_serialize_topic_coverage_match", return_value={}):
            self.assertIn("skipped", self.said(press(), 400, "topic_covered"))
        self.assertEqual((self.sent, WrittenArticle.objects.get()), ([], written))

    def test_an_order_whose_points_came_back_starts_with_a_new_press(self):
        """A phone sends the same order again after it lost the connection, maybe hours later."""
        topic = {"customTitle": "How to pick a street tree"}
        order = {"client_request_id": f"press-{uuid4().hex}", **topic}
        self.assertEqual(self.press(self.guest, **order).status_code, 202)
        spent = Ledger.objects.get(kind="SPEND")
        PointsService.refund(user=spent.user, delta=self.price, source=spent.source, description="The article stopped.", created_by_slack_id="test",
                             idempotency_key=f"refund-{uuid4().hex}", original_spend_key=spent.idempotency_key)
        again = self.press(self.guest, **order)
        self.assertIn("Its points are back", self.said(again, 409, "refunded"))
        self.assertEqual(again.data["detail"], "That article stopped, and its points are back. Press again to start a new one.")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.press(self.guest, **topic).status_code, 202)
        self.said(self.press(self.guest, **topic), 400, "topic_at_work")

    def test_the_same_press_again_is_answered_with_the_article_that_it_started(self):
        """By the time a phone sends it again, the writer has reported on the article and called it by a workflow of its own."""
        order = {"client_request_id": f"press-{uuid4().hex}", "customTitle": "How to pick a street tree"}
        run_id = self.press(self.guest, **order).data["run_id"]
        for workflow in ("article_generation", "direct_generate"):
            with self.subTest(workflow):
                ContentFactoryRun.objects.filter(run_id=run_id).update(workflow=workflow, status="running")
                again = self.press(self.guest, **order)
                self.assertEqual((again.status_code, again.data.get("run_id"), again.data.get("status")), (202, run_id, "running"), again.data)
        self.assertEqual((len(self.sent), Ledger.objects.filter(kind="SPEND").count()), (1, 1))

    def test_nobody_else_learns_anything_about_a_startup(self):
        stranger = User.objects.create_user(email=f"{uuid4().hex}@guest.example", email_verified_at=timezone.now())
        self.assertNotIn("articleError", self.press(stranger).data)
