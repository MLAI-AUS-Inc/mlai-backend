"""Public Chat interactions. The service collector verifies facts, the daily job awards them."""

from datetime import timedelta
from uuid import UUID

from ..relay_facts import QUALIFIED, permitted_scope_tokens, shadow_feed_status
from ...access import community_id
from ...models import VolunteerSourceReceipt
from .base import Hit, Reversal, Source, SourceRule, keyset, local_date, page, reason_for


class ChatRule(SourceRule):
    version = 2  # Shadow review requires collector drain watermarks for every enrolled public scope.

    def __init__(self, rule_id, badge):
        self.id = f"chat.{rule_id}"
        self.badge = f"chat.{badge}"
        self.badge_ids = (self.badge,)

    def shadow_source_status(self, until):
        return shadow_feed_status(self.badge, until)

    def qualifying(self):
        """Recheck the operator-approved public epoch and narrower project/update binding."""
        return VolunteerSourceReceipt.objects.filter(
            community=community_id(), origin=QUALIFIED, kind=self.badge, status="recorded",
            source__scope_token__in=permitted_scope_tokens(self.badge),
        )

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
        stale = {key for key, (pk, earned) in refs.items() if evidence.get(pk) != (key[0], earned)}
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
        valid = set(self.qualifying().filter(actor_id__in={h[0] for h in holders}).order_by()
                    .values_list("actor_id", flat=True).distinct())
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
