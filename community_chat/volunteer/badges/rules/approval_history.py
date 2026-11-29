"""Backfill-only rule ``approval_history``: approval-linked badges for past approvals.

The seven approval-linked badges are granted live only inside
``services.decision()`` (B5), so work approved before that never earned them.
This rule keysets approved, human-reviewed ``VolunteerRecognition`` rows whose
``action_key`` is in ``approval_links.APPROVAL_LINKS``, on ``(occurred_at, pk)``.

- Automatic approvals are excluded in SQL: any history entry with
  ``"automatic": true`` (``decision()`` records that flag; the text match works
  on SQLite and PostgreSQL alike, and never selects the JSON column).
- A hit is dated by the recognition's Melbourne date and carries the
  recognition id, so the backfill apply sets the ``recognition`` FK and a later
  reversal revokes the grant.
- ``fix_bug`` needs the reviewer's "website fix, merged" tick (new in B5). Only
  for those rows is the small ``review_history`` list read. Past approvals have
  no tick, so they become proposals (``propose=True``) for a second person.

``backfill_only``: never run by the daily job. Its badges are ``approval`` badges.
"""

from types import SimpleNamespace

from ..approval_links import APPROVAL_LINKS, NEEDS_WEBSITE_FIX_MERGED, badge_for
from .base import Hit, Rule, keyset, page, reason_for

AUTOMATIC_MARK = '"automatic": true'


class ApprovalHistory(Rule):
    """Past human approvals of the seven approval-linked actions."""

    id = "approval_history"
    version = 1
    badge_ids = tuple(sorted(set(APPROVAL_LINKS.values())))
    backfill_only = True

    def source_model(self):
        from ...models import VolunteerRecognition

        return VolunteerRecognition

    def qualifying(self):
        from ...access import community_id

        return self.source_model().objects.filter(
            community=community_id(), status="approved", action_key__in=sorted(APPROVAL_LINKS),
        ).exclude(review_history__icontains=AUTOMATIC_MARK)

    def _ticked(self, rows):
        """``{pk: website_fix_merged}`` for the page's ``fix_bug`` rows. One bounded query."""
        ids = [row["pk"] for row in rows if row["action_key"] in NEEDS_WEBSITE_FIX_MERGED]
        if not ids:
            return {}
        histories = self.source_model().objects.filter(pk__in=ids).values_list("pk", "action_key", "review_history")
        return {
            pk: badge_for(SimpleNamespace(action_key=action, review_history=history or [])) is not None
            for pk, action, history in histories[:len(ids)]
        }

    def scan(self, *, after, until, limit):
        rows = list(keyset(self.qualifying(), "occurred_at", after, until)
                    .values("pk", "user_id", "action_key", "occurred_at")[:limit + 1])
        rows, cursor, more = page(rows, limit, "occurred_at")
        ticked = self._ticked(rows)
        hits = []
        for row in rows:
            badge_id = APPROVAL_LINKS[row["action_key"]]
            propose = row["action_key"] in NEEDS_WEBSITE_FIX_MERGED and not ticked.get(row["pk"], False)
            hits.append(Hit(row["user_id"], badge_id, None, row["occurred_at"],
                            f"volunteer.recognition:{row['pk']}", reason_for(badge_id),
                            propose=propose, recognition_id=row["pk"]))
        return hits, cursor, more


RULES = (ApprovalHistory(),)
