"""Plan F2: what a founder sees about a monthly update, chosen by the server, and the registry copy ratchet.

No database.
"""
import json
from datetime import datetime, timezone as dt_timezone
from pathlib import Path

from django.test import SimpleTestCase

from content_factory import founder_outcomes as outcomes

ROOT = Path(__file__).resolve().parents[1]
STOPPED_AT = datetime(2026, 12, 4, 5, 0, tzinfo=dt_timezone.utc)  # Friday 4 pm Melbourne


class MonthlyOutcomeTests(SimpleTestCase):
    def test_monthly(self):
        self.assertEqual(outcomes.monthly_outcome(status="completed", kind=None, founder_can_fix=False, next_retry_at=None), "done")
        self.assertEqual(outcomes.monthly_outcome(status="failed", kind="no_facts", founder_can_fix=True, next_retry_at=None), "your_turn")
        self.assertEqual(outcomes.monthly_outcome(status="failed", kind="internal", founder_can_fix=False, next_retry_at=None), "fixing")
        self.assertEqual(outcomes.monthly_outcome(status="failed", kind="internal", founder_can_fix=False, next_retry_at="x"), "retrying")
        self.assertEqual(outcomes.monthly_outcome(status="running", kind=None, founder_can_fix=False, next_retry_at=None), "working")

    def test_a_monthly_run_we_are_fixing_has_a_due_day(self):
        self.assertIsNone(outcomes.monthly_due_by("your_turn", STOPPED_AT))
        self.assertTrue(outcomes.monthly_due_by("fixing", STOPPED_AT).startswith("2026-12-07"))  # Monday


class RegistryCopyRatchetTests(SimpleTestCase):
    """New registry codes must speak to founders plainly and name who acts."""

    def setUp(self):
        self.registry = json.loads((ROOT / "contracts" / "failure-codes.json").read_text())
        self.baseline = json.loads((ROOT / "contracts" / "founder-copy-lint-baseline.json").read_text())

    def test_no_new_code_uses_internal_words_in_its_founder_message(self):
        banned = self.baseline["banned_words"]
        current = {entry["code"] for entry in self.registry["codes"]
                   if any(word in str(entry.get("user_message") or "").lower() for word in banned)}
        new = sorted(current - set(self.baseline["user_message_uses_banned_words"]))
        self.assertEqual(new, [], "Rewrite these founder messages in plain words (plan F2).")

    def test_every_needs_user_code_names_a_founder_action(self):
        missing = {entry["code"] for entry in self.registry["codes"]
                   if entry["failure_class"] == "needs_user" and not entry.get("action_id")
                   and not str(entry.get("founder_copy_id") or "").startswith("ask_")}
        self.assertEqual(sorted(missing - set(self.baseline["needs_user_without_action"])), [])
