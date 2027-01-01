"""MLAI Arcade entitlements, one server-decided result for each earned round."""

import secrets

from django.contrib.auth import get_user_model
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone

from roo.services import PointsService

from . import arcade_passes
from .volunteer.access import community_id
from .volunteer.ladder import level_for
from .volunteer.models import VolunteerSourceReceipt

ORIGIN = "mlai_arcade"
FALLBACK_POINTS = 5


def _earn_round(user, key, source, *, metadata=None):
    # The scoped source key is unique even when a publication or award is replayed.
    round_, _ = VolunteerSourceReceipt.objects.get_or_create(
        community=community_id(),
        source_key=f"arcade:{key}",
        defaults=dict(actor=user, origin=ORIGIN, kind="round", source=source,
                      occurred_at=timezone.now(), status="ready", metadata=metadata or {}),
    )
    return round_


def earn_pulse_round(user, draft_id, *, organization_id=None):
    """Grant a pull to the publisher of a newly completed Pulse update."""
    return _earn_round(
        user, f"pulse:{draft_id}", {"trigger": "pulse"},
        metadata={"arcade_source": {"scope": organization_id, "draft": draft_id}}
        if organization_id is not None else None,
    )


@transaction.atomic
def earn_level_rounds(user, after, gained, *, action=None, recognition=None, ledger=None):
    """Grant each newly crossed member-facing ladder level once, including jumps."""
    if after is None or gained <= 0:
        return
    previous = level_for(max(0, after - gained))
    current = level_for(after)
    if previous == current:
        return
    from .arcade_welcome import level_scope_from_ledger
    from .volunteer.display_level import establish, level_rounds
    from .volunteer.services import lock_member

    user = lock_member(user)
    establish(user, previous, level_rounds(user))
    scope = level_scope_from_ledger(ledger) if ledger is not None else 0
    if action == "monthly_startup_update" and (ledger is None or not scope):
        scope = None
    for level in range(previous + 1, current + 1):
        _earn_round(
            user,
            f"level:{user.pk}:{level}",
            {"trigger": "level", "level": level},
            metadata={
                "level_celebration": {"action": action},
                "arcade_source": {
                    "scope": scope,
                    "recognition": str(recognition.pk) if recognition is not None else None,
                    "ledger": ledger.pk if ledger is not None else None,
                },
            },
        )


def earn_ledger_levels(user, ledger):
    """Observe contributions that can move the profile ladder before recognition."""
    from .volunteer.credits import COUNTS, UNKNOWN_KINDS, classify, ledger_amount, store_level
    from .volunteer.services import contribution_total, state_for

    # Observe the original credit in either mode. Mirroring it later adds
    # neither points nor a second play for the same crossing.
    label, kind = classify(ledger)
    if label != COUNTS:
        return
    if kind in UNKNOWN_KINDS and ledger.source in ("MANUAL", "LEGACY"):
        # A standalone, unclassified credit cannot establish a reviewed
        # opening for a wallet-only account. With an opening, it counts just
        # like any other earned entry. PointsService holds the user lock.
        from .volunteer.models import VolunteerMemberState

        state = VolunteerMemberState.objects.filter(community=community_id(), user=user).first()
        if state is None:
            return
    else:
        state = state_for(user, before_ledger=ledger)
    total = contribution_total(user, state)
    action = {
        "first_channel_post": "introduce_yourself",
        "reaction": "boost_startup",
        "startup_update": "monthly_startup_update",
    }.get(kind)
    earn_level_rounds(user, total, ledger_amount(ledger), action=action, ledger=ledger)
    store_level(state, total)


def rounds_for(user):
    """Only the signed-in member can retrieve or advance their scoped rounds."""
    return VolunteerSourceReceipt.objects.filter(
        actor_id=user.pk, community=community_id(), origin=ORIGIN, kind="round",
    )


def completed_pulse_play(row, update_id):
    """Only expose the original wallet bonus, never acknowledged ticket codes."""
    receipt = {"updateId": update_id}
    if row.metadata.get("prize") == "roo_points":
        receipt["points"] = row.metadata["points"]
    return receipt


def round_payload(round_):
    """Return member-visible result fields; inventory records stay private."""
    prize = round_.metadata.get("prize")
    result = {"id": str(round_.pk), "trigger": round_.source["trigger"], "prize": prize}
    if result["trigger"] == "pulse":
        origin = round_.metadata.get("arcade_source")
        draft = origin.get("draft") if isinstance(origin, dict) else None
        if type(draft) is int and draft > 0 and round_.source_key == f"arcade:pulse:{draft}":
            result["updateId"] = draft
    if result["trigger"] == "level":
        result["level"] = round_.source["level"]
    if prize == "roo_points":
        result["points"] = round_.metadata["points"]
    if prize in arcade_passes.PRIZES:
        result["passAvailable"] = round_.metadata["pass"]["available"]
    if prize == "event_ticket":
        from .arcade_inventory import ticket_payload
        result.update(ticket_payload(round_))
    if round_.status == "ready":
        from .arcade_welcome import preview
        if policy := preview(round_):
            result["policy"] = policy
    return result


def draw_prize(*, welcome=False, passes=False, bucket=None) -> tuple[str, int]:
    """Draw the prize and its Roo amount before applying availability rules."""
    draw = secrets.randbelow(100) if bucket is None else bucket
    if draw < 1:
        return "codex_credits", 0
    if draw < 9:
        return "event_ticket", 0
    if draw < 16:
        return "roo_points", 10
    if draw < 35:
        return "roo_points", 5
    # Reserve 36 buckets for eligible pass draws. The remaining buckets
    # preserve the larger prizes and reduce the one-point tier.
    one_point_end = (41 if welcome else 64) if passes else 65
    if draw < one_point_end:
        return "roo_points", 1
    if welcome and draw < one_point_end + 19:
        return "codex_credits", 0
    if welcome and draw < one_point_end + 23:
        return "event_ticket", 0
    if passes:
        if draw < 79:
            return "mentorship", 0
        if draw == 79:
            return "security_scan", 0
        return "coworking", 0
    return "none", 0


@transaction.atomic
def spin(user, round_id, *, passes=False):
    """Persist the draw, stock reservation or wallet credit in the same transaction."""
    from .arcade_inventory import reserve_prize
    from . import arcade_welcome as policy
    from django.conf import settings

    # Match the member-before-receipt order in the reward and moderation services.
    member = get_object_or_404(get_user_model().objects.select_for_update(), pk=user.pk, is_active=True)
    row = get_object_or_404(rounds_for(member).select_for_update(), pk=round_id)
    if row.status == "ready":
        if row.source["trigger"] == "level":
            from .level_up import preserve_level_before_legacy_action

            preserve_level_before_legacy_action(member)
        decision = policy.decide(member, row, lock=True)
        welcome = bool(decision.welcome)
        bucket = secrets.randbelow(100) if settings.MLAI_ARCADE_WELCOME_SHADOW else None
        prize, points = draw_prize(welcome=welcome, passes=passes and decision.eligible, bucket=bucket)
        candidate = prize
        fallback = ""
        result = {}
        if prize in arcade_passes.PRIZES:
            result["pass"] = {"available": True}
        elif prize in ("codex_credits", "event_ticket"):
            can_reserve = decision.eligible
            stock = reserve_prize(row, prize, timezone.now()) if can_reserve else None
            if stock is None:
                fallback = "unavailable" if can_reserve else "verification"
                prize, points = "roo_points", FALLBACK_POINTS
            else:
                result.update(stock)
        if prize == "roo_points":
            from .volunteer.services import state_for
            # Establish the member's opening before awarding points.
            state_for(member)
            ledger, _ = PointsService.award(
                user=member, delta=points, source="EVENT", description="MLAI Arcade prize",
                created_by_slack_id="mlai-arcade", idempotency_key=f"arcade:points:{row.pk}",
                reference_type="MLAI_ARCADE", reference_id=str(row.pk),
            )
            result.update(points=points, ledgerId=ledger.pk)
        policy.record_play(decision, welcome=welcome)
        result["arcade_policy"] = {
            "version": policy.POLICY,
            "play": min(3, decision.played + 1),
            "table": "welcome" if welcome else "standard",
            "candidate": candidate, "fallback": fallback,
            "revealedAt": timezone.now().isoformat(),
        }
        if bucket is not None:
            result["arcade_policy"]["shadow"] = {
                "bucket": bucket, "eligible": decision.eligible,
                "business": decision.business.pk if decision.business else None,
                "participant": decision.participant.pk,
            }
        row.metadata = {**row.metadata, **result, "prize": prize}
        row.status = "revealed"
        row.save(update_fields=("metadata", "status", "updated_at"))
    return round_payload(row)
