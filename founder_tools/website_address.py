"""The public website a founder typed is separate from an organisation's claim.

Store only an HTTPS origin and optional path. Neither this value nor a successful
preflight grants authority. Every actual fetch must still resolve and pin each
hop independently.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import quote, unquote, urlsplit

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from content_factory.saved_values import mapping
from .profile_fields import PROFILE_KEY


@dataclass(frozen=True)
class Address:
    """A scoped public URL and its host-only claim candidate."""

    url: str
    host: str


def parse(value) -> Address:
    """Canonicalise once for preflight, creation and correction, preserving the path."""
    from content_factory.preview_domain_lists import FREE_MAIL_DOMAINS, UNCLAIMABLE_ROOTS
    from .mailbox_proof import public_host
    from .website_preflight import normalise

    text = value.strip() if isinstance(value, str) else ""
    host = public_host(text)
    invalid = ValidationError({"reason": "website_required", "field": "publicUrl",
                               "detail": "Enter a public website address or use Enter details."})
    blocked = {"instagram.com", "linkedin.com", "twitter.com", "x.com", "facebook.com", "tiktok.com",
               "youtube.com", "youtu.be", "threads.net", "bsky.app"}
    if (not host or normalise(host) != host or text.startswith("//")
            or any(host == item or host.endswith("." + item)
                   for item in blocked | FREE_MAIL_DOMAINS | UNCLAIMABLE_ROOTS)):
        raise invalid
    parsed = urlsplit(text if "://" in text else "https://" + text)
    if parsed.port not in {None, 80 if parsed.scheme == "http" else 443}:
        raise invalid
    # Reject path traversal and encoded separators, including doubly encoded
    # variants. A proxy, redirect and worker must all see the same project.
    path = parsed.path
    if ("//" in path or re.search(r"%(?![a-fA-F0-9]{2})|%(?:2f|5c|25|3f|23)", path, re.I)
            or any(part in {".", ".."} for part in unquote(path).split("/"))
            or any(ord(c) < 32 or ord(c) == 127 for c in unquote(path))):
        raise invalid
    authority = "www." + host if parsed.hostname.lower().startswith("www.") and not host.startswith("www.") else host
    url = "https://" + authority + quote(path if path != "/" else "", safe="/%-._~!$&'()*+,;=:@")
    if len(url) > 500:
        raise invalid
    return Address(url, host)


def submitted(data) -> Address | None:
    """Reject conflicting hosts even when the public URL includes a path."""
    value = data.get("publicUrl") if "publicUrl" in data else data.get("domain")
    if value in (None, "") and "publicUrl" not in data:
        return None
    address = parse(value)
    if "publicUrl" in data and data.get("domain") and parse(data["domain"]).host != address.host:
        raise ValidationError({"reason": "website_required", "detail": "The two website addresses do not match."})
    return address


def _details(organization, config=None):
    from content_factory.models import OrganizationContentConfig
    if config is not None:
        return mapping(mapping(config.pillar_strategy).get(PROFILE_KEY))
    return mapping(OrganizationContentConfig.objects.filter(organization=organization)
                   .values_list(f"pillar_strategy__{PROFILE_KEY}", flat=True).first())


def public_url(organization, config=None) -> str:
    """Return the saved public address, or the legacy website if it is public."""
    if organization is None:
        return ""
    saved = _details(organization, config)
    if "publicUrl" in saved:
        return saved["publicUrl"] or ""
    domain = organization.domain or ""
    return f"https://{domain}" if domain and not domain.endswith(".invalid") else ""


def website_revision(organization, config=None) -> int:
    """Return the current website revision, zero before the first address."""
    return _details(organization, config).get("websiteRevision", 0)


def site_scope(config):
    """Identify the saved public project for a local task receipt, without a lookup."""
    details = mapping(mapping(getattr(config, "pillar_strategy", None)).get(PROFILE_KEY))
    revision, url = details.get("websiteRevision"), details.get("publicUrl")
    if type(revision) is not int or revision <= 0 or not url:
        return None
    try:
        address = parse(url)
    except (ValidationError, ValueError):
        return None
    return {"websiteRevision": revision, "publicUrl": address.url, "domain": address.host}


def save_address(organization, address: Address | None, *, receipt=None):
    """Merge an address and optional create receipt under the organisation lock."""
    from content_factory.founder_journey_cohort import _locked_config
    config = _locked_config(organization, create=True)
    strategy = mapping(config.pillar_strategy)
    details = dict(mapping(strategy.get(PROFILE_KEY)))
    if address is not None and details.get("publicUrl") != address.url:
        details.update(publicUrl=address.url, websiteRevision=details.get("websiteRevision", 0) + 1)
    elif address is None and "publicUrl" not in details:
        details.update(publicUrl="", websiteRevision=0)
    if receipt:
        details["createReceipt"] = receipt
    config.pillar_strategy = {**strategy, PROFILE_KEY: details}
    config.save(update_fields=["pillar_strategy", "updated_at"])


def _provisional_only(organization, config, host):
    """Explicit allowlist. Unknown runs and linked or published work require assistance."""
    from django.db.models import Q
    from content_factory.models import ContentFactoryJob, WrittenArticle
    from content_factory.startup_first_profile import read_state
    from content_factory.website_models import WebsiteConnection
    from founder_articles.models import Article

    # A legacy result may already have scheduled logo, audience or topic
    # work. Such results were applied directly and cannot be safely detached.
    state = read_state(organization, config)
    if not state.get("intakeVersion") and any(state.get(key) for key in
            ("appliedAt", "appliedRunId", "topicBatchAttemptedAt", "topicBatchRunId")):
        return False
    # Legacy jobs carry billing and delivery history by domain alone. This
    # table is separate from the provisional startup_autofill runs below.
    if ContentFactoryJob.objects.filter(Q(domain__iexact=organization.domain) | Q(domain__iexact=host)).exists():
        return False
    if (organization.billing_user_id or organization.external_service_connections.exists()
            or organization.google_connections.exists()
            or (config and (config.github_repo or config.github_installation_id or config.website_connection_id))
            or WebsiteConnection.objects.filter(organization=organization).exists()
            or WrittenArticle.objects.filter(organization=organization).exists()
            or Article.objects.filter(organization=organization).exists()):
        return False
    for workflow, payload in organization.content_factory_runs.values_list("workflow", "run_request"):
        if (workflow != "startup_autofill" or mapping(payload).get("research_depth") != "first_profile"
                or mapping(payload).get("draft_mode") is not True):
            return False
    return True


def correct(company, address: Address, *, user) -> bool:
    """Change an unused address in place or store an unclaimed site beside a private draft.

    The caller holds the organisation lock, has checked the current revisions,
    and will save the company and start replacement research in this transaction.
    """
    from content_factory.models import OrganizationContentConfig
    from organizations.models import Organization
    from . import services
    from .models import VibeRaisingCompany

    org = company.organization
    config = OrganizationContentConfig.objects.select_for_update().filter(organization=org).first()
    if public_url(org, config) == address.url:
        return False
    target = Organization.objects.filter(domain=address.host).exclude(pk=org.pk).first()
    if target:
        raise services.CompanyDomainClaimedError(target)
    summary = services.summarize_organization_data(org)
    roster = mapping(mapping(getattr(config, "pillar_strategy", None)).get("startup_team"))
    drafts = org.monthly_update_drafts.all()
    attached_only = org.domain.endswith(".invalid") and drafts.exists()
    permitted = (
        services.organization_owner_user_id(org) == user.pk
        and not VibeRaisingCompany.objects.filter(organization=org).exclude(pk=company.pk).exists()
        and not roster.get("frozen")
        and not (drafts.exists() and (not attached_only or drafts.exclude(
            status="draft", published_at=None, first_published_at=None, published_revision=None, ready_at=None,
            run=None, audience_visibility=["just_me"]).exists()))
        and _provisional_only(org, config, address.host)
    )
    if not permitted:
        raise services.CompanyDomainChangeBlocked(company, org.domain, address.host, summary)
    if not attached_only and org.domain != address.host:
        # Never move an invitation, pending request or domain-based permission
        # to another host. Path-only edits preserve the existing claim.
        if (roster.get("invite") or any(row.get("state") == "pending" for row in roster.get("requests", []))
                or any(row.get("state") == "unconfirmed" for row in roster.get("members", []))
                or company.team_invitations.filter(accepted_at=None, revoked_at=None, expires_at__gt=timezone.now()).exists()):
            raise services.CompanyDomainChangeBlocked(company, org.domain, address.host, summary)
        old_domain = org.domain
        try:
            with transaction.atomic():
                org.domain = address.host
                org.save(update_fields=["domain"])
        except IntegrityError:
            target = services.claimed_organization(address.host)
            if target is None:
                raise
            raise services.CompanyDomainClaimedError(target) from None
        # apply_shared_startup_details adds the current host to the evidence
        # aliases. Retire only that exact old host when correcting a typo.
        from startup_updates.models import StartupProfile
        profile = StartupProfile.objects.select_for_update().filter(organization=org).first()
        if profile is not None and old_domain in (profile.domain_aliases or []):
            profile.domain_aliases = [item for item in profile.domain_aliases if item != old_domain]
            profile.save(update_fields=["domain_aliases", "updated_at"])
        company.domain = address.host
    save_address(org, address)
    return True
