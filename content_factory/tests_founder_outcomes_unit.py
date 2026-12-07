"""Plan F2: six founder outcomes, chosen by the server, and the registry copy ratchet.

No database.
"""
import json
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from types import SimpleNamespace

from django.test import SimpleTestCase

from content_factory import founder_outcomes as outcomes

ROOT = Path(__file__).resolve().parents[1]
STOPPED_AT = datetime(2026, 12, 4, 5, 0, tzinfo=dt_timezone.utc)  # Friday 4 pm Melbourne


class OutcomeTests(SimpleTestCase):
    def test_copy_ids_map_to_one_outcome(self):
        cases = {"ask_review_draft": "your_turn", "fixing": "fixing", "stopped": "cant_do_yet",
                 "done_copy_ready_strategy": "done", "working": "working", "working_slow": "working",
                 "working_publishing": "working"}
        for copy_id, expected in cases.items():
            with self.subTest(copy_id=copy_id):
                self.assertEqual(outcomes.outcome_for_copy(copy_id), expected)

    def test_every_registry_copy_id_has_an_outcome(self):
        registry = json.loads((ROOT / "contracts" / "failure-codes.json").read_text())
        for copy_id in registry["founder_copy_ids"]:
            self.assertIn(outcomes.outcome_for_copy(copy_id), outcomes.OUTCOMES)

    def test_fixing_says_when_the_founder_hears_back(self):
        run = SimpleNamespace(result={}, updated_at=STOPPED_AT)
        decision = outcomes.with_outcome({"copyId": "fixing", "state": "working"}, run=run)
        self.assertEqual(decision["outcome"], "fixing")
        self.assertTrue(decision["dueBy"].startswith("2026-12-07"))  # Monday
        self.assertTrue(decision["body"].endswith("We'll update you by Monday 7 December."))
        self.assertIsNone(decision["retryAt"])

    def test_a_booked_self_heal_attempt_is_retrying(self):
        run = SimpleNamespace(result={"self_heal_v1": {"mode": "policy", "next_at": "2026-12-07T05:40:00+00:00"}},
                              updated_at=STOPPED_AT)
        decision = outcomes.with_outcome({"copyId": "working", "state": "working"}, run=run)
        self.assertEqual((decision["outcome"], decision["retryAt"]), ("retrying", "2026-12-07T05:40:00+00:00"))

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
