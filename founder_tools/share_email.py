"""Context for the Private-update share email. The email carries no update text."""
from django.conf import settings
from django.urls import reverse

from . import membership
from .models import VibeRaisingCompany
from .startup_invite_email import frontend_origin, logo_url


def backend_origin():
    return str(getattr(settings, "DEFAULT_BACKEND_URL", "") or "https://api.mlai.au").rstrip("/")


def startup_company(organization):
    return membership.shared_workspace(organization) or VibeRaisingCompany.objects.filter(
        organization=organization).order_by("created_at", "pk").first()


def update_label(draft):
    from community_chat.startups.presentation import update_payload

    value = update_payload(draft, published=True, community=True)
    return value.get("updateTitle") or f"{value.get('month', '')} {value.get('year', '')} update".strip()


def template_context(viewer, *, update_id=0, renewal=False):
    """Raise LookupError when the update is no longer Private and approved."""
    from community_chat.startups.publication import approved_private
    from . import update_viewers

    organization = viewer.organization
    company = startup_company(organization)
    startup_name = (company.name if company else "") or organization.name or "A startup"
    inviter = viewer.invited_by
    inviter_name = (getattr(inviter, "full_name", "") or getattr(inviter, "first_name", "") or "").strip() \
        if inviter else ""
    title = ""
    if update_id:
        draft = approved_private(organization_ids=[organization.pk]).filter(pk=update_id).first()
        if draft is None:
            raise LookupError("update_not_private")
        title = update_label(draft)
    token = update_viewers.make_link_token(viewer, update_id=update_id)
    open_url = backend_origin() + reverse("chat_startups_shared_open", kwargs={"token": token})
    stop_url = backend_origin() + reverse("chat_startups_shared_stop", kwargs={"token": token})
    reply_to = ""
    if inviter is not None and getattr(inviter, "email", "") and getattr(inviter, "email_verified_at", None):
        reply_to = inviter.email
    return {
        "startup_name": startup_name,
        "startup_logo": logo_url(company) if company else "",
        "inviter_name": inviter_name or f"The {startup_name} team",
        "update_title": title,
        "note": viewer.note,
        "open_url": open_url,
        "stop_url": stop_url,
        "renewal": bool(renewal),
        "member": viewer.kind == viewer.Kind.PERSON,
        "chat_url": frontend_origin(),
        "recipient_masked": update_viewers.mask_email(update_viewers.recipient(viewer)),
        "asset_base": str(getattr(settings, "CRM_EMAIL_ASSET_BASE_URL", "")
                          or "https://api.mlai.au/static/crm/email").rstrip("/"),
        "reply_to": reply_to,
    }
