"""What an AI agent that a founder connected can do with a saved article, through the tools it already has."""
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from rest_framework.exceptions import PermissionDenied, ValidationError

from content_factory import mcp_operations as tools, vibe_marketing_views as views
from content_factory.article_export import article_export
from content_factory.founder_journey_testing import make_new_journey_org
from founder_articles import agents, deletion, inline, runs, store, website
from founder_articles.document import CODE, HEADING, TEXT
from founder_articles.models import Article
from founder_articles.package import as_text
from founder_articles.tests.sample import MISSING, article as sample, part, without_pictures
from founder_articles.tests.test_runs import _OnNewPath, adapter
from startup_updates.mcp import articles as connector


class _WithAnAgent(_OnNewPath):
    def setUp(self):
        super().setUp()
        self.run = self.kept()
        self.article = Article.objects.get(run=self.run)

    def read(self, **how):
        return tools.draft(self.user, self.company, self.run.run_id, **how)

    def texts(self):
        return {field["id"]: field["value"] for field in self.read()["fields"]}

    def change(self, key=None, before=None, private_only=False, **values):
        """Send new texts for some fields. A dot in the name of a field is written as two underscores."""
        now, values = before or self.texts(), {name.replace("__", "."): value for name, value in values.items()}
        return tools.revise(self.user, self.company, {
            "runId": self.run.run_id, "expectedRevision": "0", "idempotencyKey": key or str(uuid4()),
            "textEdits": [{"fieldId": name, "originalValue": now[name], "value": value} for name, value in values.items()],
        }, private_only=private_only)

    def refused(self, call, *arguments, **how):
        with self.assertRaises(tools.ArticleOperationError) as caught:
            call(*arguments, **how)
        return caught.exception.detail

    def saved(self):
        self.article.refresh_from_db()
        return self.article.document


class ReadingTests(_WithAnAgent):
    def test_an_agent_reads_the_whole_article(self):
        found = self.read()
        self.assertEqual((found["runId"], found["companyId"]), (self.run.run_id, str(self.company.pk)))
        self.assertTrue(found["reviewUrl"].endswith(runs.address(self.article, self.company.pk)))
        export = found["articleExport"]
        self.assertEqual(export["markdown"], as_text(self.article.document)["text"])
        self.assertEqual(export["metadata"]["title"], "How to pick a street tree")
        self.assertIn({"url": "https://pictures.example/shade.webp", "alt": "Shade [map]", "caption": "Shade * at noon"}, export["media"])
        # It passes the check that every draft for an agent has to pass.
        self.assertEqual(article_export(found, run_id=self.run.run_id)["status"], "ready")
        texts = self.texts()
        self.assertEqual(texts["intro"], "Councils plant **thousands** of trees. See [our guide](/guides/trees).")
        self.assertEqual((texts["title"], texts["points.items.0"], texts["sizes.rows.0.0"]), ("How to pick a street tree", "One", "Gum"))
        self.assertEqual((texts["often.question"], texts["often.items.0"], texts["map.caption"]), ("How often?", "Twice a week.", "Shade * at noon"))

    def test_the_list_has_each_article_once_with_the_title_it_has_now(self):
        self.change(title="Trees for small streets")
        second = self.kept(document=sample(title="Trees for wide streets"))
        gone = self.kept(document=sample(title="Thrown away"))
        deletion.delete(Article.objects.get(run=gone))
        self.assertIn("was deleted", self.refused(tools.draft, self.user, self.company, gone.run_id)["detail"])
        older = self.run_(marked=False, keyword="parks", document=False)
        for listed in (tools.list_articles(self.user, self.company)["drafts"],
                       tools.private_article_drafts(self.user, self.company, limit=20)["drafts"]):
            titles = {card["runId"]: card["title"] for card in listed}
            self.assertEqual(len(titles), len(listed))
            self.assertEqual((titles[self.run.run_id], titles[second.run_id]), ("Trees for small streets", "Trees for wide streets"))
            self.assertIn(older.run_id, titles)
            self.assertNotIn(gone.run_id, titles)
        self.assertEqual(len(tools.list_articles(self.user, self.company, limit=1)["drafts"]), 1)

    def test_the_place_of_a_missing_picture_is_not_shown_as_a_picture(self):
        document = without_pictures()
        Article.objects.filter(pk=self.article.pk).update(document=document)
        found = self.read()
        self.assertEqual([item["url"] for item in found["articleExport"]["media"]], [document["pictures"]["face"]["url"]])
        self.assertEqual([name for name in self.texts() if name.startswith(("main-picture", "map"))], [])
        self.assertNotIn(MISSING["caption"], str(found))

    def test_a_draft_that_is_still_on_its_way_is_not_an_article_yet(self):
        writing = self.run_(document=False)
        self.assertIn("still being written", self.refused(tools.draft, self.user, self.company, writing.run_id, private_only=True)["detail"])
        listed = tools.private_article_drafts(self.user, self.company, limit=20)["drafts"]
        self.assertEqual([card["runId"] for card in listed], [self.run.run_id])

    def test_an_article_of_another_startup_is_out_of_reach(self):
        other = make_new_journey_org()
        for call in (tools.draft, tools.publication):
            with self.assertRaises(PermissionDenied):
                call(other.owner, other.company, self.run.run_id)
        with self.assertRaises(PermissionDenied):
            tools.revise(other.owner, other.company, {"runId": self.run.run_id, "idempotencyKey": str(uuid4()), "expectedRevision": "0", "textEdits": []})


class ChangingTests(_WithAnAgent):
    def test_every_text_can_be_changed_and_holds_exactly_what_was_sent(self):
        kinds = {item["id"]: item["kind"] for item in self.article.document["parts"]}
        for name in self.texts():
            key, _, at = name.partition(".")
            formatted = kinds.get(key) in (TEXT, HEADING) or at.startswith(("items", "head", "rows"))
            value = "a < b\n  <br> & `c`" if kinds.get(name) == CODE else f"New {name.replace('.', ' ')} & <more>"
            with self.subTest(name):
                self.change(**{name.replace(".", "__"): value})
                now = self.texts()[name]
                self.assertEqual(inline.words(now) if formatted else now, value)

    def test_formatting_arrives_as_formatting(self):
        self.change(intro="Plant *one* [tree](https://example.com) with **care**.")
        self.assertEqual(part(self.saved(), "intro")["text"], "Plant *one* [tree](https://example.com) with **care**.")
        self.assertIn('<a href="https://example.com">tree</a>', as_text(self.article.document)["html"])

    def test_a_founder_can_take_it_back(self):
        before = self.saved()
        self.assertEqual(self.change(intro="One.", title="Two")["revision"], "1")
        self.assertEqual(self.article.edits.get().made_by, self.user)
        store.step(self.article.pk, "undo", press="undo-of-the-founder", user=self.user)
        self.assertEqual(self.saved(), before)

    def test_a_blank_line_makes_another_paragraph(self):
        self.change(intro="First.\n\nSecond **one**.\n \nThird.")
        self.assertEqual([item["text"] for item in self.saved()["parts"][:3]], ["First.", "Second **one**.", "Third."])

    def test_a_line_that_is_emptied_does_not_move_the_change_of_another(self):
        self.change(points__items__0="", points__items__2="Third")
        self.assertEqual(part(self.saved(), "points")["items"], ["Two  \nlines", "Third", "2026\\. year"])

    def test_words_that_changed_meanwhile_are_not_written_over(self):
        read = self.texts()
        self.change(intro="The founder's words.")
        refused = self.refused(self.change, before=read, intro="The agent's words.", why="Why?")
        self.assertEqual(refused["detail"], agents.READ_AGAIN)
        self.assertEqual((part(self.saved(), "intro")["text"], part(self.article.document, "why")["text"]), ("The founder's words.", "Why C# #"))
        self.change(before=read, why="Why?")  # Nobody touched this one.
        self.assertEqual(part(self.saved(), "why")["text"], "Why?")

    def test_a_change_between_the_look_and_the_save_is_not_written_over(self):
        seen = Article.objects.get(pk=self.article.pk)
        self.change(intro="The founder's words.")
        with self.assertRaises(agents.NotSaved) as caught:
            agents.revise(seen, [{"fieldId": "intro", "originalValue": part(seen.document, "intro")["text"], "value": "Late."}], key="k", user=self.user)
        self.assertEqual(str(caught.exception), agents.READ_AGAIN)

    def test_the_same_request_goes_in_once_and_another_one_is_never_lost(self):
        key, read = str(uuid4()), self.texts()
        self.assertEqual(self.change(key, before=read, intro="One.")["revision"], "1")
        self.assertEqual(self.change(key, before=read, intro="One.")["revision"], "1")
        self.assertEqual(self.change(key, before=read, why="Two")["revision"], "2")  # The key was used again for something else.
        self.assertEqual((part(self.saved(), "intro")["text"], part(self.article.document, "why")["text"]), ("One.", "Two"))

    def test_all_of_a_request_is_saved_or_nothing(self):
        before = self.saved()
        self.assertEqual(self.refused(self.change, intro="One.", title=" ")["detail"], "An article needs a title.")
        self.assertEqual(self.refused(self.change, before={**self.texts(), "nowhere": ""}, intro="One.", nowhere="x")["detail"], agents.READ_AGAIN)
        twice = [{"fieldId": "intro", "originalValue": self.texts()["intro"], "value": value} for value in ("One.", "Two.")]
        with self.assertRaises(agents.NotSaved):
            agents.revise(self.article, twice, key="k", user=self.user)
        self.assertEqual((self.saved(), self.article.number), (before, 0))

    def test_a_hundred_changes_fit_in_one_request(self):
        lines = [f"Line {number}" for number in range(100)]
        self.article.document = sample(parts=[{"id": "long", "kind": "list", "ordered": False, "items": lines}], notes=[])
        self.article.save()
        self.change(**{f"long__items__{number}": f"New {number}" for number in range(100)})
        self.assertEqual(part(self.saved(), "long")["items"], [f"New {number}" for number in range(100)])


class PrivateConnectionTests(_WithAnAgent):
    """A connection for private drafts only, as ChatGPT has. It never reaches an article that was published."""

    def test_it_reads_and_changes_a_draft(self):
        self.assertEqual(self.read(private_only=True)["revision"], "0")
        self.assertEqual(self.change(private_only=True, intro="One.")["revision"], "1")

    def test_it_never_reaches_a_published_article(self):
        with mock.patch.object(website, "progress_of", return_value={"state": "live", "words": "", "link": "https://example.com/a"}):
            for call in (lambda: self.read(private_only=True), lambda: self.change(private_only=True, intro="One.")):
                self.assertIn("unavailable", self.refused(call)["detail"])
            self.assertEqual(tools.private_article_drafts(self.user, self.company, limit=20)["drafts"], [])
            self.assertEqual(tools.list_articles(self.user, self.company)["drafts"][0]["publishing"]["link"], "https://example.com/a")

    def test_it_reaches_one_that_never_got_to_the_website(self):
        ended = {"state": "not_there", "words": "This was closed on GitHub.", "link": ""}
        with mock.patch.object(website, "progress_of", return_value=ended):
            self.assertEqual(self.change(private_only=True, intro="One.")["revision"], "1")
            self.assertEqual(len(tools.private_article_drafts(self.user, self.company, limit=20)["drafts"]), 1)
            self.assertEqual(tools.list_articles(self.user, self.company)["drafts"][0]["publishing"], ended)

    def test_it_only_gets_text_it_may_see(self):
        found = connector.private_drafts.article_result(self.read(private_only=True))
        self.assertNotIn("hero.webp", str(found))
        self.assertIn({"id": "intro", "label": "Paragraph", "value": self.texts()["intro"], "required": False}, found["fields"])


class StartingAndPublishingTests(_WithAnAgent):
    def start(self, **how):
        arguments = {"companyId": str(self.company.pk), "topic": "Shade for hot streets", "expectedCostPoints": 6, "idempotencyKey": str(uuid4())}
        connector.validate_input(arguments, next(tool for tool in connector.TOOLS if tool["name"] == "generate_article")["inputSchema"])
        with mock.patch.object(views, "_queue_content_factory_run", return_value=SimpleNamespace(run_id="new-run", status="queued")) as queued, \
                mock.patch.object(views, "_charge_roo_points_for_article", return_value=(self.user, None, {}, None)), \
                mock.patch.object(views, "_mark_keyword_in_progress"):
            tools.start(self.user, self.company, arguments, **how)
        return queued.call_args.kwargs["payload"]

    def test_an_article_is_started_without_a_website(self):
        able = tools.capabilities(self.user, self.company)
        self.assertEqual((able["articleCapabilities"]["canGenerateArticle"], able["articleCapabilities"]["reason"], able["websiteConnection"]), (True, "", None))
        self.assertIs(able["articleCapabilities"]["canPublishArticle"], False)
        asked = self.start()
        self.assertIs(asked[runs.MARK], True)
        self.assertNotIn("image_source", asked)
        self.assertEqual(self.start(stock_images_only=True)["image_source"], "stock")

    def test_the_older_path_still_asks_for_the_reviewed_website(self):
        self.adapter = adapter(on=False)
        self.assertIs(tools.capabilities(self.user, self.company)["articleCapabilities"]["canGenerateArticle"], False)
        with self.assertRaises(ValidationError):
            self.start()

    def test_only_the_founder_publishes(self):
        state = tools.publication(self.user, self.company, self.run.run_id)
        self.assertEqual((state["founderApproved"], state["publishing"], state["instructions"]), (False, None, agents.HOW_TO_PUBLISH))
        refused = self.refused(tools.publish, self.user, self.company, {"runId": self.run.run_id, "reviewIdentity": {}, "destination": {}, "idempotencyKey": str(uuid4())})
        self.assertEqual(refused["detail"], agents.HOW_TO_PUBLISH)
        self.assertTrue(refused["reviewUrl"].endswith(runs.address(self.article, self.company.pk)))
