"""Read-only badge receipt inventory (02 §5.0). Prints JSON of counts only.

Runs inside one transaction with ``SET TRANSACTION READ ONLY`` (PostgreSQL)
and always rolls back. Never prints ids, names or error text. The plan
digests are cut to their first 12 hex characters.
"""

import json
from collections import Counter

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db.models import Count, Max, Min

from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges import keys
from community_chat.volunteer.badges.backfill import read_only
from community_chat.volunteer.badges.eligibility import ineligible_ids
from community_chat.volunteer.badges.rules.base import local_date
from community_chat.volunteer.models import VolunteerMemberState, VolunteerRecognition, VolunteerSourceReceipt

CHUNK = 500


def _day(moment):
    return local_date(moment).isoformat() if moment else None


def inventory():
    """The counts, as a dict. Call inside ``read_only()``."""
    scope = community_id()
    badges = VolunteerSourceReceipt.objects.filter(community=scope, origin=keys.ORIGIN)
    grants = badges.filter(kind=keys.GRANT_KIND)
    awarded = grants.filter(status=keys.AWARDED)

    batches = []
    for sha, count, first, last in grants.values_list("metadata__evidence_sha256").annotate(
        n=Count("pk"), first=Min("occurred_at"), last=Max("occurred_at"),
    ).values_list("metadata__evidence_sha256", "n", "first", "last"):
        batches.append(dict(batch=str(sha)[:12] if sha else "none", grants=count,
                            first=_day(first), last=_day(last), first_at=first, last_at=last))
    batches.sort(key=lambda row: (row["last_at"] is None, row["last_at"]))
    with_sha = [row for row in batches if row["batch"] != "none"]
    cutoff = _day(with_sha[-1]["first_at"]) if with_sha else None
    for row in batches:
        row.pop("first_at"), row.pop("last_at")

    by_source = {}
    for source, status, count in grants.values_list("metadata__source", "status").annotate(n=Count("pk")).values_list(
        "metadata__source", "status", "n",
    ):
        by_source.setdefault(source or "import", {})[status] = count

    holders = dict(sorted(awarded.values_list("metadata__badge_id").annotate(n=Count("actor_id", distinct=True))
                          .values_list("metadata__badge_id", "n")))
    dated = awarded.filter(metadata__has_key="awarded_on").exclude(metadata__awarded_on="").count()
    total = awarded.count()

    def by_status(kind):
        return dict(sorted(badges.filter(kind=kind).values_list("status").annotate(n=Count("pk"))
                           .values_list("status", "n")))

    published = badges.filter(kind=keys.PROFILE_KIND).values("actor_id")
    earned_unpublished = (VolunteerRecognition.objects.filter(community=scope, status="approved", reward_microroo__gt=0)
                          .exclude(user_id__in=published).values("user_id").distinct().count())
    unreconciled = VolunteerMemberState.objects.filter(community=scope, historical_microroo__isnull=True).count()

    active = set(VolunteerSourceReceipt.objects.filter(community=scope).exclude(actor__isnull=True)
                 .values_list("actor_id", flat=True).distinct())
    active |= set(VolunteerMemberState.objects.filter(community=scope).values_list("user_id", flat=True))
    reasons = Counter()
    ordered = sorted(active)
    for start in range(0, len(ordered), CHUNK):
        reasons.update(ineligible_ids(ordered[start:start + CHUNK], staff_ok=False).values())
    staff_holders = get_user_model().objects.filter(
        pk__in=awarded.values("actor_id"), is_staff=True,
    ).count()
    return dict(
        batches=batches, batch_count=len(with_sha), cutoff=cutoff,
        grants_by_source=dict(sorted(by_source.items())),
        holders_by_badge=holders,
        grants_with_awarded_on=dated, grants_without_awarded_on=total - dated,
        proposals_by_status=by_status(keys.PROPOSAL_KIND), tiers_by_status=by_status(keys.TIER_KIND),
        members_with_earned_roo_unpublished=earned_unpublished, members_unreconciled=unreconciled,
        active_members=len(active), ineligible_by_reason=dict(sorted(reasons.items())),
        staff_badge_holders=staff_holders, total_holdings=total,
    )


class Command(BaseCommand):
    help = "Read-only counts of badge receipts, batches, holders and eligibility (no ids or names)."

    def handle(self, *args, **options):
        with read_only():
            result = inventory()
        self.stdout.write(json.dumps(result, sort_keys=True))
