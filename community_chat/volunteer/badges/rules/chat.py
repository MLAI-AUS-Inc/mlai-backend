"""Public Chat interactions. The service collector verifies facts, the daily job awards them."""

from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.db.models import Q

from .. import relay_facts, slack_facts
from ..member_identity import badge_member_ids
from ...models import VolunteerSourceReceipt
from .base import Hit, Reversal, Source, SourceRule, keyset, local_date, page, reason_for


def native_configured():
    return bool(settings.COMMUNITY_CHAT_BADGE_RELAY_CHANNELS or settings.COMMUNITY_CHAT_BADGE_RELAY_DISCOVERY_FROM)


def public_feed_status(badge, until, *, legacy=False):
    """A shadow day requires every participating provider to cover the reporting day."""
    statuses = []
    if native_configured():
        statuses.append(relay_facts.shadow_feed_status(badge, until))
    slack = slack_facts.slack_feed_status(badge, until)
    if slack != "disabled":
        statuses.append(slack)
    if not statuses:
        return "ready" if legacy else "unconfigured"
    if all(status == "ready" for status in statuses):
        return "ready"
    return "waiting" if "waiting" in statuses or "ready" in statuses else "unconfigured"


def either_provider(native, slack):
    """Keep a lockable source receipt queryset across separately filtered providers."""
    return VolunteerSourceReceipt.objects.filter(
        Q(pk__in=native.order_by().values("pk")) | Q(pk__in=slack.order_by().values("pk"))
    )


class ChatRule(SourceRule):
    version = 5

    def __init__(self, rule_id, badge):
        self.id = f"chat.{rule_id}"
        self.badge = f"chat.{badge}"
        self.badge_ids = (self.badge,)

    def shadow_source_status(self, until):
        return public_feed_status(self.badge, until)

    def qualifying(self):
        """Recheck the current public epoch and the binding for this badge and source."""
        native = relay_facts.native_qualifying(self.badge)
        if self.badge in slack_facts.SUPPORTED and slack_facts.enabled():
            return either_provider(native, slack_facts.slack_qualifying(self.badge))
        return native

    def stale_qualifications(self, items):
        """Lock the exact public evidence while a new grant or reviewed batch is written.

        A later privacy/ownership change can withdraw a pending award, including
        one that would be permanent after vesting. Recheck huddle tier counts
        at their reviewed date as another qualifying session may have disappeared.
        """
        refs = {}
        prefix = "community_chat.volunteersourcereceipt:"
        for member, badge, tier, reference, earned in items:
            try:
                ref = UUID(reference.removeprefix(prefix)) if reference.startswith(prefix) else None
            except ValueError:
                ref = None
            refs[(member, badge, tier)] = (ref, earned)
        evidence = {pk: (member, local_date(at)) for pk, member, at in
                    self.qualifying().filter(pk__in=[pk for pk, _ in refs.values() if pk]).select_for_update()
                    .order_by("pk").values_list("pk", "actor_id", "occurred_at")}
        members = badge_member_ids(key[0] for key in refs)
        stale = {key for key, (pk, earned) in refs.items()
                 if members.get(key[0]) != key[0] or evidence.get(pk) != (key[0], earned)}
        if self.badge == "chat.huddle":
            history = self.ranked_units({key[0] for key in refs}, top=10)
            for key, (_, earned) in refs.items():
                sessions = history.get(key[0], [])
                tier = key[2]
                if tier not in (1, 10) or len(sessions) < tier or local_date(sessions[tier - 1][0]) > earned:
                    stale.add(key)
        return stale

    def sources(self):
        return (Source("community_chat.volunteersourcereceipt", lambda: VolunteerSourceReceipt,
                       self.qualifying, ts="occurred_at", user="actor_id", unit="pk"),)

    def _page(self, after, until, limit, *, live):
        clock = "updated_at" if live else "occurred_at"
        rows = list(keyset(self.qualifying(), clock, after, until).values("pk", "actor_id", clock)[:limit + 1])
        rows, cursor, more = page(rows, limit, clock)
        if not rows:
            return [], cursor, more
        thresholds = (1, 10) if self.badge == "chat.huddle" else (1,)
        history = self.ranked_units({row["actor_id"] for row in rows}, top=max(thresholds),
                                    upto=until - timedelta(microseconds=1))
        on_page = {r["pk"] for r in rows}
        hits = []
        for member, units in history.items():
            for threshold in thresholds:
                if len(units) < threshold:
                    continue
                at, evidence = units[threshold - 1]
                if not live and evidence not in on_page:
                    continue
                tier = threshold if self.badge == "chat.huddle" else None
                hits.append(Hit(member, self.badge, tier, at, f"community_chat.volunteersourcereceipt:{evidence}",
                                reason_for(self.badge, tier)))
        return hits, cursor, more

    def scan(self, *, after, until, limit):
        return self._page(after, until, limit, live=False)

    def scan_live(self, *, after, until, limit):
        # A late relationship (e.g. root arriving after replies) is discovered
        # on the durable change clock and dated by the actual threshold crossing.
        return self._page(after, until, limit, live=True)


class ReversibleChatRule(ChatRule):
    def reversals(self, *, holders):
        members = {member for member, _, _ in holders}
        evidence = relay_facts.native_retained(self.badge)
        if self.badge in slack_facts.SUPPORTED:
            evidence = either_provider(evidence, slack_facts.slack_retained(self.badge))
        valid = set(evidence.filter(actor_id__in=members).order_by().values_list("actor_id", flat=True).distinct())
        return [Reversal(user, badge, tier, "public_chat_evidence_withdrawn")
                for user, badge, tier in holders if user not in valid]


RULES = (
    ChatRule("huddles_shared", "huddle"),
    ReversibleChatRule("channel_adopted", "channel"),
    ReversibleChatRule("thread_three_repliers", "thread"),
    ReversibleChatRule("forum_discussed", "forum"),
    ChatRule("canvas_shared", "canvas"),
    ReversibleChatRule("pulse_comment", "pulse"),
    ChatRule("workflow_used", "workflow"),
    ReversibleChatRule("pr_merged", "repo"),
)
