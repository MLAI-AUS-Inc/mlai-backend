"""Rule ``work.human_work_six_months`` (``hello.steady``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import held_row, recognition, reverse, task_assignment, time_request
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def seed(user, at, months=5):
    """Reviewed work in ``months`` distinct earlier months (31 days apart)."""
    return [recognition(user, at - timedelta(days=31 * index), "event_recap") for index in range(1, months + 1)]


@override_settings(**SETTINGS)
class HumanWorkSixMonthsRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["work.human_work_six_months"]
    scan_from = BASE - timedelta(days=1)
    query_budget = 10

    def create(self, user, at):
        seed(user, at)
        return f"volunteer.recognition:{recognition(user, at, 'event_recap').pk}"

    def test_two_outcomes_in_one_month_are_one_month(self):
        member = make_user()
        seed(member, BASE, months=4)
        recognition(member, BASE - timedelta(hours=1), "event_recap")
        recognition(member, BASE, "event_recap")
        self.assertEqual(self.scan()[0], [])

    def test_time_and_tasks_fill_months_too(self):
        member = make_user()
        seed(member, BASE, months=4)
        time_request(member, BASE - timedelta(days=31 * 5))
        task_assignment(member, BASE)
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [member.pk])

    def test_automatic_approvals_never_count(self):
        member = make_user()
        seed(member, BASE)
        recognition(member, BASE, "event_recap", history=[{"decision": "approve", "automatic": True}])
        self.assertEqual(self.scan()[0], [])

    def test_a_reversed_month_reverses_the_badge(self):
        from community_chat.volunteer.models import VolunteerRecognition

        member = make_user()
        rows = seed(member, BASE)
        recognition(member, BASE, "event_recap")
        live_engine(self.rule)
        VolunteerRecognition.objects.filter(pk=rows[0].pk).update(status="reversed")
        reverse(self.rule)
        self.assertEqual(held_row("hello.steady", member).status, "revoked")
