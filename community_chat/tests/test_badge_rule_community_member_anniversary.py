"""Rule ``community.member_anniversary`` (``member.anniversary, tiers 1, 2, 3 and 5``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY

from django.db import connection
from django.test.utils import CaptureQueriesContext

from community_chat.tests.badge_rule_support import UNTIL, badge_rows
from community_chat.volunteer.badges.rules.base import local_date

YEAR_AGO = BASE - timedelta(days=380)


@override_settings(**SETTINGS)
class MemberAnniversaryRuleTests(TestCase):
    """A state rule: it pages members in pk order and wraps, so the event-rule contract mixin does not apply."""

    rule = REGISTRY["community.member_anniversary"]

    def scan(self, after=None, limit=500, until=UNTIL):
        return self.rule.scan(after=after, until=until, limit=limit)

    def active_member(self, anchor=YEAR_AGO, activity=BASE - timedelta(days=30)):
        member = make_user()
        f.device(member, anchor)
        f.recognition(member, activity, "event_recap")
        return member

    def test_positive_hit_is_dated_on_the_anniversary(self):
        member = self.active_member()
        hits = [hit for hit in self.scan()[0] if hit.user_id == member.pk]
        self.assertEqual([(hit.badge_id, hit.tier) for hit in hits], [("member.anniversary", 1)])
        self.assertEqual(local_date(hits[0].became_true_at), local_date(YEAR_AGO).replace(year=local_date(YEAR_AGO).year + 1))
        self.assertTrue(12 <= len(hits[0].public_reason) <= 280)

    def test_no_activity_in_the_year_before_an_anniversary_means_no_tier(self):
        member = make_user()
        f.device(member, BASE - timedelta(days=800))      # the anchor is the only activity
        tiers = [hit.tier for hit in self.scan()[0] if hit.user_id == member.pk]
        self.assertEqual(tiers, [1])                       # year 2 has no activity in the year before it

    def test_date_joined_alone_is_never_an_anchor(self):
        member = make_user()
        type(member).objects.filter(pk=member.pk).update(date_joined=BASE - timedelta(days=900))
        f.recognition(member, BASE - timedelta(days=10), "event_recap", status="pending")
        self.assertEqual([hit for hit in self.scan()[0] if hit.user_id == member.pk], [])

    def test_the_pointer_pages_and_wraps(self):
        members = [self.active_member() for _ in range(3)]
        hits, cursor, more = self.scan(after=(BASE, members[0].pk - 1), limit=2)
        self.assertTrue(more)
        self.assertEqual(cursor[1], members[1].pk)
        self.assertEqual([hit.user_id for hit in hits], [member.pk for member in members[:2]])
        hits, cursor, more = self.scan(after=cursor, limit=2)
        self.assertEqual(([hit.user_id for hit in hits], cursor[1], more), ([members[2].pk], None, False))

    def test_query_budget_is_flat(self):
        def measure(rows):
            first = None
            for _ in range(rows):
                member = self.active_member()
                first = first or member
            with CaptureQueriesContext(connection) as queries:
                self.scan(after=(BASE, first.pk - 1))
            return len(queries.captured_queries)

        self.assertEqual(measure(2), measure(9))

    def test_live_run_writes_once_and_preserves_the_source_date(self):
        member = self.active_member()
        live_engine(self.rule)
        grant = badge_rows("member.anniversary").get(actor_id=member.pk, kind="badge_tier")
        self.assertEqual((grant.metadata["source"], grant.metadata["awarded_on_source"]), ("auto", "source"))
        count = badge_rows("member.anniversary").count()
        live_engine(self.rule)
        self.assertEqual(badge_rows("member.anniversary").count(), count)

    def test_badge_engine_output_invalid_receipts_and_pending_work_do_not_renew_an_anniversary(self):
        member = make_user()
        f.device(member, BASE - timedelta(days=800))
        f.receipt(member, BASE - timedelta(days=90), origin="volunteer_badges", kind="badge_grant", status="awarded")
        f.receipt(member, BASE - timedelta(days=90), origin="relay", kind="post", status="ineligible")
        f.recognition(member, BASE - timedelta(days=90), "event_recap", status="pending")
        self.assertEqual([hit.tier for hit in self.scan()[0] if hit.user_id == member.pk], [1])
        f.recognition(member, BASE - timedelta(days=90), "event_recap")
        self.assertEqual([hit.tier for hit in self.scan()[0] if hit.user_id == member.pk], [1, 2])

    def test_after_anniversary_is_excluded_even_within_the_same_melbourne_month(self):
        from datetime import datetime
        from community_chat.volunteer.badges.rules.base import MELBOURNE

        member = make_user()
        f.device(member, datetime(2024, 10, 2, 12, tzinfo=MELBOURNE))
        f.recognition(member, datetime(2026, 10, 2, 16, tzinfo=MELBOURNE), "event_recap")
        self.assertEqual([hit.tier for hit in self.scan()[0] if hit.user_id == member.pk], [1])
        f.recognition(member, datetime(2025, 10, 2, 0, tzinfo=MELBOURNE), "event_recap")
        self.assertEqual([hit.tier for hit in self.scan()[0] if hit.user_id == member.pk], [1, 2])

    def test_verified_alias_anchor_and_recent_founder_activity_share_one_anniversary(self):
        from core.models import SlackFounderAccountLink

        alias, founder = make_user(), make_user()
        f.device(alias, BASE - timedelta(days=800))
        f.recognition(founder, BASE - timedelta(days=90), "event_recap")
        SlackFounderAccountLink.objects.create(slack_user=alias, founder_user=founder, verified_at=BASE)
        self.assertEqual([(hit.user_id, hit.tier) for hit in self.scan()[0]],
                         [(founder.pk, 1), (founder.pk, 2)])
        f.stamp(alias, is_active=False)
        self.assertEqual(self.scan()[0], [])
