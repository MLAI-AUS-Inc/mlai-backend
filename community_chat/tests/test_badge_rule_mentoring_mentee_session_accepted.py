"""Rule ``mentoring.mentee_session_accepted`` (``mentee.booked``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import (
    held_row, mentor, reverse, session,
)
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def accepted(founder, at, **fields):
    fields.setdefault("status", "accepted")
    return session(mentor(), founder, at + timedelta(days=5), responded_at=at, **fields)


@override_settings(**SETTINGS)
class MenteeSessionAcceptedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["mentoring.mentee_session_accepted"]
    query_budget = 6

    def create(self, user, at):
        return accepted(user, at).pk

    def test_declined_expired_cancelled_and_unanswered_sessions_never_count(self):
        for status in ("declined", "expired", "cancelled", "requested"):
            accepted(make_user(), BASE, status=status)
        session(mentor(), make_user(), BASE, status="accepted")      # no reply time
        own = mentor()
        session(own, own.user, BASE, status="accepted", responded_at=BASE)
        self.assertEqual(self.scan()[0], [])

    def test_completed_sessions_count(self):
        member = make_user()
        accepted(member, BASE, status="completed")
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [member.pk])

    def test_cancelled_within_seven_days_reverses_but_later_keeps(self):
        from mentoring.models import MentorSession

        quick, late = make_user(), make_user()
        first = accepted(quick, BASE)
        second = accepted(late, BASE + timedelta(minutes=1))
        live_engine(self.rule)
        MentorSession.objects.filter(pk=first.pk).update(status="cancelled", cancelled_at=BASE + timedelta(days=2))
        MentorSession.objects.filter(pk=second.pk).update(status="cancelled", cancelled_at=BASE + timedelta(days=8))
        reverse(self.rule)
        self.assertEqual(held_row("mentee.booked", quick).metadata["revoked_reason"], "cancelled")
        self.assertEqual(held_row("mentee.booked", late).status, "awarded")
