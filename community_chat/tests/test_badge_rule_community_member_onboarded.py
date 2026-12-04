"""Rule ``community.member_onboarded`` (``member.onboarded``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class MemberOnboardedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.member_onboarded"]
    query_budget = 6

    def create(self, user, at):
        return f.member_profile(user, reviewed_at=at, submitted_at=at - timedelta(days=1)).pk

    def test_forms_not_yet_approved_never_count(self):
        for status in ("incomplete", "submitted", "rejected"):
            f.member_profile(make_user(), status=status, reviewed_at=BASE, submitted_at=BASE)
        self.assertEqual(self.scan()[0], [])

    def test_dated_by_submission_then_first_device_when_never_reviewed(self):
        submitted, device_only, undated = make_user(), make_user(), make_user()
        f.member_profile(submitted, submitted_at=BASE)
        f.member_profile(device_only)
        f.device(device_only, BASE + timedelta(hours=1))
        f.member_profile(undated)
        hits = self.scan()[0]
        self.assertEqual([(hit.user_id, hit.became_true_at) for hit in hits],
                         [(submitted.pk, BASE), (device_only.pk, BASE + timedelta(hours=1))])

    def test_a_suspended_member_loses_the_badge(self):
        from community_chat.models import CommunityMemberProfile

        member = make_user()
        self.create(member, BASE)
        live_engine(self.rule)
        CommunityMemberProfile.objects.filter(user=member).update(status="suspended")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("member.onboarded", member).metadata["revoked_reason"], "membership_ended")
