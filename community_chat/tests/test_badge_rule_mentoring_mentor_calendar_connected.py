"""Rule ``mentoring.mentor_calendar_connected`` (``mentor.calendar``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    calendar, held_row, interval, mentor, reverse, stamp,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MentorCalendarConnectedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentor_calendar_connected"]
    query_budget = 6

    def create(self, user, at):
        mentor(user, approved_at=at - timedelta(days=30))
        return interval(calendar(user, at)).pk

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
        self.create(late, BASE + timedelta(minutes=1))
        live_engine(self.rule)
        from django.utils import timezone
        from integrations.models import BadgeConnectionInterval

        stamp(BadgeConnectionInterval.objects.get(pk=first), started_at=timezone.now() - timedelta(days=1))
        MentorCalendarConnection.objects.filter(user__in=(quick, late)).update(status="disconnected")
        MentorCalendarConnection.objects.filter(user=quick).update(updated_at=timezone.now() + timedelta(days=30))
        reverse(self.rule)
        self.assertEqual(held_row("mentor.calendar", quick).metadata["revoked_reason"], "disconnected")
        self.assertEqual(held_row("mentor.calendar", late).status, "awarded")

    def test_calendar_disconnect_and_reconnect_on_same_row_preserve_first_period(self):
        from django.utils import timezone
        from mentoring.calendars.service import disconnect

        member = make_user()
        stamp(mentor(member, approved_at=BASE), is_active=True)
        row = calendar(member, timezone.now() - timedelta(days=8))
        original = interval(row)
        disconnect(member, row.pk)
        original.refresh_from_db()
        first_end = original.ended_at
        self.assertIsNotNone(first_end)
        self.assertEqual(self.rule.still({member.pk}), {member.pk})
        disconnect(member, row.pk)
        original.refresh_from_db()
        self.assertEqual(original.ended_at, first_end)
        stamp(row, status="connected")
        second = interval(row)
        self.assertGreaterEqual(second.started_at, first_end)
        self.assertNotEqual(original.pk, second.pk)
