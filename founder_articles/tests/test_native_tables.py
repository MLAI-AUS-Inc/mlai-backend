"""Portable table proof compatibility. No database or website required."""
import gzip
import json
from types import SimpleNamespace
from unittest import TestCase

from website_adapter import presentation
from website_adapter.tests.test_presentation import catalogue

from .. import component_spec, look, package, quick_answers
from .sample import article


def native_setup(version):
    trial = catalogue()
    method = trial["method"]
    method["capabilities"].append(presentation.ARTICLE_NATIVE)
    method["quick_answers"]["native"] = {
        "version": version, "source": "a" * 64, "paper": "#ffffff", "ink": "#181818",
        "pieces": {"table": {"x": 16, "y": 12, "edge": "#aabbcc"}},
    }
    method["article_components"] = component_spec.kit(method["quick_answers"])
    for key in ("quick_answers_proof", "article_components_proof"):
        trial[key]["method_digest"] = presentation.method_digest(method)
    html = '<main><h1 data-part="title" data-at="text">%%MLAI:TITLE%%</h1>%%MLAI:BODY%%</main>'
    trial["look"] = gzip.compress(json.dumps({"v": 1, "page": html, "blocks": {}}).encode())
    return trial


class NativeTableTests(TestCase):
    def test_saved_review_keeps_its_method_and_wrapping(self):
        connection = SimpleNamespace(pk="site", state="connected", organization_id=10, generation=2,
                                     configuration_version=1, github_repo="team/example", repository_id=1,
                                     branch="main", app_root="", site_url="https://example.org/")
        clean = article(parts=[{"kind": "table", "id": "sizes", "head": ["Tree", "Climate"],
                                "rows": [["Bottlebrush", "Temperate"]]}])
        hint = {"schema": "article-roles-2", "opening": "none", "groups": [{"role": "data_table", "parts": ["sizes"]}]}
        trials = [native_setup(1), native_setup(2)]
        saved = []
        for trial, wrap in zip(trials, ("anywhere", "normal")):
            method = presentation.proved_method(trial, connected=True, components=True)
            self.assertEqual(method, trial["method"])
            setup = SimpleNamespace(connection_id=connection.pk, **trial)
            pinned = quick_answers.pin(clean, hint, connection, setup, connection.organization_id)
            rendered = package.package(pinned, article_id="article")
            self.assertTrue(presentation.matches(rendered, connection, setup))
            self.assertEqual(rendered["body_markdown"], package.package(clean, article_id="article")["body_markdown"])
            treatment, = quick_answers.editor_state(pinned, look.read(setup.look))["treatment"]
            for css in (treatment["style"], treatment["children"]["th"], treatment["children"]["td"]):
                self.assertIn("overflow-wrap:" + wrap, css)
                self.assertIn('style="' + css + '"', rendered["body_html"])
            saved.append((setup, pinned, rendered))
        (old, pinned, prior), (new, _, current) = saved
        self.assertNotIn("overflow-x:auto", prior["body_html"])
        self.assertIn("overflow-x:auto", current["body_html"])
        self.assertNotEqual(prior["version"], current["version"])
        self.assertFalse(presentation.matches(prior, connection, new))
        self.assertFalse(presentation.matches(current, connection, old))
        self.assertEqual(package.package(pinned, article_id="article"), prior)
        stale = {**trials[1], "article_components_proof": trials[0]["article_components_proof"]}
        self.assertEqual(presentation.proved_method(stale, connected=True, components=True), presentation.plain(new.method))
