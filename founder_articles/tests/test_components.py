"""Full article composition and compatibility. No database or external services required."""
from copy import deepcopy
import json
import re
from types import SimpleNamespace as Row
from unittest import TestCase
from unittest.mock import patch

from django.test import override_settings

from website_adapter import presentation
from website_adapter.tests.test_presentation import catalogue, proved
from .. import component_spec as spec, components, document, edits, look, package, page, publishing, quick_answers as qa, runs, store, writer
from .sample import article, part, without_pictures
from .test_page import site
from .test_quick_answers import opening


def proposal(*groups, lead="none"):
    return {"schema": components.HINT, "opening": lead, "groups": [{"role": role, "parts": keys.split()} for role, keys in groups]}


def mixed():
    return proposal(("audience_note", "intro"), ("prose_section", "why"), ("bullet_list", "points"), ("steps", "steps"),
                    ("callout", "tip"), ("data_table", "sizes"), ("figure", "map"), ("code_sample", "code"),
                    ("faq", "asked often"), ("cta", "book"), ("download", "sheet"), ("sources", "sources bureau council"))


class ComponentTests(TestCase):
    def setUp(self):
        self.org = Row(pk="group")
        self.connection = Row(pk="connection", state="connected", organization_id="group", generation=2, configuration_version=1,
                              github_repo="ours/site", repository_id=42, branch="main", app_root="", site_url="https://example.org")
        self.setup = Row(connection_id="connection", **catalogue())
        self.setup.look = site()
        self.design = look.read(self.setup.look)

    def bind(self, doc, hint):
        return qa.pin(doc, hint, self.connection, self.setup, self.org.pk)

    def test_every_editable_kind_uses_original_content_and_preserves_semantics(self):
        plain = article()
        old = package.package(plain, article_id="article")
        for variant in qa.VARIANTS:
            with self.subTest(variant=variant):
                method = self.setup.method
                method["quick_answers"]["variant"] = variant
                method["article_components"] = spec.kit(method["quick_answers"])
                self.assertEqual(len(method["article_components"]["roles"]), 46)
                pinned = self.bind(plain, mixed())
                self.assertEqual(plain, document.checked(pinned))
                self.assertEqual(package.as_text(pinned), package.as_text(plain))
                rendered = package.package(pinned, article_id="article")
                self.assertTrue(presentation.matches(rendered, self.connection, self.setup))
                self.assertNotEqual(old["version"], rendered["version"])
                self.assertEqual(old["version"], rendered["presentation"]["content_digest"])
                nodes = qa.resolve(pinned)
                self.assertEqual(set(n["id"] for n in nodes), {p["id"] for p in plain["parts"]})
                self.assertEqual([n["role"] for n in nodes if n["id"] == "map"], ["figure", "caption"])
                self.assertEqual([n["tag"] for n in nodes if n["id"] == "often"], ["h3", "p", "p"])
                self.assertEqual([n["tag"] for n in nodes if n["role"] == "sources"], ["h2", "li", "li"])
                self.assertEqual(len(nodes), page.body_html(pinned, self.design).count("data-mlai-qa="))
                self.assertIn('<pre data-mlai-qa="code_sample"', rendered["body_html"])
                for name, original in old.items():
                    if name not in ("body_html", "version"):
                        self.assertEqual(rendered[name], original)
                stripped = re.sub(' data-mlai-qa="[^"]+" data-mlai-variant="[^"]+" style="[^"]+"', "", rendered["body_html"])
                self.assertEqual(stripped, old["body_html"])

    def test_native_measurements_are_pinned_and_changing_the_method_invalidates_delivery(self):
        from website_adapter.tests.test_presentation_queue import native_catalogue

        self.setup = Row(connection_id="connection", **native_catalogue())
        self.setup.look = site()
        plain = article()
        pinned = self.bind(plain, mixed())
        rendered = package.package(pinned, article_id="article")
        self.assertIn('data-mlai-variant="native"', rendered["body_html"])
        self.assertIn('border-top-left-radius:12px', rendered["body_html"])
        self.assertEqual(rendered["body_markdown"], package.package(plain, article_id="article")["body_markdown"])
        self.assertTrue(presentation.matches(rendered, self.connection, self.setup))
        self.setup.method["quick_answers"]["native"]["pieces"]["card"]["radius"] = 31
        self.assertFalse(presentation.matches(rendered, self.connection, self.setup))
        self.assertEqual(rendered, package.package(pinned, article_id="article"))

    def test_only_the_action_gets_the_site_button_style(self):
        from website_adapter.tests.test_presentation_queue import native_catalogue

        self.setup = Row(connection_id="connection", **native_catalogue())
        self.setup.look = site()
        for role, key in (("cta", "book"), ("download", "sheet")):
            with self.subTest(role=role):
                plain = article()
                pos = next(i for i, part in enumerate(plain["parts"]) if part["id"] == key)
                plain["parts"].insert(pos, {"id": "description", "kind": "text", "text": "This is free."})
                hint = mixed()
                next(group for group in hint["groups"] if group["role"] == role)["parts"].insert(0, "description")
                pinned = self.bind(plain, hint)
                nodes = {node["id"]: node for node in qa.resolve(pinned)}
                self.assertEqual(nodes["description"]["role"], "prose_section")
                self.assertNotIn("background-color", nodes["description"]["style"])
                self.assertIn("background-color", nodes[key]["style"])
                self.assertEqual(nodes[key]["role"], role)
                self.assertTrue(presentation.matches(package.package(pinned, article_id="article"), self.connection, self.setup))

    def test_malformed_proposals_and_host_slots_do_not_bind(self):
        plain = article()
        for role in (*spec.SHELL, "citation", "caption", "unknown", "direct_answer"):
            bad = mixed()
            bad["groups"][0]["role"] = role
            self.assertIs(self.bind(plain, bad), plain)
        for ids in ([], ["intro", "intro"], ["why"], ["bad"], [23], "intro"):
            bad = mixed()
            bad["groups"][0]["parts"] = ids
            self.assertIs(self.bind(plain, bad), plain)
        for bad in ({**mixed(), "css": "color:red"}, {**mixed(), "groups": []}, {**mixed(), "opening": "quick_answers"}):
            self.assertIs(self.bind(plain, bad), plain)
        self.setup.method = proved()["method"]
        self.assertIs(self.bind(plain, mixed()), plain)

    def test_unsafe_group_alone_falls_back_and_undo_restores_exact_version(self):
        plain = article(parts=[*opening(), *article()["parts"]])
        hint = mixed()
        hint["groups"][0]["role"] = "prose_section"
        hint["groups"].insert(0, {"role": "quick_answers", "parts": [part["id"] for part in opening()]})
        hint["opening"] = "quick_answers"
        bound = self.bind(plain, hint)
        before = package.package(bound, article_id="article")
        state = qa.editor_state(bound, self.design)
        changed = edits.changed(bound, [{"do": "remove", "part": "soil"}])
        after = package.package(changed.document, article_id="article")
        self.assertNotIn('data-mlai-qa="question"', after["body_html"])
        self.assertIn('data-mlai-qa="faq"', after["body_html"])
        self.assertIn("https://example.org/guides", after["body_html"])
        self.assertNotEqual(state["layout"], qa.editor_state(changed.document, self.design)["layout"])
        undone = edits.put_back(changed.document, changed.change)
        self.assertEqual(before, package.package(undone.document, article_id="article"))
        self.assertEqual(state, qa.editor_state(undone.document, self.design))
        self.assertEqual(bound["notes"], changed.document["notes"])

    def test_missing_media_and_wrapped_editor_targets_do_not_drop_text(self):
        self.setup.look = site(table="<div%%MLAI:PART%%><table>%%MLAI:HEAD%%%%MLAI:ROWS%%</table></div>")
        bound = self.bind(without_pictures(), mixed())
        styled = {n["role"] for n in qa.resolve(bound)}
        self.assertIn("faq", styled)
        self.assertFalse({"data_table", "figure", "caption"} & styled)
        self.assertIn("<table>", package.package(bound, article_id="draft")["body_html"])
        self.assertTrue(document.current_notes(bound))

    def test_table_and_combined_figure_keep_one_owner_and_independent_display_targets(self):
        table = '<div tabindex="0"%%MLAI:PART%%>\n<table class="native"><thead>%%MLAI:HEAD%%</thead><tbody>%%MLAI:ROWS%%</tbody></table></div>'
        image = '<figure%%MLAI:PART%%><img src="%%MLAI:SRC%%" alt="%%MLAI:ALT%%">'
        caption = '<figcaption class="note"%%MLAI:AT%%>%%MLAI:WORDS%%</figcaption>'
        self.setup.look = site(table=table, picture=image + "</figure>", **{"picture-captioned": image + caption + "</figure>"})
        design = look.read(self.setup.look)
        full = article()
        plain = article(parts=[part(full, "sizes"), part(full, "map")], notes=[])

        def tags(doc):
            return [(n["tag"], n["occurrence"]) for n in qa.editor_state(doc, design)["treatment"]]

        for table_role in ("comparison", "data_table"):
            for visual_role in ("figure", "annotated_visual"):
                with self.subTest(table=table_role, image=visual_role):
                    saved = self.bind(plain, proposal((table_role, "sizes"), (visual_role, "map")))
                    self.assertEqual(tags(saved), [("table", 0), ("figure", 0), ("figcaption", 1)])
                    html = page.body_html(saved, design)
                    self.assertEqual(html.count('data-part="map"'), 1)
                    self.assertEqual(html.count('data-part="sizes"'), 1)
                    self.assertIn(f'<table data-mlai-qa="{table_role}"', html)
                    self.assertIn(f'<figure data-mlai-qa="{visual_role}"', html)
                    self.assertIn('<figcaption data-mlai-qa="caption"', html)
                    self.assertIn('data-at="caption"', html)
                    self.assertIn('data-at="rows.1.0"', html)
                    self.assertEqual(html.count('data-mlai-qa='), 3)
                    original = package.package(saved, article_id="draft")
                    self.assertTrue(presentation.matches(original, self.connection, self.setup))
                    self.assertEqual(original["body_markdown"], package.body_markdown(plain))
                    self.assertIn('<p data-mlai-qa="caption"', original["body_html"])
                    changed = edits.changed(saved, [{"do": "words", "part": "map", "at": "caption", "html": ""}])
                    self.assertEqual(tags(changed.document), [("table", 0), ("figure", 0)])
                    self.assertNotIn("<figcaption", page.body_html(changed.document, design))
                    restored = edits.put_back(changed.document, changed.change).document
                    self.assertEqual(page.body_html(restored, design), html)
                    self.assertEqual(package.package(restored, article_id="draft"), original)

        pair = article(parts=[part(full, "map"), {"kind": "picture", "id": "other", "picture": "face"}], notes=[])
        paired = self.bind(pair, proposal(("image_pair", "map other")))
        self.assertEqual([(n["tag"], n["role"]) for n in qa.resolve(paired)],
                         [("figure", "image_pair"), ("figcaption", "caption"), ("figure", "image_pair")])
        self.assertEqual(page.body_html(paired, design).count('data-mlai-qa='), 3)

    def test_ambiguous_nested_targets_fall_back_only_for_the_affected_parts(self):
        table = '<div%%MLAI:PART%%><table></table><table><thead>%%MLAI:HEAD%%</thead><tbody>%%MLAI:ROWS%%</tbody></table></div>'
        combined = ('<figure%%MLAI:PART%%><img src="%%MLAI:SRC%%" alt="%%MLAI:ALT%%">'
                    '<figcaption></figcaption><figcaption%%MLAI:AT%%>%%MLAI:WORDS%%</figcaption></figure>')
        self.setup.look = site(table=table, **{"picture-captioned": combined})
        saved = self.bind(article(), mixed())
        html = page.body_html(saved, look.read(self.setup.look))
        self.assertIn('data-mlai-qa="faq"', html)
        self.assertFalse({"map", "sizes"} & {n["id"] for n in qa.resolve(saved)})
        self.assertIn('data-at="caption"', html)
        self.assertIn('data-at="rows.1.0"', html)

    def test_mixed_review_is_bound_to_current_user_scope_and_editor(self):
        saved = self.bind(article(), mixed())
        draft = Row(pk="id", number=3, organization_id=self.org.pk, document=saved, updated_at=None, working={})
        grant = publishing.review_state(draft, "owner", self.design, publishing.version(draft))
        owner = Row(pk="owner")
        self.assertTrue(publishing.reviewed(draft, owner, grant["review"], self.connection, self.setup))
        self.assertFalse(publishing.reviewed(draft, Row(pk="other"), grant["review"], self.connection, self.setup))
        self.assertNotIn("review", publishing.review_state(draft, "owner", look.PLAIN, publishing.version(draft)))
        self.setup.method["article_components"]["roles"]["figure"]["recipe"] = "modified"
        self.assertFalse(publishing.reviewed(draft, owner, grant["review"], self.connection, self.setup))

    @override_settings(ARTICLES_COMPONENTS_ORGANIZATIONS=("group",), ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=())
    def test_collection_negotiates_only_the_proved_level(self):
        run = Row(pk=1, run_id="new", run_request={runs.MARK: True}, result={}, status="completed", organization_id=self.org.pk,
                  organization=self.org, last_event_emitted_at=None, updated_at=runs.timezone.now())
        for method, query in ((None, ""), (proved()["method"], "?composition=article-roles-1"),
                              (catalogue()["method"], "?composition=article-roles-2")):
            self.setup.method = deepcopy(method)
            with (self.subTest(query=query), patch.object(runs, "_wait", return_value=True),
                  patch.object(writer, "_call", return_value=writer.Answer(200, {"complete": True, "document": article(),
                               "composition": mixed()})) as call, patch.object(store, "_name_of", return_value="Test"),
                  patch.object(store.Article, "objects") as objects, patch("django.db.transaction.atomic"),
                  patch.object(runs.website, "connection_of", return_value=self.connection), patch("website_adapter.models.WebsiteSetup.objects") as setups,
                  patch.object(runs.website, "renew_look"), patch.object(runs.website, "start_check") as check,
                  patch("workflow_runs.models.ContentFactoryRun.objects") as run_rows):
                run_rows.select_for_update.return_value.filter.return_value.first.return_value = run
                setups.filter.return_value.first.return_value = self.setup
                setups.filter.return_value.only.return_value.first.return_value = self.setup
                objects.filter.return_value.first.return_value = None
                objects.get_or_create.side_effect = lambda run, defaults: (store.Article(**json.loads(json.dumps(defaults))), True)
                saved = runs.fetch(run, someone_waits=True)
                call.assert_called_once_with("GET", "/api/runs/new/finished-article" + query)
                self.assertEqual(qa.KEY in saved.document, query.endswith("2"))
                check.assert_called_once_with(self.org, publishing.package_of(saved), None)

    def test_proof_does_not_follow_changed_attribution_claim_or_sources(self):
        for role in ("quotation", "statistic", "case_study"):
            with self.subTest(role=role):
                source = {"id": "ref", "kind": "source", "text": "Report", "link": "https://example.org/report"}
                part = ({"id": "claim", "kind": "quote", "items": ["Full original words.", "Attributed speaker"]}
                        if role == "quotation" else {"id": "claim", "kind": "text", "text": "One of three people in the sample."})
                saved = self.bind(article(parts=[part, source], notes=[]), proposal((role, "claim"), ("sources", "ref")))
                before = package.version_of(saved)
                self.assertIn(role, {n["role"] for n in qa.resolve(saved)})
                for command in ({"do": "words", "part": "claim", "at": "items.1" if role == "quotation" else "text",
                                 "html": "" if role == "quotation" else "Other words."}, {"do": "remove", "part": "ref"}):
                    changed = edits.changed(saved, [command])
                    self.assertNotIn(role, {n["role"] for n in qa.resolve(changed.document)})
                    self.assertEqual(before, package.version_of(edits.put_back(changed.document, changed.change).document))

    def test_missing_answer_or_description_removes_only_the_affected_treatment(self):
        plain = article(parts=[{"id": "intro", "kind": "text", "text": "Read on."},
                               {"id": "map", "kind": "picture", "picture": "shade"},
                               {"id": "often", "kind": "question", "question": "How often?", "items": ["Weekly."]}])
        saved = self.bind(plain, proposal(("prose_section", "intro"), ("annotated_visual", "map"), ("faq", "often")))
        for part, field, role in (("often", "items.0", "faq"), ("map", "alt", "annotated_visual")):
            self.assertIn(role, {n["role"] for n in qa.resolve(saved)})
            result = edits.changed(saved, [{"do": "words", "part": part, "at": field, "html": ""}])
            kept = {n["role"] for n in qa.resolve(result.document)}
            self.assertNotIn(role, kept)
            self.assertIn("prose_section", kept)
