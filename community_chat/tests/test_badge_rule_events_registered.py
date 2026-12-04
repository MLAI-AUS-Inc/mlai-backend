"""Rule ``events.registered`` (``event.rsvp``, Auto+)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class RegisteredRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["events.registered"]
    query_budget = 6

    def create(self, user, at):
        return f.rsvp(user, at).pk

    def test_only_approved_live_registrations_count(self):
        f.rsvp(make_user(), BASE, approval_status="pending_approval")
        f.rsvp(make_user(), BASE, removed_at=BASE)
        self.assertEqual(self.scan()[0], [])

    def test_an_unverified_account_never_counts(self):
        f.rsvp(make_user(), BASE, verified=False)
        self.assertEqual(self.scan()[0], [])

    def test_a_contact_matched_by_email_alone_never_counts(self):
        f.rsvp(make_user(), BASE, linked=False)
        self.assertEqual(self.scan()[0], [])

    def test_verification_after_the_cursor_recovers_an_older_registration(self):
        member = make_user()
        signup = f.rsvp(member, BASE, verified=False)
        before = BASE + timedelta(days=1)
        verified = before + timedelta(days=1)
        type(member).objects.filter(pk=member.pk).update(email_verified_at=verified)
        hits, cursor, more = self.rule.scan_live(
            after=(before, None), until=verified + timedelta(days=1), limit=50,
        )
        self.assertEqual([(hit.user_id, hit.became_true_at) for hit in hits], [(member.pk, BASE)])
        self.assertEqual(cursor, (verified, signup.pk))
        self.assertFalse(more)

    def test_only_the_first_registration_hits(self):
        member = make_user()
        f.rsvp(member, BASE)
        later = f.rsvp(member, BASE.replace(day=3))
        hits, _, _ = self.scan(after=(BASE.replace(day=2), None))
        self.assertEqual(hits, [])
        self.assertTrue(later.pk)
