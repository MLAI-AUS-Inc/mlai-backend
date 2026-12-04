"""Rule ``work.roo_tasks_approved`` (``roo.task``, tiers 1, 5 and 20)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import held_row, ledger, reverse, slack_user, task_assignment
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class RooTasksApprovedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["work.roo_tasks_approved"]
    expected_tier = 1
    query_budget = 6

    def create(self, user, at):
        return task_assignment(user, at).pk

    def test_exclusions(self):
        assignee = slack_user(make_user())
        task_assignment(assignee, BASE, approver=assignee.slack_id)
        task_assignment(make_user(), BASE, awarded=False)
        task_assignment(make_user(), BASE, refunded=True)
        self.assertEqual(self.scan()[0], [])

    def test_five_distinct_tasks_reach_tier_five(self):
        member = make_user()
        rows = [task_assignment(member, BASE + timedelta(days=day)) for day in range(5)]
        task_assignment(member, BASE + timedelta(days=6), task=rows[0].task)    # the same task again
        self.assertEqual([hit.tier for hit in self.scan()[0]], [1, 5])

    def test_a_refunded_task_award_revokes_the_tier(self):
        from roo.models import Ledger

        member = make_user()
        row = task_assignment(member, BASE)
        live_engine(self.rule)
        award = Ledger.objects.get(reference_type="TASK_ASSIGNMENT", reference_id=str(row.pk))
        ledger(member, BASE + timedelta(days=2), kind="REFUND", delta=-5, refund_of=award)
        reverse(self.rule)
        self.assertEqual(held_row("roo.task", member, 1).status, "revoked")
