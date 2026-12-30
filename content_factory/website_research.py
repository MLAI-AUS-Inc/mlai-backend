"""Versioned founder review. All mutations lock organization before configuration."""
import hashlib
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from . import startup_first_profile as first
from .website_review import LIMITS, LISTS, allowed_competitors, fingerprint, merge, public_url, valid_id

KEY = "websiteResearch"
FIELDS = {"name": "name", "shortDescription": "short_description", "problemSolved": "problem_solved",
          "targetAudience": "target_audience", "companyContext": "company_context",
          "seedKeywords": "seed_keywords", "competitors": "competitors"}
AFFIRMABLE = {"name", "shortDescription", "targetAudience", "problemSolved"}
ACTIVE = ("queued", "running")


class Conflict(APIException):
    status_code = 409
    default_detail = "This startup changed. Reload the details and compare your changes."

    def __init__(self, code="stale_save"):
        super().__init__({"code": code, "reason": code, "detail": self.default_detail})


def enabled():
    return first.one_field_start_enabled() and getattr(settings, "MY_STARTUP_WEBSITE_RESEARCH_ENABLED", False)


def current(org, config=None):
    state = first.read_state(org, config)
    if state.get("intakeVersion") == 1:
        from .intake_review import approved_review
        from .models import OrganizationContentConfig
        company = org.founder_companies.filter(pk=state.get("intakeCompanyId"), closed_at=None).first()
        if not company:
            # A closed or detached intake is still managed. Never restore its
            # raw profile through the legacy dispatch path.
            return {"_intake": True, "_stale": True, "phase": "blocked", "publicUrl": ""}
        config = config or OrganizationContentConfig.objects.get(organization=org)
        return approved_review(company, config, state)
    return state.get(KEY) or {}


def values(company, config):
    org = company.organization
    profile = getattr(org, "startup_profile", None)
    return dict(name=company.name, shortDescription=getattr(profile, "short_description", ""),
                targetAudience=getattr(profile, "target_audience", ""), problemSolved=getattr(profile, "problem_solved", ""),
                companyContext=config.company_context or "", competitors=list(org.competitors or []),
                seedKeywords=list(org.seed_keywords or []))


def _base(company, config):
    org = company.organization
    domain = org.domain if first.organization_has_website(org) else ""
    saved = values(company, config)
    return dict(schemaVersion=1, companyId=str(company.pk), domain=domain, publicUrl=f"https://{domain}/" if domain else "",
                siteRevision=1, profileRevision=1, lookupId=None, runId=None, reviewVersion=0,
                phase="skipped", review="none", reason=None, checkedAt=None, retryAt=None,
                suggestions=[], sources=[], decisions=[], touchedFields=[], excludedCompetitors=[],
                acceptedProfileRevision=None, fieldHashes={k: fingerprint(v) for k, v in saved.items()})


def _sync_list_origins(review, saved, accepted=(), reconfirmed=()):
    """Keep website provenance on surviving items across edits to a mixed list."""
    derived = set(review.get("derivedFields", []))
    origins = review.setdefault("derivedItems", {})
    for field in LISTS:
        present = {fingerprint(value) for value in saved[field]}
        # Older records only marked the whole field. Preserve their conservative hold.
        previous = origins.get(field, present if field in derived else ())
        hashes = set(previous)
        hashes.update(fingerprint(row["value"]) for row in accepted if row["field"] == field)
        if field in reconfirmed:
            hashes.update(review.get("heldItems", {}).get(field, []))
        origins[field] = sorted(hashes & present)
        if origins[field]:
            derived.add(field)
        else:
            derived.discard(field)
    review["derivedFields"] = sorted(derived)


def _synchronize(review, saved, explicit=(), *, affirmed=(), force=False):
    """Detect even edits through older surfaces. A submitted empty field stays touched."""
    if review.get("_intake"):
        return review
    hashes = {k: fingerprint(v) for k, v in saved.items()}
    changed = {k for k in hashes if hashes[k] != review["fieldHashes"].get(k)}
    touched = set(review["touchedFields"])
    explicit = set(explicit)
    previous = set(review.get("affirmed", []))
    facts = ((previous - changed) | set(affirmed)) & AFFIRMABLE
    if force or changed or explicit - touched or facts != previous:
        review["profileRevision"] += 1
        if review.get("ideaIntent"):
            review.update(ideaKey=None, ideaIntent=None)
        if review.get("acceptedProfileRevision") is not None:
            review["acceptedProfileRevision"] = review["profileRevision"]
        review["fieldHashes"] = hashes
        review["touchedFields"] = sorted(touched | explicit | changed)
        review["affirmed"] = sorted(facts)
        review["requiresConfirmation"] = sorted(set(review.get("requiresConfirmation", [])) - changed)
        review["derivedFields"] = sorted(set(review.get("derivedFields", [])) - (changed - LISTS))
        _sync_list_origins(review, saved)
        for field, hashes in list(review.get("heldItems", {}).items()):
            remaining = [fingerprint(value) for value in saved[field] if fingerprint(value) in hashes]
            review["heldItems"][field] = remaining
            if remaining and field not in review["requiresConfirmation"]:
                review["requiresConfirmation"].append(field)
    return review


def _begin(review, user):
    now = timezone.now().isoformat()
    review.update(phase="queued", review="none", reason=None, retryAt=None, checkedAt=now, queuedAt=now,
                  lookupId=uuid4().hex, actorId=str(user.pk), attempt=0, runId=None, leaseUntil=None,
                  reviewVersion=review["reviewVersion"] + 1, decisions=[], suggestions=[], sources=[],
                  dispatch=None, reservation=None, sentAt=None, lease=None, nextCheck=now)


def _write(config, state, review, *, wake=False):
    if review.get("_intake"):
        if wake:
            raise Conflict("site_changed")
        state["lookup"]["ideaRequest"] = {key: review.get(key) for key in ("ideaIntent", "ideaKey", "requests")}
    else:
        state[KEY] = review
    first._write_state(config, state)
    if wake:
        from .website_research_jobs import wake_after_commit
        wake_after_commit(config.organization_id)


def site_address(raw, domain):
    try:
        return public_url(raw, domain)
    except ValueError as exc:
        raise ValidationError({"publicUrl": "Use a public HTTPS page on the same website."}) from exc


def _lock(company):
    config = first._locked_config(company.organization)
    state = first.read_state(company.organization, config) or first._empty_state()
    company.refresh_from_db()
    if company.organization_id != config.organization_id or company.closed_at:
        raise Conflict("site_changed")
    if state.get("intakeVersion") == 1:
        from .intake_review import approved_review
        if state["intakeCompanyId"] != str(company.pk):
            raise Conflict("site_changed")
        return config, state, approved_review(company, config, state)
    review = state.get(KEY) or _base(company, config)
    if review["companyId"] != str(company.pk):
        raise Conflict("site_changed")
    _synchronize(review, values(company, config))
    return config, state, review


def check_version(actual, expected, code="stale_save"):
    if type(expected) is not int or actual != expected:
        raise Conflict(code)


def check_edit(company, data):
    if not company.organization_id or not enabled():
        return
    if "expectedProfileRevision" in data or "siteRevision" in data:
        _, _, review = _lock(company)
        if "siteRevision" in data:
            check_version(review["siteRevision"], data["siteRevision"], "site_changed")
        if "expectedProfileRevision" in data:
            check_version(review["profileRevision"], data["expectedProfileRevision"])


def record_site(company, user, raw=None, *, creating=False, supplied=(), submission=None, chat_access=False):
    """Called in the save transaction, after enrollment and ownership checks."""
    if not enabled() or not company.organization_id:
        return
    config, state, review = _lock(company)
    if review.get("_intake"):
        raise Conflict("site_changed")
    domain = company.organization.domain if first.organization_has_website(company.organization) else ""
    if raw and not domain:
        raise ValidationError({"publicUrl": "Save the website domain first."})
    address = site_address(raw or domain, domain) if domain else ""
    if KEY in state and address == review["publicUrl"]:
        return
    if not creating:
        from founder_tools.services import organization_owner_user_id, guard_research_correction
        if organization_owner_user_id(company.organization) != user.pk:
            raise PermissionDenied()
        if domain == review["domain"] and address != review["publicUrl"]:
            guard_research_correction(company, domain, user=user)
        held = set(review.get("derivedFields", [])) | set(review.get("requiresConfirmation", []))
        if review.get("publicUrl") and KEY not in state:
            # Legacy origin is unknown. Do not carry it as evidence for a new website.
            held |= {k for k, v in values(company, config).items() if v}
        prior = values(company, config)
        held_items = {}
        for field in held & LISTS:
            known = set(review.get("heldItems", {}).get(field, []))
            known.update(review.get("derivedItems", {}).get(field, []))
            held_items[field] = sorted(known) or [fingerprint(v) for v in prior[field][:256]]
        review.update(siteRevision=review["siteRevision"] + 1, domain=domain, publicUrl=address, heldItems=held_items,
                      profileRevision=review["profileRevision"] + 1, requiresConfirmation=sorted(held),
                      derivedFields=[], derivedItems={}, ideaIntent=None,
                      acceptedProfileRevision=None, affirmed=sorted(set(review.get("affirmed", [])) - held),
                      ideaKey=None,
                      previousSite=review["publicUrl"], previousRevision=review.get("acceptedProfileRevision"))
        state.update(siteProfile=None, homepageMeta=None, runId=None, seedKeywordsSource=None, topicBatchRunId=None)
    else:
        if KEY in state:
            raise Conflict("site_changed")
        fields = sorted(set(supplied) & LIMITS.keys())
        review["lastCompetitors"] = values(company, config)["competitors"][:64]
        review.update(publicUrl=address, touchedFields=fields, affirmed=sorted(set(fields) & AFFIRMABLE),
                      submission=submission)
    review["chatAccess"] = chat_access
    if address:
        _begin(review, user)
    _write(config, state, review, wake=bool(address))


def record_edit(company, data, config, *, confirmed=False):
    """Keep subsequent manual changes, including removals, authoritative."""
    if not first.read_state(company.organization, config).get(KEY):
        return
    with transaction.atomic():
        config, state, review = _lock(company)
        saved = values(company, config)
        explicit = [k for k, alias in FIELDS.items() if k in data or alias in data]
        confirmed_fields = {"name", "shortDescription"} if confirmed else set()
        held = set(review.get("requiresConfirmation", [])) - confirmed_fields
        review["requiresConfirmation"] = sorted(held)
        _synchronize(review, saved, explicit, affirmed=confirmed_fields | (set(explicit) - {"name"} - held))
        if "competitors" in explicit:
            saved_hosts = {v.lower() for v in saved["competitors"]}
            removed = set(review.get("lastCompetitors", [])) - saved_hosts
            review["excludedCompetitors"] = sorted((set(review["excludedCompetitors"]) | removed) - saved_hosts)[:256]
            review["lastCompetitors"] = sorted(saved_hosts)[:64]
        _write(config, state, review)


def save_review(company, user, body):
    """The company transaction commits sparse writes, mirrors and the durable receipt together."""
    from founder_tools.services import apply_shared_startup_details
    if not enabled() or not isinstance(body, dict) or not valid_id(body.get("operationId")):
        raise ValidationError("Reload this startup before saving research.")
    config, state, review = _lock(company)
    if review.get("_intake"):
        raise Conflict("site_changed")
    digest = fingerprint([str(user.pk), body])
    receipts = review.get("receipts", {})
    op = body["operationId"]
    check_version(review["siteRevision"], body.get("siteRevision"), "site_changed")
    if op in receipts:
        if receipts[op] != digest:
            raise Conflict()
        return
    if not review["lookupId"] or body.get("lookupId") != review["lookupId"] or review["phase"] not in ("ready", "partial"):
        raise Conflict("site_changed")
    check_version(review["reviewVersion"], body.get("reviewVersion"))
    check_version(review["profileRevision"], body.get("expectedProfileRevision"))
    try:
        before = values(company, config)
        patch, choices, excluded = merge(review, before, body)
    except ValueError as exc:
        raise ValidationError({"researchReview": str(exc)}) from exc
    changes = {field: value for field, value in patch.items() if value != before[field]}
    if "name" in changes:
        company.name = patch["name"]
        company.save(update_fields=["name"])
    if changes:
        apply_shared_startup_details(user=user, company=company, data=changes, review_save=True)
    config.refresh_from_db()
    company.refresh_from_db()
    saved = values(company, config)
    accepted_ids = {row["id"] for row in body.get("decisions", []) if row["action"] == "accept"}
    accepted = [row for row in review["suggestions"] if row["id"] in accepted_ids]
    from_site = {row["field"] for row in accepted}
    accepted_again = set(review.get("requiresConfirmation", [])) if body.get("reconfirmPrevious") is True else set()
    # A new operation ID or another press on the same approval must not
    # invalidate an existing batch or its in-flight dispatch lease.
    revised = (choices != review["decisions"] or excluded != review["excludedCompetitors"]
               or bool(accepted_again or (patch.keys() - LISTS) & set(review.get("requiresConfirmation", []))))
    _synchronize(review, saved, patch, affirmed=set(patch) | accepted_again, force=revised)
    _sync_list_origins(review, saved, accepted, accepted_again)
    # Adding one new phrase must not reconfirm the whole old list. Preserve held
    # values in the editor, but pass only approved items to new requests.
    remaining = set(review.get("requiresConfirmation", [])) - accepted_again - patch.keys()
    for field, hashes in review.get("heldItems", {}).items():
        renewed = {fingerprint(row["value"]) for row in accepted if row["field"] == field}
        review["heldItems"][field] = [] if field in accepted_again else [h for h in hashes if h not in renewed]
        if review["heldItems"][field]:
            remaining.add(field)
    review["requiresConfirmation"] = sorted(remaining)
    review["derivedFields"] = sorted((set(review["derivedFields"]) - (changes.keys() - LISTS))
                                     | ((from_site | accepted_again) - LISTS))
    review.update(decisions=choices, excludedCompetitors=excluded, lastCompetitors=saved["competitors"][:64],
                  review="saved", acceptedProfileRevision=review["profileRevision"],
                  receipts=dict(list({**receipts, op: digest}.items())[-16:]))
    _write(config, first.read_state(company.organization, config), review)


def approved_values(review, saved):
    """Keep saved fields visible to editors while isolating prior-site facts from new work."""
    approved = dict(saved)
    for key in review.get("requiresConfirmation", []):
        if key in LISTS:
            held = review.get("heldItems", {}).get(key)
            approved[key] = [v for v in saved[key] if fingerprint(v) not in held] if held else []
        else:
            approved[key] = ""
    if "competitors" in approved:
        approved["competitors"] = allowed_competitors(approved["competitors"], review.get("excludedCompetitors", []))
    return approved


def snapshot(org, config=None):
    """Context is not evidence. Only explicitly affirmed fields can make first-party claims."""
    review = current(org, config)
    if not review or review.get("_stale"):
        return {}
    if config is None:
        from .models import OrganizationContentConfig
        config = OrganizationContentConfig.objects.get(organization=org)
    if config.organization_id != org.pk or review["domain"] != (org.domain if first.organization_has_website(org) else ""):
        return {}
    company = org.founder_companies.filter(pk=review["companyId"], closed_at=None).first()
    if not company:
        return {}
    saved = values(company, config)
    _synchronize(review, saved)
    context = {FIELDS[k]: v for k, v in approved_values(review, saved).items()}
    context.update(org_id=str(org.pk), affirmed_fields=[FIELDS[k] for k in review.get("affirmed", [])
                                                      if k not in review.get("requiresConfirmation", [])],
                   public_url=review["publicUrl"], excluded_competitors=review["excludedCompetitors"])
    return dict(accepted_profile_revision=review["profileRevision"], accepted_profile=context)


def dispatch_snapshot(org, config=None):
    """Legacy work may omit the snapshot. An invalid managed review must never fall back to raw fields."""
    reviewed = snapshot(org, config)
    if not reviewed and current(org, config):
        raise Conflict("site_changed")
    return reviewed


def has_idea_inputs(terms, competitors, excluded):
    """Unscoped discovery cannot regenerate a cleared list or use a dismissed competitor."""
    return any(term.strip() for term in terms) or bool(allowed_competitors(competitors, excluded))


def _dispatch_key(review):
    """The same user and company key used by the topic grant and remote dispatch."""
    raw = f"{review['ideaIntent']['actor']}:{review['companyId']}:{review['ideaKey']}"
    return "approved-ideas:" + hashlib.sha256(raw.encode()).hexdigest()


def _topic_batch(org, config, state, review):
    """Resolve only this review's discovery, including an acknowledgement lost after dispatch."""
    from workflow_runs.models import ContentFactoryRun
    from .research_workspace import current_research_runs, research_paused
    if (review["acceptedProfileRevision"] != review["profileRevision"] or not review["publicUrl"]
            or org.domain != review["domain"] or research_paused(config)):
        return None
    intent = review.get("ideaIntent") or {}
    if review.get("ideaKey") and intent.get("actor") and intent.get("revision") == review["profileRevision"]:
        lookup = {"run_request__client_request_id": _dispatch_key(review)}
    elif state.get("topicBatchRunId"):
        lookup = {"run_id": state["topicBatchRunId"]}
    else:
        return None
    rows = ContentFactoryRun.objects.filter(
        organization=org, workflow="auto_discovery", domain=review["domain"],
        run_request__accepted_profile_revision=review["profileRevision"],
        run_request__accepted_profile__public_url=review["publicUrl"],
        run_request__accepted_profile__org_id=str(org.pk), **lookup,
    ).exclude(status__in=("blocked", "cancelled", "denied", "failed"))
    return current_research_runs(rows, config).values_list("run_id", flat=True).first()


def _can_request(company, user, config, review):
    from .first_article_entitlement import topic_batch_free, topic_batch_quote_free
    from .research_workspace import research_paused
    if (review["review"] != "saved" or review["acceptedProfileRevision"] != review["profileRevision"]
            or not getattr(settings, "ARTICLES_FREE_SETUP_RESEARCH_ENABLED", False) or research_paused(config)):
        return False
    inputs = approved_values(review, values(company, config))
    if not has_idea_inputs(inputs["seedKeywords"], inputs["competitors"], review.get("excludedCompetitors", [])):
        return False
    if not review.get("ideaKey"):
        return topic_batch_free(company.organization, user)
    intent = review.get("ideaIntent") or {}
    if intent and intent["revision"] != review["profileRevision"]:
        # An old operation cannot start with the new inputs.
        return False
    if (intent.get("actor") != str(user.pk) or intent.get("revision") != review["profileRevision"]
            or parse_datetime(intent["until"]) > timezone.now()):
        return False
    # Recover a lost dispatch response against its original zero-point ledger reference.
    return topic_batch_quote_free(company.organization, user, _dispatch_key(review))


def read(company, user):
    from founder_tools.services import organization_owner_user_id
    from .models import OrganizationContentConfig
    if not enabled() or company is None or not company.organization_id:
        return Response(status=404)
    org = company.organization
    config = OrganizationContentConfig.objects.filter(organization=org).first()
    if config is None:
        return Response(status=404)
    state = first.read_state(org, config)
    review = current(org, config) or _base(company, config)
    if review.get("_intake"):
        from .intake_review import _projection
        return Response(_projection(user, company, config, first.read_state(org, config)))
    if (review["companyId"] != str(company.pk)
            or review["domain"] != (org.domain if first.organization_has_website(org) else "")):
        return Response(status=404)
    saved = values(company, config)
    _synchronize(review, saved)
    actions = ["leave"]
    if organization_owner_user_id(org) == user.pk:
        actions.append("correct_address")
    if review["phase"] in ("partial", "ready"):
        actions.append("save")
    if review["publicUrl"] and review["phase"] not in ACTIVE:
        if not review["retryAt"] or parse_datetime(review["retryAt"]) <= timezone.now():
            actions.append("retry" if review["phase"] in ("failed", "blocked", "cancelled") else "refresh")
    batch = _topic_batch(org, config, state, review)
    intent = review.get("ideaIntent") or {}
    awaiting_batch = not batch and intent.get("until") and parse_datetime(intent["until"]) > timezone.now()
    if not batch and _can_request(company, user, config, review):
        actions.append("find_ideas")
    public = {k: review[k] for k in (
        "schemaVersion", "companyId", "domain", "publicUrl", "siteRevision", "profileRevision", "lookupId",
        "runId", "reviewVersion", "phase", "review", "reason", "checkedAt", "retryAt", "suggestions", "sources",
        "decisions", "excludedCompetitors", "touchedFields", "acceptedProfileRevision")}
    public.update(savedValues=saved, approvedValues=approved_values(review, saved), topicBatchRunId=batch,
                  allowedActions=actions, costPoints=0,
                  previousSite=review.get("previousSite") or "", requiresConfirmation=review.get("requiresConfirmation", []),
                  pollAfterMs=5000 if review["phase"] in ACTIVE or awaiting_batch else None)
    return Response(public)


def _legacy_join(company, user, data, review):
    from workflow_runs.models import ContentFactoryRun
    from . import vibe_marketing_views as views
    from .website_research_jobs import matches
    if (review.get("actorId") != str(user.pk) or review["companyId"] != str(company.pk)
            or review["domain"] != company.organization.domain
            or (data.get("domain") and data["domain"] != review["domain"])
            or (data.get("publicUrl") and data["publicUrl"] != review["publicUrl"])
            or ("siteRevision" in data and data["siteRevision"] != review["siteRevision"])):
        raise Conflict("site_changed")
    if review["runId"]:
        run = ContentFactoryRun.objects.filter(organization=company.organization, run_id=review["runId"]).first()
        if run and matches(company.organization, review, run):
            return views._autofill_start_response(run, reused_active_run=True, research_company_id=company.pk)
    status = {"rate_limited": 429, "balance_required": 402}.get(review["reason"], 409)
    return Response({"code": review["reason"] or "startup_research_in_progress",
                     "companyId": str(company.pk), "retryAt": review["retryAt"]}, status=status)


def route_action(request, company_id):
    """Route v1 and attach old initial requests before legacy gates or domain reuse."""
    from founder_tools import membership
    from founder_tools.services import user_may_use_organization
    from . import vibe_marketing_views as views

    data, user = request.data, request.user
    action = data.get("researchAction")
    initial = data.get("researchDepth", data.get("research_depth")) == first.FIRST_PROFILE_DEPTH
    if action is None and not (initial and company_id):
        return None
    if action is not None and (not enabled() or not company_id):
        return Response(status=404)
    from uuid import UUID
    try:
        company_id = UUID(str(company_id))
    except ValueError:
        raise ValidationError({"companyId": "Choose a valid startup."}) from None
    if action is not None and (action not in ("refresh", "retry", "find_ideas") or data.get("draftOnly") is not True
                               or data.get("draftMode") is not True or not valid_id(data.get("operationId"))):
        raise ValidationError("Request review-only research with a unique operation ID.")
    with transaction.atomic():
        company = membership.companies_for_user(user).filter(pk=company_id).first()
        if not company or not company.organization_id or not user_may_use_organization(user, company.organization):
            return Response(status=404)
        company = membership.lock_company_edit(user, company)
        if action is None:
            existing = current(company.organization)
            return _legacy_join(company, user, data, existing) if existing and not existing.get("_intake") else None
        config, state, review = _lock(company)
        if review.get("_intake"):
            from .startup_intake import _owner
            if action != "find_ideas" or not _owner(user, company):
                raise Conflict("site_changed")
        check_version(review["siteRevision"], data.get("siteRevision"), "site_changed")
        op = data["operationId"]
        digest = fingerprint([str(user.pk), action, data.get("profileRevision"), review["siteRevision"]])
        receipts = review.get("requests", {})
        if op in receipts and receipts[op] != digest:
            raise Conflict()
        if op in receipts and action != "find_ideas":
            return read(company, user)
        check_version(review["profileRevision"], data.get("profileRevision"))
        if action == "find_ideas":
            if review["domain"] != company.organization.domain:
                raise Conflict("site_changed")
            if (op in receipts and not review.get("ideaKey")) or _topic_batch(company.organization, config, state, review):
                return read(company, user)
            if not _can_request(company, user, config, review):
                raise Conflict("startup_research_in_progress" if review.get("ideaKey") else "offer_unavailable")
            revision = review["profileRevision"]
            key = review.get("ideaKey") or f"approved:{company.pk}:{review['siteRevision']}:{revision}:{op}"
            review["ideaKey"] = key
            review["ideaIntent"] = {"actor": str(user.pk), "revision": revision,
                                    "until": (timezone.now() + timedelta(seconds=90)).isoformat()}
        else:
            if not review["publicUrl"] or review["phase"] in ACTIVE:
                raise Conflict("startup_research_in_progress")
            if review.get("retryAt") and (until := parse_datetime(review["retryAt"])) > timezone.now():
                from rest_framework.exceptions import Throttled
                raise Throttled(wait=max(1, int((until - timezone.now()).total_seconds())))
            review["chatAccess"] = request.path.startswith("/api/v1/my-startup/")
            _begin(review, user)
        review["requests"] = dict(list({**receipts, op: digest}.items())[-16:])
        _write(config, state, review, wake=action != "find_ideas")

    if action == "find_ideas":
        from founder_tools.services import get_founder_company_context
        context = get_founder_company_context(user, company_id=company.pk)
        # Keep the lease on uncertain delivery. Only an explicit retry can reuse the grant.
        result = views.start_article_research(
            user=user, context=context, request_prefix="approved-ideas:", required_revision=revision,
            data={"requestedTopicCount": 4, "expectedCostPoints": 0, "clientRequestId": key})
        run_id = (result.data or {}).get("runId") if result.status_code < 300 else None
        _finish_ideas(company.organization, key, op, run_id)
        if not run_id:
            return result
    company.refresh_from_db()
    return read(company, user)


def _finish_ideas(org, key, operation, run_id):
    def finish(state):
        review = state.get(KEY) or state.get("lookup", {}).get("ideaRequest", {})
        if review.get("ideaKey") != key:
            return None
        review.update(ideaKey=None, ideaIntent=None)
        if run_id:
            state["topicBatchRunId"] = run_id
        else:
            review["requests"].pop(operation, None)
        return state
    first._update_state(org, finish)


def run_owner(payload, workflow):
    """Never infer a review's tenant from a possibly reassigned domain."""
    from .editorial_run_state import EditorialRunConflict
    if workflow == "startup_autofill" and payload.get("research_version") == 1:
        from founder_tools.models import VibeRaisingCompany
        from django.core.exceptions import ValidationError as InvalidKey
        try:
            if VibeRaisingCompany.objects.filter(pk=payload.get("company_id"),
                                                 organization_id=payload.get("organization_id"),
                                                 organization__isnull=False).exists():
                return {"organization_id": payload["organization_id"]}
        except (ValueError, TypeError, InvalidKey):
            pass
        raise EditorialRunConflict("Cannot identify this website research request.")
    if workflow == "auto_discovery" and isinstance(payload.get("accepted_profile"), dict):
        from organizations.models import Organization
        from django.core.exceptions import ValidationError as InvalidKey
        try:
            org_id = payload["accepted_profile"]["org_id"]
            if Organization.objects.filter(pk=org_id).exists():
                return {"organization_id": org_id}
        except (KeyError, ValueError, TypeError, InvalidKey):
            pass
        raise EditorialRunConflict("Cannot identify the approved profile.")
    return {}


def for_current_profile(rows, organization, config):
    """Filter before topic pagination, deduplication and explicit-source lookup. History is untouched."""
    if not current(organization, config):
        return rows
    accepted = snapshot(organization, config)
    if not accepted:
        return rows.none()
    return rows.filter(organization=organization,
                       run_request__accepted_profile_revision=accepted["accepted_profile_revision"],
                       run_request__accepted_profile__public_url=accepted["accepted_profile"]["public_url"])
