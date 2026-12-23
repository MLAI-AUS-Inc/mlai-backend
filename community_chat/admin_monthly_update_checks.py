"""Admin-only Pulse report. Read immutable approvals, never draft audience or wallet balance."""
from collections import defaultdict
from hashlib import sha256

from django.db.models import CharField, Exists, OuterRef, Q, Subquery
from django.db.models.functions import Cast
from django.utils import timezone
from rest_framework.response import Response

from founder_tools.models import VibeRaisingCompany
from roo.models import Ledger
from startup_updates.benefits import approval_is_shared
from startup_updates.models import MonthlyUpdateApproval
from startup_updates.reward_guard import substantive_update
from startup_updates.reward_policy import MONTHLY_POINTS, STANDARD_POINTS
from startup_updates.rewards import MELBOURNE, reward_key, reward_month_bounds, reward_receipt
from vibe_raising.registration import company_is_verified
from vibe_raising.validators import normalize_abn

from .admin_access import AdminError, monthly_checks_enabled
from .admin_monthly_discounts import discount_rows
from .admin_views import MlaiAdminView


class AdminMonthlyUpdateChecksView(MlaiAdminView):
    def get(self, request):
        if not monthly_checks_enabled(request.user):
            raise AdminError()
        return Response(monthly_checks(timezone.now()))


def _name(user):
    if user is None:
        return "Former member"
    return user.full_name or "Unnamed member"


def _approvals(start, end):
    first = MonthlyUpdateApproval.objects.filter(
        revision__draft_id=OuterRef("revision__draft_id"),
    ).order_by("approved_at", "pk")
    # Keep private content out of the wire format. Only the narrative predicate
    # needs the immutable memo; no working copies, rendered text or evidence.
    return MonthlyUpdateApproval.objects.filter(
        approved_at__gte=start, approved_at__lt=end,
    ).annotate(first_id=Subquery(first.values("pk")[:1])).select_related(
        "actor", "revision__draft__organization",
    ).only(
        "actor__first_name", "actor__last_name",
        "approved_at", "content_hash", "audience_visibility", "requires_shared_update",
        "revision__audience", "revision__content_hash", "revision__structured_memo",
        "revision__draft__organization__name", "revision__draft__month",
        "revision__draft__first_published_at", "revision__draft__ready_at", "revision__draft__published_at",
    ).order_by("-approved_at", "-pk")


def _credits(drafts, month=None):
    """Batch the same reference, legacy key and reversal rules as rewards.update_ledger."""
    legacy = {reward_key(d): str(d.pk) for d in drafts}
    ids = set(legacy.values())
    # Include this month's other business credits for an earlier allowance check,
    # even if the credited draft has since been removed.
    match = Q(reference_type="MONTHLY_UPDATE_DRAFT", reference_id__in=ids) | Q(idempotency_key__in=legacy)
    if month:
        match |= Q(idempotency_key__startswith="monthly_update_reward:", idempotency_key__endswith=f":month:{month}")
    rows = Ledger.objects.filter(match, kind="EARN", source="STARTUP_UPDATE").annotate(reversed_credit=Exists(Ledger.objects.filter(
        user_id=OuterRef("user_id"), kind="ADJUST", reference_type="VOLUNTEER_CORRECTION",
        reference_id=Cast(OuterRef("pk"), CharField()), delta_microroo=-OuterRef("delta_microroo"),
    ))).order_by("created_at", "pk")
    fields = ["reference_type", "reference_id", "idempotency_key", "created_at"]
    if month:
        rows = rows.select_related("user")
        fields += ["user__first_name", "user__last_name", "delta_microroo", "delta", "points_delta"]
    rows = rows.only(*fields)
    credits, used = {}, {}
    for row in rows:
        key = row.idempotency_key or ""
        if row.reference_type == "MONTHLY_UPDATE_DRAFT" and row.reference_id in ids:
            credits.setdefault(row.reference_id, row)
        if key in legacy:
            credits.setdefault(legacy[key], row)
        if key.startswith("monthly_update_reward:organization:") and key.endswith(f":month:{month}"):
            parts = key.split(":")
            used.setdefault(("org", parts[2]), row.created_at)
            if ":business:" in key:
                used.setdefault(("business", key.split(":business:", 1)[1].split(":")[0]), row.created_at)
    return credits, used


def _reason(code, message):
    return {"code": code, "message": message}


def _no_receipt(approval, companies, used):
    revision = approval.revision
    draft = revision.draft
    at = draft.first_published_at or draft.ready_at or draft.published_at
    if not at or not draft.published_at or not approval.actor_id:
        return [_reason("missing_evidence", "No linked credit. The original approval date or account is missing.")]
    if draft.month != reward_month_bounds(at)[0].date():
        return [_reason("reporting_month", "The reporting month differs from the first publication month in Melbourne.")]
    audience = revision.audience
    if (approval.content_hash != revision.content_hash or audience not in {"community", "public", "private"}
            or approval.audience_visibility != ["just_me" if audience == "private" else audience]):
        return [_reason("receipt_mismatch", "The signed-off audience or content does not match the approved revision.")]
    if not substantive_update(revision.structured_memo):
        return [_reason("update_content", "The approved narrative needs five distinct qualifying words totalling "
                        "at least 20 characters. Links, placeholders and metrics do not count.")]
    prior = used.get(("org", str(draft.organization_id)))
    if prior and prior < at:
        return [_reason("monthly_limit", "This organisation already used its monthly credit before this submission. "
                        "A standard or subsequently reversed credit also uses the allowance.")]
    verified = [company for company in companies if company_is_verified(company)]
    reasons = []
    if not verified:
        reasons.append(_reason("registration_required", "No open business with a verified ABN is currently linked. "
                               "Check registration and ABN verification."))
    elif len(companies) == 1:
        abn = normalize_abn(verified[0].abn)
        fingerprint = sha256(f"pulse:abn:{abn}".encode("ascii")).hexdigest()
        prior = used.get(("business", fingerprint))
        if prior and prior < at:
            reasons.append(_reason("business_limit", "The currently linked ABN already used its monthly allowance "
                                   "before this approval, possibly under another organisation."))
    reasons.append(_reason("not_recorded", "No credit is linked. The original decision was not saved. "
                           "Check registration at approval and the monthly allowance."))
    return reasons


def _row(approval, credit, companies, used):
    draft, actor = approval.revision.draft, approval.actor
    receipt = reward_receipt(credit) if credit else None
    points = receipt["points"] if receipt else 0
    reasons = []
    recipient = _name(credit.user) if credit and credit.user else None
    status = "shortfall"
    if approval.pk != approval.first_id or (
        not approval.requires_shared_update and draft.first_published_at
        and draft.first_published_at < approval.approved_at
    ):
        detail = f" The original update has {points} points on record." if receipt else ""
        reasons.append(_reason("previously_approved", "This is an edit. Only first publication can earn points." + detail))
        points, recipient = 0, None
    elif not receipt:
        reasons = _no_receipt(approval, companies, used)
        if reasons[-1]["code"] in {"missing_evidence", "not_recorded"}:
            status = "unknown"
    elif receipt.get("reason") == "reversed":
        reasons.append(_reason("reversed", "The original credit was reversed. Its monthly allowance remains used."))
    elif points >= MONTHLY_POINTS:
        status = "full"
    elif points == STANDARD_POINTS and approval_is_shared(approval):
        reasons.append(_reason("verification_unconfirmed", "Shared at approval, but only standard points were credited. "
                               "Check ABN, business name, website and activities. The exact check was not saved."))
        if len(companies) == 1 and not (companies[0].domain or "").strip():
            reasons.append(_reason("website_missing", "There is currently no website on the business profile."))
    elif (points == STANDARD_POINTS and approval.revision.audience == "private"
          and approval.audience_visibility == ["just_me"] and approval.content_hash == approval.revision.content_hash):
        reasons.append(_reason("private", "Published to Just me. Full points require Community or Public sharing "
                               "at first approval. Changing visibility later does not add points."))
    else:
        status = "unknown"
        reasons.append(_reason("not_recorded", "The recorded credit does not match a known tier or disclosure."))
    if recipient and actor and credit.user_id != actor.pk:
        reasons.append(_reason("different_recipient", "The credit is linked to a different member, not the submitter."))
    elif credit and not recipient and points:
        status = "unknown"
        reasons.append(_reason("recipient_unknown", "The ledger does not identify the recipient account."))
    return {
        "approval_id": str(approval.pk),
        "submitter_name": _name(actor),
        "startup_name": draft.organization.name,
        "approved_at": approval.approved_at.isoformat(),
        "reporting_month": draft.month.strftime("%Y-%m"),
        "recipient_name": recipient,
        "points": points,
        "status": status,
        "reasons": reasons,
    }


def monthly_checks(now):
    start, end = reward_month_bounds(now)
    month = start.strftime("%Y-%m")
    approvals = list(_approvals(start, end))
    drafts = [approval.revision.draft for approval in approvals]
    submitters = {approval.actor_id for approval in approvals if approval.actor_id}
    discounts = discount_rows(now, submitters, lambda drafts: _credits(drafts)[0])
    response = {
        "discounts": discounts, "checked_at": now.isoformat(), "month_end": end.isoformat(),
        "submitter_count": len(submitters), "month": month, "timezone": MELBOURNE.key,
        "full_points": MONTHLY_POINTS, "standard_points": STANDARD_POINTS, "results": [],
    }
    if not drafts:
        return response
    credits, used = _credits(drafts, month)
    companies = defaultdict(list)
    for company in VibeRaisingCompany.objects.filter(
        organization_id__in={draft.organization_id for draft in drafts}, closed_at__isnull=True,
    ).only("organization_id", "registered", "abn", "entity_type_code", "abr_verified_at", "domain"):
        companies[company.organization_id].append(company)
    response["results"] = [
        _row(approval, credits.get(str(draft.pk)), companies[draft.organization_id], used)
        for approval, draft in zip(approvals, drafts)
    ]
    return response
