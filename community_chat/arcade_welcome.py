"""Server-side Arcade eligibility, verified ownership and allowance accounting."""

import hashlib
from dataclasses import dataclass

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import salted_hmac

from core.account_bans import account_is_banned
from founder_tools.membership import companies_for_user
from founder_tools.startup_team_domains import canonical_host
from startup_updates.models import MonthlyUpdateDraft

from .arcade_models import ArcadeAccount, ArcadeBusiness, ArcadeParticipant, ArcadeVerification, ArcadeWorkspace
from .volunteer.access import community_id
from .volunteer.models import VolunteerRecognition, VolunteerSourceReceipt

POLICY = "arcade-welcome-v1"
PLAYED = ("revealed", "acknowledged")
MAX_PLAYS = 2


@dataclass(frozen=True)
class Decision:
    played: int
    eligible: bool
    welcome: bool
    scope: int | None
    participant: ArcadeParticipant | None = None
    business: ArcadeBusiness | None = None


def protection_enabled():
    """Return whether sponsor-code verification is being enforced."""
    return settings.MLAI_ARCADE_SPONSOR_VERIFICATION_ENABLED


def tracking_enabled():
    """Keep history while disabled once tracking is turned on for launch."""
    return protection_enabled() or settings.MLAI_ARCADE_WELCOME_TRACKING_ENABLED or settings.MLAI_ARCADE_WELCOME_SHADOW


def address_digest(user, domain=""):
    """Bind approval to the reviewed address without duplicating it in policy rows."""
    return salted_hmac("mlai-arcade-address", f"{user.email.casefold()}\0{domain}", algorithm="sha256").hexdigest()


def can_verify(user):
    """Only active, verified, unbanned accounts can hold a sponsorship approval."""
    return bool(user.is_active and user.email and user.email_verified_at and not account_is_banned(user))


def draft_scope(draft_id):
    """Resolve a published Pulse draft to its server-owned issuing organisation."""
    if not str(draft_id).isdigit():
        return None
    return MonthlyUpdateDraft.objects.filter(pk=draft_id, published_at__isnull=False).values_list(
        "organization_id", flat=True,
    ).first()


def level_scope_from_ledger(ledger):
    """Recognise a startup update even if a legacy wallet writer counts it."""
    if ledger.reference_type == "MONTHLY_UPDATE_DRAFT" or ledger.source == "STARTUP_UPDATE":
        return draft_scope(ledger.reference_id)
    if ledger.description == "link-love":
        return None
    return 0


def round_scope(row):
    """Resolve the trusted earning source. Unknown origins stay unverified."""
    provenance = row.metadata.get("arcade_source", {})
    if row.source["trigger"] == "pulse":
        scope = provenance.get("scope")
        if scope is not None:
            return scope
        return draft_scope(row.source_key.removeprefix("arcade:pulse:"))
    if provenance.get("scope") is not None:
        recognition_id = provenance.get("recognition")
        if recognition_id and not VolunteerRecognition.objects.filter(
            pk=recognition_id, user_id=row.actor_id, status="approved",
        ).exists():
            return None
        return provenance["scope"]
    # Earlier level rounds have no stable reference to the crossing credit.
    return None


def startup_for(user, scope):
    """Return one current, unambiguous startup to which the member belongs."""
    companies = list(companies_for_user(user).filter(organization_id=scope)[:2])
    return companies[0] if len(companies) == 1 else None


def _root_business(business, *, lock):
    seen = set()
    query = ArcadeBusiness.objects.filter(community=business.community)
    if lock:
        query = query.select_for_update()
    while business.pk not in seen:
        seen.add(business.pk)
        business = query.get(pk=business.pk)
        if business.successor_id is None:
            return business
        business = query.get(pk=business.successor_id)
    raise ValueError("Arcade business alias cycle")


def _account(user):
    account = ArcadeAccount.objects.filter(community=community_id(), user=user).first()
    if account is None:
        # The caller holds the account row lock, including on first use.
        participant = ArcadeParticipant.objects.create(community=community_id())
        account = ArcadeAccount.objects.create(community=community_id(), user=user, participant=participant)
    return account


def link_accounts(users):
    """Share a lifetime allowance. Callers lock all supplied users in ID order."""
    accounts = [_account(user) for user in users]
    people = list(ArcadeParticipant.objects.select_for_update().filter(
        pk__in=[account.participant_id for account in accounts],
    ).order_by("pk"))
    current = dict(ArcadeAccount.objects.filter(pk__in=[account.pk for account in accounts]).values_list("pk", "participant"))
    if any(current[account.pk] != account.participant_id for account in accounts):
        raise ValueError("An Arcade account was linked concurrently. Retry with current identities.")
    if len(people) == 1:
        return people[0]
    target, *sources = people
    representative = {account.participant_id: (account, user) for account, user in zip(accounts, users)}
    target.played = min(MAX_PLAYS, sum(
        _played(*representative[person.pk], person) for person in people
    ))
    target.save(update_fields=("played",))
    ArcadeAccount.objects.filter(participant__in=sources).update(participant=target)
    ArcadeParticipant.objects.filter(pk__in=[person.pk for person in sources]).delete()
    return target


def erase_account_binding(user):
    """Remove address proofs and review rows, retaining shared and business usage."""
    accounts = ArcadeAccount.objects.filter(user=user)
    ids = list(accounts.values_list("participant_id", flat=True))
    list(ArcadeParticipant.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    removed, _ = accounts.delete()
    orphaned, _ = ArcadeParticipant.objects.filter(pk__in=ids, accounts__isnull=True).delete()
    return removed + orphaned


def _played(account, user, participant):
    if participant and participant.played >= MAX_PLAYS:
        return MAX_PLAYS
    users = ArcadeAccount.objects.filter(participant_id=account.participant_id).values("user_id") if account else [user.pk]
    rounds = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin="mlai_arcade", kind="round", actor_id__in=users,
        status__in=PLAYED,
    )
    historical = len(list(rounds.values_list("pk", flat=True)[:MAX_PLAYS]))
    return max(historical, participant.played if participant else 0)


def _verified_startup(user, scope):
    workspace = ArcadeWorkspace.objects.filter(organization_id=scope, business__community=community_id()).first()
    company = startup_for(user, scope) if workspace else None
    if not company or (canonical_host(company.domain or "") or "") != workspace.domain:
        return None, None
    return workspace, company


def _in_pilot(subject, *, startup):
    cohort = f"{POLICY}:{community_id()}:{'business' if startup else 'person'}:{subject}"
    bucket = int.from_bytes(hashlib.sha256(cohort.encode()).digest()[:4], "big") % 100
    return bucket < settings.MLAI_ARCADE_WELCOME_PERCENT


def decide(user, row, *, lock=False):
    """Evaluate a ready round. Only the spin transaction can consume usage."""
    account = _account(user) if lock else ArcadeAccount.objects.filter(community=community_id(), user=user).first()
    participant = None
    if account:
        if lock:
            participant = ArcadeParticipant.objects.select_for_update().filter(pk=account.participant_id).first()
            # A staff link can move accounts that share an allowance while
            # another device waits on the old participant's lock.
            while participant is None:
                account.refresh_from_db(fields=("participant",))
                participant = ArcadeParticipant.objects.select_for_update().filter(pk=account.participant_id).first()
        else:
            participant = ArcadeParticipant.objects.filter(pk=account.participant_id).first()
    played = _played(account, user, participant)
    scope = round_scope(row)
    if scope is None or not can_verify(user):
        return Decision(played, False, False, scope, participant)

    workspace, company = _verified_startup(user, scope) if scope else (None, None)
    review = ArcadeVerification.objects.filter(
        account=account, scope=scope,
    ).first() if account else None
    domain = workspace.domain if workspace else ""
    approved = bool(review and review.status == ArcadeVerification.Status.APPROVED
                    and review.address_digest == address_digest(user, domain))
    automatic = False
    if domain and not approved and (not review or (
        review.status == ArcadeVerification.Status.PENDING and review.decided_at is None
    )):
        from content_factory.preview_domain_claim import _mailbox_proven

        automatic = _mailbox_proven(user, company.organization, domain)
    business = workspace.business if workspace else None
    eligible = (automatic or approved) and (scope == 0 or business is not None)
    if business and eligible:
        business = _root_business(business, lock=lock)
    candidate = eligible and played < MAX_PLAYS and (not business or business.welcome_used < MAX_PLAYS)
    subject = business.pk if business else participant.pk if participant else user.pk
    welcome = candidate and _in_pilot(subject, startup=bool(business))
    return Decision(played, eligible, welcome, scope, participant, business)


def record_play(decision, *, welcome):
    """Consume personal and business usage with the locked reveal and payout."""
    participant = decision.participant
    if participant.played < MAX_PLAYS:
        participant.played = min(MAX_PLAYS, decision.played + 1)
        participant.save(update_fields=("played",))
    if welcome and decision.business:
        decision.business.welcome_used += 1
        decision.business.save(update_fields=("welcome_used",))


def preview(row):
    """Return only safe member-facing policy and eligibility fields."""
    if not tracking_enabled() or row.status != "ready":
        return None
    decision = decide(row.actor, row)
    can_request = decision.scope is not None and can_verify(row.actor)
    if can_request and decision.scope:
        can_request = startup_for(row.actor, decision.scope) is not None
    state = "welcome" if decision.welcome else "standard" if decision.eligible else "verification_needed"
    return {
        "version": POLICY, "state": state, "earlyPlay": decision.played < MAX_PLAYS,
        "previewOnly": not protection_enabled(),
        "canRequest": can_request,
        "welcomeOdds": {"codex": 20, "ticket": 12}, "standardOdds": {"codex": 1, "ticket": 8},
    }


@transaction.atomic
def request_verification(user, round_id):
    """Queue a single active review for the round's server-resolved subject."""
    from django.contrib.auth import get_user_model
    from rest_framework.exceptions import PermissionDenied, ValidationError

    from .arcade import rounds_for

    user = get_object_or_404(get_user_model().objects.select_for_update(), pk=user.pk)
    row = get_object_or_404(rounds_for(user).select_for_update(), pk=round_id, status="ready")
    scope = round_scope(row)
    if not can_verify(user):
        raise PermissionDenied("Verify your MLAI account email to request Arcade verification.")
    if scope is None or (scope and not startup_for(user, scope)):
        raise ValidationError("MLAI cannot verify this play's original source.")
    decision = decide(user, row, lock=True)
    if decision.eligible:
        return ArcadeVerification.Status.APPROVED
    account = _account(user)
    review, created = ArcadeVerification.objects.get_or_create(account=account, scope=scope)
    if not created and review.status != ArcadeVerification.Status.PENDING:
        if review.decided_at and timezone.now() - review.decided_at < timezone.timedelta(days=1):
            return review.status
        review.status = ArcadeVerification.Status.PENDING
        review.requested_at = timezone.now()
        review.save(update_fields=("status", "requested_at"))
    return review.status
