"""Aggregate Arcade rollout and shadow evidence without exposing identities or codes."""

import json
from collections import Counter
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Count
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from community_chat.arcade import draw_prize
from community_chat.arcade_inventory import stock_summary
from community_chat.arcade_models import ArcadeVerification
from community_chat.arcade_welcome import MAX_PLAYS, PLAYED
from community_chat.volunteer.access import community_id
from community_chat.volunteer.models import VolunteerSourceReceipt


class Command(BaseCommand):
    help = "Report Arcade draws, fulfilment and projected sponsored candidates."

    def handle(self, **options):
        now = timezone.now()
        cutoff = now - timedelta(days=14)
        counts, shadow_counts = Counter(), Counter()
        identity_plays, business_plays = Counter(), Counter()
        shadow_rows = []
        plays = VolunteerSourceReceipt.objects.filter(
            community=community_id(), origin="mlai_arcade", kind="round", status__in=PLAYED,
        )
        for row in plays.values("source", "metadata").iterator(chunk_size=1000):
            metadata = row["metadata"]
            trigger = row["source"]["trigger"]
            policy = metadata.get("arcade_policy", {})
            award = metadata.get("prize") or "unknown"
            table = policy.get("table", "legacy")
            counts[f"{trigger}/{table}/awarded/{award}"] += 1
            if policy.get("candidate"):
                counts[f"{trigger}/{table}/candidate/{policy['candidate']}"] += 1
            if policy.get("fallback"):
                counts[f"{trigger}/{table}/fallback/{policy['fallback']}"] += 1
            facts = policy.get("shadow")
            when = parse_datetime(policy.get("revealedAt", ""))
            if facts and when and cutoff <= when <= now:
                shadow_rows.append((when, policy["play"], facts))
        for when, actual_play, facts in sorted(shadow_rows, key=lambda entry: entry[0]):
            person, business = facts["participant"], facts["business"]
            personal_play = max(actual_play, identity_plays[person] + 1)
            identity_plays[person] = personal_play
            eligible = facts["eligible"] and personal_play <= MAX_PLAYS
            welcome = eligible and (business is None or business_plays[business] < MAX_PLAYS)
            if welcome and business is not None:
                business_plays[business] += 1
            for table, boosted in (("standard", False), ("proposed", welcome)):
                prize, _ = draw_prize(welcome=boosted, bucket=facts["bucket"])
                if prize in {"codex_credits", "event_ticket"}:
                    if facts["eligible"]:
                        shadow_counts[f"{table}/{prize}"] += 1
                    else:
                        shadow_counts[f"{table}/verification_fallback"] += 1
        stock = stock_summary()
        self.stdout.write(json.dumps({
            "lifetimeRounds": dict(counts),
            "shadow": {
                "days": 14,
                "sampledRounds": len(shadow_rows),
                "eligibleRounds": sum(facts["eligible"] for _, _, facts in shadow_rows),
                "projectedCandidates": dict(shadow_counts),
            },
            "stock": {key: stock[key] for key in ("codex", "ticket", "delivery", "codexIntervalHours")},
            "reviews": dict(ArcadeVerification.objects.filter(account__community=community_id())
                            .values_list("status").annotate(total=Count("pk"))),
        }, sort_keys=True))
