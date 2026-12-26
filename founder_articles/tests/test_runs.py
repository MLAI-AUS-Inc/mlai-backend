"""From asking for an article to its draft: starting it, keeping it, saying so once, and what older screens may still do."""
from datetime import timedelta
from itertools import product
import json
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIClient

from content_factory import failure_policy_engine, founder_journey, founder_notification_outbox as outbox, vibe_marketing_views as views
from content_factory.article_editorial import ArticleEditorialConflict
from content_factory.article_publication_evidence import useful_delivery
from content_factory.article_review_views import remote_review
from content_factory.content_first_article import website_gate_open
from content_factory.founder_article_errors import article_error_envelope
from content_factory.founder_journey import project_founder_journey
from content_factory.founder_journey_testing import ALL_P1_FLAGS_ON, _article, _connect, make_named_legacy_org, make_new_journey_org
from content_factory.founder_transitions import item_state
from content_factory.models import KeywordStatus, ResearchedKeyword, WrittenArticle
from content_factory.p2_foundation import STAMP_KEY
from content_factory.publish_reviewed_draft import publish_offer
from content_factory.run_cancellation import DRAFT_DELETED_AT_KEY
from content_factory.self_heal_testing import ALL_FLAGS_ON
from content_factory.website_contract import CONNECTION_FIELDS
from core.models import User
from founder_articles import deletion, progress, runs, unwritten, website, writer
from founder_articles.models import Article
from founder_articles.tests.sample import article
from founder_tools import startup_team
from founder_tools.services import FounderCompanyContext
from startup_updates.models import StartupProfile
from tests.website_fixtures import CallbackFixtureClient
import website_adapter
from workflow_runs.models import ContentFactoryRun

LONG_AGO = timedelta(minutes=30)


def adapter(on=True, **more):
    """The connect stage as this app sees it, for a startup that is on the new path or not."""
    return SimpleNamespace(on_new_path=lambda connection: on, comes_here=lambda connection: on, start_check=mock.Mock(return_value=None),
                           renew_look=mock.Mock(return_value=True), state_of=lambda connection: {"state": "ready", "words": "", "action": None}, **more)


class _OnNewPath(TestCase):
    def setUp(self):
        cache.clear()
        self.made = make_new_journey_org()
        self.organization, self.company, self.user = self.made.organization, self.made.company, self.made.owner
        self.client_ = APIClient()
        self.client_.force_authenticate(self.user)
        self.adapter = adapter()
        self.replace(website, "_adapter", side_effect=lambda: self.adapter)
        self.found = {}
        self.asked_for = self.replace(writer, "finished_article", side_effect=lambda run_id: self.found.get(run_id))

    def replace(self, target, name, **how):
        patcher = mock.patch.object(target, name, **how)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def context(self):
        return FounderCompanyContext(profile=self.company.profile, company=self.company, organization=self.organization)

    def run_(self, *, status="completed", ended=timedelta(0), marked=True, keyword="street trees", document=None, complete=True, request=None, **result):
        run = ContentFactoryRun.objects.create(
            run_id=f"run-{uuid4().hex[:12]}", workflow="article_generation", domain=self.organization.domain, organization=self.organization, status=status,
            run_request={"topic": keyword, "target_keyword": keyword, "delivery_mode": "content_only", "delivery_mode_explicit": True,
                         "delivery_mode_confirmed": True, "github_repo": "", "roo_points_requested_by_user_id": self.user.pk,
                         **({runs.MARK: True} if marked else {}), **(request or {})},
            result={"delivery_mode": "content_only", **result})
        over = timezone.now() - ended
        ContentFactoryRun.objects.filter(pk=run.pk).update(last_event_emitted_at=over, updated_at=over)
        run.refresh_from_db()
        if document is not False:
            self.found[run.run_id] = {"complete": complete, "document": document or article()}
        return run

    def kept(self, **how):
        """A run whose draft is here already."""
        run = self.run_(**how)
        self.assertIsNotNone(runs.fetch(run, someone_waits=True))
        return run

    def post(self, place, data):
        return self.client_.post(f"/api/v1/my-startup/{place}?company_id={self.company.pk}", data, format="json")

    def get(self, place):
        return self.client_.get(f"/api/v1/my-startup/{place}?company_id={self.company.pk}")

    def nothing_is_sent(self):
        return self.replace(views, "_call_content_factory_run_action", side_effect=AssertionError("Nothing should be sent to the writer."))


class StartTests(_OnNewPath):
    def setUp(self):
        super().setUp()
        self.queued = self.replace(views, "_queue_content_factory_run", return_value=SimpleNamespace(run_id="new-run", status="queued"))
        self.replace(views, "_charge_roo_points_for_article", return_value=(self.user, None, {}, None))
        self.replace(views, "_mark_keyword_in_progress")

    def start(self, **data):
        answer = self.post("vibe-marketing/article", {"topic": "Street trees", **data})
        self.assertEqual(answer.status_code, 202, answer.data)
        return self.queued.call_args.kwargs["payload"]

    def test_an_article_is_asked_for_whatever_state_the_website_is_in(self):
        for name in ("no website", "a website that can't take an article"):
            with self.subTest(name):
                if name != "no website":
                    connection, _ = _connect(self.organization, self.made.config, repo="example/website")
                    connection.state, connection.verified_sha = "revoked", ""
                    connection.save(update_fields=["state", "verified_sha"])
                for wish in ({"deliveryMode": "review_draft", "deliveryModeExplicit": True}, {"resolvedDeliveryMode": "review_draft"},
                             {"resolved_delivery_mode": "review_draft"}):
                    asked = self.start(**wish)
                    self.assertIs(asked[runs.MARK], True)
                    self.assertEqual((asked["delivery_mode"], asked["github_repo"]), ("content_only", ""))
                    self.assertIs(asked["delivery_mode_confirmed"], True)
                    self.assertFalse({*CONNECTION_FIELDS, "branch", "app_root", "resolved_delivery_mode"} & asked.keys())
                self.assertEqual(self.adapter.renew_look.call_count, 0 if name == "no website" else 3, "how it looks there now")

    @override_settings(**ALL_FLAGS_ON, ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=True, ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_a_founder_who_connected_a_website_writes_while_it_is_prepared(self):
        def home():
            journey = project_founder_journey(self.organization, user=self.user, company=self.company)
            step = next(step["state"] for step in journey["steps"] if step["id"] == "website")
            return journey["next"]["kind"], journey["capabilities"]["canWriteArticle"], step == "done"

        def first_article():
            return self.post("first-article/start/", {"customTopic": "Street trees", "expectedCostPoints": 0})

        StartupProfile.objects.create(organization=self.organization, short_description="We help cities look after trees.",
                                      target_audience="People who plan streets")
        self.assertEqual(home(), ("add_website", False, False))
        self.assertEqual(first_article().data["reason"], "website_not_connected")
        connection, _ = _connect(self.organization, self.made.config, repo="example/website")
        connection.targets.update(verified_at=None)
        self.assertEqual(home(), ("write_first_article", True, True))
        self.adapter = adapter(on=False)
        self.assertEqual(home(), ("add_website", False, False))
        self.adapter = adapter()
        for state, may_write in (("paused", True), ("revoked", True), ("disconnected", False), ("connected", True)):
            with self.subTest(state):
                connection.state = state
                connection.save(update_fields=["state"])
                self.assertIs(website_gate_open(self.organization), may_write)
        self.assertEqual(first_article().status_code, 201)

    def test_a_topic_is_not_written_about_twice(self):
        """The page of a second window still offered it, and another article on it cost the points once more."""
        def refused(topic):
            self.queued.reset_mock()
            answer = self.post("vibe-marketing/article", {"topic": topic})
            self.assertEqual((answer.status_code, self.queued.called), (400, False), answer.data)
            return answer.data["reason"], article_error_envelope(answer.data)["failure"]["copy"]["headline"]

        title = "Which street trees survive a hot summer in the city"
        run = self.run_(status="running", request={"topic": title, "target_keyword": "which street trees survive a hot"}, document=False)
        self.assertEqual(refused(title.upper()), ("topic_at_work", "This article is being written"))
        self.start(topic="Street trees that survive a hot city summer")
        run.status = "completed"
        run.save()
        self.assertEqual(refused(title)[0], "topic_at_work", "its draft is on its way here")
        self.found[run.run_id] = {"complete": True, "document": article(title="Shade for hot streets")}
        kept = runs.fetch(run, someone_waits=True)
        self.assertEqual(refused(title), ("topic_written", "You have an article about this"))
        self.nothing_is_sent()
        deletion.delete(kept)
        self.start(topic=title)

    def test_a_startup_on_the_older_path_starts_as_before(self):
        self.adapter = adapter(on=False)
        self.assertNotIn(runs.MARK, self.start(deliveryMode="content_only", deliveryModeConfirmed=True, deliveryModeExplicit=True))
        self.adapter = None
        self.assertNotIn(runs.MARK, self.start(deliveryMode="content_only", deliveryModeConfirmed=True, deliveryModeExplicit=True))

    def test_another_try_is_written_the_same_way(self):
        def again(run):
            return views._restart_article_payload_from_run(run=run, context=self.context(), config=self.made.config, actor_id="mlai_user:1")

        self.made.config.github_repo = "example/website"
        failed = self.run_(status="failed", document=False)
        for path in (adapter(on=False), None):
            self.adapter = path
            asked = again(failed)
            self.assertEqual((asked[runs.MARK], asked["github_repo"], asked["delivery_mode"]), (True, "", "content_only"))
        older = self.run_(status="failed", marked=False, document=False)
        self.assertNotIn(runs.MARK, again(older))
        self.adapter = adapter()
        self.assertIs(again(older)[runs.MARK], True)


class KeepingTests(_OnNewPath):
    def collect(self, **minutes):
        return runs.collect(timezone.now() + timedelta(**minutes))

    def test_a_finished_draft_is_kept_once_and_its_website_starts_on_it(self):
        _connect(self.organization, self.made.config, repo="example/website")
        run = self.run_(document=article(notes=[]))
        self.assertEqual(self.collect()["saved"], 1)
        self.assertEqual(self.collect()["saved"], 0)
        kept = Article.objects.get(run=run)
        self.assertEqual((kept.organization_id, kept.document["title"]), (self.organization.pk, "How to pick a street tree"))
        (_, package, user), _ = self.adapter.start_check.call_args
        self.assertEqual((package["article_id"], user), (str(kept.pk), self.user))
        self.assertEqual((self.adapter.start_check.call_count, self.adapter.renew_look.call_count), (1, 1))

    def test_a_website_that_fails_does_not_keep_a_draft_from_the_founder(self):
        _connect(self.organization, self.made.config, repo="example/website")
        self.adapter = adapter()
        self.adapter.start_check.side_effect = RuntimeError("their website is down")
        self.run_(document=article(notes=[]))
        self.assertEqual(self.collect()["saved"], 1)

    def test_a_half_finished_draft_waits_until_nothing_better_can_come(self):
        fresh = self.run_(status="failed", complete=False)
        self.assertEqual(self.collect()["saved"], 0)
        given_up = self.run_(status="failed", complete=False, self_heal_v1={"last_action": "stop"})
        long_over = self.run_(status="blocked", complete=False, ended=LONG_AGO)
        self.assertEqual(self.collect()["saved"], 2)
        self.assertEqual(set(Article.objects.values_list("run_id", flat=True)), {given_up.pk, long_over.pk})
        self.assertIsNone(runs.fetch(fresh, someone_waits=True))

    def test_one_article_that_breaks_does_not_hold_up_the_others(self):
        fine, broken = self.run_(), self.run_()
        real = runs.store.keep
        def keep(run, document):
            if run.pk == broken.pk:
                raise ValueError("Something nobody thought of")
            return real(run, document)
        self.replace(runs.store, "keep", side_effect=keep)
        with self.assertLogs("founder_articles.runs", "ERROR"):
            said = self.collect()
        self.assertEqual((said["saved"], said["broken"]), (1, 1))
        self.assertEqual(Article.objects.get().run_id, fine.pk)

    def test_other_runs_are_left_alone(self):
        self.run_(marked=False)
        self.run_(status="running")
        self.run_(**{DRAFT_DELETED_AT_KEY: timezone.now().isoformat()})
        self.assertEqual(self.collect()["saved"], 0)
        self.asked_for.assert_not_called()

    def test_our_staff_hear_once_of_an_article_whose_end_the_writer_cannot_tell(self):
        long_ago = [self.run_(status=status, document=False, ended=timedelta(hours=2)) for status in ("completed", "failed")]
        self.run_(document=False)
        trying = {"self_heal_v1": {"last_action": "retry", "next_at": (timezone.now() + timedelta(minutes=5)).isoformat()}}
        self.run_(status="failed", document=False, ended=timedelta(hours=2), **trying)
        with mock.patch("content_factory.founder_journey_alerts.queue_founder_journey_alert") as alert:
            self.collect()
            self.collect()
        self.assertCountEqual([(call.kwargs["alert_reason"], call.kwargs["run"].pk) for call in alert.call_args_list],
                              [("finished_draft_not_saved", run.pk) for run in long_ago])

    @override_settings(**ALL_FLAGS_ON)
    def test_a_run_is_at_work_until_its_article_can_be_read_and_then_leads_to_it(self):
        def seen():
            cache.clear()
            run_page, card = self.get(f"vibe-marketing/runs/{run.run_id}").data, self.get("journey").data
            listed = next(each for each in views._recent_article_drafts(self.organization) if each["runId"] == run.run_id)
            lines = [line["copy"]["body"] for line in run_page["writing"] or ()]
            return (run_page["status"], run_page["article"], lines[-1:], card["stage"], card["state"], listed["status"], listed["stageLabel"]), card

        run = self.run_(document=False)
        self.assertEqual(seen()[0], ("running", None, ["Up next"], "writing", "working", "running", "In progress"))
        self.found[run.run_id] = {"complete": True, "document": article()}
        now, card = seen()
        saved = Article.objects.get(run=run)
        self.assertEqual(now, ("completed", {"id": str(saved.pk), "title": "How to pick a street tree"}, [], "review", "your_turn", "completed",
                               "Ready for review"))
        self.assertEqual(card["action"]["url"], f"/my-startup/articles/{saved.pk}?company_id={self.company.pk}")
        self.assertEqual(ContentFactoryRun.objects.get(pk=run.pk).status, "completed")
        older = self.get(f"vibe-marketing/runs/{self.run_(marked=False).run_id}").data
        self.assertFalse({"article", "writing"} & set(older))

    @override_settings(**ALL_FLAGS_ON)
    def test_whoever_watches_a_run_does_not_wait_for_the_next_minute(self):
        run = self.run_()
        self.assertEqual(self.get("journey").data["stage"], "writing")
        watched = self.client_.get(f"/api/v1/my-startup/journey?company_id={self.company.pk}&runId={run.run_id}").data
        self.assertEqual((watched["stage"], watched["action"]["id"]), ("review", "review_draft"))


class _Sent(list):
    """What Resend and the chat relay were given."""

    def email(self, payload, *_, **__):
        self.append(payload["text"])


@override_settings(**ALL_P1_FLAGS_ON, RESEND_API_KEY="synthetic", COMMUNITY_CHAT_FRONTEND_URL="https://chat.example")
class NoticeTests(_OnNewPath):
    def setUp(self):
        super().setUp()
        self.sent = _Sent()
        self.user.email_verified_at = timezone.now()        # The live server writes to confirmed addresses only.
        self.user.save(update_fields=["email_verified_at"])
        self.replace(outbox, "post_email", side_effect=self.sent.email)
        self.replace(outbox, "_devices", return_value=[])

    def minute(self):
        outbox.enqueue_ready_drafts()
        outbox.drain()

    def test_one_notice_that_opens_the_article_and_only_once_it_can_be_opened(self):
        run = self.run_()
        self.minute()
        self.assertEqual(self.sent, [])
        kept = runs.fetch(run, someone_waits=True)
        self.minute()
        self.minute()
        self.assertEqual(self.sent, [f"{runs.READY}\n\nhttps://chat.example/my-startup/articles/{kept.pk}?company_id={self.company.pk}"])

    def test_a_stopped_run_with_a_draft_is_announced_and_a_deleted_one_is_not(self):
        self.kept(status="blocked", ended=LONG_AGO, complete=False)
        gone = self.kept(keyword="hedges")
        deletion.delete(Article.objects.get(run=gone))
        self.minute()
        self.assertEqual(len(self.sent), 1)

    def test_a_startup_with_an_older_history_is_told_as_well(self):
        older = make_named_legacy_org("talathrive")
        self.organization, self.company, self.user = older.organization, older.company, older.owner
        ContentFactoryRun.objects.filter(organization=self.organization).update(created_at=timezone.now() - 2 * outbox.READY_WINDOW)
        self.kept()
        self.minute()
        self.assertEqual(len(self.sent), 1)

    def test_the_switch_for_older_drafts_holds_back_only_those(self):
        self.run_(marked=False)
        outbox.enqueue_ready_drafts()        # Its notice waits, and then the switch goes off.
        with override_settings(ARTICLES_DRAFT_READY_NOTIFICATIONS_ENABLED=False):
            self.minute()
            self.assertEqual(self.sent, [])
            self.run_(marked=False, keyword="lawns")
            self.kept(keyword="hedges")
            self.minute()
            self.assertEqual(len(self.sent), 1)
            self.assertIn("/my-startup/articles/", self.sent[0])
            self.assertIs(outbox.can_notify(self.organization, self.user), True)
            self.adapter = adapter(on=False)
            self.assertIs(outbox.can_notify(self.organization, self.user), False)
        with override_settings(MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED=False):
            self.kept(keyword="roots")
            self.minute()
        self.assertEqual(len(self.sent), 1)

    def test_nothing_reminds_a_founder_to_read_and_a_run_without_a_draft_is_still_told(self):
        def state(run):
            return item_state(self.organization, run, config=self.made.config, now=timezone.now())["state"]

        self.assertEqual([state(self.kept()), state(self.kept(status="failed", ended=LONG_AGO))], ["done", "done"])
        self.assertNotEqual(state(self.run_(status="failed", document=False)), "done")


class HomeCardTests(_OnNewPath):
    def card(self):
        answer = self.get("journey")
        self.assertEqual(answer.status_code, 200, answer.data)
        return answer.data

    def test_the_home_card_asks_the_founder_to_read_the_article_whatever_stopped_its_run(self):
        run = self.kept(status="blocked", ended=LONG_AGO, complete=False)
        for flags in (ALL_P1_FLAGS_ON, ALL_FLAGS_ON):
            with self.subTest(p2=flags is ALL_FLAGS_ON), override_settings(**flags):
                card = self.card()
                self.assertEqual((card["state"], card["action"]["id"], card["runId"], card["body"]), ("your_turn", "review_draft", run.run_id, runs.READY))
                self.assertIsNone(card.get("publishOffer"))
        self.assertEqual((card["action"]["label"], card["claims"]), ("Read your article", {"count": 1}))

    def test_the_home_card_says_how_far_a_published_article_is(self):
        run = self.kept()
        here = runs.address(run.founder_article, self.company.pk)
        progress = mock.Mock()
        self.replace(website, "_publishing", return_value=SimpleNamespace(progress=progress))
        self.replace(website, "connection_of", return_value=object())
        for flags in (ALL_P1_FLAGS_ON, ALL_FLAGS_ON):
            for now, state, headline, button in (
                    ({"state": "publishing", "words": "", "link": ""}, "working", "Publishing…", ("next", "view_draft", here)),
                    ({"state": "needs_you", "words": "Press this.", "link": ""}, "your_turn", "Your article isn't online yet", ("action", "review_draft", here)),
                    ({"state": "on_us", "words": "We are on it.", "link": ""}, "working", "Your article isn't online yet", ("next", "view_draft", here)),
                    ({"state": "not_there", "words": "This was closed on GitHub.", "link": ""}, "your_turn", "Your article isn't online", ("action", "review_draft", here)),
                    ({"state": "live", "words": "", "link": "https://example.test/blog/trees"}, "done", "Your article is live!", ("next", "view_article", "https://example.test/blog/trees")),
                    ({"state": "live", "words": "", "link": ""}, "done", "Your article is live!", ("next", "view_draft", here)),
                    (None, "your_turn", "Your draft is ready", ("action", "review_draft", here))):
                with self.subTest(p2=flags is ALL_FLAGS_ON, now=now), override_settings(**flags):
                    progress.return_value = now
                    card, (part, kind, link) = self.card(), button
                    self.assertEqual((card["state"], card["headline"], card[part].get("kind") or card[part]["id"], card["runId"]), (state, headline, kind, run.run_id))
                    self.assertEqual(card[part]["url"], link)
                    if now and now["words"]:
                        self.assertEqual(card["body"], now["words"])
        progress.side_effect = RuntimeError("the website app is unwell")
        with override_settings(**ALL_FLAGS_ON):
            self.assertEqual(self.card()["headline"], "Your draft is ready")

    @override_settings(**ALL_FLAGS_ON)
    def test_a_deleted_article_is_not_asked_about_again(self):
        run = self.kept()
        deletion.delete(run.founder_article)
        self.assertNotEqual(self.card()["runId"], run.run_id)


class ProgressTests(_OnNewPath):
    """What a founder sees while an article is written."""
    STEPS = ("fetch_org_config", "load_context", "discover_research_landscape", "collect_research_bundle", "plan_article", "assemble_article",
             "plan_resource_asset", "generate_resource_pdf", "generate_content_images", "package_content_delivery", "finalize")

    def at(self, run, *, over, now="", state="running"):
        """The run with its first steps over, and the next one in a state."""
        for order, name in enumerate(self.STEPS):
            run.steps.update_or_create(step_key=name, defaults={
                "display_order": order, "status": "completed" if order < over else state if name == now else "pending"})

    def journey(self, run=None):
        """What the home page hears, or the page of one run."""
        with override_settings(**ALL_FLAGS_ON):
            answer = self.client_.get("/api/v1/my-startup/journey", {"company_id": str(self.company.pk), **({"runId": run.run_id} if run else {})})
        self.assertEqual(answer.status_code, 200, answer.data)
        return answer.data

    def page(self, run):
        return self.journey(run)["article"]

    def standing(self, run):
        return [line["copy"]["body"] for line in self.page(run)["progress"]]

    def test_each_line_says_something_else_and_one_of_them_is_now(self):
        run = self.run_(status="running", document=False)
        ContentFactoryRun.objects.filter(pk=run.pk).update(resume_available=True)
        for over, now, line in ((0, "", 0), (2, "discover_research_landscape", 0), (3, "", 1), (3, "collect_research_bundle", 1), (5, "assemble_article", 3),
                                (6, "", 4), (8, "generate_content_images", 4), (9, "", 5), (11, "", 5)):
            with self.subTest(over=over, now=now):
                self.at(run, over=over, now=now)
                self.assertEqual(self.standing(run), ["Done"] * line + ["Now"] + ["Up next"] * (5 - line))
        page = self.page(run)
        self.assertEqual(len({line["copy"]["headline"] for line in page["progress"]}), 6)
        self.assertIs(page["resumeAvailable"], False)

    def test_a_step_that_was_passed_over_does_not_hold_up_the_lines(self):
        run = self.run_(status="running", document=False)
        self.at(run, over=8, now="generate_content_images", state="failed")
        self.assertEqual(self.standing(run), ["Done"] * 5 + ["Now"])

    def test_nothing_is_now_while_an_article_waits_in_line(self):
        self.assertEqual(self.standing(self.run_(status="queued", document=False)), ["Up next"] * 6)

    def test_an_article_that_waits_between_two_steps_says_so(self):
        run, now = self.run_(status="running", document=False), timezone.now()
        self.at(run, over=5)
        run.steps.filter(status="completed").update(completed_at=now - timedelta(minutes=9))
        writing, waiting = "Writing it and checking the facts", "Waiting for its turn. Other articles are being written right now"
        ContentFactoryRun.objects.create(run_id="a-research", workflow="auto_discovery", status="running")
        others = ContentFactoryRun.objects.filter(pk=ContentFactoryRun.objects.create(
            run_id="somebody-elses", workflow="confirmed_topic", status="running").pk)
        others.update(updated_at=now - timedelta(days=2))
        self.assertEqual(self.journey(run)["body"], f"{writing}.", "no other article is being written, and an old one that nobody closed is none")
        others.update(updated_at=now - timedelta(minutes=20))
        for ended, at_work, doing in ((1, "", writing), (9, "", waiting), (9, "assemble_article", writing)):
            with self.subTest(ended=ended, at_work=at_work):
                self.at(run, over=5, now=at_work)
                run.steps.filter(status="completed").update(completed_at=now - timedelta(minutes=ended))
                self.assertEqual(self.standing(run), ["Done"] * 3 + ["Now"] + ["Up next"] * 2)
                self.assertEqual(self.page(run)["progress"][3]["copy"]["headline"], doing)
                self.assertEqual((self.journey(run)["headline"], self.journey(run)["body"]), ("We're writing your article", f"{doing}."))
        self.at(run, over=11)
        self.assertEqual(self.standing(run), ["Done"] * 5 + ["Now"], "it is finished, and we fetch it")

    def test_everything_is_done_once_the_article_can_be_opened(self):
        run = self.run_(document=False)
        self.at(run, over=11)
        self.assertEqual(self.standing(run), ["Done"] * 5 + ["Now"])
        self.found[run.run_id] = {"complete": True, "document": article()}
        runs.collect()
        self.assertEqual(self.standing(run), ["Done"] * 6)

    def test_a_stopped_run_is_at_work_until_it_is_certain_that_no_article_comes(self):
        run = self.run_(status="failed", document=False)
        ContentFactoryRun.objects.filter(pk=run.pk).update(resume_available=True)
        self.at(run, over=5, now="assemble_article", state="failed")
        self.assertEqual(self.standing(run), ["Done"] * 3 + ["Now"] + ["Up next"] * 2)
        self.assertIs(self.page(run)["resumeAvailable"], False)
        ContentFactoryRun.objects.filter(pk=run.pk).update(result={"self_heal_v1": {"last_action": "stop"}})
        run.refresh_from_db()
        self.assertIs(unwritten.close(run), True)
        self.assertEqual(self.standing(run), ["Done"] * 3 + ["Stopped here", None, None])
        self.assertIs(self.page(run)["resumeAvailable"], False)

    def test_a_founder_reads_why_an_article_stands_still_and_why_it_ended(self):
        def line(run):
            return self.page(run)["progress"][at]["copy"]

        facts, words = (1, 3, "collect_research_bundle", "Collecting facts and sources"), (3, 5, "assemble_article", "Writing it and checking the facts")
        for code, (at, over, step, usual), meanwhile, at_last in (
            ("DATAFORSEO_UNAVAILABLE", facts, "Waiting for our search service. We keep trying by ourselves", "Our search service didn't answer, so there was nothing to write from."),
            ("OPENAI_UNAVAILABLE", words, "Waiting for our writing service. We keep trying by ourselves", "Our writing service didn't answer for too long."),
            ("INSUFFICIENT_SOURCE_SUPPORT", facts, facts[-1], "There were too few good sources about this topic."),
            ("INTERNAL_ERROR", facts, facts[-1], "Something went wrong on our side."),
        ):
            with self.subTest(code=code):
                # The run itself brings the first word of it. The code follows by a way of its own, up to a minute later.
                run = self.run_(status="failed", document=False, failure={"code": code})
                self.at(run, over=over, now=step, state="failed")
                self.assertEqual((line(run)["headline"], line(run)["body"]), (meanwhile, "Now"))
                run.result = {**run.result, "error_code": code}
                run.save(update_fields=["result"])
                self.assertEqual((line(run)["headline"], line(run)["body"]), (meanwhile, "Now"))
                self.assertEqual((self.journey(run)["headline"], self.journey(run)["body"]), ("We're writing your article", f"{meanwhile}."))
                self.assertNotIn(code, json.dumps(self.journey(run), default=str))       # What stopped it is our business.
                run.refresh_from_db()
                run.result = {**run.result, "self_heal_v1": {"last_action": "stop"}}
                run.save(update_fields=["result"])
                self.assertIs(unwritten.close(run), True)
                self.assertEqual((line(run)["headline"], line(run)["body"]), (usual, "Stopped here"))
                self.assertTrue(self.journey(run)["body"].startswith(at_last), self.journey(run)["body"])

    def test_the_home_page_says_what_is_being_done_and_leads_there(self):
        run = self.run_(status="queued", document=False)

        def hears(headline, body):
            for journey in (self.journey(), self.journey(run)):
                self.assertEqual((journey["state"], journey["headline"], journey["body"]), ("working", headline, body))
                self.assertEqual((journey["next"]["kind"], journey["next"]["label"], journey["next"]["runId"]), ("view_progress", "See progress", run.run_id))
                self.assertIsNone(journey.get("copyId"))        # With one, the apps would use general words of their own.

        hears("Your article is on its way", "We're about to start.")
        ContentFactoryRun.objects.filter(pk=run.pk).update(result={"queue_name": "default", "queued_at": timezone.now().isoformat()})
        hears("Your article is on its way", "You're 1st in line.")
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="running")
        self.at(run, over=4, now="plan_article")
        hears("We're writing your article", "Planning the article.")
        ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=timezone.now() - timedelta(hours=5))
        hears("We're writing your article", "Planning the article. This one takes a little longer than usual.")
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="completed", created_at=timezone.now())
        self.at(run, over=11)
        hears("We're writing your article", "Getting it ready for you to read.")        # Until the article can be opened.

    def test_a_founder_reads_how_long_an_article_usually_takes(self):
        others, now = make_named_legacy_org("talathrive").organization, timezone.now()

        def took(*minutes):
            """The articles that others got lately."""
            cache.clear()
            Article.objects.all().delete()
            for each in minutes:
                done = ContentFactoryRun.objects.create(run_id=uuid4().hex, workflow="article_generation", organization=others, status="completed")
                ContentFactoryRun.objects.filter(pk=done.pk).update(created_at=now - timedelta(minutes=each))
                Article.objects.create(organization=others, run=done, document=article())

        def hears(headline, body, seconds):
            for journey in (self.journey(), self.journey(run)):
                self.assertEqual((journey["headline"], journey["body"], journey["etaSeconds"]), (headline, body, seconds))

        took(1, 1, 1, 1, 1)
        self.assertEqual(progress.usual_minutes(), 5)
        took(14, 15, 16, 21)
        run = self.run_(status="queued", document=False)
        hears("Your article is on its way", "We're about to start.", None)        # Four say nothing about the next one.
        took(14, 15, 16, 21, 100, *[9 * 24 * 60] * 20)      # The twenty are drafts from before, which were moved here.
        with self.assertNumQueries(1):
            self.assertEqual([progress.usual_minutes(), progress.usual_minutes()], [25, 25])
        hears("Your article is on its way", "We're about to start. Usually about 25 minutes in all.", 1_500)
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="running")
        self.at(run, over=4, now="plan_article")
        # The time is named while it can still be true. An article is late when it takes half as long again, and never before half an hour.
        for minutes, says in ((0, " Usually about 25 minutes in all."), (24, " Usually about 25 minutes in all."), (26, ""), (36, ""),
                              (38, " This one takes a little longer than usual.")):
            with self.subTest(minutes=minutes):
                ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=now - timedelta(minutes=minutes))
                hears("We're writing your article", f"Planning the article.{says}", 1_500 if "in all" in says else None)
        # Nobody knows how long a service of ours stays away.
        ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=now, status="failed", result={"failure": {"code": "OPENAI_UNAVAILABLE"}})
        self.at(run, over=4, now="plan_article", state="failed")
        hears("We're writing your article", "Waiting for our writing service. We keep trying by ourselves.", None)

    def test_a_founder_we_can_write_to_hears_that_a_letter_comes(self):
        self.run_(status="running", document=False)
        with mock.patch("content_factory.founder_journey.draft_ready_notifications", return_value=True):
            self.assertEqual(self.journey()["body"], "Reading what others wrote about this topic. We'll email you when it's ready.")

    def test_a_run_on_the_older_path_shows_its_steps_as_before(self):
        run = self.run_(status="running", marked=False, document=False)
        ContentFactoryRun.objects.filter(pk=run.pk).update(resume_available=True)
        self.at(run, over=2, now="discover_research_landscape")
        page = self.page(run)
        self.assertEqual([line["id"] for line in page["progress"]], list(self.STEPS))
        self.assertIs(page["resumeAvailable"], True)
        self.assertEqual((self.journey()["headline"], self.journey()["copyId"]), ("Working on it", "working"))


class TeamTests(_OnNewPath):
    @override_settings(**ALL_FLAGS_ON)
    def test_a_member_of_the_team_reads_and_changes_an_article_and_only_the_owner_deletes_it(self):
        run = self.kept()
        owner = self.client_
        member = User.objects.create_user(email=f"{uuid4().hex}@member.example", first_name="Member")
        for user in (self.user, member):
            User.objects.filter(pk=user.pk).update(email_verified_at=timezone.now())
            user.refresh_from_db()
        with mock.patch.object(startup_team, "_notify"):
            startup_team.request_join(user=member, join_reference=startup_team.issue_join_reference(user=member, organization=self.organization))
            self.made.config.refresh_from_db()
            asked = self.made.config.pillar_strategy["startup_team"]["requests"][0]["request_id"]
            startup_team.decide_request(organization=self.organization, user=self.user, request_id=asked, decision="approve")
        self.client_ = APIClient()
        self.client_.force_authenticate(member)
        listed = self.get("articles").data
        self.assertEqual((len(listed["articles"]), listed["canDelete"]), (1, False))
        address = f"articles/{run.founder_article.pk}"
        self.assertIs(self.get(address).data["canDelete"], False)
        self.assertIn("How to pick a street tree", self.get(f"{address}/copy").data["text"])
        saved = self.post(f"{address}/page/edits", {"number": 0, "press": uuid4().hex, "commands": [
            {"do": "words", "part": "intro", "at": "text", "html": "Theirs."}]})
        self.assertEqual((saved.status_code, saved.data["number"]), (200, 1), saved.data)
        self.assertIn(self.client_.delete(f"/api/v1/my-startup/{address}?company_id={self.company.pk}").status_code, (403, 404))
        self.assertIs(owner.get(f"/api/v1/my-startup/{address}?company_id={self.company.pk}").data["canDelete"], True)


class OlderScreensTests(_OnNewPath):
    def test_a_draft_that_is_here_counts_as_delivered_for_good(self):
        request = {STAMP_KEY: {"cohort": "p2"}}         # Nothing tries a run without it.
        run = self.kept(status="failed", ended=LONG_AGO, request=request)
        failed = self.run_(status="failed", document=False, ended=LONG_AGO, request=request)
        self.assertEqual((useful_delivery(run), useful_delivery(failed)), (True, False))
        with mock.patch("content_factory.founder_journey_alerts.alerts_since", return_value=timezone.now() - timedelta(days=1)):
            tried_again = {candidate.pk for candidate in failure_policy_engine._candidates(timezone.now(), 50)}
        self.assertEqual((run.pk in tried_again, failed.pk in tried_again), (False, True))
        deletion.delete(Article.objects.get(run=run))
        run.refresh_from_db()
        self.assertTrue(useful_delivery(run))
        self.assertIsNone(runs.article_of(run))

    def test_older_steps_say_where_the_article_is(self):
        run = self.kept()
        sent = self.nothing_is_sent()
        for action in ("approve", "publish-pr", "resume", "restart", "revise"):
            answer = views.control_article_run(user=self.user, context=self.context(), run=run, action=action, data={})
            self.assertEqual((answer.status_code, answer.data["code"], answer.data["articleId"]), (409, "article_moved", str(run.founder_article.pk)), action)
        review = remote_review(run)
        self.assertEqual((review.status_code, review.data["code"]), (409, "article_moved"))
        self.assertEqual(self.get(f"vibe-marketing/runs/{run.run_id}/article-review").status_code, 409)
        self.assertIsNone(publish_offer(run))
        self.assertFalse(sent.called)

    def test_no_older_setup_step_stands_before_the_article_whatever_the_website_waits_for(self):
        connection, _ = _connect(self.organization, self.made.config, repo="example/website")
        # The second one is real. To it, this website is from before and waits for its owner's press.
        for older_steps, looks_after in product((True, False), (adapter(), website_adapter)):
            with override_settings(ARTICLES_WEBSITE_STATUS_V1_ENABLED=older_steps):
                self.adapter = looks_after
                for path in ("vibe-marketing/bootstrap/", "vibe-marketing/website-connection/"):
                    data = self.get(path).data
                    said, journey = data["websiteStatus"], data["websiteJourney"]
                    self.assertEqual((said["state"], said["action"], said["milestones"], "setupPlan" in said), ("done", None, [], False))
                    # The apps turn down a status that is about another website, or an older version of this one.
                    self.assertEqual([said[key] for key in ("companyId", "connectionId", "connectionGeneration", "configurationRevision")],
                                     [journey[key] for key in ("companyId", "connectionId", "connectionGeneration", "configurationRevision")])
                    self.assertEqual((said["connectionId"], said["operationId"]), (str(connection.pk), None))
                self.adapter = adapter(on=False)
                older = self.get("vibe-marketing/website-connection/").data.get("websiteStatus")
                self.assertEqual(older and older["state"], "stopped" if older_steps else None)

    def test_an_older_list_shows_it_as_ready_with_the_title_it_has_now(self):
        run = self.kept(status="blocked", ended=LONG_AGO, livePreview={"previewUnavailableReason": "content_only_no_render_artifact", "status": "not_available"})
        Article.objects.filter(run=run).update(document={**article(), "title": "My title"})
        card = next(card for card in views._recent_article_drafts(self.organization) if card["runId"] == run.run_id)
        self.assertEqual((card["title"], card["status"], card["actionKind"], card["restartAvailable"], card["resumeAvailable"]),
                         ("My title", "completed", "continue", False, False))
        self.assertEqual(ContentFactoryRun.objects.get(pk=run.pk).status, "blocked")


@override_settings(ROO_API_KEY="synthetic-test-key", INTERNAL_API_KEY="synthetic-test-key")
class ReportTests(_OnNewPath):
    """The writer's last report also puts the article into the older table, which knows an article by its address."""

    def report(self, run, slug="street-trees", title="Trees for hot streets", keyword="shade", **more):
        client = CallbackFixtureClient()
        client.credentials(HTTP_X_API_KEY="synthetic-test-key")
        answer = client.put(f"/api/content-factory/runs/{run.run_id}/", {
            "run_id": run.run_id, "workflow": run.workflow, "domain": run.domain, "status": "completed", "current_step": "finalize",
            "step_states": {}, "run_request": run.run_request, "result": {"status": "completed", "delivery_mode": "content_only", "delivery_package": {
                "slug": slug, "title": title, "target_keyword": keyword, "content_packaged": True, **more}}}, format="json")
        run.refresh_from_db()
        return answer.status_code, run.status

    def at_work(self, **more):
        return self.run_(status="running", document=False, request={"analytics_article_id": str(uuid4()), **more})

    def rows(self):
        return {row.source_run_id: row.slug for row in WrittenArticle.objects.filter(organization=self.organization)}

    def test_two_articles_with_the_same_address_are_both_finished(self):
        first, second, third = (self.at_work() for _ in range(3))
        for run in (first, second, third, second):
            self.assertEqual(self.report(run), (200, "completed"))
        self.assertEqual(self.rows(), {first.run_id: "street-trees", second.run_id: "street-trees-2", third.run_id: "street-trees-3"})
        self.assertEqual(self.report(second, slug="shade-trees"), (200, "completed"))
        self.assertEqual(self.rows()[second.run_id], "street-trees-2", "an article keeps its address")

    def test_what_the_older_table_refuses_does_not_hold_up_a_finished_article(self):
        run = self.at_work()
        with mock.patch("content_factory.article_editorial.upsert_written_article", side_effect=ArticleEditorialConflict("Not this one")), \
                self.assertLogs("content_factory.vibe_marketing_views", "ERROR"):
            self.assertEqual(self.report(run), (200, "completed"))
        self.assertEqual(self.rows(), {})
        self.found[run.run_id] = {"complete": True, "document": article()}
        self.assertIsNotNone(runs.fetch(run, someone_waits=True))


class DeletingTests(_OnNewPath):
    def setUp(self):
        super().setUp()
        self.nothing_is_sent()

    def hidden(self, run):
        return bool(ContentFactoryRun.objects.get(pk=run.pk).result.get(DRAFT_DELETED_AT_KEY))

    def written(self, run, keyword="street trees"):
        """The row the topic memory and the older library have of it."""
        row = _article(self.organization, slug=keyword.replace(" ", "-"), published=False, run=run)
        WrittenArticle.objects.filter(pk=row.pk).update(publish_status="written", primary_keyword=keyword, pr_url="")
        topic = ResearchedKeyword.objects.create(organization=self.organization, keyword=keyword, keyword_normalized=keyword,
                                                 status=KeywordStatus.WRITTEN, written_article=row)
        return row, topic

    def test_deleting_takes_one_article_and_frees_its_topic(self):
        run, other = self.kept(status="completed"), self.kept(keyword="hedges")
        before, (row, topic) = run.updated_at, self.written(run)
        failed = self.run_(status="failed", document=False)
        delivered = self.run_(marked=False, document=False, draft_ready_v1={"version": 1})
        address = f"/api/v1/my-startup/articles/{run.founder_article.pk}?company_id={self.company.pk}"
        self.assertEqual(self.client_.delete(address).status_code, 204)
        self.assertEqual((self.client_.get(address).status_code, self.client_.delete(address).status_code), (404, 404))
        run.refresh_from_db()
        topic.refresh_from_db()
        self.assertEqual((run.status, run.updated_at, self.hidden(run), topic.status), ("completed", before, True, KeywordStatus.PENDING))
        self.assertFalse(WrittenArticle.objects.filter(pk=row.pk).exists())
        self.assertTrue(self.hidden(failed), "an earlier failed try does not come back in its place")
        self.assertEqual((self.hidden(other), self.hidden(delivered)), (False, False))
        self.assertEqual([each["runId"] for each in self.get("articles").data["articles"]], [other.run_id])

    def test_deleting_frees_the_topic_that_was_asked_for_when_the_writer_chose_other_words(self):
        run = self.kept(keyword="street trees")
        self.written(run, keyword="shade for hot streets")
        asked = views._mark_keyword_in_progress(self.organization, "street trees")
        self.assertEqual(views._stored_keyword_topic_candidates(self.organization), [])
        deletion.delete(run.founder_article)
        asked.refresh_from_db()
        self.assertEqual(asked.status, KeywordStatus.PENDING)
        # The writer's own words are no topic: nobody chose or researched them. And nobody measured the one that was chosen.
        (topic,) = views._stored_keyword_topic_candidates(self.organization)
        self.assertEqual((topic["keyword"], topic["volume"], topic["opportunityScore"]), ("street trees", None, None))

    def test_one_that_is_still_live_leaves_every_list_and_its_topic_stays_covered(self):
        """Its founder disconnected the website and kept what was on it."""
        def seen():
            library = self.client_.get(f"/api/v1/vibe-marketing/editorial-catalog/articles/?company_id={self.company.pk}")
            live = founder_journey._live_article(self.organization)
            return ([row["runId"] for row in views._recent_written_topics(self.organization)],
                    [row["runId"] for row in library.data["articles"]], library.data["total"], live and live.source_run_id)

        run = self.kept()
        row, topic = self.written(run)
        WrittenArticle.objects.filter(pk=row.pk).update(publish_status="live", live_url=f"https://{self.organization.domain}/blog/street-trees")
        kept_answer = views._bootstrap_state_fingerprint(self.organization, self.company, self.made.config)
        self.assertEqual(seen(), ([run.run_id], [run.run_id], 1, run.run_id))
        deletion.delete(run.founder_article)
        self.assertEqual(seen(), ([], [], 0, None))
        self.assertNotEqual(views._bootstrap_state_fingerprint(self.organization, self.company, self.made.config), kept_answer)
        topic.refresh_from_db()
        self.assertEqual(topic.status, KeywordStatus.WRITTEN)

    def test_one_that_is_still_being_written_is_in_no_older_list(self):
        """The writer names it to the older table some minutes before it is finished. For that long the Articles page called
        it approved and on its way to the website, with a button that threw it away."""
        def seen():
            library = self.client_.get(f"/api/v1/vibe-marketing/editorial-catalog/articles/?company_id={self.company.pk}")
            return ([row["runId"] for row in views._recent_written_topics(self.organization)], [row["runId"] for row in library.data["articles"]])

        run, older = self.run_(status="running", document=False), self.run_(marked=False, document=False)
        _, topic = self.written(run)
        self.written(older, keyword="hedges")
        self.assertEqual(seen(), ([older.run_id], [older.run_id]))
        self.assertEqual(topic.status, KeywordStatus.WRITTEN, "nobody is offered its topic a second time")
        before = views._bootstrap_state_fingerprint(self.organization, self.company, self.made.config)
        Article.objects.create(organization=self.organization, run=run, document=article())
        self.assertEqual([set(each) for each in seen()], [{run.run_id, older.run_id}] * 2)
        self.assertNotEqual(views._bootstrap_state_fingerprint(self.organization, self.company, self.made.config), before)

    def test_an_article_on_the_website_stays_until_it_is_taken_off_there(self):
        _connect(self.organization, self.made.config, repo="example/website")
        run = self.kept()
        address = f"/api/v1/my-startup/articles/{run.founder_article.pk}?company_id={self.company.pk}"
        for holds, words in ((mock.Mock(return_value=True), "off your website"), (mock.Mock(side_effect=RuntimeError), "can't tell")):
            with mock.patch.object(website, "_publishing", return_value=SimpleNamespace(holds=holds)):
                answer = self.client_.delete(address)
                self.assertEqual(answer.status_code, 409)
                self.assertIn(words, answer.data["detail"])
                older = self.post(f"vibe-marketing/runs/{run.run_id}/cancel", {"cancel_group": True})
                self.assertEqual(older.status_code, 409, older.data)
        self.assertFalse(self.hidden(run))
        with mock.patch.object(website, "_publishing", return_value=SimpleNamespace(holds=mock.Mock(return_value=False))):
            self.assertEqual(self.client_.delete(address).status_code, 204)

    def test_the_older_delete_buttons_take_only_that_article(self):
        first, second, newer = self.kept(), self.kept(), self.run_(status="failed", document=False)
        answer = self.post(f"vibe-marketing/runs/{first.run_id}/cancel", {"cancel_group": True})
        self.assertEqual((answer.status_code, answer.data["cancelledRunIds"], answer.data["protectedRunIds"]), (202, [first.run_id], []), answer.data)
        self.assertEqual((self.hidden(first), self.hidden(second)), (True, False))
        self.assertNotIn(second.pk, {member.pk for member in views._article_draft_group_members(newer, self.organization)})
        row, _ = self.written(second)
        with mock.patch.object(views, "refresh_publish_statuses"):
            answer = self.client_.post(f"/api/v1/vibe-marketing/written-articles/{row.pk}/discard/", {"companyId": str(self.company.pk)}, format="json")
        self.assertEqual((answer.status_code, answer.data["discarded"], answer.data["cancelledRunIds"]), (200, True, [second.run_id]), answer.data)
        self.assertTrue(self.hidden(second))
        self.assertFalse(WrittenArticle.objects.filter(pk=row.pk).exists())

    def test_an_article_whose_run_is_gone_is_really_deleted(self):
        run = self.kept()
        kept = run.founder_article
        ContentFactoryRun.objects.filter(pk=run.pk).delete()
        kept.refresh_from_db()
        deletion.delete(kept)
        self.assertFalse(Article.objects.filter(pk=kept.pk).exists())
