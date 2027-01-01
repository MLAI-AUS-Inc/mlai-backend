"""Opt-in startup intake commands and account-scoped recovery.

One create receipt lives in each admitted company's private profile settings.
The cache is only a short in-flight hint. It never grants access or determines
the result of a committed command.
"""
from __future__ import annotations

from datetime import timedelta

from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from content_factory.founder_journey_cohort import CREATE_KEY_WINDOW_HOURS
from content_factory.saved_values import mapping, stamp
from . import idempotency, membership, one_field_start, website_address
from .models import VibeRaisingProfile
from .profile_fields import visible_companies

UNAVAILABLE = {"reason": "intake_unavailable", "detail": "Refresh My startup and try again."}
INVALID_KEY = {"reason": "invalid_idempotency_key", "detail": "Reload My startup and try again."}
NAME_REQUIRED = {"reason": "name_required", "field": "name", "detail": "Enter a name of up to 255 characters."}
CREATE_FIELDS = {"intakeVersion", "firstProfile", "createNew", "domain", "publicUrl", "name",
                 "shortDescription", "timezone", "useAnyway", "notDuplicate", "goal"}


def requested(data):
    """Never let an unsupported or incomplete intake command become a legacy save."""
    return any(key in data for key in ("intakeVersion", "publicUrl", "expectedWebsiteRevision",
                                       "expectedProfileRevision", "researchReview"))


def plain_edit(data):
    """A founder's own edit on Website details, typed beside the website review.

    It names that review's integer number so a save never lands on newer details.
    The intake's number is a string, so an intake command can't look like this.
    """
    return (type(data.get("expectedProfileRevision")) is int and bool(data.get("companyId"))
            and not any(key in data for key in ("intakeVersion", "createNew", "firstProfile", "confirmProfile", "domain",
                                                "publicUrl", "expectedWebsiteRevision", "researchReview")))


def validate_request(request):
    """Validate version, shape and scope before performing any work."""
    data = request.data
    if type(data.get("intakeVersion")) is not int or data["intakeVersion"] != 1:
        raise ValidationError(UNAVAILABLE)
    if not idempotency.valid_key(request.headers.get("Idempotency-Key")):
        raise ValidationError(INVALID_KEY)
    if data.get("createNew") is True:
        if (data.get("firstProfile") is not True or set(data) - CREATE_FIELDS
                or any(key in request.query_params for key in ("companyId", "company_id"))
                or any(type(data[key]) is not bool for key in ("useAnyway", "notDuplicate") if key in data)):
            raise ValidationError({"detail": "Add one startup without selecting an existing one."})
        return
    if (not data.get("companyId") or data.get("createNew") or data.get("firstProfile")
            or type(data.get("expectedWebsiteRevision")) is not int
            or not isinstance(data.get("expectedProfileRevision"), str) or not data["expectedProfileRevision"]):
        raise ValidationError({"reason": "stale_profile", "detail": "Reload the saved details before continuing."})


def prepare(data, *, creating):
    """Validate only supplied text, preserving explicit clearing and sparse saves."""
    body = dict(data)
    address = website_address.submitted(body)
    if address:
        body["domain"] = address.host
    if "name" in body or address is None or not creating:
        name = body.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 255:
            raise ValidationError(NAME_REQUIRED)
        body["name"] = name.strip()
    if ((creating and not address) or data.get("confirmProfile") and "shortDescription" in data):
        value = body.get("shortDescription")
        text = " ".join(value.split()) if isinstance(value, str) else ""
        if not one_field_start.DESCRIPTION_MIN <= len(text) <= one_field_start.DESCRIPTION_MAX:
            raise ValidationError({**one_field_start.DESCRIPTION_REQUIRED, "field": "shortDescription"})
        body["shortDescription"] = text
    return body, address


def receipt(request, company):
    """Private receipt. Never store request text, raw keys or a response snapshot."""
    return {"userId": request.user.pk, "companyId": str(company.pk),
            "key": one_field_start.create_key_sha256(request),
            "fingerprint": idempotency.request_sha256(request.data),
            "at": timezone.now().isoformat()}


def _receipt_for(profile, key_sha):
    from content_factory.models import OrganizationContentConfig

    path = "pillar_strategy__startup_profile_details__createReceipt"
    rows = OrganizationContentConfig.objects.filter(
        organization__founder_companies__profile=profile,
        **{path + "__key": key_sha, path + "__userId": profile.user_id},
    ).values_list(path, flat=True)
    return mapping(rows.first())


def lookup(profile, user, key_sha, *, data=None):
    """Recheck current visibility. A removed creator must never get a replay."""
    from .services import user_may_use_organization

    record = _receipt_for(profile, key_sha) if profile else {}
    if not record:
        return "unknown", None
    created = stamp(record.get("at"))
    if not created or created < timezone.now() - timedelta(hours=CREATE_KEY_WINDOW_HOURS):
        return "expired", None
    if data is not None and record.get("fingerprint") != idempotency.request_sha256(data):
        return "conflict", None
    company = visible_companies(membership.companies_for_user(user)).filter(
        profile=profile, pk=record["companyId"]).first()
    if not company or not user_may_use_organization(user, company.organization):
        return "unavailable", None
    return "created", company


def attempt_response(request):
    """Recover a lost response without submitting a write or disclosing a stale selection."""
    if not idempotency.valid_key(request.headers.get("Idempotency-Key")):
        raise ValidationError(INVALID_KEY)
    key_sha = one_field_start.create_key_sha256(request)
    profile = VibeRaisingProfile.objects.filter(user=request.user).first()
    state, company = lookup(profile, request.user, key_sha)
    if company:
        return Response({"status": "created", "companyId": str(company.pk)})
    if state == "unknown" and one_field_start.in_progress(request.user.pk, key_sha):
        state = "in_progress"
    return Response({"status": "unknown" if state == "unavailable" else state})


def replay(request, profile, key_sha, render):
    """Compare a frozen body before repeating a probe and again under the profile lock."""
    state, company = lookup(profile, request.user, key_sha, data=request.data)
    if company:
        return render(company, status_code=200)
    if state == "unknown":
        return None
    if state == "unavailable":
        return Response({"reason": "unavailable", "detail": "This startup is unavailable."}, status=403)
    return Response({"reason": "attempt_expired" if state == "expired" else "idempotency_conflict",
                     "detail": "Check your saved startups before trying again."}, status=409)
