"""Portable contract examples. No Django runner, database, secrets or HTTP."""
import json
import unittest
from copy import deepcopy
from pathlib import Path

from .website_review import merge, project, public_url

EXAMPLE = json.loads((Path(__file__).resolve().parents[1] / "contracts/website-research-v1.json").read_text())["example"]


class WebsiteReviewTests(unittest.TestCase):
    def setUp(self):
        self.review = deepcopy(EXAMPLE["read"])
        self.saved = self.review["savedValues"]
        self.body = deepcopy(EXAMPLE["save"]["researchReview"])

    def test_matching_path_only(self):
        self.assertEqual(public_url("https://www.SUNROOM.example/Shop/Store/?utm=x#1", "sunroom.example"),
                         "https://www.sunroom.example/Shop/Store/")
        for invalid in ("https://a:b@sunroom.example/p", "https://sunroom.example:8000/",
                        "http://sunroom.example/", "https://sunroom.example\\@elsewhere.example",
                        "https://other.example/shop", "https://sunroom.example/X/%2e%2e/b", "https://@sunroom.example"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                public_url(invalid, "sunroom.example")

    def test_example_round_trip(self):
        patch, decisions, excluded = merge(self.review, self.saved, self.body)
        expected = EXAMPLE["afterSave"]
        for key in ("seedKeywords", "targetAudience", "companyContext", "competitors"):
            self.assertEqual(patch[key], expected[key])
        self.assertEqual(excluded, expected["excludedCompetitors"])
        self.assertEqual(decisions, self.body["decisions"])
        self.assertNotIn("name", patch)
        self.assertEqual(self.saved["competitors"], [])

    def test_dismiss_does_not_remove_existing(self):
        self.saved["competitors"] = ["prior.example"]
        patch, _, excluded = merge(self.review, self.saved, dict(operationId="x", decisions=[
            dict(id="c1", action="dismiss"), dict(id="c2", action="dismiss")]))
        self.assertNotIn("competitors", patch)
        self.assertEqual(excluded, ["citypots.example", "opengarden.example"])

    def test_clear_remove_and_unsure(self):
        self.saved["competitors"] = ["a.example", "b.example"]
        patch, choices, excluded = merge(self.review, self.saved, dict(operationId="x",
            decisions=[dict(id="c1", action="unsure")], remove={"competitors": ["a.example"]},
            additions={"targetAudience": "", "seedKeywords": []}))
        self.assertEqual(patch, {"competitors": ["b.example"], "targetAudience": "", "seedKeywords": []})
        self.assertEqual(choices, [{"id": "c1", "action": "unsure"}])
        self.assertEqual(excluded, ["a.example"])
        patch, _, excluded = merge(self.review, self.saved, dict(operationId="x", additions={"competitors": []}))
        self.assertEqual(patch["competitors"], [])
        self.assertEqual(excluded, ["a.example", "b.example"])

    def test_undo_and_edit_do_not_borrow_an_observation(self):
        self.review.update(excludedCompetitors=["citypots.example"], decisions=[dict(id="c1", action="dismiss")])
        patch, choices, excluded = merge(self.review, self.saved, dict(operationId="undo", decisions=[
            dict(id="c1", action="accept", value="fake.example"),
            dict(id="term1", action="edit", value="indoor plants", metric=500)]))
        self.assertEqual(patch, {"competitors": ["citypots.example"], "seedKeywords": ["indoor plants"]})
        self.assertEqual(excluded, [])
        self.assertNotIn("metric", choices[1])

    def test_edit_replaces_a_saved_choice_and_preserves_unrelated_manual_entries(self):
        self.saved.update(seedKeywords=["balcony herb garden", "manual phrase"],
                          competitors=["manual.example", "edited.example"])
        self.review.update(decisions=[dict(id="term1", action="accept"),
                                      dict(id="c1", action="edit", value="edited.example")],
                           excludedCompetitors=["citypots.example"])
        changes = dict(operationId="change", decisions=[dict(id="term1", action="edit", value="new phrase"),
                                                        dict(id="c1", action="edit", value="new.example")],
                       additions={"seedKeywords": ["NEW PHRASE"], "competitors": ["www.new.example"]})
        patch, decisions, excluded = merge(self.review, self.saved, changes)
        self.assertEqual(patch, {"seedKeywords": ["manual phrase", "new phrase"],
                                 "competitors": ["manual.example", "new.example"]})
        self.assertEqual(excluded, ["citypots.example", "edited.example"])
        self.review.update(decisions=decisions, excludedCompetitors=excluded)
        self.assertEqual(merge(self.review, patch, changes), (patch, decisions, excluded))
        restored, _, blocked = merge(self.review, patch, dict(operationId="restore", decisions=[
            dict(id="c1", action="accept"), dict(id="term1", action="clear")]))
        self.assertEqual(restored, {"competitors": ["manual.example", "citypots.example"],
                                    "seedKeywords": ["manual phrase"]})
        self.assertEqual(blocked, ["edited.example", "new.example"])

    def test_editing_an_unsaved_guess_does_not_remove_an_independent_manual_value(self):
        self.saved["competitors"] = ["citypots.example"]
        patch, _, excluded = merge(self.review, self.saved, dict(operationId="change", decisions=[
            dict(id="c1", action="edit", value="new.example")]))
        self.assertEqual(patch["competitors"], ["citypots.example", "new.example"])
        self.assertEqual(excluded, [])

    def test_refuse_null_invalid_and_duplicate_without_mutation(self):
        before = deepcopy(self.saved)
        for body in ({"decisions": [dict(id="wrong", action="accept")]}, {"decisions": None},
                     {"additions": {"competitors": None}}, {"additions": {"seedKeywords": [None]}},
                     {"additions": {"competitors": ["sunroom.example"]}}, {"additions": {"githubRepo": "x"}},
                     {"decisions": [dict(id="customer", action="accept")] * 2},
                     {"decisions": [dict(id="c1", action="edit", value="https://x.example/p")]}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                merge(self.review, self.saved, dict(operationId="x", **body))
            self.assertEqual(self.saved, before)

    def test_evidence_and_dismissal_boundaries(self):
        self.review["sources"].append(dict(id="bad", url="javascript:alert(1)", readAt="2026-10-01"))
        self.review["suggestions"].extend([
            dict(id="fake", field="name", value="Unknown", sourceIds=["bad"], origin="captured"),
            dict(id="pub", field="competitors", value="journal.example", type="publication", origin="inferred")])
        sources, rows = project(self.review, self.review["domain"], ["opengarden.example"])
        self.assertEqual([s["id"] for s in sources], ["home"])
        self.assertEqual([s["id"] for s in rows], ["line", "customer", "problem", "about", "term1", "term2", "c1"])
        self.assertEqual(project({"schemaVersion": 9}, self.review["domain"], []), ([], []))

    def test_observed_zero_is_distinct_from_a_ranking_default(self):
        row = self.review["suggestions"][4]
        for metric in (None, 0, 50, {"value": 0}):
            row["metric"] = metric
            self.assertIsNone(project(self.review, self.review["domain"], [])[1][4]["metric"])
        row["metric"] = dict(value=0, kind="observed", phrase=row["value"], provider="Google Search Console", market="AU",
                             metric="impressions", language="en", window="2026-10-01/2026-10-31",
                             collectedAt="2026-11-01T10:00:00Z")
        self.assertEqual(project(self.review, self.review["domain"], [], market="AU")[1][4]["metric"]["value"], 0)
        self.assertIsNone(project(self.review, self.review["domain"], [], market="NZ")[1][4]["metric"])
        row["metric"].update(provider="DataForSEO", kind="estimated", metric="estimatedMonthlySearches")
        self.assertEqual(project(self.review, self.review["domain"], [], market="AU")[1][4]["metric"]["metric"],
                         "estimated_monthly_searches")
        row["metric"]["phrase"] = "other"
        self.assertIsNone(project(self.review, self.review["domain"], [], market="AU")[1][4]["metric"])
