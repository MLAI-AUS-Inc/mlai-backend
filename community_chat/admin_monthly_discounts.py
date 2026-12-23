"""Batch today's pricing evidence for the admin report. No wallets or external checks."""
from collections import defaultdict
from datetime import timedelta, timezone

from django.contrib.auth import get_user_model
from django.db.models import Exists, Min, OuterRef, Q

from core.models import SlackFounderAccountLink
from founder_tools.models import VibeRaisingCompany
from roo.models import Ledger
from roo.services import CoworkingService
from startup_updates.benefits import (
    discount_candidates, discount_decision, discount_role, monthly_reward_key, publication_anchor,
)
from startup_updates.models import MonthlyUpdateApproval, MonthlyUpdateDraft, UserStartupBinding
from startup_updates.rewards import reward_month_bounds
from vibe_raising.registration import company_is_verified
from vibe_raising.validators import validate_abn_checksum

from .models import AccountDeletionRequest, CommunityChatDevice, CommunityMemberProfile, DeviceBindingStatus


WINDOW = timedelta(days=CoworkingService.MONTHLY_UPDATE_DISCOUNT_WINDOW_DAYS)
REASONS = {
    "identity": "The linked Founder Tools account is unavailable. Check the account link.",
    "no_binding": "No startup is linked to this account. Check the Founder Tools account and startup link.",
    "disabled": "The discount is disabled for this member’s startup link.",
    "role": "The member is not listed as a founder, director or owner of the business profile.",
    "no_registration": "No business registration is linked to this startup.",
    "missing_abn": "Add the business ABN and verify it with the Australian Business Register.",
    "invalid_abn": "The saved ABN is invalid. Check the number and verify it again.",
    "unverified": "Business registration is not verified. Complete the Australian Business Register check.",
    "missing": "No published update. Approve a monthly update and share it with Community or Public.",
    "pending": "This month’s update hasn’t been published. Review it and approve Community or Public sharing.",
    "expired": "The 30-day window from first approval has ended. Publish a new shared update.",
    "private": "Approved for Just me only. Share with Community or Public within the original 30 days.",
    "receipt_mismatch": "The approval doesn’t confirm the saved audience and content. Check the publication record.",
    "reporting_month": "The reporting month differs from the month of first approval in Melbourne.",
    "update_content": "The shared update needs five distinct narrative words totalling at least 20 characters.",
    "timing": "The publication dates are missing or inconsistent. Check the original approval.",
}
UNCONFIRMED = {"timing", "receipt_mismatch"}


def _members(submitters):
    """Include members without earnings, badges, bindings or even a draft."""
    deleting = AccountDeletionRequest.objects.exclude(status=AccountDeletionRequest.Status.COMPLETED)
    devices = CommunityChatDevice.objects.filter(
        user_id=OuterRef("pk"), status=DeviceBindingStatus.VERIFIED,
        revoked_at__isnull=True,
    )
    profiles = CommunityMemberProfile.objects.filter(user_id=OuterRef("pk"))
    users = get_user_model().objects.filter(is_active=True).exclude(
        Exists(deleting.filter(user_id=OuterRef("pk"))),
    ).filter(
        Exists(profiles.filter(status=CommunityMemberProfile.Status.APPROVED))
        | (Exists(devices) & ~Exists(profiles))
        | Q(slack_id__regex=r"^[UW][A-Z0-9]+$")
        | Exists(UserStartupBinding.objects.filter(user_id=OuterRef("pk")))
        | Exists(VibeRaisingCompany.objects.filter(profile__user_id=OuterRef("pk"), closed_at__isnull=True))
        | Q(pk__in=submitters)
    ).only("first_name", "last_name").order_by("pk")
    # As in coworking_eligibility_user_ids, an explicit link replaces the
    # Slack-side identity, even when its target cannot qualify. Never use email.
    links = {}
    for slack, owner, active, removing in SlackFounderAccountLink.objects.annotate(
        removing=Exists(deleting.filter(user_id=OuterRef("founder_user_id"))),
    ).values_list("slack_user_id", "founder_user_id", "founder_user__is_active", "removing"):
        links[slack] = (owner, active and not removing)
    members = {}
    for user in users:
        owner, active = links.get(user.pk, (user.pk, True))
        key = owner if active else None
        # Prefer the founder's display name if both identities are members.
        if not active or owner == user.pk or owner not in members:
            members[owner if active else user.pk] = (user.full_name or "Unnamed member", key)
    return sorted(members.values(), key=lambda item: item[0].casefold())


def _registration(companies):
    if any(company_is_verified(company) for company in companies):
        return None
    if not companies:
        return "no_registration"
    if not any((company.abn or "").strip() for company in companies):
        return "missing_abn"
    if not any(validate_abn_checksum(company.abn) for company in companies):
        return "invalid_abn"
    return "unverified"


def _original_credits(drafts, companies):
    """Batch monthly_reward_history, including old company keys and closed registrations."""
    keys = {}
    for draft in drafts:
        org, month = draft.organization_id, draft.month
        keys[monthly_reward_key(org, month)] = (org, month)
        for company in companies[org]:
            keys[f"monthly_update_reward:{company.pk}:{month:%Y-%m}"] = (org, month)
    history = defaultdict(list)
    for credit in Ledger.objects.filter(
        source="STARTUP_UPDATE", kind="EARN", idempotency_key__in=keys,
    ).only("reference_type", "reference_id", "created_at", "idempotency_key").order_by("created_at", "pk"):
        history[keys[credit.idempotency_key]].append(credit)
    return history


def _publication_status(orgs, companies, now, load_credits):
    """One result per organisation. Inspect only approval memos inside the pricing window."""
    cutoff = now - WINDOW
    month = reward_month_bounds(now)[0].date()
    states = {}
    # Only dates for older publications and the existence of this month's drafts.
    dates = MonthlyUpdateDraft.objects.filter(organization_id__in=orgs).filter(
        Q(published_at__isnull=False) | Q(month=month),
    ).values("pk", "organization_id", "first_published_at", "ready_at", "published_at").annotate(
        first=Min("revisions__approval__approved_at"),
    )
    for row in dates:
        org = row["organization_id"]
        if not row["published_at"]:
            if states.get(org, (None,))[0] != "timing":
                states[org] = ("pending", None)
        else:
            at = row["first"] or row["first_published_at"] or row["ready_at"]
            if not at or at > now:
                states[org] = ("timing", None)
            else:
                states.setdefault(org, ("expired", None))

    drafts = list(discount_candidates(orgs, cutoff, now).only(
        "organization_id", "month", "published_at", "first_published_at", "ready_at",
    ).order_by("first_approved_at", "published_at", "pk"))
    if not drafts:
        return states
    history = _original_credits(drafts, companies)
    receipts = defaultdict(list)
    for approval in MonthlyUpdateApproval.objects.filter(
        revision__draft_id__in=[d.pk for d in drafts],
    ).select_related("revision").only(
        "requires_shared_update", "audience_visibility", "content_hash",
        "revision__draft_id", "revision__audience", "revision__content_hash", "revision__structured_memo",
    ):
        receipts[approval.revision.draft_id].append(approval)
    credits = load_credits(drafts)
    for draft in drafts:
        org = draft.organization_id
        original = next((c for c in history[org, draft.month] if not (
            c.reference_type == "MONTHLY_UPDATE_DRAFT" and c.reference_id == str(draft.pk)
        )), None)
        anchor = publication_anchor(draft, draft.first_approved_at, original)
        earned, reason = discount_decision(
            draft, anchor, receipts[draft.pk], lambda d: credits.get(str(d.pk)),
        )
        previous, expiry = states.get(org, (None, None))
        if earned and cutoff < earned <= now:
            until = earned.astimezone(timezone.utc) + WINDOW
            if expiry is None or until > expiry:
                states[org] = (None, until)
        elif not expiry and previous not in UNCONFIRMED:
            if anchor <= cutoff or (earned and earned <= cutoff):
                reason = "expired"
            elif anchor > now:
                reason = "timing"
            states[org] = (reason, None)
    return states


def _member_row(name, owner, bindings, registration, publications):
    reasons, active, startups = [], [], []
    if not bindings:
        reasons.append(("identity" if owner is None else "no_binding", ""))
    for binding in bindings:
        org = binding.organization_id
        startup = binding.organization.name
        startups.append(startup)
        code = registration[org]
        if not binding.coworking_discount_eligible:
            code = "disabled"
        elif not binding.eligible_role:
            code = "role"
        if not code:
            code, expiry = publications.get(org, ("missing", None))
            if expiry:
                active.append(expiry)
                continue
        reasons.append((code, startup))
    status = "unknown" if any(code in UNCONFIRMED for code, _ in reasons) else "inactive"
    return {
        "name": name, "startups": startups, "status": "active" if active else status,
        "expires_at": max(active).isoformat() if active else None,
        "reasons": [] if active else [
            {"code": code, "message": f"{startup} — {REASONS[code]}" if len(bindings) > 1 else REASONS[code]}
            for code, startup in reasons
        ],
    }


def discount_rows(now, submitters, load_credits):
    members = _members(submitters)
    owners = {owner for _, owner in members if owner is not None}
    bindings = defaultdict(list)
    orgs = set()
    for binding in UserStartupBinding.objects.filter(user_id__in=owners).annotate(
        eligible_role=Exists(UserStartupBinding.objects.filter(pk=OuterRef("pk")).filter(discount_role())),
    ).select_related("organization").only(
        "user_id", "organization__name", "coworking_discount_eligible",
    ).order_by("organization__name", "pk"):
        bindings[binding.user_id].append(binding)
        orgs.add(binding.organization_id)
    companies = defaultdict(list)
    for company in VibeRaisingCompany.objects.filter(organization_id__in=orgs).only(
        "organization_id", "registered", "abn", "entity_type_code", "abr_verified_at",
    ):
        companies[company.organization_id].append(company)
    registration = {org: _registration(companies[org]) for org in orgs}
    verified = {
        b.organization_id for group in bindings.values() for b in group
        if b.coworking_discount_eligible and b.eligible_role and not registration[b.organization_id]
    }
    publications = _publication_status(verified, companies, now.astimezone(timezone.utc), load_credits)
    return [_member_row(name, owner, bindings[owner], registration, publications) for name, owner in members]
