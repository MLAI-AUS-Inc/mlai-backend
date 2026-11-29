"""Rule ``work.human_work_first`` (``hello.deliver``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    held_row, recognition, reverse, slack_user, task_assignment, time_request,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class HumanWorkFirstRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["work.human_work_first"]
    query_budget = 10

    def create(self, user, at):
        return f"volunteer.recognition:{recognition(user, at, 'event_recap').pk}"

    def test_manual_time_and_tasks_count(self):
        timed, tasked = make_user(), make_user()
        time_request(timed, BASE)
        task_assignment(tasked, BASE + timedelta(minutes=1))
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [timed.pk, tasked.pk])

    def test_exclusions(self):
        recognition(make_user(), BASE, "event_recap", history=[{"decision": "approve", "automatic": True}])
        recognition(make_user(), BASE, "boost_startup")
        recognition(make_user(), BASE, "introduce_yourself")
        recognition(make_user(), BASE, "event_recap", status="pending")
        own = slack_user(make_user())
        time_request(own, BASE, approver=own.slack_id)
        time_request(make_user(), BASE, approver="")
        time_request(make_user(), BASE, refunded=True)
        assignee = slack_user(make_user())
        task_assignment(assignee, BASE, approver=assignee.slack_id)
        task_assignment(make_user(), BASE, awarded=False)
        task_assignment(make_user(), BASE, refunded=True)
        self.assertEqual(self.scan()[0], [])

    def test_a_reversed_recognition_reverses_the_badge(self):
        from community_chat.volunteer.models import VolunteerRecognition

        member = make_user()
        row = recognition(member, BASE, "event_recap")
        live_engine(self.rule)
        VolunteerRecognition.objects.filter(pk=row.pk).update(status="reversed")
        reverse(self.rule)
        self.assertEqual(held_row("hello.deliver", member).metadata["revoked_reason"], "work_reversed")
