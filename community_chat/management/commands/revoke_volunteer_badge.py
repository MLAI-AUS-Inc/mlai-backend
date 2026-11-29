"""Preview or apply a manual revoke of one member's badge or badge tier, or of a backfill batch.

Preview is the default; ``--apply`` writes. Only a superuser or admin may act.
A manual revoke touches any row (engine or reviewed import), records
``manual_revoke`` so the engine never brings it back, and prints counts only.

Batch mode (``--batch-sha256 <sha>``) withdraws one backfill batch: only rows
with ``metadata.source="backfill"`` and that plan sha (grants, their tiers,
and the batch's open proposals, which are skipped). It does not set
``manual_revoke``, so a corrected backfill or a live rule can bring them back.
"""

import re

import json

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges import keys
from community_chat.volunteer.badges.catalogue import definition, tier_level
from community_chat.volunteer.badges.grants import revoke_badge, revoke_tier
from community_chat.volunteer.models import VolunteerSourceReceipt

ACTOR_ROLES = frozenset({"superuser", "admin"})


class Command(BaseCommand):
    help = "Preview (default) or apply a manual revoke of one member's badge or tier."

    def add_arguments(self, parser):
        parser.add_argument("--member-id", type=int)
        parser.add_argument("--badge")
        parser.add_argument("--batch-sha256", help="Withdraw every row of one backfill plan")
        parser.add_argument("--tier", type=int, help="Tier threshold value, for example 5")
        parser.add_argument("--reason-code", required=True)
        parser.add_argument("--actor-id", type=int, required=True)
        parser.add_argument("--apply", action="store_true")

    def _actor(self, options):
        from roo.permissions import mlai_admin_role

        actor = get_user_model().objects.filter(pk=options["actor_id"], is_active=True).first()
        if actor is None or mlai_admin_role(actor) not in ACTOR_ROLES:
            raise CommandError("The actor must be an active superuser or admin")
        return actor

    def _batch(self, options):
        from community_chat.volunteer.badges.backfill import revoke_batch

        sha = str(options["batch_sha256"]).strip().lower()
        if not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise CommandError("--batch-sha256 must be a full 64-character sha256")
        actor = self._actor(options)
        result = revoke_batch(sha, actor=actor, apply=bool(options["apply"]))
        self.stdout.write(json.dumps(result, sort_keys=True))

    def handle(self, *args, **options):
        badge_id, tier, reason = options["badge"], options["tier"], options["reason_code"]
        if not keys.REASON_CODE.match(reason or ""):
            raise CommandError("Reason code must be 3 to 64 lowercase letters, digits or underscores")
        if options["batch_sha256"] is not None:
            if options["member_id"] is not None or badge_id is not None or tier is not None:
                raise CommandError("--batch-sha256 cannot be combined with --member-id, --badge or --tier")
            return self._batch(options)
        if options["member_id"] is None or badge_id is None:
            raise CommandError("--member-id and --badge are required (or --batch-sha256)")
        if definition(badge_id) is None:
            raise CommandError("Unknown badge")
        if tier is not None and tier_level(badge_id, tier) is None:
            raise CommandError("Unknown tier for this badge")
        users = get_user_model().objects
        actor = self._actor(options)
        member = users.filter(pk=options["member_id"]).first()
        if member is None:
            raise CommandError("Member account not found")

        scope = community_id()
        rows = VolunteerSourceReceipt.objects.filter(
            community=scope, origin=keys.ORIGIN, actor_id=member.pk, status=keys.AWARDED,
        )
        if tier is None:
            grants = rows.filter(kind=keys.GRANT_KIND, source_key=keys.grant_key(member.pk, badge_id)).count()
            tiers = rows.filter(kind=keys.TIER_KIND,
                                source_key__startswith=keys.tier_prefix(member.pk, badge_id)).count() if grants else 0
        else:
            grants = 0
            tiers = rows.filter(kind=keys.TIER_KIND, source_key=keys.tier_key(member.pk, badge_id, tier)).count()

        changed = False
        if options["apply"] and (grants or tiers):
            with transaction.atomic():
                if tier is None:
                    changed = revoke_badge(member, badge_id, reason_code=reason, actor=actor,
                                           only_sources=None, manual=True)
                else:
                    changed = revoke_tier(member, badge_id, tier, reason_code=reason, actor=actor,
                                          only_sources=None, manual=True)
        self.stdout.write(json.dumps(dict(
            grants=grants, tiers=tiers, applied=bool(options["apply"]), changed=changed,
        ), sort_keys=True))
