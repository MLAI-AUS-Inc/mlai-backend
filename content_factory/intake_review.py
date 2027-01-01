"""Negotiated website review v1 over the existing Add startup lookup.

There is one website identity, one dispatch and one place to store decisions.
The older Add review retains its own string validator and confirmation receipt.
"""
from __future__ import annotations

import hashlib
import json

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from founder_tools import membership, website_address
from founder_tools.profile_fields import is_research_workspace
from founder_tools.services import (
    CompanyDomainChangeBlocked, apply_shared_startup_details, user_may_use_organization,
)

from . import startup_first_profile as first, startup_intake as intake, startup_onboarding
from . import website_review as evidence
from .models import OrganizationContentConfig
from .saved_values import mapping, stamp

PHASES = {"pending": "queued", "running": "running", "complete": "ready", "partial": "partial",
          "blocked": "blocked", "failed": "failed", "cancelled": "cancelled", "not_applicable": "skipped"}
REASONS = {"insufficient_points": "balance_required", "access_changed": "permission_denied",
           "disabled": "unavailable", "rate_limited": "rate_limited", "empty_result": "no_result",
           "limited_evidence": "partial_result", "timeout": "timeout"}
ACTIVE = ("queued", "running")
READY = ("ready", "partial")


class Conflict(APIException):
    status_code = 409

    def __init__(self, reason="stale_save", detail="This startup changed. Reload the details and compare your changes."):
        super().__init__({"code": reason, "reason": reason, "detail": detail})


def enabled():
    """Expose the detail screen independently of the Add startup creation capability."""
    return first.one_field_start_enabled() and getattr(settings, "MY_STARTUP_WEBSITE_RESEARCH_ENABLED", False)


def capture(review, result, state, market):
    """Keep only bounded evidence. Legacy results remain usable as unverified suggestions."""
    rich = result.get("researchReview")
    if not rich:
        return
    site = website_address.parse(state["publicUrl"])
    sources, suggestions = evidence.project(rich, site.host, state.get("excludedCompetitors", ()),
                                             address=site.url, market=market)
    if not suggestions:
        return
    review["evidence"] = {"sources": sources, "suggestions": suggestions}
    # The older client decides whole fields. Do not attach evidence or replace
    # a legacy field where the worker already supplied its own representation.
    extra = {}
    for item in suggestions:
        field, value = item["field"], item["value"]
        if field in evidence.LISTS:
            extra.setdefault(field, []).append(value)
        else:
            extra.setdefault(field, value)
    for field, value in extra.items():
        if field in review["suggestions"]:
            continue
        if field in evidence.LISTS:
            bound, width = (24, 120) if field == "seedKeywords" else (16, 160)
            value = [text for text in value if len(text) <= width][:bound]
        if value:
            review["suggestions"][field] = value
            review["origins"][field] = "suggested"


def _items(review, domain, omitted, excluded):
    rich = mapping(review.get("evidence"))
    suggestions = [item for item in rich.get("suggestions", []) if item["field"] not in omitted]
    fields = {item["field"] for item in suggestions} | omitted
    ids = {item["id"] for item in suggestions}
    legacy = []
    for field, value in mapping(review.get("suggestions")).items():
        if field in fields:
            continue
        for i, text in enumerate(value if isinstance(value, list) else [value]):
            key = f"intake.{field}.{i}"
            if key not in ids:
                legacy.append({"id": key, "field": field, "value": text, "origin": "inferred"})
    # Never infer crawl times, metrics, quotes or source links from Add's
    # field-only suggestions. The original sources remain in its full review.
    _, rows = evidence.project({"schemaVersion": 1, "suggestions": legacy}, domain, excluded)
    return (suggestions + rows)[:48]


def _revision(company, row, state):
    # Use an independent JSON-safe integer with a monotonic save generation.
    # Settings and older clients can also edit fields outside this endpoint.
    values = [str(company.pk), row["fields"], row["websiteRevision"], row["publicUrl"], state.get("confirmedAt")]
    digest = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).digest()
    return state.get("saveVersion", 0) * (1 << 32) + int.from_bytes(digest[:4], "big")


def approved_review(company, config, state):
    """Project the Add startup review into the writer's contract without enrolling a second lookup."""
    row = intake._snapshot(company, config)
    job = mapping(state.get("lookup"))
    current = (state.get("intakeCompanyId") == str(company.pk) and state.get("publicUrl") == row["publicUrl"]
               and state.get("websiteRevision") == row["websiteRevision"])
    accepted = mapping(job.get("choices")).get("acceptedProfileRevision") if current else None
    revision = _revision(company, row, state)
    held = state.get("requiresConfirmation", [])
    affirmed = {"name", "shortDescription"} if row["confirmed"] else set()
    return {
        "_intake": True, "_stale": state.get("intakeVersion") == 1 and not current,
        "companyId": str(company.pk),
        "domain": company.organization.domain if row["publicUrl"] else "", "publicUrl": row["publicUrl"],
        "siteRevision": row["websiteRevision"], "profileRevision": revision, "acceptedProfileRevision": accepted,
        "review": "saved" if accepted == revision else "none", "phase": PHASES.get(job.get("state"), "skipped"),
        "requiresConfirmation": held, "heldItems": state.get("heldItems", {}),
        "affirmed": sorted(affirmed - set(held)), "excludedCompetitors": state.get("excludedCompetitors", []),
        **mapping(job.get("ideaRequest")),
    }


def _projection(user, company, config, state, *, compact=False):
    row = intake._snapshot(company, config)
    owner, exempt = intake._confirmation(user, company, config, row)
    try:
        address = website_address.parse(row["publicUrl"]) if row["publicUrl"] else None
    except (ValidationError, ValueError):
        address = None
    domain = address.host if address else ""
    url = address.url if address else ""
    current = (state.get("intakeCompanyId") == str(company.pk) and state.get("publicUrl") == url
               and state.get("websiteRevision") == row["websiteRevision"])
    job = mapping(state.get("lookup")) if current and address else {}
    review = mapping(job.get("review"))
    phase = PHASES.get(job.get("state"), "blocked" if address else "skipped")
    choices = mapping(job.get("choices"))
    accepted = choices.get("acceptedProfileRevision")
    revision = _revision(company, row, state)
    omitted = set(state.get("reviewedFields", [])) - set(choices.get("decidedFields", []))
    items = _items(review, domain, omitted, job.get("excludedAtStart", []))
    pending = {item["id"] for item in items} - {choice["id"] for choice in choices.get("decisions", [])}
    status = "pending" if items else "none"
    if accepted is not None:
        status = "saved" if revision == accepted else "outdated"
    actions = ["leave"]
    if owner:
        actions.append("correct_address")
        can_review = phase in READY and (items or choices)
        # A replacement site can fail to return any evidence. Allow the
        # founder to review the held fields against this saved address.
        can_reconfirm = (phase not in ACTIVE and job.get("id") and state.get("requiresConfirmation"))
        if status != "outdated" and (row["confirmed"] or exempt) and (can_review or can_reconfirm):
            actions.append("save")
        now = timezone.now()
        if (address and phase not in ACTIVE and intake.lookup_available(research=True)
                and (stamp(job.get("retryAt")) or now) <= now):
            actions.append("retry" if phase in ("failed", "blocked", "cancelled") else "refresh")
    from . import website_research
    batch = None
    approval = approved_review(company, config, state)
    awaiting_batch = stamp((approval.get("ideaIntent") or {}).get("until"))
    if owner and status == "saved":
        batch = website_research._topic_batch(company.organization, config, state, approval)
        if not batch and website_research._can_request(company, user, config, approval):
            actions.append("find_ideas")
    reason = job.get("reason") or ("disabled" if address and not job else None)
    result = {
        "schemaVersion": 1, "companyId": str(company.pk), "publicUrl": url, "domain": domain,
        "siteRevision": row["websiteRevision"], "profileRevision": revision, "acceptedProfileRevision": accepted,
        "lookupId": job.get("id"), "runId": state.get("runId") if current and job else None,
        "reviewVersion": choices.get("version", 0), "phase": phase, "review": status,
        "reason": REASONS.get(reason, "failed") if reason else None,
        "checkedAt": state.get("appliedAt") if current and job else None,
        "retryAt": job.get("retryAt"), "pollAfterMs": 5000 if phase in ACTIVE or (
            owner and not batch and awaiting_batch and awaiting_batch > timezone.now()) else None,
        "allowedActions": actions, "costPoints": 0, "confirmed": row["confirmed"],
        "exempt": exempt, "canConfirm": owner and startup_onboarding.enabled(),
        "hasSuggestions": bool(pending), "topicBatchRunId": batch,
    }
    if not compact:
        result.update(
            savedValues={k: v for k, v in row["fields"].items() if k in evidence.LIMITS},
            sources=mapping(review.get("evidence")).get("sources", []), suggestions=items,
            decisions=choices.get("decisions", []), excludedCompetitors=state.get("excludedCompetitors", []),
            touchedFields=state.get("reviewedFields", []), previousSite=state.get("previousSite", ""),
            requiresConfirmation=state.get("requiresConfirmation", []),
        )
        if approval["_stale"]:
            result["approvedValues"] = {k: [] if k in evidence.LISTS else "" for k in result["savedValues"]}
        else:
            result["approvedValues"] = website_research.approved_values(approval, result["savedValues"])
    return result


def _check_company(company):
    if (not enabled() or company is None or not company.organization_id or company.closed_at
            or is_research_workspace(company)):
        raise NotFound("This website review is unavailable.")


def read(request, company):
    """A passive summary or the authenticated, editable review. Never initiate a lookup."""
    _check_company(company)
    config = OrganizationContentConfig.objects.filter(organization_id=company.organization_id).first()
    state = first.read_state(company.organization, config)
    compact = request.query_params.get("summary") == "1"
    if state.get("websiteResearch"):
        from . import website_research
        response = website_research.read(company, request.user)
        if response.status_code != 200:
            return response
        payload = response.data
        row = intake._snapshot(company, config)
        owner, exempt = intake._confirmation(request.user, company, config, row)
        payload.update(confirmed=row["confirmed"], exempt=exempt, canConfirm=owner and startup_onboarding.enabled(),
                       hasSuggestions=bool(payload["suggestions"]))
        if compact:
            for key in ("sources", "suggestions", "decisions", "savedValues", "approvedValues", "excludedCompetitors", "touchedFields"):
                payload.pop(key, None)
    else:
        payload = _projection(request.user, company, config, state, compact=compact)
    return intake._response(request, payload)


def _lock(request, company):
    data = request.data
    if type(data.get("researchVersion")) is not int or data["researchVersion"] != 1 or "intakeVersion" in data:
        raise ValidationError("Choose a supported website review.")
    _check_company(company)
    if str(company.pk) != data.get("companyId"):
        raise ValidationError("Include the selected startup in the save request.")
    company = membership.lock_company_edit(request.user, company)
    _check_company(company)
    if not user_may_use_organization(request.user, company.organization):
        raise NotFound("Startup not found.")
    if not intake._owner(request.user, company):
        raise PermissionDenied("Only the startup owner can change this review.")
    config = first._locked_config(company.organization)
    state = first.read_state(company.organization, config)
    return company, config, state, _projection(request.user, company, config, state)


def _check_version(expected, supplied, reason="stale_save"):
    if type(supplied) is not int or expected != supplied:
        raise Conflict(reason)


def check_edit(company, data):
    """Compare a plain profile edit with the number `read` shows for this startup now.

    The caller holds the company lock. A startup that never had a review has a
    number too, derived from its saved details.
    """
    if "expectedProfileRevision" not in data or not enabled() or not company.organization_id:
        return
    config = first._locked_config(company.organization)
    company.refresh_from_db()
    state = first.read_state(company.organization, config)
    if state.get("websiteResearch"):
        from . import website_research
        website_research.check_edit(company, data)
        return
    _check_version(_revision(company, intake._snapshot(company, config), state), data["expectedProfileRevision"])


def _receipt(request, state, operation):
    if not evidence.valid_id(operation):
        raise ValidationError("Use a unique operation identifier.")
    key = evidence.fingerprint([request.user.pk, request.data["companyId"], operation])
    digest = evidence.fingerprint(request.data)
    receipts = state.get("researchReceipts", [])
    for receipt in receipts:
        if receipt["key"] == key:
            if receipt["digest"] != digest:
                raise Conflict("idempotency_conflict")
            return None
    return [*receipts[-31:], {"key": key, "digest": digest}]


def _decide(request, company, config, state, view):
    data = request.data
    body = data.get("researchReview")
    if (set(data) - {"researchVersion", "companyId", "name", "researchReview"} or not isinstance(body, dict)
            or set(body) - {"operationId", "lookupId", "expectedProfileRevision", "siteRevision", "reviewVersion",
                            "decisions", "additions", "remove", "reconfirmPrevious"}):
        raise ValidationError("Choose only the details to save.")
    _check_version(view["siteRevision"], body.get("siteRevision"), "site_changed")
    receipts = _receipt(request, state, body.get("operationId"))
    if receipts is None:
        return
    if not view["lookupId"] or body.get("lookupId") != view["lookupId"] or "save" not in view["allowedActions"]:
        raise Conflict("site_changed")
    _check_version(view["reviewVersion"], body.get("reviewVersion"))
    _check_version(view["profileRevision"], body.get("expectedProfileRevision"))
    try:
        patch, choices, excluded = evidence.merge(view, view["savedValues"], body)
    except ValueError as exc:
        raise ValidationError({"researchReview": str(exc)}) from exc
    if "shortDescription" in patch and len(patch["shortDescription"]) < 3:
        raise ValidationError({"shortDescription": "Describe your startup in 3 to 280 characters."})
    changed = {key: value for key, value in patch.items() if view["savedValues"][key] != value}
    if (not changed and view["review"] == "saved" and view["decisions"] == choices
            and view["excludedCompetitors"] == excluded
            and not (view["requiresConfirmation"] and body.get("reconfirmPrevious") is True)):
        state["researchReceipts"] = receipts
        first._write_state(config, state)
        return
    if "name" in changed:
        company.name = patch["name"]
        company.save(update_fields=["name", "updated_at"])
    if changed:
        apply_shared_startup_details(user=request.user, company=company, data=changed, bind=False)
    config.refresh_from_db()
    company.refresh_from_db()
    state = first.read_state(company.organization, config)
    state["saveVersion"] = state.get("saveVersion", 0) + 1
    decisions = {decision["id"]: decision["action"] for decision in choices}
    decided = {item["field"] for item in view["suggestions"] if item["id"] in decisions}
    accepted = {item["field"] for item in view["suggestions"] if decisions.get(item["id"]) == "accept"}
    state["reviewedFields"] = sorted(set(state.get("reviewedFields", [])) | decided | set(patch))
    state.update(researchReceipts=receipts, excludedCompetitors=excluded)
    saved = intake._snapshot(company, config)
    from .website_research import _sync_list_origins
    # Keep manual list entries usable after an address change. A new phrase
    # never re-approves a suggestion that came from the previous website.
    selected = [item for item in view["suggestions"] if decisions.get(item["id"]) == "accept"]
    held = set(state.get("requiresConfirmation", []))
    confirmed = held.copy() if body.get("reconfirmPrevious") is True else set()
    _sync_list_origins(state, saved["fields"], selected, confirmed)
    held.difference_update(confirmed | (patch.keys() - evidence.LISTS))
    for field, pending in state.get("heldItems", {}).items():
        approved = {evidence.fingerprint(item["value"]) for item in selected if item["field"] == field}
        retained = {evidence.fingerprint(value) for value in saved["fields"][field]}
        remaining = [] if field in confirmed else sorted((set(pending) & retained) - approved)
        state["heldItems"][field] = remaining
        if not remaining:
            held.discard(field)
    state["requiresConfirmation"] = sorted(held)
    state["lookup"].pop("ideaRequest", None)
    origins = state.setdefault("acceptedOrigins", {})
    for field in set(patch) | confirmed:
        origins.pop(field, None)
        if field in accepted or (field in confirmed and field not in patch):
            origins[field] = {"digest": intake._digest(saved["fields"][field]), "origin": "suggested"}
    if "seedKeywords" in patch:
        state["seedKeywordsSource"] = "suggestion" if "seedKeywords" in accepted else "founder"
    state["lookup"]["choices"] = {
        "version": view["reviewVersion"] + 1, "decisions": choices, "decidedFields": sorted(decided),
        "acceptedProfileRevision": _revision(company, saved, state),
    }
    first._write_state(config, state)


def _edit(request, company, view):
    from founder_tools.serializers import FounderCompanyUpsertSerializer
    from founder_tools.views import attempt_company_verification, set_unverified_company_abn

    data = request.data
    keys = {"companyId", "researchVersion", "name", "expectedProfileRevision"}
    _check_version(view["profileRevision"], data.get("expectedProfileRevision"))
    if data.get("confirmProfile") is True:
        if not view["canConfirm"] or set(data) - keys - {"shortDescription", "abn", "confirmProfile"}:
            raise ValidationError("Save your startup basics separately.")
        serializer = FounderCompanyUpsertSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        line = data.get("shortDescription")
        if not isinstance(line, str) or not 3 <= len(" ".join(line.split())) <= 280:
            raise ValidationError({"shortDescription": "Describe your startup in 3 to 280 characters."})
        company.name = serializer.validated_data["name"]
        if "abn" in serializer.validated_data:
            set_unverified_company_abn(company, serializer.validated_data["abn"])
        company.save()
        if "abn" in serializer.validated_data:
            attempt_company_verification(company, abn=company.abn)
        apply_shared_startup_details(user=request.user, company=company, data={"shortDescription": line}, bind=False)
        startup_onboarding.confirm(company.organization, user=request.user)
    else:
        if (set(data) - keys - {"publicUrl", "domain", "siteRevision"}
                or not data.get("publicUrl") or data.get("name") != company.name):
            raise ValidationError("Save the website and other details separately.")
        _check_version(view["siteRevision"], data.get("siteRevision"), "site_changed")
        address = website_address.submitted(data)
        try:
            changed = website_address.correct(company, address, user=request.user)
        except CompanyDomainChangeBlocked as exc:
            raise Conflict("assisted_change", "Ask MLAI support to change this site without moving startup data.") from exc
        if not changed:
            raise Conflict("site_changed")
        company.save(update_fields=["domain", "updated_at"])
        apply_shared_startup_details(user=request.user, company=company, data={}, bind=False)
        intake.begin(company, user=request.user, research=True)

    def saved(state):
        state["saveVersion"] = state.get("saveVersion", 0) + 1
        if data.get("confirmProfile"):
            state["reviewedFields"] = sorted(set(state.get("reviewedFields", [])) | {"name", "shortDescription"})
        return state
    first._update_state(company.organization, saved)


@transaction.atomic
def save(request, company):
    """Commit one explicit decision, correction or check under the company lock."""
    from founder_tools.serializers import FounderCompanySerializer
    company, config, state, view = _lock(request, company)
    if state.get("websiteResearch"):
        from . import website_research
        if "researchReview" in request.data:
            website_research.save_review(company, request.user, request.data["researchReview"])
        else:
            old = state["websiteResearch"]
            website_research.check_version(old["profileRevision"], request.data.get("expectedProfileRevision"))
            if request.data.get("confirmProfile") is True:
                _edit(request, company, {**view, "profileRevision": old["profileRevision"]})
            else:
                website_research.check_version(old["siteRevision"], request.data.get("siteRevision"), "site_changed")
                address = website_address.submitted(request.data)
                if not address or address.host != company.organization.domain:
                    raise Conflict("assisted_change", "Ask MLAI support to change this website.")
                website_research.record_site(company, request.user, address.url, chat_access=True)
    elif "researchReview" in request.data:
        _decide(request, company, config, state, view)
    else:
        _edit(request, company, view)
    company.refresh_from_db()
    return Response(FounderCompanySerializer(company).data)


def action(request, company):
    """Dispatch free ideas only from an explicit approval, outside all database locks."""
    from . import website_research
    data = request.data
    if type(data.get("researchVersion")) is not int or data["researchVersion"] != 1 or "intakeVersion" in data:
        raise ValidationError("Choose a supported website review.")
    _check_company(company)
    state = first.read_state(company.organization)
    if data.get("researchAction") not in ("find_ideas", "retry", "refresh"):
        raise ValidationError("Choose a website review action.")
    if data.get("researchAction") == "find_ideas":
        if (not state.get("websiteResearch") and not state.get("lookup", {}).get("choices")
                or set(data) - {"researchVersion", "companyId", "draftOnly", "draftMode", "researchAction",
                                "operationId", "siteRevision", "profileRevision"}):
            raise ValidationError("Choose a saved review before requesting ideas.")
        if not intake._owner(request.user, company):
            raise PermissionDenied("Only the startup owner can request these ideas.")
    elif not state.get("websiteResearch"):
        return _refresh(request, company)
    return website_research.route_action(request, company.pk)


@transaction.atomic
def _refresh(request, company):
    """Only a fresh, explicit retry or refresh can dispatch the same read again."""
    company, _, state, view = _lock(request, company)
    data = request.data
    command = data.get("researchAction")
    if (set(data) - {"researchVersion", "companyId", "draftOnly", "draftMode", "researchAction",
                     "operationId", "siteRevision", "profileRevision"}
            or command not in ("retry", "refresh") or data.get("draftOnly") is not True
            or data.get("draftMode") is not True):
        raise ValidationError("Choose an explicit website read.")
    _check_version(view["siteRevision"], data.get("siteRevision"), "site_changed")
    receipts = _receipt(request, state, data.get("operationId"))
    if receipts is not None:
        _check_version(view["profileRevision"], data.get("profileRevision"))
        if command not in view["allowedActions"]:
            raise Conflict()
        intake.begin(company, user=request.user, research=True, refresh=True)

        def record(current):
            current.update(researchReceipts=receipts, saveVersion=current.get("saveVersion", 0) + 1)
            return current

        first._update_state(company.organization, record)
    return Response({"companyId": str(company.pk), "requested": command}, status=202)
