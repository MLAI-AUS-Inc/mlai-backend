"""Pilot invariants. These tests deliberately need no database, writer, network or credentials."""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace as Row
from unittest import TestCase
from unittest.mock import patch
import json
import re

from django.test import override_settings
from website_adapter import presentation
from website_adapter.tests.test_presentation import proved

from .. import document, edits, look, package, page, publishing, quick_answers as qa, writer
from .sample import article
from .test_page import site


def opening():
    """The labels and IDs deliberately bear no resemblance to the writer's defaults."""
    return [{"id": "heading", "kind": "heading", "level": 2, "text": "At a glance"},
            {"id": "depth", "kind": "heading", "level": 3, "text": "How deep?"},
            {"id": "soil", "kind": "text", "text": "As deep as the **root ball**."},
            {"id": "caution", "kind": "text", "text": "See [this guide](https://example.org/guides)."},
            {"id": "time", "kind": "heading", "level": 3, "text": "When?"},
            {"id": "season", "kind": "text", "text": "In autumn."}]


def hint():
    return {"schema": "article-roles-1", "opening": "quick_answers", "groups": [
        {"id": "opening-1", "role": "quick_answers", "heading": "heading", "reason": "distinct_reader_questions",
         "items": [{"question": "depth", "answer": ["soil", "caution"]}, {"question": "time", "answer": ["season"]}]}]}


class PilotTests(TestCase):
    def setUp(self):
        self.connection = Row(pk="website", organization_id="startup", generation=2, configuration_version=1, github_repo="owner/site",
                              repository_id=42, branch="main", app_root="web", state="connected", site_url="https://example.org")
        self.setup = Row(connection_id="website", **proved())
        self.setup.look = site()
        self.design = look.read(self.setup.look)
        full = article()
        self.clean = article(parts=[full["parts"][0], *opening(), *full["parts"][1:]])
        self.doc = self.pin(hint())
        self.founder = Row(pk=9)
        self.article = Row(pk="draft", number=1, document=self.doc, organization_id="startup", updated_at=None, working={})

    def pin(self, proposal):
        return qa.pin(self.clean, proposal, self.connection, self.setup, "startup")

    def test_four_recipes_do_not_touch_the_document_or_clipboard(self):
        original = package.package(self.clean, article_id="draft")
        versions = set()
        for variant in qa.VARIANTS:
            self.setup.method["quick_answers"]["variant"] = variant
            bound = self.pin(hint())
            self.assertEqual(self.clean, document.checked(bound))
            self.assertEqual(package.as_text(bound), package.as_text(self.clean))
            enhanced = package.package(bound, article_id="draft")
            self.assertTrue(presentation.matches(enhanced, self.connection, self.setup))
            self.assertEqual(package.version_of(bound), enhanced["version"])
            versions.add(enhanced.pop("version"))
            plan = enhanced.pop("presentation")
            self.assertEqual(plan["content_digest"], original["version"])
            self.assertEqual(len(plan["nodes"]), 6)
            for part, node in zip(opening(), plan["nodes"]):
                self.assertEqual(part["id"], node["id"])
                self.assertEqual(enhanced["body_markdown"][node["start"]:node["end"]], package.part_markdown(part, bound))
            self.assertEqual(enhanced["body_html"].count("data-mlai-qa="), 6)
            enhanced["body_html"] = re.sub(' data-mlai-qa="[^"]+" data-mlai-variant="[^"]+" style="[^"]+"', "", enhanced["body_html"])
            self.assertEqual({**enhanced, "version": plan["content_digest"]}, original)
        self.assertEqual(len(versions), 4)

    def test_no_scope_or_evidence_means_no_change(self):
        for edit in ({"generation": 3}, {"configuration_version": 2}, {"branch": "next"}, {"app_root": ""}):
            alternate = Row(**{**vars(self.connection), **edit})
            self.assertFalse(presentation.matches(publishing.package_of(self.article), alternate, self.setup))
        self.assertIs(qa.pin(self.clean, hint(), self.connection, self.setup, "elsewhere"), self.clean)
        self.setup.method["quick_answers"]["accent"] = "red; background:url(https://example.org)"
        self.assertIs(self.pin(hint()), self.clean)
        self.setup.method = proved()["method"]
        self.setup.look = None
        self.assertIs(self.pin(hint()), self.clean)
        self.assertEqual(qa.editor_state(self.doc, look.PLAIN)["treatment"], [])
        self.assertIs(self.pin(None), self.clean)

    def test_wrapped_website_handles_stay_editable_without_requiring_an_impossible_review(self):
        for tag in ("h2", "h3", "p"):
            block = f"<div%%MLAI:PART%%><{tag}%%MLAI:AT%%>%%MLAI:WORDS%%</{tag}></div>"
            self.setup.look = site(**{tag: block})
            self.assertEqual(look.read(self.setup.look).blocks[tag], block)
            self.assertIs(self.pin(hint()), self.clean)
            self.setup.look = site(**{tag: f"<div>{look.PLAIN_BLOCKS[tag]}</div>"})
            self.assertIn(qa.KEY, self.pin(hint()))

    def test_no_partial_or_forged_group_or_client_supplied_presentation(self):
        self.assertNotIn(qa.KEY, document.checked({**self.clean, qa.KEY: self.doc[qa.KEY]}))
        for bad in (None, [], {}, {"unexpected": "data"}, {**hint(), "css": "x"}):
            self.assertIs(self.pin(bad), self.clean)
        for answer in ("soil", [], ["soil"], ["soil", "soil"], ["season"], ["soil", "caution", "time"], ["x"] * 100):
            proposal = hint()
            proposal["groups"][0]["items"][0]["answer"] = answer
            self.assertIs(self.pin(proposal), self.clean)
        self.assertNotIn("data-mlai-qa", page.body_html(self.clean, self.design))
        self.assertNotIn("presentation", package.package(self.clean, article_id="draft"))

    def test_edit_delete_move_undo_and_redo(self):
        version = package.version_of(self.doc)
        state = qa.editor_state(self.doc, self.design)
        self.assertEqual(page.body_html(self.doc, self.design).count("data-mlai-qa="), 6)
        typed = edits.changed(self.doc, [{"do": "words", "part": "season", "html": "Early in autumn."}]).document
        self.assertEqual(state, qa.editor_state(typed, self.design))
        self.assertNotEqual(version, package.version_of(typed))
        for command in ({"do": "remove", "part": "soil"}, {"do": "words", "part": "time", "html": "Timing"},
                        {"do": "move", "part": "caution", "after": "map"}, {"do": "set", "part": "depth", "values": {"level": 2}}):
            changed = edits.changed(self.doc, [command])
            self.assertNotIn("presentation", package.package(changed.document, article_id="draft"))
            self.assertNotEqual(state["layout"], qa.editor_state(changed.document, self.design)["layout"])
            self.assertNotIn("data-mlai-qa", page.body_html(changed.document, self.design))
            self.assertEqual(changed.document["notes"], self.doc["notes"])
            self.assertIn("https://example.org/guides", package.body_markdown(changed.document))
            undo = edits.put_back(changed.document, changed.change)
            self.assertEqual(package.version_of(undo.document), version)
            self.assertEqual(edits.put_back(undo.document, undo.change).document, changed.document)

    def test_review_is_specific_to_user_scope_edit_and_version(self):
        a = self.article
        a.document = json.loads(json.dumps(a.document))
        version = publishing.package_of(a)["version"]
        self.assertEqual(publishing.version(a), version)
        self.assertTrue(publishing.not_ready(a))  # The unreviewed note still counts.
        token = publishing.review_state(a, self.founder.pk, self.design, version)["review"]
        self.assertNotIn("review", publishing.review_state(a, self.founder.pk, look.PLAIN, version))
        def valid(value=token, user=self.founder):
            return publishing.reviewed(a, user, value, self.connection, self.setup)
        self.assertTrue(valid())
        self.assertFalse(valid(user=Row(pk=4)))
        self.assertFalse(valid(None))
        self.assertFalse(valid(token + "x"))
        with patch("django.core.signing.time.time", return_value=9_999_999_999):
            self.assertFalse(valid())
        self.connection.generation += 1
        self.assertFalse(valid())
        self.connection.generation -= 1
        a.number += 1
        self.assertFalse(valid())
        a.number -= 1
        a.document["title"] += "!"
        self.assertFalse(valid())
        a.document = deepcopy(self.clean)
        self.assertTrue(publishing.reviewed(a, self.founder, None, None, None))

    def test_first_save_preserves_existing_article_and_fails_open_on_optional_look(self):
        from .. import store
        run = Row(organization=Row(pk="startup"), organization_id="startup")
        with patch.object(store, "_name_of", return_value="Example"), patch.object(store.Article, "objects") as objects:
            objects.get_or_create.return_value = (self.article, False)
            with override_settings(ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=()):
                self.assertIs(store.keep(run, self.clean, composition=hint()), self.article)
                self.assertNotIn(qa.KEY, objects.get_or_create.call_args.kwargs["defaults"]["document"])
            with (override_settings(ARTICLES_QUICK_ANSWERS_ORGANIZATIONS={"startup"}), patch("django.db.transaction.atomic") as atomic,
                  patch("founder_articles.website.connection_of", return_value=self.connection),
                  patch("website_adapter.models.WebsiteSetup.objects") as setups):
                setups.filter.return_value.first.return_value = self.setup
                self.assertIs(store.keep(run, self.clean, composition=hint()), self.article)
                self.assertIn(qa.KEY, objects.get_or_create.call_args.kwargs["defaults"]["document"])
                atomic.assert_called_once()
                setups.filter.side_effect = ValueError("unavailable")
                with self.assertLogs(qa.__name__, level="ERROR"):
                    self.assertIs(store.keep(run, self.clean, composition=hint()), self.article)
                self.assertNotIn(qa.KEY, objects.get_or_create.call_args.kwargs["defaults"]["document"])

    def test_writer_opt_in_preserves_the_old_url_and_no_draft_semantics(self):
        with patch.object(writer, "_call", return_value=writer.Answer(404, {"detail": {"state": "no_draft"}})) as get:
            for enabled, suffix in (((), ""), ({"startup"}, "?composition=article-roles-1")):
                with override_settings(ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=enabled):
                    self.assertEqual(writer.finished_article("a/b", composition=qa.eligible("startup")), {})
                    get.assert_called_with("GET", "/api/runs/a%2Fb/finished-article" + suffix)

    def test_collection_keeps_the_ordinary_save_call_and_checks_the_first_saved_version(self):
        from .. import runs, store

        run = Row(pk=12, run_id="one", run_request={runs.MARK: True}, result={}, status="completed",
                  organization_id="startup", organization=Row(pk="startup"), last_event_emitted_at=None, updated_at=runs.timezone.now())
        for allowed, offered, enhanced in (((), False, False), ({"other"}, True, False), ({"startup"}, False, False), ({"startup"}, True, True)):
            response = {"complete": True, "document": self.clean}
            if offered:
                response["composition"] = hint()
            with (self.subTest(allowed=allowed, offered=offered), override_settings(ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=allowed),
                  patch.object(runs, "_wait", return_value=True), patch.object(writer, "_call", return_value=writer.Answer(200, response)) as get,
                  patch.object(store, "_name_of", return_value="Example"), patch.object(store, "keep", wraps=store.keep) as keep,
                  patch.object(store.Article, "objects") as objects, patch("django.db.transaction.atomic"),
                  patch.object(runs.website, "connection_of", return_value=self.connection), patch("website_adapter.models.WebsiteSetup.objects") as setups,
                  patch.object(runs.website, "renew_look"), patch.object(runs.website, "start_check") as check,
                  patch("workflow_runs.models.ContentFactoryRun.objects") as run_rows):
                run_rows.select_for_update.return_value.filter.return_value.first.return_value = run
                setups.filter.return_value.first.return_value = self.setup
                objects.filter.return_value.first.return_value = None
                objects.get_or_create.side_effect = lambda run, defaults: (store.Article(**json.loads(json.dumps(defaults))), True)
                saved = runs.fetch(run, someone_waits=True)
                suffix = "?composition=article-roles-1" if "startup" in allowed else ""
                get.assert_called_once_with("GET", "/api/runs/one/finished-article" + suffix)
                if enhanced:
                    keep.assert_called_once_with(run, self.clean, composition=hint())
                else:
                    keep.assert_called_once_with(run, self.clean)
                    setups.filter.assert_not_called()
                self.assertEqual(qa.KEY in saved.document, enhanced)
                payload = publishing.package_of(saved)
                self.assertEqual("presentation" in payload, enhanced)
                check.assert_called_once_with(run.organization, payload, None)
                objects.filter.return_value.first.return_value = saved
                self.assertIs(runs.fetch(run, someone_waits=True), saved)
                get.assert_called_once()
                check.assert_called_once()
