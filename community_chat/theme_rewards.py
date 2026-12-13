"""Issue creator credits through the existing wallet, once per qualifying event."""

from hashlib import sha256

from django.db import transaction
from rest_framework.exceptions import NotFound, PermissionDenied

from core.account_bans import account_is_banned
from core.models import User
from crm.models import CrmAuditEvent
from roo.models import Ledger
from roo.permissions import IdempotencyConflictError
from roo.services import PointsService

from .admin_access import require_mlai_admin
from .onboarding import has_community_access
from .permissions import has_verified_installation
from .theme_registry import shipped_theme
from .volunteer.access import community_id

ACCEPTED = "CHAT_THEME_ACCEPTED"
ADOPTED = "CHAT_THEME_ADOPTED"


def _eligible(member):
    return (
        member is not None and member.is_active and member.email_verified_at is not None
        and has_community_access(member) and not account_is_banned(member)
    )


def _participants(session, theme_id, *, review):
    release = shipped_theme(community_id(), theme_id)
    if release is None or (not review and session.platform not in release.platforms):
        raise NotFound()
    # Lock in account order, including when two creators select each other's
    # themes. Recheck the caller's session binding before moving any points.
    members = {
        user.community_chat_profile_id: user
        for user in User.objects.select_for_update().filter(
            community_chat_profile_id__in=(session.user.community_chat_profile_id, release.creator_profile_id)
        ).order_by("pk")
    }
    actor = members.get(session.user.community_chat_profile_id)
    creator = members.get(release.creator_profile_id)
    if (
        not _eligible(actor) or actor.pk != session.user_id
        or actor.auth_version != session.auth_version
        or not has_verified_installation(actor, session.public_key, session.installation_id)
    ):
        raise PermissionDenied()
    if review:
        require_mlai_admin(actor)
    if not _eligible(creator):
        raise NotFound()
    return release, actor, creator


def _key(release, adopter=None):
    # No version, amount, reviewer, timestamp or device in this operation ID.
    # Do not publish selectors' identities to creators in wallet history.
    prefix = f"theme:{sha256(release.community.encode()).hexdigest()}:{release.theme_id}"
    if adopter is None:
        return f"{prefix}:accepted"
    fingerprint = sha256(f"{prefix}:{adopter.community_chat_profile_id}".encode()).hexdigest()
    return f"{prefix}:adopted:{fingerprint}"


def _receipt(release, creator, adopter=None):
    receipt = Ledger.objects.filter(idempotency_key=_key(release, adopter)).first()
    if receipt is None:
        return None
    # A rate change applies only to new credits. A changed owner, conflicting
    # operation, or malformed credit must never be treated as a valid approval.
    if not (
        receipt.user_id == creator.pk and receipt.kind == "EARN" and receipt.source == "EVENT"
        and receipt.reference_type == (ACCEPTED if adopter is None else ADOPTED)
        and receipt.reference_id == release.theme_id
        and receipt.delta and receipt.delta > 0
        and receipt.delta_microroo == PointsService.roo_to_microroo(receipt.delta)
        and receipt.created_by_slack_id == "system:chat_themes"
    ):
        raise IdempotencyConflictError("Conflicting theme reward receipt")
    return receipt


@transaction.atomic
def accept_theme(session, theme_id):
    """Approve a registered release and credit its creator once, with a staff audit."""
    release, reviewer, creator = _participants(session, theme_id, review=True)
    if reviewer.pk == creator.pk:
        raise PermissionDenied("Another administrator must review your theme.")
    if _receipt(release, creator):
        return False
    ledger, created = PointsService.award(
        user=creator, delta=release.acceptance_points, source="EVENT",
        description=f"Community theme accepted · {release.theme_id}",
        created_by_slack_id="system:chat_themes", idempotency_key=_key(release),
        reference_type=ACCEPTED, reference_id=release.theme_id,
    )
    if created:
        CrmAuditEvent.objects.create(
            actor=reviewer, action=CrmAuditEvent.Action.EDIT,
            target_type="chat_theme_acceptance", target_id=release.theme_id,
            detail={
                "community": release.community, "chat_commit": release.chat_commit,
                "platforms": sorted(release.platforms), "creator_id": creator.pk,
                "ledger_id": ledger.pk, "acceptance_points": release.acceptance_points,
                "adoption_points": release.adoption_points,
            },
        )
    return created


@transaction.atomic
def record_adoption(session, theme_id):
    """Record an authenticated member's explicit selection of an approved release."""
    release, adopter, creator = _participants(session, theme_id, review=False)
    if not _receipt(release, creator):
        raise NotFound()
    if adopter.pk == creator.pk:
        return False
    if not _receipt(release, creator, adopter):
        PointsService.award(
            user=creator, delta=release.adoption_points, source="EVENT",
            description=f"A member chose your community theme · {release.theme_id}",
            created_by_slack_id="system:chat_themes", idempotency_key=_key(release, adopter),
            reference_type=ADOPTED, reference_id=release.theme_id,
        )
    return True
