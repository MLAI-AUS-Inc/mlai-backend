"""The three stops of a search for article ideas, as the apps read them: its own order, a worker double, real rows."""
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote as escaped

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from roo.models import Ledger
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStep

from . import founder_transitions as transitions, idea_search
from .dispatch_models import ContentFactoryDispatchOutbox as Outbox
from .dispatch_outbox import process_dispatch_outbox
from .founder_journey_testing import make_new_journey_org
from .models import OrganizationContentConfig, ResearchedKeyword, WrittenArticle
from .reviewed_lifecycle import settle_reviewed_research
from .tests_article_briefs_unit import ONCE
from .tests_reviewed_api import ReviewedApiCase
from .tests_reviewed_orders import CUSTOM, GENERAL, SETTINGS

NEW = "application/json, application/vnd.mlai.article-options+json, application/vnd.mlai.article-ideas+json"


def found(keyword, title, volume, months=None, difficulty=12, **more):
    """One idea as the search delivers it."""
    history = [{"year": 2026, "month": 7 + place, "search_volume": value} for place, value in enumerate(months or ())]
    return {"keyword": keyword, "suggested_title": title, "difficulty": difficulty, "difficulty_source": "dataforseo_labs",
            "monthly_searches": history, "trend_basis": "search_volume", "in_scope": True, **({} if volume is None else {
                "search_volume_evidence": {"country": "AU", "language": "en", "query": keyword, "volume": volume,
                                           "source": "dataforseo_labs", "unit": "searches_per_month",
                                           "monthly_searches": history}}), **more}


IDEAS = [found("shade loving herbs", "Ten herbs that love the shade", 480, [320, 320, 320, 390, 720, 880], 34),
         found("herbs for a dark balcony", "Herbs for a dark balcony", 170, [110, 110, 110, 170, 260, 170]),
         found("grow mint indoors", "Grow mint indoors", 30, [40, 30, 20, 30, 30, 50])]


@override_settings(**SETTINGS)
class SearchCase(ReviewedApiCase):
    """A founder with one search ordered. The worker only took it over after ``handed_over``."""

    def setUp(self):
        super().setUp()
        cache.delete("idea-search:usual-seconds")
        self.factory.defaults["HTTP_ACCEPT"] = NEW

    def start(self, scope=CUSTOM, *, key="one"):
        data = {"version": 1, "product": "research", "scope": scope, "expectedRevision": 1}
        quote = self.call("post", self.path + "quote/", body=data, contract="ReviewedQuoteResponseV1")["quote"]
        self.call("post", self.path + "order/", key=key, contract="ReviewedReceiptResponseV1",
                  body={**data, "quoteId": quote["quoteId"], "clientRequestId": key})
        return Outbox.objects.latest("pk")

    def handed_over(self, row, name="worker-1"):
        self.worker.return_value.json = lambda: {"run_id": name, "status": "queued"}
        process_dispatch_outbox(only_id=row.pk)
        return ContentFactoryRun.objects.get(run_id=name)

    def at(self, run, step, report=None, **fields):
        ContentFactoryRun.objects.filter(pk=run.pk).update(
            status="running", current_step=step, result={"idea_search": {"version": 1, **report}} if report else {}, **fields)

    def done(self, run, options, *, status="completed", report=None, **result):
        """The search is over. Its numbers were looked up while it ran."""
        options = deepcopy(options)
        for option in options or ():
            if evidence := option.get("search_volume_evidence"):
                evidence["checked_at"] = timezone.now().isoformat()
        run.status = status
        run.result = {**({"idea_search": {"version": 1, **report}} if report else {}), **result,
                      **({"selection_data": {"options": options}} if options is not None else {})}
        run.save()
        settle_reviewed_research(run)
        run.refresh_from_db()
        return run

    def page(self, path="article-requests/one/search/", **args):
        answer = self.call("get", path, contract=None if args.get("status") else "ArticleSearchResponseV1", **args)
        return answer.get("search")


class LookingTests(SearchCase):
    def test_it_says_what_roo_does_from_the_first_second(self):
        row = self.start()
        page = self.page()
        self.assertEqual((page["state"], page["title"], page["text"], page["asked"]),
                         ("looking", "Roo is looking for ideas", "About “shade herbs”. Usually done in 1 to 3 minutes.", "shade herbs"))
        self.assertEqual([(line["state"], line["text"], line["count"]) for line in page["lines"]][:2],
                         [("now", "Reading your articles", "Starting now"),
                          ("next", "Looking up what people type into Google", None)])
        run = self.handed_over(row)
        # A worker from before this page says only which step it is at. No number is made up for it.
        self.at(run, "research_sources")
        lines = self.page()["lines"]
        self.assertEqual([(line["state"], line["text"], line["count"]) for line in lines], [
            ("done", "Read your articles", None), ("now", "Looking up what people type into Google", "Now"),
            ("next", "Leaving out what you’ve already written about", None),
            ("next", "Picking the best and giving each a title", None)])

    def test_every_line_has_the_number_that_the_search_reported(self):
        run = self.handed_over(self.start())
        self.at(run, "research_sources", {"stage": "ideas", "articles": 74, "found": 1196, "used": 79, "phrases": [
            {"text": "shade herbs", "searches": 480, "fate": "best"}, {"text": "sun herbs", "searches": 90, "fate": "out"},
            {"text": "basil", "fate": "someday"}, {"text": ""}, "not a row", {"text": "bell\x07"}]})
        page = self.page("article-research/worker-1/search/")
        self.assertEqual([line["count"] for line in page["lines"]], ["all 74", "1,196 searches found", "79 of 1,196", "Now"])
        self.assertEqual(page["phrases"], [{"text": "shade herbs", "searches": 480, "fate": "best"},
                                           {"text": "sun herbs", "searches": 90, "fate": "out"},
                                           {"text": "basil", "searches": None, "fate": "found"}])
        self.assertEqual((page["requestId"], page["runId"], page["briefId"]), ("one", "worker-1", self.brief["id"]))
        self.assertEqual((page["ideas"], page["covered"], page["cost"], page["foundAt"]), ([], [], None, None))
        for found_, used, number in ((0, 0, "none"), (1, 0, "none"), (1, 1, "1 of 1"), (40, 0, "none of them")):
            self.at(run, "research_sources", {"stage": "ideas", "articles": 0, "found": found_, "used": used})
            self.assertEqual([line["count"] for line in self.page()["lines"]][::2], ["none yet", number])

    def test_a_long_search_says_that_it_goes_on(self):
        row = self.start()
        run = self.handed_over(row)
        self.at(run, "research_sources", created_at=timezone.now() - timedelta(minutes=5, seconds=20))
        Outbox.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(minutes=5, seconds=20))
        page = self.page()
        self.assertEqual((page["title"], page["text"]), (
            "Roo is still looking", "This one takes longer than usual. There’s no need to start again."))
        self.assertEqual(page["lines"][1]["count"], "5 minutes so far")

    def test_the_receipt_tells_older_apps_the_same(self):
        run = self.handed_over(self.start())
        self.at(run, "research_sources", {"stage": "used"})
        receipt = self.call("get", self.read, contract="ReviewedReceiptResponseV1")["receipt"]
        self.assertEqual((receipt["state"], receipt["phase"]), ("working", "Leaving out what you’ve already written about"))
        self.assertGreater(receipt["etaSeconds"], 120)
        self.at(run, "research_sources", created_at=timezone.now() - timedelta(minutes=9))
        receipt = self.call("get", self.read, contract="ReviewedReceiptResponseV1")["receipt"]
        self.assertNotIn("etaSeconds", receipt, "nothing is promised that already went by")

    def test_how_long_it_takes_comes_from_the_newest_searches(self):
        for number, seconds in enumerate((50, 95, 130, 175, 290, 400)):
            run = ContentFactoryRun.objects.create(
                run_id=f"earlier-{number}", workflow="auto_discovery", organization=self.company.organization,
                domain="x.example.test", status="completed", run_request={"settlement_policy": "manual_topic_v1"})
            ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=timezone.now() - timedelta(days=1))
            ContentFactoryRunStep.objects.create(run=run, step_key="finalize", status="completed",
                completed_at=timezone.now() - timedelta(days=1) + timedelta(seconds=seconds))
        self.assertEqual(idea_search.usual_minutes(), (1, 5))
        self.start()
        self.assertIn("Usually done in 1 to 5 minutes.", self.page()["text"])


class FoundTests(SearchCase):
    def test_the_ideas_are_posters_with_their_numbers(self):
        run = self.done(self.handed_over(self.start()), IDEAS)
        page = self.page()
        self.assertEqual((page["state"], page["title"], page["text"]), ("ready", "Pick an idea",
            "You wrote “shade herbs”. These are the closest things people in Australia search for."))
        best, second, third = page["ideas"]
        self.assertEqual((best["title"], best["query"], best["searches"], best["months"], best["growth"], best["competition"]), (
            "Ten herbs that love the shade", "shade loving herbs", 480, [320, 320, 320, 390, 720, 880],
            {"direction": "up", "text": "Doubled in six months"}, {"level": 2, "text": "Some competition"}))
        self.assertEqual([idea["best"] for idea in page["ideas"]], [True, False, False])
        self.assertEqual((second["growth"]["text"], second["competition"]["text"]), ("Growing", "Little competition"))
        self.assertEqual(third["growth"], {"direction": "level", "text": "Steady"}, "twenty searches more are no trend")
        self.assertEqual({idea["note"] for idea in page["ideas"]}, {None})
        self.assertEqual((page["lines"], page["phrases"], page["covered"], page["cost"]), ([], [], [], None))
        self.assertEqual(page["foundAt"], run.updated_at.isoformat())

    def test_what_was_skipped_long_ago_can_be_picked_when_the_founder_asks_for_it(self):
        """MLAI's own dead end of 2 January 2027: one old skip took all three ideas of every search."""
        org = self.company.organization
        ResearchedKeyword.objects.create(organization=org, keyword="how to grow shade loving herbs", status="skipped")
        ResearchedKeyword.objects.create(organization=org, keyword="grow mint indoors", status="skipped",
                                         cooldown_until=timezone.now() + timedelta(days=9))
        self.done(self.handed_over(self.start()), IDEAS)
        self.assertEqual([idea["selectableNow"] for idea in self.page()["ideas"]], [True, True, True])
        found_again = self.call("get", "article-research/worker-1/", contract="ArticleResearchResponseV1")["research"]
        self.assertEqual({row["selectableNow"] for row in found_again["results"]}, {True})
        # The message's own choice agrees with the page.
        from .vibe_marketing_views import _topic_selection_candidates_for_source
        offered = _topic_selection_candidates_for_source(org, self.built.config, "worker-1")
        self.assertEqual({row["keyword"] for row in offered}, {idea["keyword"] for idea in IDEAS})

    def test_an_idea_that_was_passed_on_stays_with_its_way_back(self):
        self.done(self.handed_over(self.start()), IDEAS)
        first = self.page()["ideas"][0]
        self.call("post", "article-research/worker-1/feedback/", status=204, body={
            "version": 1, "dismiss": True, "candidateId": first["candidateId"], "resultRevision": first["resultRevision"]})
        page = self.page()
        self.assertEqual((page["state"], page["ideas"][0]["selectableNow"], page["ideas"][0]["note"], page["ideas"][0]["undo"]),
                         ("ready", False, "You passed on this one", True))
        self.assertEqual([idea["best"] for idea in page["ideas"]], [False, True, False])
        for idea in page["ideas"][1:]:
            self.call("post", "article-research/worker-1/feedback/", status=204, body={
                "version": 1, "dismiss": True, "candidateId": idea["candidateId"], "resultRevision": idea["resultRevision"]})
        page = self.page()
        self.assertEqual((page["state"], page["title"], page["cost"]),
                         ("used", "You’ve been through these ideas", "This search cost 4 points."))
        self.assertEqual(len(page["ideas"]), 3)

    def test_roos_own_suggestions_and_a_single_idea_have_their_own_words(self):
        self.done(self.handed_over(self.start(GENERAL)), IDEAS[:1])
        page = self.page()
        self.assertEqual((page["asked"], page["text"]), (
            None, "People in Australia search for this, and you haven’t written about it yet."))


class NothingToPickTests(SearchCase):
    def written(self, title, keyword):
        return WrittenArticle.objects.create(organization=self.company.organization, title=title, slug=title.lower().replace(" ", "-"),
                                             category="garden", primary_keyword=keyword)

    def test_covered_ideas_name_the_article_that_covers_them(self):
        article = self.written("Herbs in the shade of a tree", "shade loving herbs")
        self.done(self.handed_over(self.start()), IDEAS[:1], report={"found": 196, "used": 79, "covered": [
            {"query": "herbs shade loving", "searches": 900}, {"query": "something nobody wrote about", "searches": 5000}]})
        page = self.page()
        self.assertEqual((page["state"], page["title"], page["text"]), (
            "covered", "You’ve already written about this", "People do search for this, and your article already answers them. "
            "A second one would compete with your own."))
        self.assertEqual(page["covered"], [{"query": "herbs shade loving", "searches": 900, "kind": "legacy",
                                            "id": str(article.pk), "title": "Herbs in the shade of a tree"}])
        self.assertEqual((page["ideas"], page["cost"]), ([], "Your 4 points are back."))

    def test_an_article_that_says_it_in_other_words_is_found_by_its_title(self):
        """The search compares meanings. By words alone, nothing connects these two."""
        trees, balcony = self.written("Herbs in the shade of a tree", "shade loving herbs"), self.written("A dark balcony in bloom", "")
        run = self.handed_over(self.start())
        for searches, text in ((None, "Your articles already answer this. A second one would compete with your own."),
                               (70, "People do search for this, and your articles already answer them. "
                                    "A second one would compete with your own.")):
            with self.subTest(text):
                self.done(run, None, status="failed", error_code="NO_OPPORTUNITIES", report={"found": 3, "used": 3, "covered": [
                    {"query": "what grows without sun", "searches": searches, "article": trees.title},
                    {"query": "window box without light", "searches": None, "article": balcony.title},
                    {"query": "moss lawn", "searches": 20, "article": "An article that is gone"}]})
                page = self.page()
                self.assertEqual([(pair["query"], pair["title"]) for pair in page["covered"]], [
                    ("what grows without sun", trees.title), ("window box without light", balcony.title)])
                self.assertEqual((page["state"], page["text"]), ("covered", text))

    def test_some_new_ideas_and_one_line_about_what_was_left_out(self):
        self.written("Herbs in the shade of a tree", "shade loving herbs")
        self.done(self.handed_over(self.start()), IDEAS)
        page = self.page()
        self.assertEqual((page["state"], [idea["note"] for idea in page["ideas"]]), ("ready", ["Already written", None, None]))
        self.assertEqual(page["ideas"][0]["article"]["title"], "Herbs in the shade of a tree")
        self.assertEqual([pair["query"] for pair in page["covered"]], ["shade loving herbs"])

    def test_a_search_that_found_nothing_says_which_kind_of_nothing(self):
        self.written("Herbs in the shade of a tree", "shade loving herbs")
        run = self.handed_over(self.start())
        for report, expected in (
            ({"found": 0}, ("unsearched", "People don’t search for this yet")),
            ({"found": 12, "used": 12, "covered": [{"query": "shade loving herbs", "searches": 480}]},
             ("covered", "You’ve already written about this")),
            ({"found": 12, "used": 0, "covered": []}, ("nothing", "Nothing that fits this time")),
            ({"found": 1, "used": 0, "covered": []}, ("nothing", "Nothing that fits this time")),
        ):
            with self.subTest(expected[0]):
                self.done(run, None, status="failed", report=report, error_code="NO_OPPORTUNITIES")
                page = self.page()
                self.assertEqual((page["state"], page["title"], page["cost"]), (*expected, "Your 4 points are back."))
                if expected[0] == "nothing":
                    one = report["found"] == 1
                    self.assertEqual(page["text"], f"Roo found {'1 search, but it doesn’t fit' if one else '12 searches, but none of them fits'} "
                                                   "your readers. Try other words.")

    def test_only_the_founders_own_words_without_a_number_is_not_an_idea(self):
        """The search falls back on the words it was given. They say nothing about what people search for."""
        self.done(self.handed_over(self.start()), [found("shade herbs", "Shade herbs", None, origin="seed_fallback")])
        page = self.page()
        self.assertEqual((page["state"], page["text"]), (
            "unsearched", "Roo found no searches for “shade herbs” in Australia. It can still make a good article."))

    def test_a_search_that_broke_says_why_and_that_it_cost_nothing(self):
        run = self.handed_over(self.start())
        for code, why in (("DATAFORSEO_UNAVAILABLE", "The service that counts Google searches didn’t answer."),
                          ("INTERNAL_ERROR", "Something went wrong on our side.")):
            with self.subTest(code):
                self.done(run, None, status="failed", error_code=code)
                page = self.page()
                self.assertEqual((page["state"], page["title"], page["text"], page["cost"]), (
                    "failed", "We couldn’t find ideas this time", f"{why} Your 4 points are back. Your idea is saved.", None))
        self.assertEqual(Ledger.objects.filter(kind="REFUND").count(), 1)

    def test_it_isnt_over_before_the_reason_is_there(self):
        """The worker reports the end and then the reason. Whoever reads in between would see the wrong one for good."""
        self.written("Herbs in the shade of a tree", "shade loving herbs")
        run = self.handed_over(self.start())
        report = {"found": 12, "used": 12, "covered": [{"query": "shade loving herbs", "searches": 480}]}
        self.done(run, None, status="failed", report=report)
        page = self.page()
        self.assertEqual((page["state"], len(page["lines"]), page["cost"]), ("looking", 4, None))
        self.done(run, None, status="failed", report=report, error_code="NO_OPPORTUNITIES")
        self.assertEqual(self.page()["state"], "covered")
        self.done(run, None, status="failed")  # Sometimes none comes.
        ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.page()["text"], "Something went wrong on our side. Your 4 points are back. Your idea is saved.")

    def test_nobody_else_opens_it(self):
        self.done(self.handed_over(self.start()), IDEAS)
        other = make_new_journey_org()
        for path in ("article-requests/one/search/", "article-research/worker-1/search/"):
            self.page(path, actor=other.owner, status=404)
            self.page(path, actor=other.owner, query=f"company_id={other.company.pk}", status=404)
        self.page("article-research/nobody-knows/search/", status=404)

    def test_an_article_order_is_not_a_search(self):
        data = {"version": 1, "product": "article", "scope": None, "expectedRevision": 1}
        quote = self.call("post", self.path + "quote/", body=data, contract="ReviewedQuoteResponseV1")["quote"]
        self.call("post", self.path + "order/", key="one", body={**data, "quoteId": quote["quoteId"], "clientRequestId": "one"})
        self.page(status=404)


class WriteAnywayTests(SearchCase):
    def setUp(self):
        super().setUp()
        self.article = WrittenArticle.objects.create(
            organization=self.company.organization, title="Herbs in shade", slug="herbs", category="garden",
            primary_keyword="herbs in shade")
        self.data = {"version": 1, "product": "article", "scope": None, "expectedRevision": 1}

    def test_the_last_check_names_the_article_and_lets_the_founder_write_anyway(self):
        refused = self.call("post", self.path + "quote/", body=self.data, status=409)
        self.assertEqual((refused["code"], refused["detail"], refused["atWork"], refused["article"]), (
            "topic_covered", "One of your articles already covers this.", False,
            {"kind": "legacy", "id": str(self.article.pk), "title": "Herbs in shade"}))
        body = {**self.data, "writeAnyway": True}
        quote = self.call("post", self.path + "quote/", body=body, contract="ReviewedQuoteResponseV1")["quote"]
        order = {"quoteId": quote["quoteId"], "clientRequestId": "one"}
        self.call("post", self.path + "order/", key="one", body={**self.data, **order}, status=409)
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())
        self.call("post", self.path + "order/", key="one", body={**body, **order}, contract="ReviewedReceiptResponseV1")
        self.assertEqual(Ledger.objects.filter(kind="SPEND").count(), 1)

    def test_not_while_the_same_article_is_being_written(self):
        ContentFactoryRun.objects.create(
            run_id="writing", workflow="article_generation", organization=self.company.organization, status="running",
            domain=self.company.organization.domain, run_request={"saved_article": True, "topic": "Herbs in shade",
                                                                  "target_keyword": "Herbs in shade"})
        refused = self.call("post", self.path + "quote/", body={**self.data, "writeAnyway": True}, status=409)
        self.assertEqual((refused["code"], refused["atWork"], refused["article"]), ("topic_covered", True, None))


class EverywhereElseTests(SearchCase):
    def ideas(self):
        return self.call("get", "article-ideas/", contract="ArticleIdeasResponseV1")["ideas"]

    def space(self):
        return self.open()

    def test_ideas_of_all_searches_wait_each_only_once(self):
        self.assertEqual(self.ideas(), [])
        self.done(self.handed_over(self.start()), IDEAS[:2])
        self.done(self.handed_over(self.start(GENERAL, key="two"), "worker-2"), [IDEAS[1], IDEAS[2]])
        self.assertEqual([(idea["runId"], idea["title"]) for idea in self.ideas()], [
            ("worker-2", "Herbs for a dark balcony"), ("worker-2", "Grow mint indoors"), ("worker-1", "Ten herbs that love the shade")])
        ContentFactoryRun.objects.filter(run_id="worker-2").update(created_at=timezone.now() - timedelta(days=1))
        self.assertEqual([idea["title"] for idea in self.ideas()],
                         ["Ten herbs that love the shade", "Herbs for a dark balcony", "Grow mint indoors"])
        WrittenArticle.objects.create(organization=self.company.organization, title="Mint", slug="mint", category="garden",
                                      primary_keyword="grow mint indoors")
        self.assertEqual(len(self.ideas()), 2)

    def test_the_articles_page_and_the_dashboard_say_that_roo_is_looking_and_then_that_ideas_are_ready(self):
        from community_chat.startup_dashboard import task_summary
        self.assertEqual(self.space()["searches"], [])
        row = self.start()
        for handed_over in (False, True):
            run = self.handed_over(row) if handed_over else None
            strip, = self.space()["searches"]
            self.assertEqual((strip["state"], strip["title"], strip["text"], strip["button"], strip["requestId"], strip["count"]),
                             ("looking", "Roo is looking for ideas", "shade herbs", "Watch", "one", None))
        self.assertEqual(task_summary(self.company, self.built.owner)["ideaSearch"], self.space()["searches"][0])
        self.done(run, IDEAS)
        strip, = self.space()["searches"]
        self.assertEqual((strip["state"], strip["title"], strip["button"], strip["count"]),
                         ("ready", "3 ideas are ready", "Pick one", 3))
        ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - timedelta(days=8))
        self.assertEqual(self.space()["searches"], [])

    def test_a_picked_idea_ends_the_offer(self):
        self.done(self.handed_over(self.start()), IDEAS)
        idea = self.page()["ideas"][1]
        brief = self.call("post", "article-briefs/", key="picked", status=201, contract="ArticleBriefResponseV1", body={
            "version": 1, "changes": {**self.workspace["defaults"], "reader": self.brief["reader"], "reviewTitle": idea["title"],
                                      "selection": {key: idea[key] for key in ("runId", "candidateId", "resultRevision")}}})["brief"]
        path, data = f"article-briefs/{brief['id']}/", {"version": 1, "product": "article", "scope": None, "expectedRevision": 1}
        quote = self.call("post", path + "quote/", body=data)["quote"]
        self.call("post", path + "order/", key="write", body={**data, "quoteId": quote["quoteId"], "clientRequestId": "write"})
        self.assertEqual(self.space()["searches"], [])
        self.assertEqual(len(self.ideas()), 2)
        page = self.page()
        self.assertEqual((page["state"], page["ideas"][1]["note"]), ("ready", "Being written now"))

    def test_a_search_without_ideas_is_told_for_a_day(self):
        run = self.done(self.handed_over(self.start()), None, status="failed", error_code="DATAFORSEO_UNAVAILABLE")
        strip, = self.space()["searches"]
        self.assertEqual((strip["state"], strip["title"], strip["button"]), ("nothing", "We couldn’t find ideas this time", "See why"))
        ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(self.space()["searches"], [])

    def test_the_button_has_its_price_and_says_what_is_missing(self):
        offer = self.space()["ideaOffer"]
        self.assertEqual((offer["blocked"], offer["usually"], [choice["text"] for choice in offer["choices"]][:4]),
                         (None, "Finding ideas takes 1 to 3 minutes.", ["1 point", "2 points", "3 points", "4 points"]))
        self.assertEqual({choice["short"] for choice in offer["choices"]}, {None})
        self.assertTrue(offer["suggests"])
        with override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True):
            offer = self.space()["ideaOffer"]
            self.assertEqual([choice["text"] for choice in offer["choices"]][3:5], ["Free", "5 points"])
        other = make_new_journey_org()
        with patch("content_factory.reviewed_orders._balance", side_effect=(1, 7)):
            shorts = [self.call("get", "article-workspace/", actor=other.owner, query=f"company_id={other.company.pk}",
                                contract="ReviewedWorkspaceV1")["ideaOffer"]["choices"][3]["short"] for _ in range(2)]
        self.assertEqual(shorts, ["Finding 4 ideas costs 4 points. You have 1.",
                                  "Finding 4 ideas costs 4 points, and you need 10 in your account to start. You have 7."])

    def test_older_apps_get_exactly_what_they_know(self):
        self.start()
        for accept in ("application/json", "application/json, application/vnd.mlai.article-options+json"):
            self.factory.defaults["HTTP_ACCEPT"] = accept
            self.assertFalse({"searches", "ideaOffer"} & set(self.space()))

    def test_what_stands_in_the_way_is_said_before_the_press(self):
        with patch("content_factory.service_capabilities.reviewed_start_enabled", side_effect=lambda name: name == "article"):
            self.assertEqual(self.space()["ideaOffer"]["blocked"]["kind"], "paused")
        with patch("content_factory.founder_journey_cohort.organization_has_website", return_value=False):
            blocked = self.space()["ideaOffer"]["blocked"]
        self.assertEqual(blocked, {"kind": "address", "text": "Roo needs your website address to see what you’ve written."})

    def test_roo_only_offers_to_suggest_when_it_knows_something_to_start_from(self):
        """A new startup has told us nothing yet. The page doesn't offer what its order would refuse."""
        other = make_new_journey_org()
        new = {"actor": other.owner, "query": f"company_id={other.company.pk}"}
        space = self.call("get", "article-workspace/", contract="ReviewedWorkspaceV1", **new)
        self.assertFalse(space["ideaOffer"]["suggests"])
        brief = self.call("post", "article-briefs/", key="new", status=201, contract="ArticleBriefResponseV1", **new, body={
            "version": 1, "changes": {**space["defaults"], "reader": ONCE, "reviewTitle": "Herbs in shade"}})
        refused = self.call("post", f"article-briefs/{brief['brief']['id']}/quote/", status=409, **new, body={
            "version": 1, "product": "research", "scope": GENERAL, "expectedRevision": 1})
        self.assertEqual(refused["code"], "research_seed_required")

    def test_reading_changes_nothing(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.done(self.handed_over(self.start()), IDEAS)
        idea_search.usual_seconds()
        for read in (self.page, self.ideas, self.space):
            with CaptureQueriesContext(connection) as queries:
                read()
            for query in queries:
                self.assertNotRegex(query["sql"], r"^(INSERT|UPDATE|DELETE)|FOR (NO KEY )?UPDATE")
            self.assertLess(len(queries), 90, [query["sql"][:90] for query in queries][-5:])


@override_settings(MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=True, MY_STARTUP_TURN_REMINDERS_ENABLED=False,
                   COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test")
class MessageTests(SearchCase):
    """What MLAI Chat writes to a founder once their search is over."""

    def setUp(self):
        super().setUp()
        cache.delete("founder-transitions:cursor")
        self.address = f"https://chat.example.test/my-startup/articles/ideas?company_id={self.company.pk}&runId="

    def told(self):
        """The messages about searches that the sweep has queued so far. Nothing leaves the test."""
        with patch.object(transitions, "drain", return_value={}):
            transitions.run_transition_sweep()
        self.config = OrganizationContentConfig.objects.get(organization=self.company.organization)
        kept = self.config.pillar_strategy.get("founder_notices", {}).get("outbox", {}).values()
        return [notice for notice in kept if notice["channel"] == "dm" and notice["item"].startswith("research:")]

    def test_three_ideas_with_their_numbers_and_a_way_to_each(self):
        self.done(self.handed_over(self.start()), IDEAS, status="awaiting_confirmation")
        first, second, third = self.page()["ideas"]
        notice, = self.told()
        pick = f"https://chat.example.test/my-startup/runs/worker-1?company_id={self.company.pk}&topic_selection=1&topic="
        self.assertEqual(transitions._chat_text(notice), "\n".join([
            "**Your 3 ideas are ready.** You asked about “shade herbs”.", "",
            "**1. Ten herbs that love the shade**",
            "Roo’s pick. 480 searches a month. Doubled in six months. Some competition.",
            f"[Write this one]({pick}{escaped(first['candidateId'], safe='')})", "",
            "**2. Herbs for a dark balcony**", "170 searches a month. Growing. Little competition.",
            f"[Write this one]({pick}{escaped(second['candidateId'], safe='')})", "",
            "**3. Grow mint indoors**", "30 searches a month. Steady. Little competition.",
            f"[Write this one]({pick}{escaped(third['candidateId'], safe='')})", "",
            "Nothing is written until you pick one.", "", f"[See all 3 ideas]({self.address}worker-1)"]))
        self.assertEqual(len(self.told()), 1, "one search is told once")

    def test_a_search_without_new_ideas_is_told_once_and_only_to_whoever_asked(self):
        WrittenArticle.objects.create(organization=self.company.organization, title="Herbs in the shade of a tree",
                                      slug="shade", category="garden", primary_keyword="shade loving herbs")
        run = self.handed_over(self.start())
        report = {"found": 12, "used": 12, "covered": [{"query": "shade loving herbs", "searches": 480}]}
        self.assertEqual(self.told(), [])
        self.done(run, None, status="failed", report=report)
        self.assertEqual(self.told(), [], "the reason isn't there yet")
        self.done(run, None, status="failed", error_code="NO_OPPORTUNITIES", report=report)
        notice, = self.told()
        self.assertEqual(transitions._chat_text(notice), (
            "**No new ideas about “shade herbs” this time.** People do search for this, and your article “Herbs in the shade "
            f"of a tree” already answers them. Your 4 points are back.\n\n[See what you can do]({self.address}worker-1)"))
        self.assertEqual(len(self.told()), 1)
        now = timezone.now()
        self.assertEqual(transitions._current(self.config, notice, now=now), self.built.owner)
        ContentFactoryRun.objects.filter(pk=run.pk).update(run_request={
            **run.run_request, "roo_points_requested_by_user_id": make_new_journey_org().owner.pk})
        self.assertIsNone(transitions._current(self.config, notice, now=now), "a colleague's search is theirs")

    def test_a_search_that_broke_says_so_in_the_words_of_its_page(self):
        self.done(self.handed_over(self.start()), None, status="failed", error_code="DATAFORSEO_UNAVAILABLE")
        notice, = self.told()
        self.assertEqual((notice["subject"], notice["body"]), (
            "We couldn’t find ideas this time", "The service that counts Google searches didn’t answer. Your 4 points are "
            "back. Your idea is saved."))

    def test_nothing_is_told_about_a_search_that_was_stopped_used_or_is_long_over(self):
        run = self.handed_over(self.start())
        self.done(run, None, status="cancelled")
        self.assertEqual(self.told(), [])
        self.done(run, None, status="failed", error_code="INTERNAL_ERROR")
        ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(self.told(), [])


@override_settings(ROO_API_KEY="synthetic")
class UsedUpTests(SearchCase):
    """What the search asks while it runs: which of these topics can't be picked any more."""

    TOPICS = [{"keyword": "shade loving herbs", "title": "Herbs that love the shade"}, {"keyword": "grow mint indoors", "title": None},
              {"keyword": "basil in winter", "title": "Basil in winter"}]

    def setUp(self):
        super().setUp()
        org = self.company.organization
        WrittenArticle.objects.create(organization=org, title="Herbs in the shade of a tree", slug="shade", category="garden",
                                      primary_keyword="herbs that love shade")
        ResearchedKeyword.objects.create(organization=org, keyword="grow mint indoors", status="skipped")

    def ask(self, status=200, **body):
        answer = APIClient().post("/api/seo/topics/used-up/", {
            "domain": self.company.organization.domain, "topics": self.TOPICS, **body}, format="json",
            HTTP_X_API_KEY="synthetic")
        self.assertEqual(answer.status_code, status, answer.content)
        return answer.json()

    def test_it_is_the_rule_of_the_page(self):
        row = self.start()
        covered = {"index": 0, "reason": "already_covered", "article": "Herbs in the shade of a tree"}
        for how in ({"client_request_id": row.client_request_id}, {"run_id": self.handed_over(row).run_id}):
            self.assertEqual(self.ask(**how), {"used_up": [covered]}, "an old skip doesn't stand in a founder's way")
        # Nobody asked for the daily research. What was skipped once isn't suggested again.
        self.assertEqual(self.ask(), {"used_up": [covered, {"index": 1, "reason": "skipped", "article": None}]})

    def test_a_question_that_makes_no_sense_is_refused(self):
        for body in ({"topics": None}, {"topics": [{"title": "No keyword"}]}, {"topics": [{"keyword": "x"}] * 1001},
                     {"topics": [{"keyword": "x", "title": 7}]}):
            self.ask(status=400, **body)
        self.ask(status=404, domain="nobody.example.test")
        self.assertEqual(self.ask(topics=[]), {"used_up": []})
        refused = APIClient().post("/api/seo/topics/used-up/", {"topics": []}, format="json", HTTP_X_API_KEY="wrong")
        self.assertEqual(refused.status_code, 403)
