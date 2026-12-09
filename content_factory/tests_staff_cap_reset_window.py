"""Staff may reset a preparation's setup cap once a day, not once for its lifetime.

MLAI (org 16): the one lifetime reset was spent on 29 Nov 2026, so on 9 Dec,
after three setup fixes shipped, staff could not give setup another round.
"""
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace

from django.test import SimpleTestCase

from content_factory import staff_operation_actions as actions

NOW = datetime(2026, 12, 9, 2, 30, tzinfo=dt_timezone.utc)


def op_with(*ats):
    return SimpleNamespace(receipt={actions.CAP_RESET_KEY: [{"at": at, "by_user_id": 1} for at in ats]})


class CapResetWindowTests(SimpleTestCase):
    def test_a_reset_more_than_a_day_old_no_longer_counts(self):
        op = op_with("2026-11-29T05:00:00+00:00")
        self.assertEqual(actions.recent_cap_resets(op, now=NOW), [])

    def test_a_reset_within_the_day_counts(self):
        op = op_with((NOW - timedelta(hours=3)).isoformat())
        self.assertEqual(len(actions.recent_cap_resets(op, now=NOW)), 1)

    def test_an_unreadable_time_still_counts(self):
        self.assertEqual(len(actions.recent_cap_resets(op_with("not a time", ""), now=NOW)), 2)

    def test_a_time_without_a_zone_is_read_as_utc(self):
        op = op_with((NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat())
        self.assertEqual(len(actions.recent_cap_resets(op, now=NOW)), 1)

    def test_the_window_is_one_day_and_the_limit_one(self):
        self.assertEqual((actions.CAP_RESET_LIMIT, actions.CAP_RESET_WINDOW), (1, timedelta(hours=24)))
