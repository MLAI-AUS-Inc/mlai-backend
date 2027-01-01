"""The opt-in Add startup contract. The shipped v3 journey remains unchanged."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.response import Response

from . import startup_first_profile as first
from . import startup_onboarding
from .models import OrganizationContentConfig

OPTIONAL = {"targetAudience", "problemSolved", "companyContext", "seedKeywords", "competitors"}
REVIEW_FIELDS = OPTIONAL | {"name", "shortDescription"}
# Everything a founder can type on Website details. The address is beside it.
DETAIL_FIELDS = REVIEW_FIELDS | {
    "abn", "acn", "registered", "location", "companyLinkedInUrl", "brandName", "notes", "stage",
    "organizationKind", "hasRevenue", "founderNames", "founderProfiles", "defaultTimezone"}
EDIT_FIELDS = {"intakeVersion", "companyId", "name", "createNew",
               "expectedProfileRevision", "expectedWebsiteRevision"}


def capabilities():
    """Negotiate a compatible creation contract separately from dispatch."""
    if not (getattr(settings, "MY_STARTUP_INTAKE_ENABLED", False)
            and first.one_field_start_enabled() and startup_onboarding.enabled()):
        return None
    return {"version": 1, "review": True,
            "lookup": bool(getattr(settings, "MY_STARTUP_INTAKE_LOOKUP_ENABLED", False))}


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _fields(company, config):
    org = company.organization
    profile = getattr(org, "startup_profile", None)
    return {
        "name": company.name, "shortDescription": getattr(profile, "short_description", "") or "",
        "targetAudience": getattr(profile, "target_audience", "") or "",
        "problemSolved": getattr(profile, "problem_solved", "") or "",
        "companyContext": getattr(config, "company_context", "") or "",
        "seedKeywords": list(org.seed_keywords or []), "competitors": list(org.competitors or []),
        "abn": company.abn or "",
    }


def _snapshot(company, config):
    from founder_tools.website_address import public_url, website_revision
    state = first.read_state(company.organization, config)
    fields = _fields(company, config)
    revision = website_revision(company.organization, config=config)
    # Derive from persisted values, including edits from Settings or an older
    # client. Progress and suggestions alone must not invalidate a typed draft.
    token = _digest([str(company.pk), revision, fields, state.get("confirmedAt"), state.get("saveVersion")])
    return {
        "companyId": str(company.pk), "profileRevision": token, "websiteRevision": revision,
        "publicUrl": public_url(company.organization, config=config), "fields": fields,
        "confirmed": bool(state.get("confirmedAt")),
    }


def _error(code, detail, status=409):
    return Response({"code": code, "reason": code, "detail": detail}, status=status)


def _owner(user, company):
    from founder_tools.services import organization_owner_user_id
    return bool(company.organization_id and not company.closed_at and
                organization_owner_user_id(company.organization) == user.pk)


def _confirmation(user, company, config, row):
    from .founder_journey import _connection
    owner = _owner(user, company)
    exempt = not row["confirmed"] and (not owner or not startup_onboarding.is_unconfirmed(
        company.organization, config=config, connection=_connection(company.organization),
        one_liner=row["fields"]["shortDescription"]))
    return owner, exempt


def _response(request, payload):
    """Only reuse a validator for this person, company and exact wire representation."""
    tag = '"' + _digest([request.user.pk, payload]) + '"'
    response = Response(status=304) if request.headers.get("If-None-Match") == tag else Response(payload)
    response["ETag"] = tag
    response["Cache-Control"] = "private, no-store"
    return response


def review_response(request, company):
    """Return current facts and separate uncommitted suggestions. Never dispatch from GET."""
    from founder_tools.profile_fields import is_research_workspace
    if (request.query_params.get("review") != "1" or company is None or not company.organization_id
            or company.closed_at or is_research_workspace(company)):
        return _error("not_found", "This review is unavailable.", 404)
    org = company.organization
    config = OrganizationContentConfig.objects.filter(organization=org).first()
    state = first.read_state(org, config)
    if not capabilities() and not state.get("intakeVersion"):
        return _error("not_enabled", "This review is unavailable.", 404)
    row = _snapshot(company, config)
    current = state.get("intakeCompanyId") == str(company.pk) and (
        row["websiteRevision"] == state.get("websiteRevision") and row["publicUrl"] == state.get("publicUrl"))
    lookup = state.get("lookup", {}) if current else {}
    values = row["fields"]
    origins = {key: "founder" for key, value in values.items() if value}
    if state.get("derivedName") and values["name"] == state["derivedName"]:
        origins["name"] = "suggested"
    if state.get("seedKeywordsSource") == "fallback":
        origins["seedKeywords"] = "suggested"
    for key, accepted in state.get("acceptedOrigins", {}).items():
        if key in values and accepted["digest"] == _digest(values[key]):
            origins[key] = accepted["origin"]
    review = lookup.get("review", {})
    omitted = set(state.get("reviewedFields", []))
    proposals = {key: value for key, value in review.get("suggestions", {}).items() if key not in omitted}
    origins.update({key: review["origins"][key] for key in proposals})
    owner, exempt = _confirmation(request.user, company, config, row)
    can_confirm = owner and bool(capabilities())
    status = lookup.get("state", "not_applicable" if not row["publicUrl"] else "blocked")
    retry_at = parse_datetime(lookup["retryAt"]) if lookup.get("retryAt") else None
    payload = {
        **row, "version": 1, "canConfirm": can_confirm, "exempt": exempt, "lookupId": lookup.get("id"),
        "state": status, "reason": lookup.get("reason") or ("legacy" if not current and row["publicUrl"] else None),
        "retryAfterSeconds": max(0, int((retry_at - timezone.now()).total_seconds())) if retry_at else None,
        "pollAfterSeconds": 4 if status in ("pending", "running") else None,
        "researchReview": {"suggestions": proposals, "origins": origins, "sources": review.get("sources", [])},
    }
    if request.query_params.get("summary") == "1":
        payload.pop("researchReview")
        payload.pop("fields")
        payload["hasSuggestions"] = bool(proposals)
    return _response(request, payload)


def lookup_available(*, research=False):
    """The intake pause switch wins for enrolled Add workspaces."""
    intake = capabilities()
    if intake or not research:
        return bool(intake and intake["lookup"])
    from .website_research import enabled
    return enabled()


def begin(company, *, user, created=False, research=False, refresh=False):
    """Record a committed address change in the same transaction as its profile."""
    from . import startup_intake_lookup as jobs
    from founder_tools.website_address import public_url, website_revision
    org = company.organization
    config = first._locked_config(org)
    state = first.read_state(org, config) or first._empty_state()
    url = public_url(org, config=config)
    revision = website_revision(org, config=config)
    same_site = (state.get("intakeCompanyId") == str(company.pk) and state.get("publicUrl") == url
                 and state.get("websiteRevision") == revision)
    if same_site and not refresh:
        return
    if not same_site:
        prior = state.get("publicUrl")
        if prior:
            state["previousSite"] = prior
            from .website_review import LISTS, fingerprint
            held = (set(state.get("requiresConfirmation", [])) | set(state.get("acceptedOrigins", {}))
                    | set(state.get("derivedFields", [])))
            fields = _fields(company, config)
            held_items = state.setdefault("heldItems", {})
            for field in held & LISTS:
                existing = set(held_items.get(field, [])) | set(state.get("derivedItems", {}).get(field, []))
                held_items[field] = sorted(existing) or [fingerprint(item) for item in fields[field]]
            state["requiresConfirmation"] = sorted(held)
        # An explicit dismissal belongs to the startup, even when the next
        # website supplies the same competitor again.
        for key in ("acceptedOrigins", "derivedFields", "derivedItems", "topicBatchRunId"):
            state.pop(key, None)
    # Keep confirmed founder values, receipts, authority and existing grants.
    # Nothing derived from the superseded address is installed on the profile.
    for key in ("homepageMeta", "siteProfile", "appliedRunId", "appliedAt", "runId", "startedAt",
                "fallbackValues", "retryCount", "reviewedFields"):
        state.pop(key, None)
    eligible = url and lookup_available(research=research) and _owner(user, company)
    lookup = {"state": "not_applicable"}
    if eligible:
        lookup = {"id": uuid.uuid4().hex, "state": "pending", "attempt": 0, "userId": user.pk,
                  "requestedAt": timezone.now().isoformat()}
        if research:
            lookup["researchVersion"] = 1
        if state.get("excludedCompetitors"):
            lookup["excludedAtStart"] = state["excludedCompetitors"]
    elif url:
        lookup = {"state": "blocked", "reason": "disabled"}
    state.update(intakeVersion=1, intakeCompanyId=str(company.pk), websiteRevision=revision,
                 publicUrl=url, lookup=lookup)
    if created:
        state["intakeCreated"] = True
    first._write_state(config, state)
    if eligible:
        transaction.on_commit(lambda: jobs.wake(company.pk, lookup["id"]), robust=True)


def _details_only(data):
    """A founder's own edits, without a confirmation, a decision or a new address."""
    return not {"confirmProfile", "researchReview", "domain", "publicUrl"} & set(data)


def _receipt(request, company):
    key = str(request.headers.get("Idempotency-Key", "")).strip()
    if not key or len(key) > 200:
        return None
    return {"key": _digest([request.user.pk, str(company.pk), key]), "body": _digest(request.data)}


def _decisions(data, state):
    review = data.get("researchReview", {})
    if not isinstance(review, dict) or set(review) - {"lookupId", "acceptedFields", "dismissedFields"}:
        return _error("invalid_review", "Choose the details you want to keep.", 400)
    accepted, dismissed = review.get("acceptedFields", []), review.get("dismissedFields", [])
    if not all(isinstance(items, list) and len(items) <= len(REVIEW_FIELDS)
               and all(isinstance(k, str) and k in REVIEW_FIELDS for k in items) for items in (accepted, dismissed)):
        return _error("invalid_review", "Choose the details you want to keep.", 400)
    if set(accepted) & set(dismissed) or len(set(accepted + dismissed)) != len(accepted + dismissed):
        return _error("invalid_review", "A suggestion can only be decided once.", 400)
    lookup = state.get("lookup", {})
    if review and review.get("lookupId") != lookup.get("id"):
        return _error("stale_website", "The website changed. Reload your details.")
    suggestions = lookup.get("review", {}).get("suggestions", {})
    if (any(key not in suggestions or key in state.get("reviewedFields", []) for key in accepted + dismissed)
            or any(key not in data for key in accepted)):
        return _error("invalid_review", "Reload the suggestions and choose again.", 400)
    return None


def check_save(request, company):
    """Called under the existing company lock, before mutation. A replay is scope checked too."""
    from founder_tools.serializers import FounderCompanySerializer
    data = request.data
    details = _details_only(data)
    # Everyone with access to a shared startup may edit its details, as in
    # every released app. Only its owner confirms them or moves the website.
    if not details and not _owner(request.user, company):
        return _error("owner_required", "Only the startup owner can confirm these details.", 403)
    config = first._locked_config(company.organization)
    company.refresh_from_db()
    state = first.read_state(company.organization, config)
    receipt = _receipt(request, company)
    if receipt is None:
        return _error("key_required", "Use a save key for this change.", 400)
    for item in state.get("saveReceipts", []):
        if item["key"] == receipt["key"] and parse_datetime(item["at"]) >= timezone.now() - timedelta(days=1):
            if item["body"] != receipt["body"]:
                return _error("idempotency_conflict", "This save key has already been used.")
            return Response(FounderCompanySerializer(company).data, status=200)
    if not capabilities():
        return _error("not_enabled", "Reload your details before saving.")
    row = _snapshot(company, config)
    if type(data.get("expectedWebsiteRevision")) is not int or data["expectedWebsiteRevision"] != row["websiteRevision"]:
        return _error("stale_website", "The website changed. Reload your details.")
    if data.get("expectedProfileRevision") != row["profileRevision"]:
        return _error("stale_profile", "Your details have changed. Review them before saving.")
    # A correction and an acceptance refer to different website revisions.
    # Restrict this surface to the fields on each screen, including on replay
    # after an older client has changed the profile in Settings. Website
    # details is one form with one button: it may move the website and carry
    # the founder's own edits in the same save.
    confirm = data.get("confirmProfile") is True
    if confirm:
        allowed = REVIEW_FIELDS | {"abn", "researchReview", "confirmProfile"}
    elif details:
        allowed = DETAIL_FIELDS
    else:
        allowed = DETAIL_FIELDS | {"domain", "publicUrl"}
    if (set(data) - EDIT_FIELDS - allowed or data.get("createNew", False) is not False
            or (not confirm and not details and not data.get("publicUrl"))):
        return _error("invalid_review", "Save the website and profile changes separately.", 400)
    if confirm:
        for field, count, width in (("seedKeywords", 24, 120), ("competitors", 16, 160)):
            items = data.get(field, [])
            if (not isinstance(items, list) or len(items) > count
                    or any(not isinstance(s, str) or not 1 <= len(s.strip()) <= width for s in items)):
                return _error("invalid_review", f"Use up to {count} entries of {width} characters each.", 400)
        line = data.get("shortDescription", row["fields"]["shortDescription"])
        if not isinstance(line, str) or not 3 <= len(" ".join(line.split())) <= 280:
            return _error("description_required", "Describe your startup in 3 to 280 characters.", 400)
    return _decisions(data, state)


def saved(request, company):
    """Remember the independent save receipt and provenance, never trust a client source label."""
    data = request.data
    receipt = _receipt(request, company)
    review = data.get("researchReview") or {}
    touched = REVIEW_FIELDS.intersection(data)
    now = timezone.now()

    def update(state):
        receipts = [row for row in state.get("saveReceipts", []) if parse_datetime(row["at"]) >= now - timedelta(days=1)]
        state["saveReceipts"] = [*receipts[-31:], {**receipt, "at": now.isoformat()}]
        # Saved values already move both profile numbers. Counting a location or
        # a logo line here would put an approved review out of date for nothing.
        if not _details_only(data):
            state["saveVersion"] = int(state.get("saveVersion", 0)) + 1
        choices = state.get("lookup", {}).get("review", {})
        accepted = state.setdefault("acceptedOrigins", {})
        for field in touched:
            accepted.pop(field, None)
            if (field in review.get("acceptedFields", []) and
                    choices.get("suggestions", {}).get(field) == data[field]):
                accepted[field] = {"digest": _digest(data[field]), "origin": choices["origins"][field]}
        if "seedKeywords" in touched:
            state["seedKeywordsSource"] = "suggestion" if "seedKeywords" in accepted else "founder"
        if data.get("confirmProfile") or review:
            state["reviewedFields"] = sorted(set(state.get("reviewedFields", [])) | touched |
                                             set(review.get("dismissedFields", [])))
        return state
    first._update_state(company.organization, update)
