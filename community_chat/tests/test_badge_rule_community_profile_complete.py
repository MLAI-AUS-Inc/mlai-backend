"""Rule ``community.profile_complete`` (``profile.complete``, Auto+ state rule)."""

from datetime import timedelta

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, UNTIL, badge_rows, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class ProfileCompleteRuleTests(TestCase):
    """A state rule: it pages qualifying members in pk order and wraps."""

    rule = REGISTRY["community.profile_complete"]

    def scan(self, after=None, limit=500, until=UNTIL):
        return self.rule.scan(after=after, until=until, limit=limit)

    def ids(self, hits):
        return [hit.user_id for hit in hits]

    def test_a_bio_and_a_member_set_photo_hit_dated_when_noticed(self):
        member = f.complete_profile(make_user(), BASE)
        hits = self.scan()[0]
        self.assertEqual(self.ids(hits), [member.pk])
        self.assertEqual(hits[0].became_true_at, UNTIL - timedelta(microseconds=1))
        self.assertTrue(12 <= len(hits[0].public_reason) <= 280)

    def test_a_slack_photo_never_counts(self):
        member = make_user()
        type(member).objects.filter(pk=member.pk).update(
            about="I build careful machine learning tools for local clinics.",
            avatar_url="https://example.test/slack.png")
        self.assertEqual(self.scan()[0], [])

    def test_a_short_bio_never_counts(self):
        f.complete_profile(make_user(), BASE, about="   Short bio, under forty characters.     ")
        self.assertEqual(self.scan()[0], [])

    def test_a_cleared_photo_never_counts(self):
        member = f.complete_profile(make_user(), BASE)
        type(member).objects.filter(pk=member.pk).update(avatar_url="")
        self.assertEqual(self.scan()[0], [])

    def test_the_pointer_pages_and_wraps(self):
        members = [f.complete_profile(make_user(), BASE) for _ in range(3)]
        hits, cursor, more = self.scan(after=(BASE, members[0].pk - 1), limit=2)
        self.assertEqual((self.ids(hits), cursor[1], more), ([m.pk for m in members[:2]], members[1].pk, True))
        hits, cursor, more = self.scan(after=cursor, limit=2)
        self.assertEqual((self.ids(hits), cursor[1], more), ([members[2].pk], None, False))

    def test_query_budget_is_flat_and_never_reads_the_bio(self):
        def measure(rows):
            first = None
            for _ in range(rows):
                member = f.complete_profile(make_user(), BASE)
                first = first or member
            with CaptureQueriesContext(connection) as queries:
                self.scan(after=(BASE, first.pk - 1))
            return queries.captured_queries

        small, large = measure(2), measure(9)
        self.assertEqual(len(small), len(large))
        self.assertEqual(len(large), 1)
        self.assertIn("LIMIT", large[0]["sql"])
        self.assertNotIn('"core_user"."about",', large[0]["sql"].split(" FROM ")[0])

    def test_live_run_writes_once_and_marks_the_date_as_noticed(self):
        member = f.complete_profile(make_user(), BASE)
        live_engine(self.rule)
        grant = badge_rows("profile.complete").get(actor_id=member.pk, kind="badge_grant")
        self.assertEqual((grant.metadata["source"], grant.metadata["awarded_on_source"]), ("auto", "noticed"))
        count = badge_rows("profile.complete").count()
        self.assertNotIn("created", live_engine(self.rule).counts)
        self.assertEqual(badge_rows("profile.complete").count(), count)

    def test_staff_are_not_granted(self):
        member = f.complete_profile(make_user(is_staff=True), BASE)
        tally = live_engine(self.rule)
        self.assertEqual(tally.ineligible.get("staff"), 1)
        self.assertFalse(badge_rows("profile.complete").filter(actor_id=member.pk).exists())
