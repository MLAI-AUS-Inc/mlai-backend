"""Read-only Volunteer history classification and 200-level ladder report.

It writes nothing: on PostgreSQL the whole run is a READ ONLY transaction
that is rolled back, and it never creates the per-member Volunteer record
that a first visit would create. The output is aggregate counts only.
"""

import json

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.models import Q, Sum

from community_chat.models import CommunityChatDevice
from community_chat.volunteer import ladder
from community_chat.volunteer.access import community_id
from community_chat.volunteer.models import VolunteerMemberState, VolunteerMilestone
from community_chat.volunteer.policy import roo
from community_chat.volunteer.services import contribution_total
from roo.models import Ledger, PointsAccount


def read_only_total(user):
    """The member's total today, or None while their history is being checked."""
    state = VolunteerMemberState.objects.filter(
        community=community_id(), user=user
    ).first()
    if state is not None:
        return contribution_total(user, state)
    account = PointsAccount.objects.filter(user=user).first()
    has_earnings = (
        Ledger.objects.filter(user=user)
        .exclude(source="purchased_topup")
        .filter(Q(kind="EARN") | Q(kind__isnull=True, delta__gt=0))
        .exists()
    )
    if has_earnings or (
        account and (account.lifetime_earned or account.lifetime_earned_microroo)
    ):
        return None
    return 0


def legacy_level_bonuses(member_ids):
    """Counts of the retired seven-level wallet bonuses, which are history only."""
    bonuses = Ledger.objects.filter(
        user_id__in=member_ids, reference_type="VOLUNTEER_LEVEL_BONUS"
    )
    paid = bonuses.aggregate(value=Sum("delta_microroo"))["value"] or 0
    return dict(
        milestones=VolunteerMilestone.objects.filter(
            community=community_id(), user_id__in=member_ids
        ).count(),
        ledger_rows=bonuses.count(),
        roo=roo(paid),
    )


class Command(BaseCommand):
    help = "Read-only Volunteer history classification and 200-level ladder counts."

    def handle(self, *args, **options):
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
            report = self.report()
            transaction.set_rollback(True)
        self.stdout.write(json.dumps(report, indent=2, sort_keys=True))

    def report(self):
        levels, ranks, frames = {}, {}, {}
        report = dict(
            community_id=community_id(),
            policy=ladder.VERSION,
            members=0,
            unreconciled=0,
            unknown_members=0,
        )
        member_ids = CommunityChatDevice.objects.filter(status="verified").values(
            "user_id"
        )
        for user in (
            get_user_model()
            .objects.filter(is_active=True, pk__in=member_ids)
            .order_by("pk")
            .iterator()
        ):
            report["members"] += 1
            total = read_only_total(user)
            if total is None:
                report["unreconciled"] += 1
                report["unknown_members"] += 1
                continue
            where = ladder.position(total)
            levels[where["level"]] = levels.get(where["level"], 0) + 1
            name = where["rank"]["name"]
            ranks[name] = ranks.get(name, 0) + 1
            frame = where["frame"]["key"]
            frames[frame] = frames.get(frame, 0) + 1
        report["levels"] = {str(level): levels[level] for level in sorted(levels)}
        report["ranks"] = ranks
        report["frames"] = frames
        report["legacy_level_bonuses"] = legacy_level_bonuses(member_ids)
        report["ledger_sources"] = [
            dict(
                source=row["source"], kind=row["kind"], microroo=str(row["total"] or 0)
            )
            for row in Ledger.objects.filter(user_id__in=member_ids)
            .values("source", "kind")
            .annotate(total=Sum("delta_microroo"))
            .order_by("source", "kind")
        ]
        return report
