"""Event rules (``events.*``). First wave: the first verified check-in.

Every event rule reads check-ins through ``checkins``: the live scan pages
``VolunteerAttendance`` (``scan_attendance``), and "is this their first"
checks both sources (the earliest attendance row, one bounded aggregate, and
pre-``AUTO_SYNC_FROM`` CRM history), so a member whose first check-in is in
CRM history never gets a second "first".
"""

from .base import Hit, Reversal, Rule, reason_for


class FirstCheckin(Rule):
    """``hello.attend``: the member's first verified event check-in."""

    id = "events.first_checkin"
    version = 1
    badge_ids = ("hello.attend",)

    def source_model(self):
        from ...models import VolunteerAttendance

        return VolunteerAttendance

    def scan(self, *, after, until, limit):
        from .. import checkins

        after_at, after_pk = after if after is not None else (None, None)
        rows = checkins.scan_attendance(after_at=after_at, after_pk=after_pk, until=until, limit=limit + 1)
        more = len(rows) > limit
        rows = rows[:limit]
        cursor = (rows[-1].checked_in_at, rows[-1].pk) if rows else None
        first_at = {}
        for row in rows:
            first_at.setdefault(row.user_id, row.checked_in_at)
        earlier = set()
        if first_at:
            from django.db.models import Min

            from ...access import community_id

            earliest = dict(
                self.source_model().objects.filter(community=community_id(), user_id__in=sorted(first_at))
                .values("user_id").annotate(first=Min("checked_in_at")).order_by("user_id")
                .values_list("user_id", "first")[:len(first_at)]
            )
            earlier = {uid for uid, at in first_at.items() if earliest.get(uid) is not None and earliest[uid] < at}
            for item in checkins.crm_history_checkins(set(first_at) - earlier, until=until):
                if item.checked_in_at < first_at[item.user_id]:
                    earlier.add(item.user_id)
        hits, seen = [], set()
        for row in rows:
            if row.user_id in seen or row.user_id in earlier:
                continue
            seen.add(row.user_id)
            hits.append(Hit(row.user_id, "hello.attend", None, row.checked_in_at,
                            f"volunteer.attendance:{row.pk}", reason_for("hello.attend")))
        return hits, cursor, more

    def reversals(self, *, holders):
        """Every verified check-in was removed."""
        from .. import checkins

        user_ids = {user_id for user_id, _, _ in holders}
        if not user_ids:
            return []
        counts = checkins.checkin_counts(user_ids)
        return [Reversal(user_id, badge_id, tier, "attendance_removed")
                for user_id, badge_id, tier in holders if not counts.get(user_id)]


RULES = (FirstCheckin(),)
