"""Rule ``founder.pulse_shared`` (``pulse.first``)."""

from datetime import date, timedelta
from uuid import uuid4

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, make_user, organisation
from community_chat.volunteer.badges.rules import REGISTRY


def approval(user, at, audience=("community",), org=None):
    from startup_updates.models import (
        MonthlyEvidenceSnapshot, MonthlyUpdateApproval, MonthlyUpdateDraft, MonthlyUpdateRevision,
    )

    org = org or organisation()
    month = date(2026, 9, 1)
    digest = uuid4().hex * 2
    draft = MonthlyUpdateDraft.objects.create(organization=org, month=month)
    snapshot = MonthlyEvidenceSnapshot.objects.create(organization=org, month=month, content_hash=digest, payload={})
    revision = MonthlyUpdateRevision.objects.create(draft=draft, snapshot=snapshot, number=1,
                                                    audience=audience[0] if audience else "private",
                                                    content_hash=digest)
    row = MonthlyUpdateApproval.objects.create(revision=revision, actor=user, content_hash=digest,
                                               audience_visibility=list(audience))
    MonthlyUpdateApproval.objects.filter(pk=row.pk).update(approved_at=at)
    return row.pk


@override_settings(**SETTINGS)
class PulseSharedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.pulse_shared"]

    def create(self, user, at):
        return approval(user, at)

    def test_just_me_and_investor_only_updates_never_count(self):
        approval(make_user(), BASE, audience=("just_me",))
        approval(make_user(), BASE, audience=("investors",))
        approval(make_user(), BASE, audience=())
        self.assertEqual(self.scan()[0], [])

    def test_public_and_mixed_audiences_count(self):
        public, mixed = make_user(), make_user()
        approval(public, BASE, audience=("public",))
        approval(mixed, BASE + timedelta(minutes=1), audience=("community", "investors"))
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [public.pk, mixed.pk])

    def test_only_the_first_shared_update_counts(self):
        member = make_user()
        approval(member, BASE)
        approval(member, BASE + timedelta(days=30))
        self.assertEqual(len(self.scan()[0]), 1)
        self.assertEqual(self.scan(after=(BASE + timedelta(days=1), None))[0], [])

    def test_test_organisations_are_excluded(self):
        org = organisation()
        approval(make_user(), BASE, org=org)
        with self.settings(FOUNDER_TEST_ORGANIZATION_IDS=str(org.pk)):
            self.assertEqual(self.scan()[0], [])

    def test_staff_approvals_are_dropped_by_the_engine(self):
        from community_chat.tests.badge_rule_support import badge_rows, live_engine

        approval(make_user(is_staff=True), BASE)
        tally = live_engine(self.rule)
        self.assertEqual(dict(tally.ineligible), {"staff": 1})
        self.assertFalse(badge_rows("pulse.first").exists())
