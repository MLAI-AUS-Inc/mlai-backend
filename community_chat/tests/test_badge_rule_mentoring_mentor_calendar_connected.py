"""Rule ``mentoring.mentor_calendar_connected`` (``mentor.calendar``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    calendar, held_row, mentor, reverse,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MentorCalendarConnectedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentor_calendar_connected"]
    query_budget = 6

    def create(self, user, at):
        mentor(user, approved_at=at - timedelta(days=30))
        return calendar(user, at).pk

    def test_only_approved_mentors_with_a_connected_calendar_count(self):
        pending = make_user()
        mentor(pending)
        calendar(pending, BASE)
        calendar(make_user(), BASE)                      # no mentor profile
        rejected = make_user()
        mentor(rejected, approved_at=BASE, rejected_at=BASE)
        calendar(rejected, BASE)
        broken = make_user()
        mentor(broken, approved_at=BASE)
        calendar(broken, BASE, status="error")
        self.assertEqual(self.scan()[0], [])

    def test_disconnected_within_seven_days_reverses_but_later_keeps(self):
        from mentoring.calendar_models import MentorCalendarConnection

        quick, late = make_user(), make_user()
        first = self.create(quick, BASE)
        second = self.create(late, BASE + timedelta(minutes=1))
        live_engine(self.rule)
        MentorCalendarConnection.objects.filter(pk=first).update(status="disconnected",
                                                                 updated_at=BASE + timedelta(days=1))
        MentorCalendarConnection.objects.filter(pk=second).update(status="disconnected",
                                                                  updated_at=BASE + timedelta(days=9))
        reverse(self.rule)
        self.assertEqual(held_row("mentor.calendar", quick).metadata["revoked_reason"], "disconnected")
        self.assertEqual(held_row("mentor.calendar", late).status, "awarded")
