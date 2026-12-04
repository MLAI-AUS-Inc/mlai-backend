"""Rule ``community.intro_approved`` (``hello.intro``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, badge_rows, live_engine, make_user
from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges.rules import REGISTRY


def intro(user, at, *, status="approved", action="introduce_yourself", community=None):
    from community_chat.volunteer.models import VolunteerRecognition

    row = VolunteerRecognition.objects.create(
        community=community or community_id(), user=user, outcome_key=f"{action}:{user.pk}:{at.isoformat()}",
        action_key=action, occurred_at=at, status=status,
    )
    VolunteerRecognition.objects.filter(pk=row.pk).update(updated_at=at)
    return row.pk


@override_settings(**SETTINGS)
class IntroApprovedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.intro_approved"]

    def create(self, user, at):
        return intro(user, at)

    def test_exclusions(self):
        intro(make_user(), BASE, status="pending")
        intro(make_user(), BASE, status="reversed")
        intro(make_user(), BASE, action="helpful_answer")
        intro(make_user(), BASE, community="another-community")
        self.assertEqual(self.scan()[0], [])

    def test_a_later_approval_is_seen_and_dated_by_the_introduction(self):
        from community_chat.volunteer.models import VolunteerRecognition

        member = make_user()
        pk = intro(member, BASE, status="pending")
        hits, cursor, _ = self.scan(until=BASE + timedelta(days=5))
        self.assertEqual(hits, [])
        VolunteerRecognition.objects.filter(pk=pk).update(status="approved", updated_at=BASE + timedelta(days=6))
        hits, _, _ = self.scan(after=cursor)
        self.assertEqual([(hit.user_id, hit.became_true_at) for hit in hits], [(member.pk, BASE)])

    def test_reversal_revokes_only_engine_grants(self):
        from community_chat.volunteer.badges import daily
        from community_chat.volunteer.models import VolunteerRecognition

        member = make_user()
        pk = intro(member, BASE)
        live_engine(self.rule)
        VolunteerRecognition.objects.filter(pk=pk).update(status="reversed")
        tally = daily._Tally()
        daily.run_reversals(self.rule, now=BASE + timedelta(days=60), tally=tally)
        grant = badge_rows("hello.intro").get(actor_id=member.pk)
        self.assertEqual((grant.status, grant.metadata["revoked_reason"]), ("revoked", "reversed"))
        # Re-approval brings the engine grant back through the next live pass.
        VolunteerRecognition.objects.filter(pk=pk).update(status="approved")
        again = live_engine(self.rule)
        self.assertEqual(again.counts.get("reactivated"), 1)
