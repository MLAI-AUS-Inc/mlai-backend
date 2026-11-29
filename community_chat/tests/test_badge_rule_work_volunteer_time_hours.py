"""Rule ``work.volunteer_time_hours`` (``volunteer.time``, tiers 1, 10 and 50 hours)."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_factories import held_row, ledger, reverse, slack_user, time_request
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class VolunteerTimeHoursRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["work.volunteer_time_hours"]
    expected_tier = 1
    query_budget = 6

    def create(self, user, at):
        return time_request(user, at, minutes=60).pk

    def test_minutes_add_up_to_an_hour(self):
        member = make_user()
        time_request(member, BASE, minutes=30)
        second = time_request(member, BASE + timedelta(days=1), minutes=45)
        hits = self.scan()[0]
        self.assertEqual([(hit.tier, hit.evidence_ref) for hit in hits], [(1, f"roo.pointsrequest:{second.pk}")])

    def test_ten_hours_reaches_the_second_tier(self):
        member = make_user()
        time_request(member, BASE, minutes=540)
        time_request(member, BASE + timedelta(days=1), minutes=60)
        self.assertEqual([hit.tier for hit in self.scan()[0]], [1, 10])

    def test_a_threshold_earned_beyond_the_first_history_page_is_counted(self):
        member = make_user()
        time_request(member, BASE, minutes=20)
        time_request(member, BASE + timedelta(minutes=1), minutes=20)
        crossing = time_request(member, BASE + timedelta(minutes=2), minutes=20)
        with patch.object(type(self.rule), "history_cap", 2):
            hits = self.scan()[0]
        self.assertEqual([(hit.tier, hit.evidence_ref) for hit in hits],
                         [(1, f"roo.pointsrequest:{crossing.pk}")])

    def test_exclusions(self):
        own = slack_user(make_user())
        time_request(own, BASE, approver=own.slack_id)
        time_request(make_user(), BASE, approver="")
        time_request(make_user(), BASE, approver=None)
        time_request(make_user(), BASE, refunded=True)
        pending = time_request(make_user(), BASE)
        type(pending).objects.filter(pk=pending.pk).update(status="pending")
        self.assertEqual(self.scan()[0], [])

    def test_a_refund_revokes_tiers_above_the_new_total(self):
        member = make_user()
        row = time_request(member, BASE, minutes=60)
        live_engine(self.rule)
        ledger(member, BASE + timedelta(days=2), kind="REFUND", delta=-6, refund_of=row.ledger_entry)
        reverse(self.rule)
        self.assertEqual(held_row("volunteer.time", member, 1).metadata["revoked_reason"], "refunded")
