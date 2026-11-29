"""Backfill-only rule ``approval_history``: approval-linked badges for past approvals.

The seven approval-linked badges are granted live only inside
``services.decision()`` (B5), so work approved before that never earned them.
This rule keysets approved, human-reviewed ``VolunteerRecognition`` rows whose
``action_key`` is in ``approval_links.APPROVAL_LINKS``, on ``(occurred_at, pk)``.

Only the latest approval decision establishes human review. The database
projects its decision flags without loading notes or full review histories.
An unticked website fix becomes a proposal for a second reviewer.
Recognition IDs and original Melbourne dates are rechecked on apply.
"""

from django.db import models

from ..approval_links import APPROVAL_LINKS, NEEDS_WEBSITE_FIX_MERGED
from .base import Hit, Rule, keyset, page, reason_for


class ApprovalEvidence(models.Func):
    """Project the last approve decision as 0 (unproven), 1 (human), or 2 (merged fix)."""
    output_field = models.IntegerField()

    def as_postgresql(self, compiler, connection, **extra):
        return self.as_sql(compiler, connection, template=(
            "(SELECT CASE WHEN entry->'automatic' = 'false'::jsonb OR "
            "(NOT (entry ? 'automatic') AND NULLIF(entry->>'actor_id', '') IS NOT NULL) THEN "
            "CASE WHEN entry->'website_fix_merged' = 'true'::jsonb THEN 2 ELSE 1 END ELSE 0 END "
            """FROM (SELECT jsonb_path_query_array(%(expressions)s, 'strict $[*] ? (@.decision == "approve")', """
            """'{}'::jsonb, true) -> -1 AS entry) AS approval)"""
        ))

    def as_sqlite(self, compiler, connection, **extra):
        return self.as_sql(compiler, connection, template=(
            "(SELECT CASE WHEN json_type(item.value, '$.automatic') = 'false' OR "
            "(json_type(item.value, '$.automatic') IS NULL AND NULLIF(json_extract(item.value, '$.actor_id'), '') "
            "IS NOT NULL) THEN CASE WHEN json_type(item.value, '$.website_fix_merged') = 'true' "
            "THEN 2 ELSE 1 END ELSE 0 END FROM json_each(%(expressions)s) AS item "
            "WHERE typeof(item.key) = 'integer' AND CASE WHEN item.type = 'object' "
            "THEN json_extract(item.value, '$.decision') END = 'approve' "
            "ORDER BY item.key DESC LIMIT 1)"
        ))


class ApprovalHistory(Rule):
    """Past human approvals of the seven approval-linked actions."""

    id = "approval_history"
    version = 2
    badge_ids = tuple(sorted(set(APPROVAL_LINKS.values())))
    backfill_only = True

    def source_model(self):
        from ...models import VolunteerRecognition

        return VolunteerRecognition

    def qualifying(self):
        from ...access import community_id

        return self.source_model().objects.filter(
            community=community_id(), status="approved", action_key__in=sorted(APPROVAL_LINKS),
        ).alias(approval_code=ApprovalEvidence("review_history")).filter(approval_code__gte=1)

    def scan(self, *, after, until, limit):
        rows = list(keyset(self.qualifying(), "occurred_at", after, until)
                    .values("pk", "user_id", "action_key", "occurred_at")[:limit + 1])
        rows, cursor, more = page(rows, limit, "occurred_at")
        fixes = [row["pk"] for row in rows if row["action_key"] in NEEDS_WEBSITE_FIX_MERGED]
        merged = set(self.qualifying().filter(pk__in=fixes, approval_code=2).values_list("pk", flat=True)[:len(fixes)])
        hits = []
        for row in rows:
            badge_id = APPROVAL_LINKS[row["action_key"]]
            propose = row["action_key"] in NEEDS_WEBSITE_FIX_MERGED and row["pk"] not in merged
            hits.append(Hit(row["user_id"], badge_id, None, row["occurred_at"],
                            f"volunteer.recognition:{row['pk']}", reason_for(badge_id),
                            propose=propose, recognition_id=row["pk"]))
        return hits, cursor, more


RULES = (ApprovalHistory(),)
