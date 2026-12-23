"""Keeping, changing and opening articles, on a real database."""
from datetime import timedelta
import json
from unittest import mock
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from content_factory.founder_journey_testing import make_new_journey_org
from content_factory.models import OrganizationContentConfig
from founder_articles import asked, lease, publishing, runs, store, website
from founder_articles.edits import changed
from founder_articles.models import Article, ArticleEdit
from founder_articles.tests.sample import MISSING, STORE, article, part, without_pictures
from founder_articles.writer import Answer
from roo.permissions import InsufficientBalanceError
from workflow_runs.models import ContentFactoryRun


def press():
    return uuid4().hex


def text(words):
    return {"kind": "text", "text": words}


def written(*parts):
    """The writer's answer to a change that was asked for: the parts that go in the place of one."""
    return Answer(200, {"status": "done", "result": {"parts": list(parts)}})


class _WithArticle(TestCase):
    def setUp(self):
        made = make_new_journey_org()
        self.user, self.company, self.organization = made.owner, made.company, made.organization
        self.run_ = ContentFactoryRun.objects.create(run_id=f"run-{uuid4().hex[:12]}", workflow="article_generation", status="completed",
                                                     domain=self.organization.domain, organization=self.organization)
        self.article = store.keep(self.run_, article())
        self.client_ = APIClient()
        self.client_.force_authenticate(self.user)

    def url(self, rest="", *, article_id=None):
        return f"/api/v1/my-startup/articles/{article_id or self.article.pk}{rest}?company_id={self.company.pk}"

    def ask(self, action, **data):
        return self.client_.post(self.url(f"/page/{action}"), data, format="json")

    def words(self, html, *, number=0, part_id="intro", name=None):
        return self.ask("edits", number=number, press=name or press(), commands=[{"do": "words", "part": part_id, "at": "text", "html": html}])


class SavingTests(_WithArticle):
    def test_a_run_has_one_article_and_a_second_hand_over_changes_nothing(self):
        self.words("Mine.")
        again = store.keep(self.run_, article(title="Something else"))
        self.assertEqual((again.pk, again.document["title"], again.number), (self.article.pk, "How to pick a street tree", 1))

    def test_an_article_nobody_was_chosen_for_carries_the_name_of_the_startup(self):
        def name():
            Article.objects.all().delete()
            return store.keep(self.run_, article(author={})).document["author"]["name"]

        self.assertEqual(self.article.document["author"]["name"], "Ada Lovelace")
        self.assertEqual(name(), self.organization.name)
        OrganizationContentConfig.objects.filter(organization=self.organization).update(brand_name="Banksia & Co")
        self.assertEqual(name(), "Banksia & Co")

    def test_a_save_is_kept_once_however_often_it_is_sent(self):
        name = press()
        first, second = self.words("Mine.", name=name), self.words("Mine.", name=name)
        self.assertEqual((first.status_code, second.status_code, second.data["number"]), (200, 200, 1))
        self.assertEqual(ArticleEdit.objects.count(), 1)
        self.assertIn("Mine.", second.data["parts"]["intro"])

    def test_two_people_on_different_parts_both_count_and_on_the_same_part_the_second_is_told(self):
        self.assertEqual(self.words("Theirs.").status_code, 200)
        self.assertEqual(self.words("Mine", part_id="why").status_code, 200)
        refused = self.words("Mine.")
        self.assertEqual((refused.status_code, refused.data["number"]), (409, 2))
        self.assertIn("Theirs.", refused.data["body"])
        self.assertEqual(self.words("Mine.", number=2).status_code, 200)

    def test_undo_and_redo(self):
        self.words("Mine.")
        undone = self.ask("undo", press=press())
        self.assertEqual((undone.data["number"], undone.data["undo"], undone.data["redo"], undone.data["changed"]), (2, False, True, ["intro"]))
        self.assertIn("Councils plant", undone.data["body"])
        redone = self.ask("redo", press=press())
        self.assertIn("Mine.", redone.data["body"])
        self.assertEqual(self.ask("redo", press=press()).status_code, 409)
        self.assertEqual(list(ArticleEdit.objects.values_list("number", "kind", "takes_back")), [(3, "redo", 2), (2, "undo", 1), (1, "edit", None)])

    def test_what_cannot_be_kept_is_refused_with_words(self):
        for data in ({"commands": []}, {"commands": [{"do": "words", "part": "title", "html": ""}]}, {"commands": "x"},
                     {"commands": [{"do": "keep-picture", "id": "x1", "picture": {"url": STORE + "x.webp"}}]}):
            answer = self.ask("edits", number=0, press=press(), **data)
            self.assertEqual(answer.status_code, 400, data)
            self.assertTrue(answer.data["detail"])
        self.assertEqual(self.ask("edits", number="0", press=press(), commands=[]).status_code, 400)
        self.assertEqual(self.ask("edits", number=0, press="short", commands=[]).status_code, 400)
        self.assertEqual(self.client_.post(self.url("/page/drop"), {}, format="json").status_code, 404)

    def test_only_the_startup_of_the_article_can_open_or_change_it(self):
        other = make_new_journey_org()
        stranger = APIClient()
        stranger.force_authenticate(other.owner)
        for company in (other.company, self.company):
            address = f"/api/v1/my-startup/articles/{self.article.pk}"
            self.assertEqual(stranger.get(f"{address}?company_id={company.pk}").status_code, 404)
            self.assertEqual(stranger.post(f"{address}/page/undo?company_id={company.pk}", {"press": press()}, format="json").status_code, 404)
            self.assertEqual(stranger.get(f"{address}/copy?company_id={company.pk}").status_code, 404)
            self.assertEqual(stranger.post(f"{address}/prepare?company_id={company.pk}", {}, format="json").status_code, 404)
        self.assertIn(APIClient().get(self.url()).status_code, (401, 403))


class OpeningTests(_WithArticle):
    def test_the_page_opens_from_its_address_alone_and_only_for_a_while(self):
        described = self.client_.get(self.url()).data
        self.assertEqual((described["title"], described["number"], described["notice"], described["notes"]),
                         ("How to pick a street tree", 0, website.PLAIN_PAGE["not_connected"], 1))
        address = described["page"]["url"]
        # Without a host: behind a proxy this server may take itself for another one than the app asked.
        self.assertTrue(address.startswith("/api/v1/my-startup/article-page/"), address)
        opened = APIClient().get(address)
        html = opened.content.decode()
        self.assertEqual(opened.status_code, 200)
        self.assertIn("Councils plant <strong>thousands</strong>", html)
        self.assertIn(described["page"]["key"], html)
        self.assertIn("sandbox allow-scripts", opened["Content-Security-Policy"])
        self.assertEqual((opened["Cache-Control"], opened["Referrer-Policy"]), ("private, no-store", "no-referrer"))
        self.assertNotIn("X-Frame-Options", opened)
        with mock.patch.object(lease, "LIFETIME", -1):
            self.assertEqual(APIClient().get(address).status_code, 410)
        self.assertEqual(APIClient().get("/api/v1/my-startup/article-page/forged/").status_code, 410)

    def test_the_address_stops_when_the_person_leaves_the_startup(self):
        address = self.client_.get(self.url()).data["page"]["url"]
        self.user.is_active = False
        self.user.save()
        self.assertEqual(APIClient().get(address).status_code, 410)

    def test_a_website_that_is_broken_or_not_connected_changes_nothing_but_the_picture(self):
        with mock.patch.object(website, "_adapter", side_effect=RuntimeError("down")):
            described = self.client_.get(self.url())
            self.assertEqual((described.status_code, described.data["notice"]), (200, website.PLAIN_ELSE))
            self.assertEqual(self.words("Still saved.").status_code, 200)
            prepared = self.client_.post(self.url("/prepare"), {}, format="json")
            self.assertEqual((prepared.status_code, prepared.data["check"]), (200, None))

    def test_a_marked_sentence_waits_for_the_founder_and_nothing_else_does(self):
        self.assertIn("One place", publishing.not_ready(self.article))
        with mock.patch.object(website, "start_check") as started:
            self.client_.post(self.url("/prepare"), {}, format="json")
            started.assert_not_called()
            note = self.article.document["notes"][0]
            settled = self.ask("edits", number=0, press=press(), commands=[{"do": "settle", "part": note["part"], "words": note["words"]}])
            self.assertEqual((settled.status_code, settled.data["notReady"], settled.data["notes"]), (200, "", []))
            started.return_value = {"state": "checking"}
            self.assertEqual(self.client_.post(self.url("/prepare"), {}, format="json").data["check"], {"state": "checking"})
            self.assertEqual(started.call_args.args[1]["version"], settled.data["version"])
        self.assertIn("One place", self.ask("undo", press=press()).data["notReady"])
        self.assertEqual(self.words("Another opening.").data["notReady"], "")

    def test_the_screen_says_why_the_page_does_not_look_like_the_website(self):
        with mock.patch.object(website, "state_of", return_value={"state": "getting_ready"}):
            self.assertIn("Once your website is ready", self.client_.get(self.url()).data["notice"])
        with mock.patch.object(website, "look_of", return_value=mock.Mock(of_website=True)):
            self.assertEqual(self.client_.get(self.url()).data["notice"], "")

    def test_the_whole_article_can_be_copied_as_it_is_now(self):
        self.words("Copied <b>opening</b>.")
        copied = self.client_.get(self.url("/copy")).data
        self.assertTrue(copied["text"].startswith("# How to pick a street tree\n\n!["))
        self.assertIn("Copied **opening**.", copied["text"])
        self.assertTrue(copied["html"].startswith("<h1>How to pick a street tree</h1>\n<p><img src="))
        self.assertIn("Copied <strong>opening</strong>.", copied["html"])

    def test_the_version_follows_the_words(self):
        first = self.client_.get(self.url()).data["version"]
        self.assertEqual(publishing.package_of(self.article)["version"], first)
        self.assertNotEqual(self.words("One more change.").data["version"], first)
        self.assertEqual(self.ask("undo", press=press()).data["version"], first)
        self.assertEqual(list(publishing.of(self.article.organization)), [self.article])

    def test_a_list_of_articles_reads_and_works_out_each_of_them_once(self):
        with mock.patch.object(publishing, "version_of", wraps=publishing.version_of) as worked_out:
            for _ in range(3):
                [listed] = publishing.of(self.organization)
                with self.assertNumQueries(1 if _ == 0 else 0):
                    self.assertEqual(publishing.version(listed), publishing.package_of(self.article)["version"])
                    self.assertEqual(publishing.marked_places(listed), 1)
            self.assertEqual(worked_out.call_count, 1)
        with self.assertNumQueries(1):
            [row] = publishing.listed(self.organization)
        self.assertEqual((row["id"], row["runId"], row["title"], row["picture"]),
                         (str(self.article.pk), self.run_.run_id, "How to pick a street tree", STORE + "hero.webp"))
        Article.objects.filter(pk=self.article.pk).update(document=without_pictures())
        self.assertEqual(publishing.listed(self.organization)[0]["picture"], "", "the main picture could not be made")


class AskedTests(_WithArticle):
    def setUp(self):
        super().setUp()
        self.answers = {}
        for name, does in (("ask", lambda request: self.sent.append(json.loads(json.dumps(request))) or Answer(202, {})),
                           ("result", lambda job: self.answers.get(job, Answer(200, {"status": "working"})))):
            patcher = mock.patch(f"founder_articles.asked.writer.{name}", side_effect=does)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sent = []

    def test_a_part_is_written_again_and_can_be_undone(self):
        name = press()
        started = self.ask("change", part="intro", words="Shorter", press=name)
        self.assertEqual((started.status_code, started.data["working"]), (202, {"intro": "rewrite"}))
        self.assertEqual((self.sent[0]["part"]["text"], self.sent[0]["words"], self.sent[0]["job"]), (part(article(), "intro")["text"], "Shorter", name))
        self.assertEqual(self.ask("change", part="intro", words="Again", press=press()).status_code, 409)
        self.assertEqual(self.ask("latest", number=0).data["working"], {"intro": "rewrite"})
        self.answers[name] = written(text("Trees **last**."), text("A second one."))
        latest = self.ask("latest", number=0)
        self.assertEqual((latest.data["working"], latest.data["number"], len(latest.data["changed"])), ({}, 1, 2))
        self.assertIn("Trees <strong>last</strong>.", latest.data["body"])
        self.assertIn("Councils plant", self.ask("undo", press=press()).data["body"])

    def test_the_title_and_the_description_are_written_again_too(self):
        title, description = press(), press()
        self.assertEqual(self.ask("change", part="title", words="Shorter", press=title).status_code, 202)
        self.ask("change", part="description", words="Mention Melbourne", press=description)
        self.assertEqual([request["part"] for request in self.sent], [{"kind": "title", "text": article()["title"]}, {"kind": "description", "text": article()["description"]}])
        self.assertEqual(len(self.sent[0]["near"]), 3, "how the article begins")
        self.answers.update({title: written({"kind": "title", "text": "Pick a **street** tree"}),
                             description: written({"kind": "description", "text": "For Melbourne. And beyond."})})
        latest = self.ask("latest", number=0)
        self.assertEqual((latest.data["working"], latest.data["around"]["title"], latest.data["around"]["description"]),
                         ({}, "Pick a street tree", "For Melbourne. And beyond."))
        self.ask("undo", press=press())
        self.assertEqual(self.ask("undo", press=press()).data["around"]["title"], article()["title"])
        self.assertEqual(self.ask("change", part="author", words="Shorter", press=press()).status_code, 409)

    def test_whatever_the_writer_gives_back_goes_in_the_place_of_the_part_and_undo_brings_it_back(self):
        steps = {"kind": "list", "ordered": True, "items": ["Look at the **spot**.", "Pick a tree."]}
        table = {"kind": "table", "head": ["Tree"], "rows": [["Gum"]]}
        question = {"kind": "question", "question": "How often?", "items": ["Daily."]}
        for part_id, given, kept in (
                ("intro", [steps], [{**steps, "id": "intro"}]),
                ("why", [text("Trees cool a street.")], [{**text("Trees cool a street."), "id": "why"}]),
                ("steps", [{"kind": "heading", "text": "In short"}, steps], [{"kind": "heading", "text": "In short", "level": 2}, {**steps, "id": "steps"}]),
                ("sizes", [table, text("In metres.")], [{**table, "id": "sizes"}, text("In metres.")]),
                ("often", [question], [{**question, "id": "often"}]),
                ("tip", [], [])):
            with self.subTest(part_id):
                name, before = press(), Article.objects.get().document
                at = [item["id"] for item in before["parts"]].index(part_id)
                self.assertEqual(self.ask("change", part=part_id, words="Another way, please", press=name).status_code, 202)
                self.assertEqual({**self.sent[-1]["part"], "id": part_id}, before["parts"][at])
                self.answers[name] = written(*given)
                latest = self.ask("latest", number=0)
                self.assertEqual((latest.data["working"], latest.data["failed"]), ({}, {}))
                after = Article.objects.get().document["parts"]
                self.assertEqual(after[at:at + len(kept)], [{"id": item["id"], **new} for item, new in zip(after[at:], kept)])
                self.assertEqual(after[:at] + after[at + len(kept):], before["parts"][:at] + before["parts"][at + 1:])
                self.ask("undo", press=press())
                self.assertEqual(Article.objects.get().document, before)

    def test_words_typed_meanwhile_stay_and_a_part_that_is_gone_is_left_alone(self):
        name = press()
        self.ask("change", part="intro", words="Shorter", press=name)
        self.ask("edits", number=0, press=press(), commands=[{"do": "remove", "part": "intro"}])
        self.answers[name] = written(text("Trees."))
        latest = self.ask("latest", number=1)
        self.assertEqual((latest.data["working"], latest.data["number"]), ({}, 1))

    def test_a_failure_is_told_and_can_be_tried_again(self):
        name = press()
        self.ask("change", part="intro", words="Shorter", press=name)
        self.answers[name] = Answer(200, {"status": "failed"})
        self.assertEqual(set(self.ask("latest", number=0).data["failed"]), {"intro"})
        self.assertEqual(self.ask("change", part="intro", words="Shorter", press=press()).status_code, 202)

    def test_the_founder_reads_what_is_missing_when_the_writer_says_so(self):
        name = press()
        self.ask("change", part="intro", words="Say how many trees", press=name)
        self.answers[name] = Answer(200, {"status": "failed", "reason": "We don't know how many trees.\n Add the number and ask again."})
        self.assertEqual(self.ask("latest", number=0).data["failed"], {"intro": "We don't know how many trees. Add the number and ask again."})
        self.assertEqual(self.client_.get(self.url()).data["failed"], {"intro": "We don't know how many trees. Add the number and ask again."})

    def test_what_was_asked_for_is_finished_when_nobody_comes_back(self):
        done, failed = press(), press()
        self.ask("change", part="intro", words="Shorter", press=done)
        self.ask("change", part="why", words="Shorter", press=failed)
        self.answers.update({done: written(text("Trees.")), failed: Answer(200, {"status": "failed"})})
        now = timezone.now()
        self.assertEqual(runs.collect(now)["settled"], 1)
        self.article.refresh_from_db()
        self.assertEqual((part(self.article.document, "intro")["text"], set(self.article.working)), ("Trees.", {"why"}))
        runs.collect(now + timedelta(days=8))
        self.article.refresh_from_db()
        self.assertEqual(self.article.working, {}, "old news of a change that could not be made is dropped")

    def test_a_change_that_never_comes_back_is_given_up(self):
        name = press()
        self.ask("change", part="intro", words="Shorter", press=name)
        about = {**Article.objects.get().working["intro"], "at": (timezone.now() - timedelta(minutes=16)).isoformat()}
        Article.objects.update(working={"intro": about})
        self.assertEqual(set(self.ask("latest", number=0).data["failed"]), {"intro"})

    def test_a_request_that_never_arrived_is_sent_again(self):
        name = press()
        self.ask("change", part="intro", words="Shorter", press=name)
        self.answers[name] = Answer(404, {})
        self.ask("latest", number=0)
        self.assertEqual([request["job"] for request in self.sent], [name, name])

    def test_a_picture_that_can_no_longer_be_paid_is_told_and_the_article_still_opens(self):
        name = press()
        self.answers[name] = Answer(404, {})
        about = {"kind": "picture", "job": name, "words": "A wattle", "at": timezone.now().isoformat(), "user": self.user.pk, "cost": 2}
        Article.objects.update(working={"map": about})
        with mock.patch("roo.services.PointsService.spend", side_effect=InsufficientBalanceError("not enough")):
            opened = self.client_.get(self.url())
        self.assertEqual((opened.status_code, opened.data["working"], opened.data["failed"]),
                         (200, {}, {"map": "A new picture uses 2 Roo Points, and you have fewer than that."}))
        self.assertEqual(self.sent, [])

    def test_a_new_picture_is_charged_once_and_paid_back_when_it_fails(self):
        with mock.patch("founder_articles.asked.picture_cost", return_value=2), mock.patch("roo.services.PointsService.spend") as spend, \
                mock.patch("roo.services.PointsService.refund") as refund, mock.patch("roo.models.Ledger.objects") as ledger:
            ledger.filter.return_value.exists.return_value = True
            name = press()
            self.assertEqual(self.ask("picture", part="main-picture", words="A wattle", press=name).status_code, 202)
            self.assertEqual((spend.call_args.kwargs["delta"], self.sent[0]["picture"]["asked"]), (2, "A young gum tree beside a road"))
            self.answers[name] = Answer(200, {"status": "done", "result": {"picture": {"url": STORE + "new.webp", "alt": "A wattle", "asked": "A wattle"}}})
            latest = self.ask("latest", number=0)
            self.assertEqual(latest.data["around"]["main-picture.url"], STORE + "new.webp")
            refund.assert_not_called()
            second = press()
            self.ask("picture", part="map", words="", press=second)
            self.answers[second] = Answer(200, {"status": "failed", "reason": "Try to describe it another way."})
            self.assertEqual(self.ask("latest", number=1).data["failed"], {"map": "Try to describe it another way. Any points were returned."})
            self.assertEqual(refund.call_args.kwargs["original_spend_key"], f"founder-article:{second}:charge")
        self.assertEqual(asked.picture_price(self.organization) == "" or "Roo Point" in asked.picture_price(self.organization), True)

    def picture(self, name, url="new.webp"):
        self.answers[name] = Answer(200, {"status": "done", "result": {"picture": {"url": STORE + url, "alt": "A wattle", "asked": "A wattle"}}})
        return self.ask("latest", number=Article.objects.get().number).data

    def test_a_picture_that_is_still_missing_is_made_at_no_cost(self):
        Article.objects.update(document=without_pictures())
        with mock.patch("founder_articles.asked.picture_cost", return_value=2), mock.patch("roo.services.PointsService.spend") as spend, \
                mock.patch("roo.services.PointsService.refund") as refund:
            failed, name = press(), press()
            self.assertEqual(self.ask("picture", part="map", words="", press=failed).status_code, 202)
            self.assertEqual(self.sent[0]["picture"], {"asked": MISSING["asked"], "alt": "", "caption": "Noon"})
            self.answers[failed] = Answer(200, {"status": "failed"})
            self.assertEqual(set(self.ask("latest", number=0).data["failed"]), {"map"})
            self.ask("picture", part="map", words="", press=name)
            self.assertEqual(len(self.picture(name)["notes"]), 2)
            self.assertEqual(part(Article.objects.get().document, "map")["picture"], "pic-" + name[:16].lower())
            spend.assert_not_called()
            refund.assert_not_called()
            # Another one instead of it is a new picture like any other.
            self.ask("picture", part="map", words="A wattle", press=press())
            self.assertEqual(spend.call_args.kwargs["delta"], 2)

    @mock.patch("founder_articles.asked.picture_cost", return_value=0)
    def test_a_picture_is_added_after_a_part_and_undo_takes_it_out(self, _cost):
        name = press()
        self.assertEqual(self.ask("picture", part="intro", words="", add=True, press=press()).status_code, 400)
        self.assertEqual(self.ask("picture", part="intro", words="A wattle", add=True, press=name).data["working"], {"intro": "add"})
        self.assertEqual((self.sent[0]["kind"], self.sent[0]["place"], self.sent[0]["picture"]), ("picture", "body", {"asked": "", "alt": "", "caption": ""}))
        self.assertIn(STORE + "new.webp", self.picture(name)["body"])
        parts = Article.objects.get().document["parts"]
        self.assertEqual([each["kind"] for each in parts[:3]], ["text", "picture", "heading"])
        self.assertNotIn(STORE + "new.webp", self.ask("undo", press=press()).data["body"])

    @mock.patch("founder_articles.asked.picture_cost", return_value=0)
    def test_an_article_without_a_main_picture_gets_one(self, _cost):
        Article.objects.update(document=article(main_picture=""))
        name = press()
        self.assertEqual(self.ask("picture", part="main-picture", words="A wattle", press=name).status_code, 202)
        self.assertEqual((self.sent[0]["place"], self.sent[0]["picture"]["asked"]), ("main", ""))
        self.assertEqual(self.picture(name)["around"]["main-picture.url"], STORE + "new.webp")
        self.assertEqual(self.ask("undo", press=press()).data["around"]["main-picture.url"], "")

    @mock.patch("founder_articles.asked.picture_cost", return_value=0)
    def test_a_founder_who_chose_real_photos_keeps_getting_them(self, _cost):
        self.ask("picture", part="map", words="A wattle", press=press())
        self.run_.run_request = {"image_source": "stock"}
        self.run_.save(update_fields=["run_request"])
        self.ask("picture", part="main-picture", words="A wattle", press=press())
        self.assertEqual([request["stock"] for request in self.sent], [False, True])

    def test_a_picture_that_costs_more_than_the_founder_has_is_not_started(self):
        with mock.patch("founder_articles.asked.picture_cost", return_value=2), \
                mock.patch("roo.services.PointsService.spend", side_effect=InsufficientBalanceError("not enough")):
            answer = self.ask("picture", part="map", words="A wattle", press=press())
        self.assertEqual((answer.status_code, answer.data["detail"]), (402, "A new picture uses 2 Roo Points, and you have fewer than that."))
        self.assertEqual((self.sent, Article.objects.get().working), ([], {}))

    def test_there_is_an_end_to_changes_in_one_day(self):
        with mock.patch.object(asked, "A_DAY", 1):
            name = press()
            self.ask("change", part="intro", words="Shorter", press=name)
            self.answers[name] = Answer(200, {"status": "failed"})
            self.ask("latest", number=0)
            answer = self.ask("change", part="why", words="Shorter", press=press())
            Article.objects.update(document=without_pictures())
            missing = self.ask("picture", part="map", words="", press=press())
            with mock.patch("founder_articles.asked.picture_cost", return_value=2), mock.patch("roo.services.PointsService.spend"):
                paid = self.ask("picture", part="intro", words="A wattle", add=True, press=press())
        self.assertEqual((answer.status_code, missing.status_code, paid.status_code), (429, 429, 202))
        self.assertIn("You can keep typing", answer.data["detail"])

    def test_an_answer_that_cannot_be_used_counts_as_a_failure(self):
        for result in ({}, {"parts": "words"}, {"parts": [text(" ")]}, {"parts": [{"kind": "picture", "picture": "hero"}]}, {"parts": [{"kind": "music"}]}):
            name = press()
            self.ask("change", part="points", words="Shorter", press=name)
            self.answers[name] = Answer(200, {"status": "done", "result": result})
            self.assertEqual(set(self.ask("latest", number=0).data["failed"]), {"points"}, result)
        self.assertEqual(Article.objects.get().document, article())


class HistoryTests(_WithArticle):
    def test_the_history_holds_the_words_before_and_after(self):
        self.words("Mine.")
        row = ArticleEdit.objects.get()
        self.assertEqual(row.change["parts"]["intro"]["after"]["text"], "Mine.")
        self.assertEqual(row.made_by, self.user)
        self.assertEqual(changed(article(), [{"do": "words", "part": "intro", "at": "text", "html": "Mine."}]).change, row.change)
        self.assertEqual(Article.objects.get().number, 1)
