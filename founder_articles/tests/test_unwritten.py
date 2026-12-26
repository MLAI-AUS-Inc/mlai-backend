"""An article that can't be written: what its founder reads until that is certain, what they get back, and what they are told."""
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from django.core.cache import cache
from django.db import connection
from django.test import override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from content_factory import (
    article_publication_evidence as evidence, founder_notification_outbox as outbox, founder_stuck_alerts, founder_transitions, mcp_operations as tools,
    vibe_marketing_views as views, website_notification_transport as transport)
from content_factory.failure_policy_engine import decide
from content_factory.first_article_entitlement import release_entitlement
from content_factory.founder_journey import project_founder_journey
from content_factory.founder_journey_testing import make_named_legacy_org
from content_factory.models import KeywordStatus, ResearchedKeyword
from content_factory.reconciliation import _refund_failed_run
from content_factory.self_heal_testing import ALL_FLAGS_ON
from core.models import User
from founder_articles import runs, unwritten
from founder_articles.models import Article
from founder_articles.tests.test_runs import _OnNewPath, _Sent
from integrations.services.article_generation import maybe_auto_refund_terminal_failure
from roo.models import Ledger
from roo.services import PointsService
from startup_updates.models import StartupProfile
from workflow_runs.models import ContentFactoryRun

# What is on for founders today. ALL_FLAGS_ON also holds switches that stay off.
LIVE = {**ALL_FLAGS_ON, "ARTICLES_REGISTRY_REFUNDS_ENABLED": False, "ARTICLES_CHANNEL_SWITCH_ENABLED": False,
        "ARTICLES_NO_GENERIC_STOP_ENABLED": True, "ARTICLES_SELF_HEAL_CLASS_BEFORE_WALL_ENABLED": True,
        "ARTICLES_FREE_FIRST_ARTICLE_ENABLED": True, "MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED": True}
GIVEN_UP = {"last_action": "stop"}
REFUNDED = {"state": "refunded", "points": 12}


@override_settings(**LIVE, RESEND_API_KEY="synthetic", COMMUNITY_CHAT_FRONTEND_URL="https://chat.example")
class UnwrittenTests(_OnNewPath):
    def setUp(self):
        super().setUp()
        self.replace(views, "get_content_factory_article_cost_points", return_value=12)
        self.replace(views, "_refresh_article_editorial_payload", return_value=None)

    def founder_of(self, name):
        older = make_named_legacy_org(name)
        self.organization, self.company, self.user = older.organization, older.company, older.owner
        self.client_.force_authenticate(self.user)

    def stopped(self, *, free=False, status="failed", keyword="street trees", nothing=True, **how):
        """A run that stopped before there was an article, and that its founder paid for or has for free."""
        if not free:
            PointsService.award(user=self.user, delta=12, source="MANUAL", description="For the test", created_by_slack_id="system",
                                idempotency_key=str(uuid4()))
        request = {"domain": self.organization.domain, "topic": keyword, "client_request_id": str(uuid4()), "delivery_mode": "content_only",
                   "delivery_mode_confirmed": True, "delivery_mode_explicit": True, "slack_user_id": views.founder_actor_id_for_user(self.user)}
        with override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=free):
            refused = views._charge_roo_points_for_article(
                SimpleNamespace(user=self.user, data={"expectedCostPoints": 0 if free else 12}), context=self.context(), payload=request)[3]
        self.assertIsNone(refused, getattr(refused, "data", None))
        run = self.run_(status=status, keyword=keyword, document=False, request=request, **{"error_code": "INTERNAL_ERROR", **how})
        ResearchedKeyword.objects.update_or_create(organization=self.organization, keyword_normalized=keyword,
                                                   defaults={"keyword": keyword, "status": KeywordStatus.IN_PROGRESS})
        if nothing:
            self.found[run.run_id] = {}
        return run

    def balance(self):
        return PointsService.get_balance(self.user)["balance"]

    def closes(self, **later):
        """How many runs the next minute closes."""
        return runs.collect(timezone.now() + timedelta(**later))["closed"]

    def journey(self, run=None):
        cache.clear()
        return project_founder_journey(self.organization, user=self.user, company=self.company, run_id=run and run.run_id)

    def home(self, run=None):
        journey = self.journey(run)
        return journey["state"], journey["headline"], journey["body"], (journey["next"] or {}).get("label")

    def asks_again(self, run):
        """After how many milliseconds an app asks again that shows this article, and one that shows the home page."""
        return self.journey(run)["pollAfterMs"], self.journey()["pollAfterMs"]

    def page(self, run):
        cache.clear()
        page = self.get(f"vibe-marketing/runs/{run.run_id}").data
        return page["status"], page.get("copyId"), page.get("pointsOutcome"), page["resumeAvailable"], page["restartAvailable"]

    def topic(self, keyword="street trees"):
        return ResearchedKeyword.objects.get(organization=self.organization, keyword_normalized=keyword).status

    def given_up(self, run, **healing):
        run.refresh_from_db()
        run.result = {**run.result, "self_heal_v1": healing or GIVEN_UP}
        run.save(update_fields=["result"])

    def test_a_founder_gets_the_points_back_and_reads_so_as_soon_as_nothing_tries_the_run_again(self):
        run = self.stopped()
        self.assertEqual((self.closes(), self.balance(), self.topic()), (0, 0, KeywordStatus.IN_PROGRESS))
        for journey in (self.home(), self.home(run)):
            self.assertEqual((journey[0], journey[1], journey[3]), ("working", "We're writing your article", "See progress"))
        self.assertEqual(self.page(run), ("running", "working", None, False, False))
        self.assertEqual(decide(run).action, "stop")
        self.given_up(run)
        self.assertEqual([self.closes(), self.closes(), self.balance(), self.topic()], [1, 0, 12, KeywordStatus.PENDING])
        for journey in (self.home(), self.home(run)):
            self.assertEqual(journey, (None, "We couldn't write this one", "Something went wrong on our side. Refunded 12 points.", "Try again"))
        self.assertEqual(self.page(run), ("failed", "stopped", REFUNDED, False, False))
        run.refresh_from_db()
        self.assertEqual(decide(run).action, "none")
        _refund_failed_run(run, reason="Once more")
        self.assertEqual((self.balance(), Ledger.objects.filter(kind="REFUND").count()), (12, 1))

    def test_a_free_article_is_free_again(self):
        run = self.stopped(free=True, self_heal_v1=GIVEN_UP)
        self.assertEqual(self.closes(), 1)
        self.assertEqual(self.home(), (None, "We couldn't write this one", "Something went wrong on our side. Your free article is still waiting for you.",
                                       "Write my first article · free"))
        self.assertEqual(self.page(run)[1:3], ("stopped", {"state": "no_charge", "points": None}))
        self.assertIs(evidence.refund_owns_charge(ContentFactoryRun.objects.get(pk=run.pk)), True)
        self.stopped(free=True, keyword="hedges", self_heal_v1=GIVEN_UP)        # The next one costs nothing either, and is the last.
        self.assertEqual(self.closes(), 1)
        self.assertEqual(self.home(), (None, "We couldn't write this one", "Something went wrong on our side. No charge.", "Try again"))

    def test_a_founder_reads_why_and_needs_another_topic_only_when_it_was_the_topics_fault(self):
        for code, why, way_on in (
            ("INSUFFICIENT_SOURCE_SUPPORT", "There were too few good sources about this topic.", "Try another topic"),
            ("invalid_prompt", "Our writing service wouldn't write about this topic.", "Try another topic"),
            ("DATAFORSEO_UNAVAILABLE", "Our search service didn't answer, so there was nothing to write from.", "Try again"),
            ("OPENAI_UNAVAILABLE", "Our writing service didn't answer for too long.", "Try again"),
            ("dispatch_rejected", "Something went wrong on our side.", "Try again"),
            ("", "Something went wrong on our side.", "Try again"),
        ):
            with self.subTest(code=code):
                run = self.stopped(error_code=code, self_heal_v1=GIVEN_UP)
                self.assertEqual(self.closes(), 1)
                body = f"{why} Refunded 12 points."
                for journey in (self.home(), self.home(run)):
                    # Without a state no app writes one above it. The phone app wrote "Done".
                    self.assertEqual(journey, (None, "We couldn't write this one", body, way_on))
                # With a run the way on leads back to that article. There is none to go back to when it was the topic's fault.
                back = run.run_id if way_on == "Try again" else None
                self.assertEqual(self.journey(run)["next"]["runId"], back)
                # The page of the run in the phone app draws its own last word from these.
                self.assertEqual(self.get(f"vibe-marketing/runs/{run.run_id}").data["lastWord"],
                                 {"headline": "We couldn't write this one", "body": body, "button": way_on, "runId": back})
                self.assertEqual(founder_transitions._copy("article_stopped", {"run": ContentFactoryRun.objects.get(pk=run.pk)}, self.organization)[1],
                                 f"We couldn't write {unwritten.name_of(run)}. {body}")

    def test_the_list_says_what_was_ordered_so_that_it_can_be_ordered_again(self):
        brief = {"audience_id": "gardeners", "audience_version": 1, "country": "NZ", "conversion_intent": "offer", "offer_id": "walk", "offer_version": 2,
                 "no_offer_reason": None, "reader_task": "Pick a tree", "distinct_contribution": "What our arborists see", "acceptance_criteria": ["Names three trees"]}
        chosen = {"topic_candidate_id": "topic:run:r1:street-trees", "author_id": "mei", "editorial_brief": brief}
        over = {"article_terminal_refund": {"settlement_reason": unwritten.REASON}}
        run = self.run_(status="running", document=False, request=chosen)
        self.run_(status="failed", document=False, keyword="hedges", marked=False, request=chosen, **over)
        nothing = {"hedges": None, "street trees": None}

        def listed():
            return {card["targetKeyword"]: card.get("order") for card in views._recent_article_drafts(self.organization)}

        # Its topic can't be chosen while it is being written, or may be tried again by itself.
        self.assertEqual(listed(), nothing)
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="failed")
        self.assertEqual(listed(), nothing)
        ContentFactoryRun.objects.filter(pk=run.pk).update(result={**run.result, **over})
        self.assertEqual(listed(), {**nothing, "street trees": {
            "topicCandidateId": "topic:run:r1:street-trees", "authorId": "mei", "audienceId": "gardeners", "country": "NZ", "offerId": "walk",
            "readerTask": "Pick a tree", "contribution": "What our arborists see", "criteria": ["Names three trees"]}})

    def test_a_run_that_was_held_back_ends_the_same_way_and_keeps_its_status(self):
        first, second = (self.stopped(status="blocked", self_heal_v1=GIVEN_UP) for _ in range(2))
        self.assertEqual((self.closes(), self.balance(), self.topic()), (2, 24, KeywordStatus.PENDING))
        for run in (first, second):
            self.assertEqual(self.page(run)[:3], ("blocked", "stopped", REFUNDED))

    def test_a_run_is_not_given_up_while_it_may_be_tried_again(self):
        now = timezone.now()
        run = self.stopped(ended=timedelta(hours=5), self_heal_v1={"last_action": "retry", "next_at": (now + timedelta(minutes=40)).isoformat()})
        self.assertEqual([unwritten.given_up(run, now + timedelta(minutes=later)) for later in (0, 41, 99, 101)], [False, False, False, True])
        # Nothing is decided yet: that is a matter of a minute, unless something is wrong on our side.
        undecided = self.stopped(ended=timedelta(minutes=30))
        self.assertEqual([unwritten.given_up(undecided, now + timedelta(minutes=later)) for later in (0, 31)], [False, True])
        # It ended when we heard of it last. A run that was lost has nothing newer to say itself.
        ContentFactoryRun.objects.filter(pk=undecided.pk).update(updated_at=now)
        undecided.refresh_from_db()
        self.assertIs(unwritten.given_up(undecided, now + timedelta(minutes=31)), False)
        self.assertEqual((self.closes(), self.balance()), (0, 0))

    def test_a_try_that_the_writer_never_takes_is_given_up_after_an_hour_however_often_it_is_asked(self):
        now = timezone.now()
        for state, over in (("uncertain", True), ("reserved", True), ("accepted", False)):
            with self.subTest(state):
                run = self.stopped(ended=timedelta(hours=5), self_heal_v1={
                    "last_action": "resume", "next_at": (now + timedelta(minutes=2)).isoformat(), "pending_action": {"state": state},
                    "history": [{"at": (now - timedelta(minutes=50)).isoformat(), "action": "resume", "attempt": 1}]})
                self.assertEqual([unwritten.given_up(run, now + timedelta(minutes=later)) for later in (0, 9, 11)], [False, False, over])

    @skipUnlessDBFeature("has_select_for_no_key_update")
    def test_the_sweep_and_the_writer_do_not_wait_for_each_other(self):
        """The writer reports on a run while the sweep looks at it, and each report adds rows that belong to the startup."""
        def locks(run):
            with CaptureQueriesContext(connection) as asked:
                unwritten.close(run)
            return [query["sql"].rsplit("FOR ", 1)[1] for query in asked if " FOR " in query["sql"]]
        self.assertEqual(locks(self.stopped()), [])
        startup, run, *_ = locks(self.stopped(self_heal_v1=GIVEN_UP))
        self.assertEqual(startup, "NO KEY UPDATE")
        self.assertTrue(run.startswith("UPDATE OF"), run)

    def test_nothing_is_decided_before_the_writer_said_that_there_is_no_draft(self):
        silent = self.stopped(nothing=False, self_heal_v1=GIVEN_UP)
        self.assertEqual((self.closes(), self.home()[0]), (0, "working"))
        half = self.run_(status="failed", keyword="hedges", complete=False, self_heal_v1=GIVEN_UP)
        self.found[silent.run_id] = {}
        cache.clear()
        self.assertEqual(self.closes(), 1)
        self.assertEqual(Article.objects.get().run_id, half.pk)
        self.assertNotIn("article_terminal_refund", ContentFactoryRun.objects.get(pk=half.pk).result)

    def test_only_the_minute_closes_a_run_and_not_a_founder_who_looks_at_it(self):
        run = self.stopped(self_heal_v1=GIVEN_UP)
        self.assertEqual((self.home(run)[0], self.page(run)[0], self.balance()), ("working", "running", 0))

    def test_points_that_can_not_be_returned_now_are_returned_later(self):
        run = self.stopped(self_heal_v1=GIVEN_UP)
        with mock.patch.object(PointsService, "refund", side_effect=RuntimeError("The ledger is away.")) as refund:
            self.assertEqual(self.closes(), 1)
        refund.assert_called_once()
        self.assertEqual((self.home()[2], self.page(run)[2]),
                         ("Something went wrong on our side. We're checking the points for this article.", {"state": "pending", "points": None}))
        self.assertEqual(self.asks_again(run), (5_000, 5_000))
        self.assertEqual((self.closes(), self.balance()), (0, 12))
        self.assertEqual(self.home()[2], "Something went wrong on our side. Refunded 12 points.")
        self.assertEqual(self.asks_again(run), (30_000, 30_000))

    @override_settings(ARTICLES_SELF_HEAL_POLICY_ENABLED=False)
    def test_while_nothing_tries_a_run_again_founders_read_the_same_after_ten_minutes(self):
        run = self.stopped(ended=timedelta(minutes=9))
        self.assertEqual((self.closes(), self.page(run)[0]), (0, "running"))
        ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - timedelta(minutes=11), last_event_emitted_at=None)
        cache.clear()
        self.assertEqual((self.closes(), self.balance()), (1, 12))
        self.assertEqual(self.page(run)[:3], ("failed", "stopped", REFUNDED))

    def test_one_letter_tells_every_founder_once_the_points_are_settled(self):
        sent = _Sent()
        self.replace(transport, "post_email", side_effect=sent.email)
        self.replace(outbox, "_devices", return_value=[])

        def minute():
            cache.clear()
            runs.collect()
            founder_transitions.run_transition_sweep()

        for older in (False, True):
            with self.subTest(older=older):
                if older:
                    self.founder_of("talathrive")
                User.objects.filter(pk=self.user.pk).update(email_verified_at=timezone.now())
                minute()        # What there was to say before.
                sent.clear()
                run = self.stopped()
                minute()
                self.assertEqual(sent, [])
                self.given_up(run)
                for _ in range(3):
                    minute()
                self.assertEqual(sent, ["We couldn't write “street trees”. Something went wrong on our side. Refunded 12 points.\n\n"
                                        f"Open your startup: https://chat.example/my-startup/?company_id={self.company.pk}"])

    def test_the_older_ways_to_settle_a_run_stand_back(self):
        def older(run):
            job = SimpleNamespace(job_id=run.run_id, request_meta=run.run_request, domain=run.domain, client_request_id=run.run_request["client_request_id"],
                                  billing_status="charged", billing_amount=12)
            return (maybe_auto_refund_terminal_failure(job, error_code="INTERNAL_ERROR", error_message="", refundable=True),
                    evidence.exhausted_article_candidate(run), evidence.unrecoverable_refund_code(run))

        failed = self.stopped(failure={"code": "CORPUS_INCOMPLETE", "requires_user_action": True, "retryable": False})
        blocked = self.stopped(status="blocked", budget={"exhausted": True})
        for run in (failed, blocked):
            before = ContentFactoryRun.objects.get(pk=run.pk).result
            self.assertEqual(older(run), ((False, 0), False, None))
            self.assertEqual(ContentFactoryRun.objects.get(pk=run.pk).result, before)
            del run.run_request[runs.MARK]
        self.assertEqual((evidence.unrecoverable_refund_code(failed), evidence.exhausted_article_candidate(blocked)), ("CORPUS_INCOMPLETE", True))

    def test_a_run_that_we_stopped_ourselves_says_the_same_and_one_the_founder_stopped_does_not(self):
        settled = {"article_terminal_refund": {"status": "not_required"}}
        ours = self.stopped(status="cancelled", cancelled_by="system", cancellation_reason="system_stop", **settled)
        self.assertEqual((self.home()[1], self.page(ours)[1]), ("We couldn't write this one", "stopped"))
        theirs = self.stopped(status="cancelled", cancelled_by="owner", cancellation_reason="owner_cancelled", **settled)
        self.assertNotIn("We couldn't write this one", self.home())
        self.assertNotEqual(self.page(theirs)[1], "stopped")

    def test_a_founder_who_stopped_an_article_reads_what_became_of_the_points(self):
        StartupProfile.objects.update_or_create(organization=self.organization, defaults={"target_audience": "People with a small garden"})
        done, proof = {"cancelled_by": "owner", "cancellation_reason": "owner_cancelled"}, {"article_cancellation_v1": {"outcome": "no_article_effect"}}
        free = self.stopped(free=True, status="cancelled", **done, **proof, article_terminal_refund={"status": "not_required"})
        release_entitlement(organization=None, run=free, reason="cancelled_without_delivery")
        self.assertEqual(self.home(free), (None, "You stopped this article", "Your free article is still waiting for you.", "Write my first article · free"))
        for facts, says in (
                ({}, "We're checking the points for this article."),
                ({**proof, "article_terminal_refund": {"status": "pending"}}, "We're checking the points for this article."),
                ({**proof, "article_terminal_refund": {"status": "refunded"}}, "Refunded 12 points."),
                ({**proof, "reconciliation_required": True}, "We're checking the points for this article."),
                (proof, "This article used 12 points.")):
            with self.subTest(facts=facts):
                run = self.stopped(status="cancelled", **done, **facts)
                self.assertEqual(self.home(run)[:3], (None, "You stopped this article", says))
                # They wait for that line to change, so the app doesn't let half a minute go by.
                self.assertEqual(self.asks_again(run)[0], 5_000 if "checking" in says else 30_000)
                self.assertNotEqual(self.home()[1], "You stopped this article")
                seen = self.get(f"vibe-marketing/runs/{run.run_id}").data
                self.assertNotIn("copyId", seen)
                # The older run pages say the same line.
                self.assertEqual(seen["pointsOutcome"], unwritten.points(run))

    def test_an_agent_hears_the_same_as_the_founder(self):
        self.replace(views, "_call_content_factory_run_status", return_value={"status": "failed", "current_step": "assemble_article"})
        run = self.stopped()

        def hears():
            cache.clear()
            told = tools.run_status(self.user, self.company, run.run_id)
            with self.assertRaises(tools.ArticleOperationError) as refused:
                tools.draft(self.user, self.company, run.run_id)
            return told["run"]["status"], told["run"].get("copyId"), told["workerStatus"].get("status"), refused.exception.detail["detail"]

        self.assertEqual(hears(), ("running", "working", None, "This article is still being written."))
        self.given_up(run)
        self.closes()
        self.assertEqual(hears(), ("failed", "stopped", "failed", tools.CLOSED_RUN_DRAFT_DETAIL))

    def test_our_staff_do_not_hear_that_a_founder_is_stuck_who_can_start_anew(self):
        run = self.stopped(self_heal_v1=GIVEN_UP)
        row = ContentFactoryRun.objects.filter(pk=run.pk).values(*founder_stuck_alerts.RUN_FIELDS)
        self.assertIsNotNone(founder_stuck_alerts._run_condition(row.get(), now=timezone.now()))
        self.closes()
        self.assertIsNone(founder_stuck_alerts._run_condition(row.get(), now=timezone.now()))
