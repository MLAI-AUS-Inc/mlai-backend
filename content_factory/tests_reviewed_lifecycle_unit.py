"""DB-free acceptance tests of status, destination and replacement distinctions."""
from types import SimpleNamespace
from unittest import TestCase

from founder_articles.tests.sample import article, without_pictures
from .article_briefs import BriefError
from .reviewed_controls import _title, same_topic
from .reviewed_library import _merge
from .reviewed_lifecycle import _state
from .reviewed_settlement import ORDER


class ReviewedLifecycleUnitTests(TestCase):
    def test_no_replacement_is_implicit_or_equivalent(self):
        for action, title in (("switch", None), ("switch", ""), ("switch", "x" * 161),
                              ("switch", "!!!"), ("stop", "Another"), ("retry", None)):
            with self.subTest(action=action, title=title), self.assertRaises(BriefError):
                _title(action, title)
        self.assertEqual(_title("switch", " A  different\narticle  "), "A different article")
        self.assertIsNone(_title("stop", None))
        self.assertTrue(same_topic(" CAFÉ  trees?", "Cafe\u0301 trees"))
        self.assertFalse(same_topic("Sydney to Cairns", "Cairns to Sydney"))

    def test_usable_text_and_missing_assets_are_separate_from_terminal_state(self):
        row = SimpleNamespace(payload={ORDER: {"product": "article"}}, state="delivered", attempts=1)
        run = SimpleNamespace(status="completed", result={})
        self.assertEqual(_state(row, None, None, {}, []), "unavailable")
        self.assertEqual(_state(row, run, None, {}, []), "waiting")
        run.status = "failed"
        self.assertEqual(_state(row, run, None, {}, []), "waiting")
        issues = []
        saved = SimpleNamespace(document=without_pictures())
        self.assertEqual(_state(row, run, saved, {}, issues), "partial")
        self.assertEqual(issues, ["One place needs a check.", "2 pictures are missing."])
        saved.document = article(notes=[])
        self.assertEqual(_state(row, run, saved, {}, []), "ready")

    def test_status_never_specs_delivery_from_an_unknown_response(self):
        row = SimpleNamespace(payload={ORDER: {"product": "research"}}, state="awaiting_resolution", attempts=5)
        self.assertEqual(_state(row, None, None, {}, []), "waiting")
        run = SimpleNamespace(status="completed")
        self.assertEqual(_state(row, run, None, {}, []), "unavailable")
        self.assertEqual(_state(row, run, None, {"classificationFrozen": True, "state": "partial"}, []), "partial")
        for status, state in (("running", "working"), ("queued", "queued"), ("denied", "failed"),
                              ("cancelled", "stopped"), ("unknown", "unavailable")):
            run.status = status
            self.assertEqual(_state(row, run, None, {}, []), state)

    def test_merge_before_filter_and_page_across_all_aliases(self):
        def row(i, kind):
            return (str(i), {"id": str(i), "kind": kind, "title": f"{kind} {i}", "updatedAt": "2026-01-01"},
                    (f"keyword {i}" if kind == "legacy" else f"description {i}",))
        sources = [[row(i, "article") for i in range(21)], [row(i, "legacy") for i in range(22)]]
        first = _merge(sources, "", 1)
        last = _merge(sources, "", 2)
        self.assertTrue(first["hasMore"])
        self.assertFalse(last["hasMore"])
        self.assertEqual(first["total"], 22)
        self.assertEqual(len({item["id"] for item in first["items"] + last["items"]}), 22)
        for query in ("KEYWORD  18", "description 18", "LEGACY 18"):
            self.assertEqual(_merge(sources, query, 1)["items"], [row(18, "article")[1]])
