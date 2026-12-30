"""Keeping, changing and opening articles, on a real database."""
from base64 import b64encode
from datetime import timedelta
from functools import partial
import gzip
from io import BytesIO
import json
import random
from unittest import mock
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from content_factory.founder_journey_testing import make_new_journey_org
from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from founder_articles import asked, lease, own_picture, publishing, runs, store, website
from founder_articles.edits import changed
from founder_articles.models import Article, ArticleEdit
from founder_articles.tests.sample import MISSING, STORE, article, covered, part, without_pictures
from founder_articles.tests.test_page import site
from founder_articles.writer import Answer
from PIL import Image, ImageDraw
from roo.permissions import InsufficientBalanceError
from website_adapter import publishing as website_publishing
from website_adapter.models import WebsiteChange, WebsiteJob, WebsiteSetup
from website_adapter.publishing import CantPublish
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

    def test_a_change_beside_an_e_mail_address_never_saves_a_cover_of_it(self):
        """On a real website a paragraph lost its address that way, and a dead link took its place."""
        us = "ada@trees.example"
        places = {("intro", "text"): f"Write to {us}. ", ("why", "text"): f"Ask {us} ", ("points", "items.1"): f"Or {us} ", ("sizes", "rows.0.1"): f"{us} ",
                  ("often", "items.0"): f'<a href="mailto:{us}">Ada</a> knows. ', ("often", "question"): f"May I write to {us}? ",
                  ("code", "text"): f"to {us} ", ("book", "text"): f"Write to {us} ", ("shade", "caption"): f"By {us} "}
        parts = {"shade": "map"}
        commands = [{"do": "words", "part": parts.get(name, name), "at": at, "html": covered(html) + "And more."} for (name, at), html in places.items()]
        saved = self.ask("edits", number=0, press=press(), commands=commands)
        self.assertEqual(saved.status_code, 200, saved.data)
        self.article.refresh_from_db()
        kept = json.dumps(self.article.document)
        self.assertEqual((kept.count(us), kept.count("And more.")), (len(places), len(places)), kept)
        self.assertNotIn("protect", kept)
        self.assertEqual(part(self.article.document, "often")["items"][0], f"[Ada](mailto:{us}) knows. And more.")
        self.assertIn(us, saved.data["parts"]["intro"], "and the page that sent it gets the address back")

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
        self.assertEqual((opened["Cache-Control"], opened["Referrer-Policy"]), ("private, no-store, no-transform", "no-referrer"))
        self.assertNotIn("Content-Encoding", opened)
        packed = APIClient().get(address, HTTP_ACCEPT_ENCODING="gzip, br")
        self.assertEqual(packed["Content-Encoding"], "gzip", "nobody packs it on the way, when nobody may change it")
        self.assertIn("Councils plant <strong>thousands</strong>", gzip.decompress(packed.content).decode())
        self.assertNotIn("X-Frame-Options", opened)
        with mock.patch.object(lease, "LIFETIME", -1):
            self.assertEqual(APIClient().get(address).status_code, 410)
        self.assertEqual(APIClient().get("/api/v1/my-startup/article-page/forged/").status_code, 410)

    def test_the_page_carries_the_day_that_the_article_went_live_with(self):
        def day():
            html = APIClient().get(self.client_.get(self.url()).data["page"]["url"]).content.decode()
            return json.loads(html.split('id="mlai-start"', 1)[1].split(">", 1)[1].split("</script>", 1)[0])["day"]

        def change(number, **values):
            WebsiteChange.objects.create(id=uuid4(), connection=connection, number=number, kind=WebsiteChange.ARTICLE, article_id=str(self.article.pk),
                                         **{"state": WebsiteChange.LIVE, "landed": {"at": f"2026-12-2{number}T05:00:00+00:00"}, **values})

        self.assertEqual(day(), "")
        connection = WebsiteConnection.objects.create(organization=self.organization, repository_id=42, github_repo="ada/site", installation_id="123",
                                                      branch="main", site_url="https://example.test")
        OrganizationContentConfig.objects.update_or_create(organization=self.organization, defaults={"website_connection": connection})
        WebsiteSetup.objects.create(connection=connection)
        change(1, state=WebsiteChange.WAITING, made={"date": "2026-12-01"})
        self.assertEqual(day(), "")
        change(2, made={"date": "2026-12-20"})
        self.assertEqual(day(), "2026-12-20")
        change(3, made={"date": "2026-12-20T09:00:00+11:00"})
        self.assertEqual(day(), "2026-12-20")
        change(4, made={"words": "Older changes don't name a day."})
        self.assertEqual(day(), "")
        with mock.patch.object(website, "_publishing", side_effect=RuntimeError), self.assertLogs(website.logger, "ERROR"):
            self.assertEqual(day(), "")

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
            latest = self.ask("latest", number=1, look="of-the-day-before", dress=True)
            self.assertEqual((latest.status_code, latest.data["renewing"], "page" in latest.data), (200, False, False), "it stays as it is")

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

    def test_an_article_with_nothing_in_it_waits_for_words(self):
        parts = [part["id"] for part in self.article.document["parts"]]
        empty = self.ask("edits", number=0, press=press(), commands=[{"do": "remove", "part": part} for part in parts])
        self.assertEqual((empty.status_code, empty.data["notReady"]), (200, "There is nothing to read in this article yet."))
        self.article.refresh_from_db()
        with self.assertRaisesMessage(CantPublish, "There is nothing to read in this article yet."):
            website_publishing.press(self.organization, self.user, articles=[{"id": str(self.article.pk), "version": empty.data["version"]}])
        self.assertIn("One place", self.ask("undo", press=press()).data["notReady"])
        again = self.ask("redo", press=press())
        written = self.ask("edits", number=again.data["number"], press=press(),
                           commands=[{"do": "add", "after": "", "part": {"id": "p0123456789ab", "kind": "text", "html": True, "text": "A fresh start."}}])
        self.assertEqual((written.status_code, written.data["notReady"]), (200, ""))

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


class AnotherDesignTests(_WithArticle):
    """The founder changes how their website looks, and an article shows in it a little later, also one that is open."""

    def setUp(self):
        super().setUp()
        self.connection = WebsiteConnection.objects.create(organization=self.organization, repository_id=42, github_repo="ada/site", installation_id="123",
                                                           branch="main", site_url="https://example.test")
        OrganizationContentConfig.objects.update_or_create(organization=self.organization, defaults={"website_connection": self.connection})
        WebsiteSetup.objects.create(connection=self.connection, method_version=1)
        self.has("before")

    def has(self, design):
        """A worker brings how the website looks now."""
        setup = WebsiteSetup.objects.get()
        setup.look = site(f'<html><body class="{design}"><h1>%%MLAI:TITLE%%</h1>%%MLAI:BODY%%</body></html>') if design else None
        setup.save()
        WebsiteJob.objects.update(state=WebsiteJob.DONE)

    def opened(self):
        html = APIClient().get(self.client_.get(self.url()).data["page"]["url"]).content.decode()
        return json.loads(html.split('id="mlai-start"', 1)[1].split(">", 1)[1].split("</script>", 1)[0])

    def test_an_open_article_gets_the_new_design_and_keeps_its_words(self):
        start = self.opened()
        self.assertEqual((start["renewing"], [job.about for job in WebsiteJob.objects.all()]), (True, [["preview"]]))
        self.words("Mine.")
        waits = self.ask("latest", number=1, look=start["look"], dress=True).data
        self.assertEqual((waits["renewing"], waits["look"], "page" in waits, "body" in waits), (True, start["look"], False, False))
        self.has("after")
        told = self.words("Mine as well.", number=1, part_id="why").data
        self.assertNotIn(told["look"], ("", start["look"]), "every answer names the design that its parts are drawn in")
        busy = self.ask("latest", number=1, look=start["look"], dress=False).data
        self.assertEqual((busy["renewing"], busy["look"], "page" in busy, "body" in busy), (False, told["look"], False, True), "someone is typing there")
        new = self.ask("latest", number=1, look=start["look"], dress=True).data
        self.assertEqual((new["renewing"], new["look"], new["number"], "body" in new), (False, told["look"], 2, False))
        for words in ('<body class="after">', "Mine.", "Mine as well."):
            self.assertIn(words, new["page"])
        self.assertNotIn("page", self.ask("latest", number=2, look=new["look"], dress=True).data)
        self.assertEqual(self.opened()["look"], new["look"])

    def test_a_plain_page_gets_their_design_once_the_website_is_ready(self):
        """They write while the website is being prepared. What the app says above the page keeps up with it."""
        self.has("")
        WebsiteSetup.objects.update(method_version=0)
        connecting = WebsiteJob.objects.create(connection=self.connection, kind=WebsiteJob.CONNECT)
        start = self.opened()
        self.assertEqual((start["renewing"], start["look"]), (True, ""))
        latest = partial(self.ask, "latest", number=0, look="", dress=True)
        waits = latest().data
        self.assertEqual((waits["renewing"], waits["notice"], "page" in waits), (True, website.PLAIN_PAGE["getting_ready"], False))
        WebsiteJob.objects.filter(pk=connecting.pk).update(state=WebsiteJob.NEEDS_FOUNDER, problem="no_public_site")
        stuck = latest().data
        self.assertEqual((stuck["renewing"], stuck["notice"], "page" in stuck), (False, website.PLAIN_ELSE, False), "nobody knows for how long")
        WebsiteSetup.objects.update(method_version=1)
        self.has("theirs")
        ready = latest().data
        self.assertEqual((ready["notice"], ready["look"] == self.opened()["look"], "body" in ready), ("", True, False))
        self.assertIn('<body class="theirs">', ready["page"])
        older = self.ask("latest", number=0).data
        self.assertEqual([name for name in ("page", "renewing", "notice") if name in older], [], "an app that can't take back what it says")

    def test_nothing_is_drawn_in_another_design_that_nobody_can_put_on(self):
        """An older page names no design, and one that shows the website's never falls back to the plain page."""
        start = self.opened()
        self.has("after")
        older = self.ask("latest", number=0).data
        self.assertEqual(("page" in older, "renewing" in older), (False, False))
        self.has("")
        gone = self.ask("latest", number=0, look=start["look"], dress=True).data
        self.assertEqual(("page" in gone, gone["look"]), (False, ""))
        for unknown in (None, 7, ["x"]):
            self.assertNotIn("page", self.ask("latest", number=0, look=unknown, dress=True).data)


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
                         (200, {}, {"map": "A new picture uses 2 points, and you have fewer than that."}))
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
        for cost, words in ((None, ""), (1, "Making one uses 1 point. Your own costs nothing."), (2, "Making one uses 2 points. Your own costs nothing.")):
            with mock.patch.object(asked, "picture_cost", return_value=cost):
                self.assertEqual(asked.picture_price(self.organization), words)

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
    def test_two_pictures_with_the_same_description_are_two_files(self, _cost):
        for part_id in ("map", "main-picture"):
            name = press()
            self.ask("picture", part=part_id, words="A wattle", press=name)
            self.answers[name] = Answer(200, {"status": "done", "result": {"picture": {"url": STORE + part_id, "name": "a-wattle.jpg", "type": "image/jpeg"}}})
            self.ask("latest", number=0)
        sent = publishing.package_of(Article.objects.get())["pictures"]
        self.assertEqual([picture["name"] for picture in sent if "wattle" in picture["name"]], ["a-wattle-2.jpg", "a-wattle.jpg"])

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
        self.assertEqual((answer.status_code, answer.data["detail"]), (402, "A new picture uses 2 points, and you have fewer than that."))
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


def photo(width=300, height=200, *, kind="JPEG", colour="green", exif=None, noise=False):
    """A picture as the article's page sends it."""
    picture = Image.new("RGBA" if len(colour) == 9 else "RGB", (width, height), colour)
    if noise:
        picture = Image.frombytes(picture.mode, picture.size, random.Random(1).randbytes(width * height * len(picture.getbands())))
    file = BytesIO()
    picture.save(file, format=kind, **({"exif": exif} if exif else {}))
    return f"data:image/{kind.lower()};base64,{b64encode(file.getvalue()).decode()}"


class OwnPictureTests(_WithArticle):
    """A founder's own picture instead of one that is made for them."""

    def setUp(self):
        super().setUp()
        self.kept = {}
        patcher = mock.patch("core.firebase_utils.upload_file_to_storage", side_effect=self.keep)
        self.storage = patcher.start()
        self.addCleanup(patcher.stop)

    def keep(self, file, path, content_type):
        self.kept[STORE + path] = (Image.open(BytesIO(file.read())), content_type)
        return STORE + path

    def put(self, part_id, data=None, *, name="IMG 2041.HEIC", press_=None, number=0, **more):
        return self.ask("picture", part=part_id, words="", number=number, press=press_ or press(), own={"name": name, "data": data or photo()}, **more)

    def shown(self, part_id):
        document = Article.objects.get().document
        return document["pictures"][document["main_picture"] if part_id == "main-picture" else part(document, part_id)["picture"]]

    def test_it_takes_the_place_of_a_picture_and_undo_brings_the_old_one_back(self):
        with mock.patch("roo.services.PointsService.spend") as spend:
            answer = self.put("map")
        picture = self.shown("map")
        stored, kind = self.kept[picture["url"]]
        self.assertEqual((answer.status_code, answer.data["number"], stored.size, kind), (200, 1, (300, 200), "image/jpeg"))
        self.assertEqual({key: picture[key] for key in ("name", "type", "width", "height", "alt", "caption", "asked")},
                         {"name": "img-2041.jpg", "type": "image/jpeg", "width": 300, "height": 200, "alt": "", "caption": "Shade * at noon", "asked": ""})
        self.assertRegex(picture["url"], f"^{STORE}article-pictures/{self.article.pk}/[0-9a-f]{{32}}\\.jpg$")
        self.assertEqual(list(answer.data["parts"]), ["map"])
        self.assertIn(picture["url"], answer.data["parts"]["map"])
        self.assertEqual(answer.data["details"]["pictures"]["map"], {"alt": "", "caption": "Shade * at noon", "asked": "", "made": True})
        spend.assert_not_called()
        self.assertEqual(ArticleEdit.objects.get().kind, ArticleEdit.PICTURE)
        self.ask("undo", press=press())
        self.assertEqual(self.shown("map")["url"], STORE + "shade.webp")

    def test_it_gets_a_new_place_after_a_part_or_before_the_first(self):
        after, first = self.put("intro", add=True), self.put("", add=True)
        parts = Article.objects.get().document["parts"]
        self.assertEqual([each["kind"] for each in parts[:4]], ["picture", "text", "picture", "heading"])
        self.assertEqual([list(answer.data["parts"]) for answer in (first, after)], [[parts[0]["id"]], [parts[2]["id"]]])
        self.assertEqual([self.shown(parts[index]["id"])["name"] for index in (0, 2)], ["img-2041-2.jpg", "img-2041.jpg"])

    def test_it_can_be_the_main_picture_also_where_none_was_made(self):
        for document in (article(), article(main_picture=""), without_pictures()):
            Article.objects.update(document=document)
            answer = self.put("main-picture", number=Article.objects.get().number)
            self.assertEqual(answer.data["around"]["main-picture.url"], self.shown("main-picture")["url"])
        self.assertEqual(self.put("map", number=3).status_code, 200)
        self.assertEqual([note["part"] for note in Article.objects.get().document["notes"]], ["intro"])
        self.assertEqual(len(self.client_.get(self.url()).data["notReady"]) > 0, True)

    def test_a_picture_that_is_sent_twice_is_kept_once(self):
        name = press()
        first, second = self.put("intro", press_=name, add=True), self.put("intro", press_=name, add=True)
        self.assertEqual((first.data["parts"], first.data["number"]), (second.data["parts"], second.data["number"]))
        self.assertEqual((len(self.kept), Article.objects.get().number), (1, 1))

    def test_a_photo_stands_upright_and_does_not_say_where_it_was_taken(self):
        sideways = Image.Exif()
        sideways[0x0112] = 6
        sideways.get_ifd(0x8825).update({1: "S", 2: (37.0, 48.0, 50.0)})
        self.put("map", photo(exif=sideways))
        stored, _ = self.kept[self.shown("map")["url"]]
        self.assertEqual((stored.size, dict(stored.getexif()), self.shown("map")["height"]), ((200, 300), {}, 300))

    def test_it_is_light_enough_for_a_page_and_a_logo_or_a_screenshot_stays_sharp(self):
        for data, kind, size in ((photo(2000, 1000), "image/jpeg", (1600, 800)), (photo(500, 6000), "image/jpeg", (400, 4800)),
                                 (photo(kind="PNG"), "image/png", (300, 200)), (photo(kind="PNG", colour="#ff000080"), "image/png", (300, 200)),
                                 (photo(1500, 1000, kind="PNG", noise=True), "image/jpeg", None),
                                 (photo(1500, 1000, kind="PNG", colour="#ff000080", noise=True), "image/webp", None)):
            made = own_picture.made_from(data)
            stored = Image.open(BytesIO(made.data))
            self.assertEqual((f"image/{made.kind.lower()}", stored.format), (kind, made.kind))
            self.assertEqual(stored.size, size or stored.size)
            self.assertEqual((made.width, made.height), stored.size)
        self.assertEqual(max(stored.size), 1000)
        self.assertEqual(stored.mode, "RGBA")

    def test_what_is_no_picture_is_refused_with_words(self):
        moving = BytesIO()
        Image.new("RGB", (9, 9), "red").save(moving, format="WEBP", save_all=True, append_images=[Image.new("RGB", (9, 9), "blue")])
        for data in ("", "words", "data:image/png;base64,", "data:image/png;base64,####", "data:image/png;base64," + b64encode(b"<svg>").decode(),
                     photo(kind="GIF"), "data:image/webp;base64," + b64encode(moving.getvalue()).decode(), {"not": "words"}):
            answer = self.put("map", data or "-")
            self.assertEqual((answer.status_code, answer.data["detail"]), (400, own_picture.NOT_ONE), str(data)[:40])
        with mock.patch("content_factory.author_photos.MAX_PHOTO_PIXELS", 100):
            self.assertEqual(self.put("map").data["detail"], own_picture.TOO_LARGE)
        for own in ("words", None, [1]):
            self.assertEqual(self.ask("picture", part="map", words="", number=0, press=press(), own=own).status_code, 400)
        self.assertEqual((self.kept, Article.objects.get().number), ({}, 0))

    def test_all_pictures_of_an_article_fit_in_one_change_of_the_website(self):
        document = article()
        for key in ("hero", "face"):
            document["pictures"][key]["bytes"] = 2_000_000
        document["pictures"]["shade"]["bytes"] = 500_000
        Article.objects.update(document=document)
        full = self.put("intro", add=True)
        self.assertEqual((full.status_code, full.data["detail"], self.kept), (409, own_picture.FULL, {}))
        self.assertEqual(self.put("map").status_code, 200)  # The one it takes the place of doesn't count.

    def test_a_place_that_is_gone_or_was_changed_by_someone_else_is_told(self):
        for part_id, more in (("nothing", {}), ("nothing", {"add": True}), ("intro", {}), ("author", {}), ("title", {"add": True})):
            answer = self.put(part_id, **more)
            self.assertEqual((answer.status_code, answer.data["detail"]), (409, "The place for that picture is no longer in the article."), part_id)
            self.assertIn("body", answer.data)
        self.put("map")
        late = self.put("map", number=0)
        self.assertEqual((late.status_code, late.data["detail"], late.data["number"]), (409, "Someone else changed this just now.", 1))

    def test_a_picture_that_could_not_be_made_is_old_news_once_the_founder_has_their_own(self):
        Article.objects.update(working={"map": {"kind": "picture", "job": "job", "failed": "It could not be made."}})
        self.assertEqual(self.put("map").data["failed"], {})
        Article.objects.update(working={"map": {"kind": "picture", "job": "job"}})
        busy = self.put("map", number=1)
        self.assertEqual((busy.status_code, busy.data["detail"]), (409, "A new picture is already being made here."))
        self.assertEqual(self.put("map", number=1, add=True).status_code, 200)

    def test_storage_that_does_not_answer_and_too_many_in_a_day_change_nothing(self):
        self.storage.side_effect = OSError("down")
        broken = self.put("map")
        with mock.patch.object(asked, "A_DAY", 1):
            many = self.put("map")
        self.assertEqual((broken.status_code, broken.data["detail"], many.status_code), (502, own_picture.NOT_KEPT, 429))
        self.assertEqual(Article.objects.get().document, article())

    def test_only_the_startup_of_the_article_can_add_one(self):
        self.client_.force_authenticate(make_new_journey_org().owner)
        self.assertEqual(self.put("map").status_code, 404)
        self.assertEqual(self.kept, {})


class HistoryTests(_WithArticle):
    def test_the_history_holds_the_words_before_and_after(self):
        self.words("Mine.")
        row = ArticleEdit.objects.get()
        self.assertEqual(row.change["parts"]["intro"]["after"]["text"], "Mine.")
        self.assertEqual(row.made_by, self.user)
        self.assertEqual(changed(article(), [{"do": "words", "part": "intro", "at": "text", "html": "Mine."}]).change, row.change)
        self.assertEqual(Article.objects.get().number, 1)
