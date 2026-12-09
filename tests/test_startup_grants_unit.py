"""Grants scan rules without Django, credentials or a database."""
from datetime import date
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("startup_grants_logic", ROOT / "startup_grants" / "logic.py")
logic = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(logic)

TODAY = date(2026, 12, 9)


def opportunity(**overrides):
    row = {
        "title": "Breakthrough AI Grant", "provider": "LaunchVic", "url": "https://launchvic.org/grants/ai?utm_source=x",
        "kind": "grant", "amount": "Up to $50k", "deadline": "2027-02-01", "rolling": False, "open_now": True,
        "summary": "Matched funding for early-stage AI startups in Victoria.",
        "eligibility": "Victorian company, under $2m revenue.", "why_fit": "Victorian AI startup, pre-revenue.", "fit": 0.9,
    }
    row.update(overrides)
    return row


class CleanOpportunitiesTests(unittest.TestCase):
    def clean(self, rows, posted=()):
        return logic.clean_opportunities(rows, today=TODAY, min_fit=0.8, posted_keys=set(posted))

    def test_keeps_a_strong_open_match(self):
        [item] = self.clean([opportunity()])
        self.assertEqual(item["key"], "https://launchvic.org/grants/ai")
        self.assertEqual(item["deadline"], "2027-02-01")

    def test_drops_weak_closed_soon_closing_and_insecure(self):
        rows = [
            opportunity(fit=0.6),
            opportunity(open_now=False),
            opportunity(deadline="2026-12-12"),
            opportunity(deadline="", rolling=False),
            opportunity(url="http://launchvic.org/x"),
            opportunity(url="not a url"),
            opportunity(title=""),
        ]
        self.assertEqual(self.clean(rows), [])

    def test_rolling_programs_need_no_deadline(self):
        [item] = self.clean([opportunity(deadline="", rolling=True)])
        self.assertEqual(item["deadline"], "")

    def test_skips_recently_posted_and_duplicates(self):
        self.assertEqual(self.clean([opportunity()], posted={"https://launchvic.org/grants/ai"}), [])
        rows = [opportunity(), opportunity(url="https://www.launchvic.org/grants/ai/")]
        self.assertEqual(len(self.clean(rows)), 1)

    def test_bad_input_is_ignored(self):
        self.assertEqual(self.clean(None), [])
        self.assertEqual(self.clean(["x", 3, {"fit": "high"}]), [])


class ParseTests(unittest.TestCase):
    def test_reads_fenced_and_wrapped_json(self):
        self.assertEqual(logic.parse_json_output('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(logic.parse_json_output('Here: {"a": 1} done'), {"a": 1})
        self.assertIsNone(logic.parse_json_output("no json"))
        self.assertIsNone(logic.parse_json_output("[1, 2]"))


class MatchTests(unittest.TestCase):
    def test_adds_only_strong_known_startups_and_caps_them(self):
        base = logic.clean_opportunities([opportunity()], today=TODAY, min_fit=0.8, posted_keys=set())
        base[0]["startups"] = [{"company_id": "a", "name": "Alpha", "mentions": [], "reason": "fit"}]
        candidates = {cid: {"company_id": cid, "name": cid.upper(), "mentions": [f"U{cid}"]} for cid in "bcdef"}
        output = {"matches": [
            {"opportunity_index": 0, "company_id": "b", "fit": 0.95, "reason": "Vic AI"},
            {"opportunity_index": 0, "company_id": "c", "fit": 0.5, "reason": "weak"},
            {"opportunity_index": 0, "company_id": "zz", "fit": 0.99, "reason": "unknown"},
            {"opportunity_index": 3, "company_id": "d", "fit": 0.99, "reason": "bad index"},
            {"opportunity_index": 0, "company_id": "a", "fit": 0.99, "reason": "already the pick"},
            {"opportunity_index": 0, "company_id": "e", "fit": 0.85, "reason": "ok"},
            {"opportunity_index": 0, "company_id": "f", "fit": 0.9, "reason": "ok"},
        ]}
        [item] = logic.apply_matches(base, output, candidates, min_fit=0.8, max_extra=2)
        self.assertEqual([s["company_id"] for s in item["startups"]], ["a", "b", "f"])

    def test_no_output_keeps_the_pick(self):
        items = logic.apply_matches([{"title": "x", "startups": [{"company_id": "a"}]}], None, {}, min_fit=0.8, max_extra=4)
        self.assertEqual(items[0]["startups"], [{"company_id": "a"}])


class PickTests(unittest.TestCase):
    def test_never_researched_first_then_oldest(self):
        pool = [{"company_id": cid, "created_at": f"2026-0{i}"} for i, cid in enumerate("abcd", start=1)]
        last = {"a": "2026-12-01", "b": "2026-11-01"}
        self.assertEqual([p["company_id"] for p in logic.choose_picks(pool, last, 3)], ["c", "d", "b"])


class MessageTests(unittest.TestCase):
    def test_post_reads_like_the_jobs_digest(self):
        items = [{
            "url": "https://launchvic.org/grants/ai", "title": "AI <Grant>", "provider": "LaunchVic",
            "amount": "Up to $50k", "deadline": "2027-02-01", "summary": "Matched funding for AI startups.",
            "startups": [
                {"name": "Alpha & Co", "mentions": ["U1", "U2", "U3"], "reason": "Victorian AI startup"},
                {"name": "Beta", "mentions": [], "reason": "Melbourne health AI"},
            ],
        }]
        message = logic.format_message(TODAY, items)
        self.assertTrue(message["text"].startswith("1 grant + free opportunity for MLAI startups · Wednesday, 9 December 2026"))
        self.assertIn("*1. <https://launchvic.org/grants/ai|AI &lt;Grant&gt;>* — LaunchVic", message["text"])
        self.assertIn("(Up to $50k · closes 1 Feb 2027)", message["text"])
        self.assertIn("• <@U1> <@U2> (*Alpha &amp; Co*): Victorian AI startup", message["text"])
        self.assertNotIn("<@U3>", message["text"])
        self.assertIn("• *Beta*: Melbourne health AI", message["text"])
        self.assertEqual(message["blocks"][0]["type"], "header")
        self.assertEqual(message["blocks"][-1]["type"], "context")

    def test_brief_never_exceeds_limit(self):
        brief = logic.startup_brief({"name": "A", "description": "x " * 1000}, limit=200)
        self.assertLessEqual(len(brief), 200)


if __name__ == "__main__":
    unittest.main()


class PlainTextTests(unittest.TestCase):
    def test_strips_citations_links_and_urls(self):
        _clip = logic._clip
        cut = "OpenAI backed Watt The Hack. ([watt-the-hack.com](https://watt-the"
        self.assertEqual(_clip(cut, 200), "OpenAI backed Watt The Hack.")
        full = "Teams keep testing after judging ([featherless.ai](https://featherless.ai/x?utm_source=openai))."
        self.assertEqual(_clip(full, 200), "Teams keep testing after judging.")
        self.assertEqual(_clip("See [the guide](https://x.org/a) now", 200), "See the guide now")
