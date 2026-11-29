"""Rule ``community.coworking_days`` (``cowork.first and cowork.regular``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, UNTIL, RuleContractCases, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY

from datetime import datetime, time

from django.db import connection
from django.test.utils import CaptureQueriesContext

from community_chat.volunteer.badges.rules.base import MELBOURNE, local_date


@override_settings(**SETTINGS)
class CoworkingDaysRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["community.coworking_days"]
    expected_badge = "cowork.first"
    query_budget = 6

    def create(self, user, at):
        return f.coworking(user, local_date(at)).pk

    def cursor_at(self, at):
        return datetime.combine(local_date(at), time.min, tzinfo=MELBOURNE)

    def _measure(self, rows, day):
        # A booking is dated by its day, so the page window spans whole days.
        start = BASE + timedelta(days=day * 3)
        for _ in range(rows):
            self.create(make_user(), start)
        with CaptureQueriesContext(connection) as queries:
            hits, _, _ = self.scan(after=(start, None), until=start + timedelta(days=1), limit=500)
        self.assertEqual(len(hits), rows)
        return queries.captured_queries

    # A booking's time is its day, and its pk is a UUID, so bookings on one day are ordered by
    # pk only. The two contract cases below space the members a day apart instead of a minute.
    # (A booking is counted only once its day has passed, so a same-day booking never arrives
    # after the cursor has moved past that day.)

    def test_contract_cursor_is_monotonic(self):
        first, second = make_user(), make_user()
        self.create(first, BASE)
        hits, cursor, _ = self.scan()
        self.assertEqual([hit.user_id for hit in hits], [first.pk])
        self.create(second, BASE + timedelta(days=1))
        hits, later, _ = self.scan(after=cursor)
        self.assertEqual([hit.user_id for hit in hits], [second.pk])
        self.assertEqual(self.scan(after=later)[0], [])

    def test_contract_row_cap_pages_rows(self):
        members = [make_user() for _ in range(5)]
        pks = [self.create(member, BASE + timedelta(days=index)) for index, member in enumerate(members)]
        hits, cursor, more = self.scan(limit=2)
        self.assertEqual(([hit.user_id for hit in hits], more), ([member.pk for member in members[:2]], True))
        self.assertEqual(cursor, (self.cursor_at(BASE + timedelta(days=1)), self.rule.pk_field.to_python(pks[1])))
        hits, cursor, more = self.scan(after=cursor, limit=2)
        self.assertEqual([hit.user_id for hit in hits], [member.pk for member in members[2:4]])
        hits, cursor, more = self.scan(after=cursor, limit=2)
        self.assertEqual(([hit.user_id for hit in hits], more), ([members[4].pk], False))

    def test_ten_days_reach_the_first_regular_tier(self):
        member = make_user()
        for day in range(10):
            f.coworking(member, local_date(BASE) + timedelta(days=day))
        hits = self.scan()[0]
        self.assertEqual([(hit.badge_id, hit.tier) for hit in hits], [("cowork.first", None), ("cowork.regular", 10)])

    def test_cancelled_and_future_bookings_never_count(self):
        f.coworking(make_user(), local_date(BASE), status="cancelled")
        f.coworking(make_user(), local_date(UNTIL) + timedelta(days=3))
        self.assertEqual(self.scan()[0], [])

    def test_a_cancelled_day_reverses(self):
        from roo.models import CoworkingBooking

        member = make_user()
        pk = self.create(member, BASE)
        live_engine(self.rule)
        CoworkingBooking.objects.filter(pk=pk).update(status="cancelled")
        f.reverse(self.rule)
        self.assertEqual(f.held_row("cowork.first", member).metadata["revoked_reason"], "cancelled")
