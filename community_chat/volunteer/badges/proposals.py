"""Badge proposals: evidence that needs a second person before a grant is written.

A proposal row (``kind="badge_proposal"``) moves ``proposed`` -> ``awarded`` or
``skipped``. Approving writes the grant through ``grant_badge(source="approval")``.
A skipped proposal never blocks a later grant, because the grant key differs.
"""

import hashlib
from dataclasses import dataclass
from datetime import date

from django.db import transaction
from django.utils import timezone

from ..access import VolunteerError, community_id
from ..models import VolunteerRecognition, VolunteerSourceReceipt
from . import keys
from .catalogue import definition
from .eligibility import UNKNOWN_BADGE, ineligible_ids
from .grants import (
    REVOKED_HOLD, BadgeGrantError, GrantResult, _lock_member, _validate, grant_badge,
)

APPROVER_ROLES = frozenset({"superuser", "admin", "committee"})
DECISIONS = {"approve": keys.AWARDED, "skip": keys.SKIPPED}
HELD = "held"
OPEN = "open"
NOTE_LIMIT = 500
IDEMPOTENCY_LIMIT = 100


@dataclass(frozen=True)
class ProposalDecision:
    # approved | skipped | already_decided | ineligible | held_back | recognition_reversed
    outcome: str
    proposal_key: str
    grant: GrantResult | None = None


def proposal_version(row):
    """Opaque token for optimistic checks: changes whenever the row changes."""
    stamp = f"{row.pk}:{row.status}:{row.updated_at.isoformat() if row.updated_at else ''}"
    return hashlib.sha256(stamp.encode()).hexdigest()[:16]


def propose_badge(user, badge_id, *, nominator=None, rule_id=None, evidence_ref, public_reason,
                  awarded_on, dry_run=False, extra=None, nomination=None, recognition=None) -> GrantResult:
    """Write a ``proposed`` row unless the member holds the badge or has one open.

    ``extra`` takes the backfill's audit keys (``evidence_sha256``,
    ``reviewer_id``), so a batch revoke can find the batch's open proposals.
    ``nomination`` (``{"note", "key"}``, committee nominations only) stores the
    nominator's own words as the admin-only ``nomination_note`` and the
    request's idempotency key as ``nomination_key``; neither is ever public.
    ``recognition`` (the backfill's ``approval_history`` proposals) is stored
    as ``recognition_id``, so approving links the grant to that approval and
    reversing the approval later revokes it.

    Returns ``created``, ``exists`` (``reason="held"`` or ``"open"``),
    ``ineligible``, ``unknown_badge`` or ``dry_run``.
    """
    entry = definition(badge_id)
    if entry is None:
        return GrantResult("unknown_badge", keys.grant_key(user.pk, badge_id), UNKNOWN_BADGE)
    if nominator is not None and nominator.pk == user.pk:
        raise BadgeGrantError("self_nomination")
    audit = _validate(badge_id, source="approval", awarded_on=awarded_on, evidence_ref=evidence_ref,
                      public_reason=public_reason, public_url=None, rule_id=None, rule_version=None, extra=extra)
    if set(audit) - {"evidence_sha256", "reviewer_id"}:
        raise BadgeGrantError("invalid_extra")
    if rule_id is not None and (not isinstance(rule_id, str) or not rule_id):
        raise BadgeGrantError("invalid_rule_id")
    reason = ineligible_ids([user.pk], staff_ok=entry["staff_ok"]).get(user.pk)
    if reason is not None:
        return GrantResult("ineligible", keys.grant_key(user.pk, badge_id), reason)
    if dry_run:
        return GrantResult("dry_run", keys.proposal_prefix(user.pk, badge_id))
    scope = community_id()
    with transaction.atomic():
        if _lock_member(user) is None:
            return GrantResult("ineligible", keys.grant_key(user.pk, badge_id), "inactive")
        grant = VolunteerSourceReceipt.objects.filter(
            community=scope, source_key=keys.grant_key(user.pk, badge_id), status=keys.AWARDED,
        ).exists()
        if grant:
            return GrantResult("exists", keys.grant_key(user.pk, badge_id), HELD)
        existing = list(VolunteerSourceReceipt.objects.filter(
            community=scope, origin=keys.ORIGIN, kind=keys.PROPOSAL_KIND, actor_id=user.pk,
            source_key__startswith=keys.proposal_prefix(user.pk, badge_id),
        ).values_list("source_key", "status"))
        open_key = next((key for key, status in existing if status == keys.PROPOSED), None)
        if open_key is not None:
            return GrantResult("exists", open_key, OPEN)
        key = keys.proposal_key(user.pk, badge_id, len(existing) + 1)
        metadata = dict(
            badge_id=badge_id, public_reason=public_reason.strip(), evidence_ref=evidence_ref,
            awarded_on=awarded_on.isoformat(), history=[],
        )
        if nominator is not None:
            metadata["nominated_by"] = nominator.pk
        if nomination is not None:
            metadata["nomination_note"] = str(nomination["note"])[:NOTE_LIMIT]
            metadata["nomination_key"] = str(nomination["key"])[:IDEMPOTENCY_LIMIT]
        if rule_id is not None:
            metadata["rule_id"] = rule_id
        if recognition is not None:
            metadata["recognition_id"] = str(recognition.pk)
        metadata.update(audit)
        VolunteerSourceReceipt.objects.create(
            community=scope, source_key=key, origin=keys.ORIGIN, kind=keys.PROPOSAL_KIND, actor_id=user.pk,
            status=keys.PROPOSED, metadata=metadata, occurred_at=timezone.now(),
        )
    return GrantResult("created", key)


def _approver_role(approver):
    from roo.permissions import mlai_admin_role

    return mlai_admin_role(approver)


def decide_proposal(proposal_id, approver, decision, *, version_token=None) -> ProposalDecision:
    """Approve or skip one proposal. Raises ``VolunteerError`` for a refused decision.

    The approver must hold an MLAI admin role and be neither the nominator nor
    the member. Deciding the same way twice returns the earlier outcome. A
    ``version_token`` from ``proposal_version()``, when given, must still match.

    An approval that writes no grant leaves the proposal open: ``ineligible``,
    ``held_back`` (the member's grant was revoked and may not come back, for
    example a manual revoke) or ``recognition_reversed`` (the linked approval
    was reversed since the proposal was made).
    """
    if decision not in DECISIONS:
        raise VolunteerError("invalid_decision", 400)
    if _approver_role(approver) not in APPROVER_ROLES:
        raise VolunteerError("not_allowed", 403)
    scope = community_id()
    preview = VolunteerSourceReceipt.objects.filter(
        community=scope, pk=proposal_id, origin=keys.ORIGIN, kind=keys.PROPOSAL_KIND,
    ).select_related("actor").first()
    if preview is None:
        raise VolunteerError("proposal_not_found", 404)
    member = preview.actor
    if approver.pk in (member.pk, preview.metadata.get("nominated_by")):
        raise VolunteerError("self_decision", 403)
    with transaction.atomic():
        _lock_member(member)
        row = VolunteerSourceReceipt.objects.select_for_update().get(pk=preview.pk)
        target = DECISIONS[decision]
        if row.status != keys.PROPOSED:
            outcome = "approved" if row.status == keys.AWARDED else "skipped"
            if row.status == target:
                return ProposalDecision(outcome, row.source_key)
            return ProposalDecision("already_decided", row.source_key)
        if version_token is not None and version_token != proposal_version(row):
            raise VolunteerError("stale_proposal", 409)
        metadata = dict(row.metadata)
        grant = None
        if decision == "approve":
            extra = {"approved_by": approver.pk}
            if metadata.get("nominated_by") is not None:
                extra["nominated_by"] = metadata["nominated_by"]
            recognition = None
            if metadata.get("recognition_id") is not None:
                recognition = VolunteerRecognition.objects.filter(
                    community=scope, pk=metadata["recognition_id"], user=member, status="approved",
                ).first()
                if recognition is None:
                    return ProposalDecision("recognition_reversed", row.source_key)
            grant = grant_badge(
                member, metadata["badge_id"], source="approval",
                awarded_on=date.fromisoformat(metadata["awarded_on"]), evidence_ref=metadata["evidence_ref"],
                public_reason=metadata["public_reason"], proposal_key=row.source_key, actor=approver, extra=extra,
                recognition=recognition,
            )
            if grant.status in ("ineligible", "unknown_badge"):
                return ProposalDecision("ineligible", row.source_key, grant)
            if grant.reason == REVOKED_HOLD:
                return ProposalDecision("held_back", row.source_key, grant)
        metadata["history"] = [*metadata.get("history", []),
                               dict(decision=decision, actor_id=approver.pk, at=timezone.now().isoformat())]
        if decision == "approve":
            metadata["approved_by"] = approver.pk
        row.status = target
        row.metadata = metadata
        row.save(update_fields=["status", "metadata", "updated_at"])
    return ProposalDecision("approved" if decision == "approve" else "skipped", row.source_key, grant)


def require_nominator(nominator):
    """Check the staff role before revealing any information about the target."""
    if _approver_role(nominator) not in APPROVER_ROLES:
        raise VolunteerError("not_permitted", 403)


def nominate(nominator, member, badge_id, *, note, idempotency_key) -> GrantResult:
    """A committee nomination for a Confirm badge (B14, plan 4.10).

    The nominator must hold an MLAI admin role (superuser, admin or
    committee) and cannot nominate themself; the badge must be a ``confirm``
    badge. The public reason is the catalogue template, never the note. A
    redelivered request (same ``idempotency_key`` on the open proposal)
    returns ``created`` again with the same key. Raises ``VolunteerError``
    with the refusal code.
    """
    from .rules.base import MELBOURNE, reason_for

    require_nominator(nominator)
    if nominator.pk == member.pk:
        raise VolunteerError("self_nomination_forbidden", 403)
    entry = definition(badge_id) if isinstance(badge_id, str) else None
    if entry is None:
        raise VolunteerError("unknown_badge", 404)
    if entry["mode"] != "confirm":
        raise VolunteerError("not_confirm_badge", 409)
    note = " ".join(str(note or "").split()) if isinstance(note, str) else ""
    if not 3 <= len(note) <= NOTE_LIMIT:
        raise VolunteerError("invalid_reason")
    if not isinstance(idempotency_key, str) or not 8 <= len(idempotency_key) <= IDEMPOTENCY_LIMIT:
        raise VolunteerError("invalid_idempotency_key")
    replay = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, kind=keys.PROPOSAL_KIND, actor_id=member.pk,
        source_key__startswith=keys.proposal_prefix(member.pk, badge_id), metadata__nomination_key=idempotency_key,
    ).values_list("source_key", flat=True).first()
    if replay is not None:
        return GrantResult("created", replay, "replay")
    digest = hashlib.sha256(idempotency_key.encode()).hexdigest()[:24]
    result = propose_badge(
        member, badge_id, nominator=nominator, evidence_ref=f"slack.nomination:{digest}",
        public_reason=reason_for(badge_id), awarded_on=timezone.localdate(timezone=MELBOURNE),
        nomination={"note": note, "key": idempotency_key},
    )
    if result.status in ("ineligible", "unknown_badge"):
        raise VolunteerError("ineligible", 409)
    return result
