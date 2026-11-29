"""Current and retained connector evidence, including immutable disconnects and reconnects."""
from datetime import timedelta

from django.db.models import F, Q
from django.db.models.functions import Greatest

from .base import STATE_EPOCH, Source


class ConnectionIntervals:
    version = 2
    reason_code = "disconnected"
    connection_types = ()
    providers = ()
    mentor_only = False

    def sources(self):
        from integrations.models import BadgeConnectionInterval

        def qualifying():
            rows = BadgeConnectionInterval.objects.filter(source__in=self.connection_types)
            if self.providers:
                rows = rows.filter(provider__in=self.providers)
            if self.mentor_only:
                approved = "user__mentor_profile__approved_at"
                rows = rows.filter(user__mentor_profile__rejected_at__isnull=True,
                                   user__mentor_profile__approved_at__isnull=False)
                rows = rows.annotate(qualified_at=Greatest("started_at", approved))
                rows = rows.filter(Q(ended_at__isnull=True) | Q(ended_at__gt=F(approved)))
            else:
                rows = rows.annotate(qualified_at=F("started_at"))
            return rows.filter(Q(ended_at__isnull=True) | Q(ended_at__gte=F("started_at") + timedelta(days=7)))

        return (Source("integrations.badgeconnectioninterval", lambda: BadgeConnectionInterval, qualifying,
                       ts="qualified_at", user="user_id", unit="provider", extra=("observed_start",)),)

    def scan_live(self, *, after, until, limit):
        """Recover still-connected legacy members at cutover and approvals arriving later.

        Visit qualifying interval IDs in bounded pages. Previously reviewed historical
        events stay behind the cutover. Older state-only starts can earn a noticed badge.
        """
        from ...access import community_id
        from ...models import BadgeRuleState

        source, = self.sources()
        cutoff = BadgeRuleState.objects.filter(community=community_id(), rule_id=self.id).values_list(
            "live_from", flat=True).first()
        query = source.query().filter(qualified_at__lt=until)
        if cutoff is not None:
            query = query.filter(Q(qualified_at__gte=cutoff) | Q(observed_start=True))
        if after and after[0] == STATE_EPOCH and after[1] is not None:
            query = query.filter(pk__gt=after[1])
        batch = list(query.order_by("pk").values("pk", "user_id", "qualified_at", "provider", "observed_start")[:limit+1])
        more = len(batch) > limit
        rows = [dict(pk=row["pk"], user_id=row["user_id"], ts=row["qualified_at"], unit=row["provider"],
                     ref=f"{source.tag}:{row['pk']}", observed_start=row["observed_start"])
                for row in batch[:limit]]
        rows.sort(key=lambda row: (row["ts"], row["pk"]))
        return self.hits_for_rows(rows, until), (STATE_EPOCH, batch[limit-1]["pk"] if more else None), more
