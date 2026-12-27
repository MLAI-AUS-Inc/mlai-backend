"""Article component admission, proof and replay using only local values."""
from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace
from unittest import TestCase

from .. import presentation as qa


def catalogue():
    """A worker must prove both trials against one final program."""
    from founder_articles.component_spec import kit

    setup = proved()
    method = setup["method"]
    method["capabilities"].append(qa.ARTICLE_COMPONENTS)
    method["article_components"] = kit(method["quick_answers"])
    proof = {**setup["quick_answers_proof"], "method_digest": qa.method_digest(method)}
    return {**setup, "quick_answers_proof": proof, "article_components_proof": dict(proof)}


def proved():
    """One successful setup and the evidence the worker sends at the end."""
    method = {"format": "mlai-method-1", "files": {"add_article.py": "sample é"}, "capabilities": [qa.QUICK_ANSWERS],
              "quick_answers": {"variant": "panels", "accent": "#a0b1c2"}}
    return {"method": method, "prepared_commit": "c1", "look": "bG9vaw==", "facts": {"look_of": {"commit": "c1", "their_code": "code"}},
            "quick_answers_proof": {"method_digest": qa.method_digest(method), "phone": True, "computer": True}}


class Example(TestCase):
    def setUp(self):
        self.connection = SimpleNamespace(pk="one", organization_id="ours", generation=2, configuration_version=3,
                                          github_repo="owner/site", repository_id=100, branch="main", app_root="site", site_url="example.test")
        self.setup = SimpleNamespace(connection_id="one", **proved())
        plan = {"schema": qa.QUICK_ANSWERS, "method_digest": qa.method_digest(self.setup.method), "variant": "panels",
                "scope_digest": qa.scope_digest(self.connection, self.setup), "content_digest": "c" * 64,
                "revision": "a" * 64, "nodes": [{"id": f"p{index}"} for index in range(5)]}
        self.first = {"format": "mlai-article-2", "article_id": "a", "version": qa.method_digest(plan), "presentation": plan}
        self.plain = {"format": "mlai-article-2", "article_id": "a", "version": "legacy"}
        self.row = SimpleNamespace(pk="row-a", article_id="a", article_version=self.first["version"], kind="article", state="live",
                                   landed={}, on_top_of=[], number=1, checked={"passed": True, "presentation": self.first["version"], "answers": "a" * 64})

    def full(self):
        self.setup.method = catalogue()["method"]
        self.first = self.package()
        self.row.article_version = self.first["version"]
        self.row.checked.update(presentation=self.row.article_version, presentation_schema=qa.ARTICLE_COMPONENTS)

    def package(self, **overrides):
        plan = {**self.first["presentation"], "schema": qa.ARTICLE_COMPONENTS, "method_digest": qa.method_digest(self.setup.method), **overrides}
        return {**self.first, "presentation": plan, "version": qa.method_digest(plan)}


class Admission(Example):
    def test_both_trials_bind_the_same_final_method_or_use_a_fresh_v1_trial(self):
        setup, v1 = catalogue(), proved()
        ordinary = qa.plain(v1["method"])
        self.assertEqual(qa.proved_method(setup, connected=True, components=True), setup["method"])
        self.assertEqual(qa.proved_method(v1, connected=True, components=True), v1["method"])
        self.assertEqual(qa.proved_method(setup, connected=True), ordinary)
        self.assertEqual(qa.proved_method(setup, connected=False, components=True), ordinary)
        for name in ("article_components_proof", "quick_answers_proof"):
            for proof in (None, v1["quick_answers_proof"], {**setup[name], "phone": False}, {**setup[name], "computer": 1}):
                self.assertEqual(qa.proved_method({**setup, name: proof}, connected=True, components=True), ordinary)

    def test_catalogue_is_closed_and_matches_the_site(self):
        method = catalogue()["method"]
        self.assertTrue(qa.supports_components(method))
        self.assertEqual(len(method["article_components"]["roles"]), 46)
        for capabilities in ([qa.QUICK_ANSWERS], [qa.ARTICLE_COMPONENTS], method["capabilities"][::-1], [*method["capabilities"], "other"]):
            self.assertFalse(qa.supported({**method, "capabilities": capabilities}))
        for change in ({"article_components": {}}, {"quick_answers": {"variant": "panels", "accent": "#111111"}}):
            self.assertFalse(qa.supported({**method, **change}))
        method["article_components"]["roles"]["callout"]["recipe"] = "other"
        self.assertFalse(qa.supported(method))
        stripped = qa.plain({**method, "capabilities": [*method["capabilities"], "other"]})
        self.assertEqual(stripped, {**qa.plain(proved()["method"]), "capabilities": ["other"]})

    def test_component_limits_and_method_binding(self):
        self.assertFalse(qa.matches(self.package(), self.connection, self.setup))
        self.full()
        self.assertTrue(qa.matches(self.package(schema=qa.QUICK_ANSWERS), self.connection, self.setup))
        for count in (0, 1, 256, 257):
            article = self.package(nodes=[{"id": str(i)} for i in range(count)])
            self.assertEqual(qa.matches(article, self.connection, self.setup), 1 <= count <= 256)
        remaining = 65_536 - len(json.dumps(self.package(nodes=[{"id": ""}])["presentation"]).encode())
        for extra in (0, 1):
            article = self.package(nodes=[{"id": "x" * (remaining + extra)}])
            self.assertEqual(qa.matches(article, self.connection, self.setup), extra == 0)
        for invalid in ({"schema": "future"}, {"other": "not allowed"}, {"variant": "bad"}, {"method_digest": "0" * 64}):
            self.assertFalse(qa.matches(self.package(**invalid), self.connection, self.setup))

    def test_live_replay_requires_the_same_component_receipt(self):
        self.full()
        request = {"articles": [self.plain], "live": {"a": self.first}}
        self.assertTrue(qa.current(request, self.connection, self.setup, [self.row]))
        self.row.checked.pop("presentation_schema")
        self.assertFalse(qa.current(request, self.connection, self.setup, [self.row]))

    def test_success_or_no_binding_but_the_whole_method_stays(self):
        evidence = proved()
        legacy = qa.plain(evidence["method"])
        self.assertEqual(qa.proved_method(evidence, connected=True), evidence["method"])
        self.assertEqual(qa.proved_method(evidence, connected=False), legacy)
        self.assertEqual(qa.proved_method({"method": legacy}, connected=True), legacy)
        for bad in ({"look": None}, {"prepared_commit": "c2"}, {"facts": {}}, {"quick_answers_proof": {}},
                    *({"quick_answers_proof": {**evidence["quick_answers_proof"], field: False}} for field in ("method_digest", "phone", "computer"))):
            self.assertEqual(qa.proved_method({**evidence, **bad}, connected=True), legacy)
        evidence["method"]["files"]["add_article.py"] += " changed"
        self.assertFalse(qa.supported(qa.proved_method(evidence, connected=True)))

    def test_design_tokens_are_closed(self):
        for variant in ("panels", "rail", "band", "rules"):
            self.setup.method["quick_answers"]["variant"] = variant
            self.assertTrue(qa.supported(self.setup.method))
        for bad in ({"variant": "other"}, {"accent": "#ABCDEF"}, {"accent": "#000000;background:url(#x)"}, {"css": ""}):
            self.assertFalse(qa.supported({**self.setup.method, "quick_answers": {**self.setup.method["quick_answers"], **bad}}))
        self.assertFalse(qa.supported({**self.setup.method, "files": {}}))

    def test_matching_words_are_not_matching_design_or_destination(self):
        self.assertTrue(qa.matches(self.first, self.connection, self.setup))
        self.assertTrue(qa.matches(self.plain, None, None))
        self.assertFalse(qa.matches(self.first, self.connection, None))
        for field in vars(self.connection):
            changed = SimpleNamespace(**{**vars(self.connection), field: "other"})
            self.assertFalse(qa.matches(self.first, changed, self.setup), field)
        for field in ("version", "presentation", "format"):
            self.assertFalse(qa.matches({**self.first, field: None}, self.connection, self.setup))
        for wrong in ({"unknown": "claim"}, {"nodes": []}, {"nodes": ["x" * 8000] * 5}, {"content_digest": None}):
            altered = {**self.first["presentation"], **wrong}
            self.assertFalse(qa.matches({**self.first, "presentation": altered, "version": qa.method_digest(altered)}, self.connection, self.setup))
        self.setup.method["quick_answers"]["accent"] = "#abcdef"
        self.assertFalse(qa.matches(self.first, self.connection, self.setup))

    def test_live_edit_needs_the_proved_package_including_when_new_version_is_plain(self):
        request = {"articles": [self.plain], "live": {"a": self.first}}
        self.assertTrue(qa.required(request, []))
        self.assertTrue(qa.current(request, self.connection, self.setup, [self.row]))
        self.assertFalse(qa.current(request, self.connection, self.setup, []))
        for previous in ({}, {"b": self.first}, {"a": self.plain}, {"a": {**self.first, "version": "older"}}):
            self.assertFalse(qa.current({**request, "live": previous}, self.connection, self.setup, [self.row]))
        wrong = deepcopy(self.setup)
        wrong.method["files"]["another"] = "new code"
        self.assertFalse(qa.current(request, self.connection, wrong, [self.row]))
        self.assertTrue(qa.required({"articles": [{"article_id": "a"}]}, [self.row]))
        self.assertTrue(qa.required({}, [self.row], taking_out=True))
        self.assertFalse(qa.required({"articles": [{"article_id": "b"}]}, [self.row]))

    def test_a_batch_is_one_delivery(self):
        request = {"articles": [self.plain, {**self.first, "article_id": "b"}]}
        self.assertTrue(qa.required(request, []))
        self.assertTrue(qa.current(request, self.connection, self.setup, []))
        self.connection.generation += 1
        self.assertFalse(qa.current(request, self.connection, self.setup, []))
