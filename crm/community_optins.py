"""Project community contacts and their independent email choices into CRM."""

import logging
from collections import Counter
from functools import partial

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from community_chat.onboarding_models import CommunityMemberConsent, CommunityMemberProfile
from core.models import AccountBan

from .emails import normalize_contact_email
from .engagement import marketing_review_hold
from .models import Contact, ContactConsentEvent, CrmAuditEvent

SOURCE = "community_onboarding:"
logger = logging.getLogger(__name__)


def opted_in_q():
    """The current community permission as a bulk predicate, not a cached import flag."""
    from .queries import marketing_eligible_q
    latest = CommunityMemberConsent.objects.filter(user_id=OuterRef('user_id'), purpose='marketing_email').order_by(
        '-created_at', '-pk').values('granted')[:1]
    profiles = CommunityMemberProfile.objects.filter(user_id=OuterRef('user_id'), status='approved',
        marketing_opt_in=True, user__is_active=True, user__email_verified_at__isnull=False,
        user__email__iexact=OuterRef('email')).annotate(current_permission=Subquery(latest)).filter(current_permission=True)
    return marketing_eligible_q(timezone.now()) & Q(marketing_consent='granted') & Q(Exists(profiles))


def current_consent(profile):
    """Return the latest affirmative evidence only for a verified, active member."""
    user = profile.user
    if not (
        profile.status == CommunityMemberProfile.Status.APPROVED
        and profile.marketing_opt_in is True
        and user.is_active
        and user.email_verified_at
    ):
        return None
    evidence = CommunityMemberConsent.objects.filter(
        user=user, purpose="marketing_email"
    ).order_by("-created_at", "-pk").first()
    return evidence if evidence and evidence.granted else None


def contact_is_opted_in(contact, *, include_review_hold=True):
    """Check current permission; only send checks include the separate review hold.

    Source reconciliation passes ``include_review_hold=False`` so a hold cannot
    be mistaken for a person's withdrawal. Genuine source withdrawals still win.
    """
    if ((include_review_hold and marketing_review_hold(contact.attributes))
            or not contact.user_id or contact.email_status != Contact.EmailStatus.ACTIVE
            or contact.marketing_consent != Contact.MarketingConsent.GRANTED):
        return False
    profile = CommunityMemberProfile.objects.select_related("user").filter(user_id=contact.user_id).first()
    return bool(
        profile and current_consent(profile)
        and normalize_contact_email(profile.user.email) == contact.email
        and not AccountBan.objects.filter(email__iexact=contact.email, revoked_at__isnull=True).exists()
    )


def sync_community_optins(*, actor=None, dry_run=False, user_id=None):
    """Link submitted members to CRM and grant marketing only with affirmative evidence."""
    counts = Counter()
    now = timezone.now()
    with transaction.atomic():
        status = CommunityMemberProfile.Status
        profiles = CommunityMemberProfile.objects.select_related("user").filter(
            Q(status=status.APPROVED) | Q(status=status.PENDING, submitted_at__isnull=False),
            user__is_active=True,
            user__email_verified_at__isnull=False,
        )
        if user_id is not None:
            profiles = profiles.filter(user_id=user_id)
        for profile in profiles.order_by("user_id").iterator():
            email = normalize_contact_email(profile.user.email)
            if not email:
                counts["ineligible"] += 1
                continue
            if AccountBan.objects.filter(email__iexact=email, revoked_at__isnull=True).exists():
                counts["suppressed"] += 1
                continue
            contact, created = Contact.objects.select_for_update().get_or_create(
                email=email, defaults={"source": Contact.Source.CHAT_ACCOUNT, "first_seen_at": now}
            )
            if contact.user_id and contact.user_id != profile.user_id:
                counts["suppressed"] += 1
                continue
            fields = []
            for field, value in {
                "user_id": profile.user_id, "first_name": profile.first_name,
                "last_name": profile.last_name, "city": profile.city,
            }.items():
                if not getattr(contact, field) and value:
                    setattr(contact, field, value)
                    fields.append(field)
            evidence = (
                current_consent(profile)
                if contact.email_status == Contact.EmailStatus.ACTIVE
                and contact.marketing_consent == Contact.MarketingConsent.UNKNOWN
                else None
            )
            if evidence:
                source = f"{SOURCE}{evidence.pk}"
                contact.marketing_consent = Contact.MarketingConsent.GRANTED
                contact.marketing_consent_source = source
                contact.marketing_consent_at = evidence.created_at
                fields += ["marketing_consent", "marketing_consent_source", "marketing_consent_at"]
                ContactConsentEvent.objects.create(
                    contact=contact, kind=ContactConsentEvent.Kind.GRANTED, source=source,
                    actor=actor, occurred_at=evidence.created_at,
                    detail={"profile_id": profile.pk, "consent_event_id": evidence.pk,
                            "policy_version": evidence.policy_version, "imported_at": now.isoformat()},
                )
                counts["consent_granted"] += 1
            if fields:
                contact.save(update_fields=fields + ["updated_at"])
            counts["created" if created else "updated" if fields else "unchanged"] += 1
        # Withdrawal of the original choice must also reach CRM/listmonk.
        from .listmonk_sync import record_email_opt_out
        withdrawals = Contact.objects.filter(
            marketing_consent_source__startswith=SOURCE, marketing_consent=Contact.MarketingConsent.GRANTED,
            email_status=Contact.EmailStatus.ACTIVE,
        ).select_related("user")
        if user_id is not None:
            withdrawals = withdrawals.filter(user_id=user_id)
        for contact in withdrawals.order_by("pk"):
            if not contact_is_opted_in(contact, include_review_hold=False):
                record_email_opt_out(contact.email, "unsubscribed", source="community_onboarding:withdrawal", now=now)
                counts["withdrawn"] += 1
        if dry_run:
            transaction.set_rollback(True)
        elif any(counts[key] for key in ("created", "updated", "withdrawn")):
            CrmAuditEvent.objects.create(
                actor=actor, action=CrmAuditEvent.Action.IMPORT, target_type="community_optins",
                detail=dict(counts),
            )
    return dict(counts)


def schedule_community_optin_sync(user_id):
    """Refresh one committed account; the independent sweep retries missed work.

    This projects the contact and any current marketing permission. It creates
    no campaign, queue entry, provider subscription or outbound message. Do not call while
    holding locks outside an atomic block: on_commit must release those first.
    """
    transaction.on_commit(partial(_sync_account_after_commit, user_id))


def _sync_account_after_commit(user_id):
    try:
        sync_community_optins(user_id=user_id)
    except Exception as exc:
        # Source intent has already committed. The next full sweep reads it
        # again; never leak addresses/provider responses or fail the API write.
        logger.warning("community_optin_sync_deferred user_id=%s error_type=%s",
                       user_id, type(exc).__name__)
