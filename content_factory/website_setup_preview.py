"""Durable, bounded review metadata for the visual Articles setup."""

from copy import copy
import re
from urllib.parse import urlsplit
from uuid import UUID

from django.conf import settings

from .activation import mapping
from .website_contract import SHA_PATTERN, WebsiteAuthorityError


KEY = "setup_preview_v1"
STAMP = "setup_preview_version_v1"
APPROVED = "setup_preview_approved_revision"
WORKFLOWS = {"article_system_setup", "scaffold_articles"}
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,100}")
DIGEST = re.compile(r"[0-9a-f]{64}")
ROUTE = re.compile(r"/[A-Za-z0-9._~/-]{0,239}")
SCOPED_FIELDS = ("run_id", "website_connection_id", "connection_generation", "repository_id", "github_repo")
SURFACES = ("directory", "example", "existing_directory")
VIEWPORTS = ("desktop", "mobile")


def _configured_domains():
    raw = str(getattr(settings, "ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS", "") or "")
    return {item.strip().lower().rstrip(".") for item in raw.split(",") if item.strip()} if raw.strip() else None


def explicitly_enrolled(domain):
    """A configured canary, independently of the global all-sites capture mode."""
    return (getattr(settings, "ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED", False) is True
            and str(domain or "").strip().lower().rstrip(".") in (_configured_domains() or ()))


def required(run):
    from .website_verified_setup_publication import is_recovered
    if _setup_run(run) and is_recovered(run):
        return True
    if getattr(settings, "ARTICLES_SETUP_VISUAL_PREVIEW_REQUIRED", False) is not True or not _setup_run(run):
        return False
    allowed = _configured_domains()
    return allowed is None or str(getattr(run, "domain", "") or "").strip().lower().rstrip(".") in allowed


def _setup_run(run):
    return (getattr(run, "workflow", "") in WORKFLOWS or
            mapping(mapping(getattr(run, "result", None)).get("publish_pr_v1")).get("kind") in ("setup", "scaffold", "proxy"))


def _awaits_owner(run):
    return run.status in {"awaiting_approval", "approval_required", "needs_review"} and run.approval_state == "approval_required"


def recoverable(run):
    return run.workflow in WORKFLOWS and _awaits_owner(run) and candidate_head(run.result) is not None


def _match(pattern, value):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def _interactive_url(value):
    if not isinstance(value, str) or not 0 < len(value) <= 2048 or "\\" in value or any(ord(c) <= 32 for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.port in {None, 443} and not parsed.username and not parsed.password
                and not parsed.query and not parsed.fragment
                and re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z][a-z0-9-]{1,62}", parsed.hostname or "")):
            return value
    except ValueError:
        pass
    return None


def normalize(value):
    """Copy only the public schema. Unknown or malformed metadata cannot qualify."""
    value = mapping(value)
    kind = value.get("kind")
    connection_id = value.get("website_connection_id")
    if (type(value.get("version")) is not int or value["version"] != 1
            or type(value.get("sample_content_version")) is not int or value["sample_content_version"] != 1
            or not isinstance(kind, str) or kind not in {"design", "exact"}
            or not _match(DIGEST, value.get("revision")) or not _match(IDENTIFIER, value.get("run_id"))
            or not isinstance(connection_id, str) or len(connection_id) != 36
            or any(type(value.get(key)) is not int or value[key] < 1 for key in ("repository_id", "connection_generation"))
            or not _match(re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}"), value.get("github_repo"))
            or not _match(SHA_PATTERN, value.get("source_sha"))
            or (kind == "exact" or value.get("candidate_sha") is not None) and not _match(SHA_PATTERN, value.get("candidate_sha"))
            or value.get("integration_verified") is not (kind == "exact")):
        return {}
    try:
        if str(UUID(connection_id)) != connection_id:
            return {}
    except ValueError:
        return {}
    normalized = {name: value.get(name) for name in (
        "version", "sample_content_version", "revision", "kind", *SCOPED_FIELDS, "source_sha", "candidate_sha",
        "integration_verified")}
    ids = set()
    surfaces = (name for name in SURFACES if name != "existing_directory" or name in value)
    for name in surfaces:
        surface = mapping(value.get(name))
        route = surface.get("route")
        if not _match(ROUTE, route) or "//" in route or {"..", "."}.intersection(route.split("/")):
            return {}
        if name == "example" and route.rstrip("/") == normalized["directory"]["route"].rstrip("/"):
            return {}
        if name == "existing_directory" and (kind != "exact" or route != normalized["directory"]["route"]):
            return {}
        normalized[name] = {"route": route}
        for viewport in VIEWPORTS:
            artifact = mapping(surface.get(viewport))
            identifier, digest = artifact.get("artifact_id"), artifact.get("sha256")
            if not _match(IDENTIFIER, identifier) or not _match(DIGEST, digest) or identifier in ids:
                return {}
            ids.add(identifier)
            normalized[name][viewport] = {"artifact_id": identifier, "sha256": digest}
            if "review_manifest" in artifact:
                manifest = mapping(artifact["review_manifest"])
                identifier, digest = manifest.get("artifact_id"), manifest.get("sha256")
                if (kind != "exact" or not _match(IDENTIFIER, identifier)
                        or not _match(DIGEST, digest) or identifier in ids):
                    return {}
                ids.add(identifier)
                normalized[name][viewport]["review_manifest"] = {"artifact_id": identifier, "sha256": digest}
    if kind == "exact" and (url := _interactive_url(value.get("interactive_url"))):
        normalized["interactive_url"] = url
    if kind == "exact" and value.get("capture") == "live_preview":
        # Content Factory took these pictures online, from the hosted preview it had just verified
        # (its decision 2026-12-09a). The app captions them as the live page, not an offline copy.
        normalized["capture"] = "live_preview"
    return normalized


def has_editor_assets(preview):
    return bool(preview and preview.get("kind") == "exact"
                and all("review_manifest" in preview[name][device] for name in SURFACES
                        if name in preview for device in VIEWPORTS))


def retained(incoming):
    incoming = mapping(incoming)
    top, nested = incoming.get(KEY), mapping(incoming.get("article_system_setup")).get(KEY)
    if top is not None and nested is not None and top != nested:
        return {}
    return normalize(top if top is not None else nested)


def _execution_stamp(envelope):
    generation, version = mapping(envelope).get("generation"), mapping(envelope).get("state_version")
    if type(generation) is int and generation >= 0 and type(version) is int and version >= 0:
        return (generation, version)
    return None


def _same_scope(record, previous):
    return all(record[field] == previous[field] for field in SCOPED_FIELDS)


def merge_preview(existing, result, *, observation=None, incoming=None):
    """Preserve the current visual through sparse results, and replace it atomically."""
    existing = mapping(existing)
    result = dict(mapping(result))
    previous = retained(existing)
    current = retained(result if incoming is None else incoming)
    head = candidate_head(result)
    if current and head and current["candidate_sha"] is not None and current["candidate_sha"] != head:
        current = {}
    stamp = _execution_stamp(result if observation is None else observation)
    saved = _execution_stamp(existing.get(STAMP))
    newer = (stamp is not None and (saved is None or stamp > saved))
    if previous:
        # A design must not downgrade a working exact visual for the same
        # candidate. A new candidate may start again with its new design.
        same_candidate = (current and current["source_sha"] == previous["source_sha"]
                          and current["candidate_sha"] in {None, previous["candidate_sha"]})
        if (not current or not _same_scope(current, previous) or
                (not newer and current["revision"] != previous["revision"]) or
                current["revision"] == previous["revision"] or
                (same_candidate and previous["kind"] == "exact" and current["kind"] == "design")
                or (same_candidate and has_editor_assets(previous) and not has_editor_assets(current))):
            current, stamp = previous, saved
    if current:
        result[KEY] = current
        if stamp is not None:
            result[STAMP] = {"generation": stamp[0], "state_version": stamp[1]}
        else:
            result.pop(STAMP, None)
    else:
        result.pop(KEY, None)
        result.pop(STAMP, None)
    if KEY in mapping(result.get("article_system_setup")):
        result["article_system_setup"] = {name: value for name, value in result["article_system_setup"].items() if name != KEY}
    return result


def merge_snapshot_preview(existing, result, *, envelope, incoming_result):
    """Use the original worker evidence with counters from its outer snapshot."""
    incoming = dict(mapping(incoming_result))
    if KEY in envelope:
        if KEY in incoming and incoming[KEY] != envelope[KEY]:
            incoming = {}
        else:
            incoming[KEY] = envelope[KEY]
    return merge_preview(existing, result, incoming=incoming,
                         observation=envelope if _execution_stamp(envelope) is not None else incoming_result)


def candidate_head(result):
    result = mapping(result)
    setup = mapping(result.get("article_system_setup"))
    ladder = mapping(result.get("setup_ladder")) or mapping(setup.get("setup_ladder"))
    values = (ladder.get("head_sha"), result.get("branch_commit_sha"), setup.get("branch_commit_sha"),
              result.get("preview_commit_sha"), setup.get("preview_commit_sha"),
              mapping(result.get("publish_pr_v1")).get("head_sha"))
    return next((value for value in values if _match(SHA_PATTERN, value)), None)


def _model_led(result):
    from .website_model_led_setup import TIER

    return any(mapping(surface.get("setup_ladder")).get("tier") == TIER
               for surface in (result, mapping(result.get("article_system_setup"))))


def bound_site(run, organization):
    """Resolve the current selected consent for this exact setup run."""
    from .models import OrganizationContentConfig
    from .website_connections import scoped_run_contract
    from .website_operations import deletion_epoch

    organization_id = getattr(organization, "pk", None)
    if not organization_id or run.organization_id != organization_id:
        return None, {}
    saved = scoped_run_contract(run)
    identifier = saved.get("website_connection_id")
    if not isinstance(identifier, str):
        return None, {}
    try:
        identifier = UUID(identifier)
    except ValueError:
        return None, {}
    config = OrganizationContentConfig.objects.select_related("website_connection").filter(organization=organization,
        website_connection_id=identifier, website_connection__state="connected",
        website_connection__generation=saved.get("connection_generation"),
        website_connection__repository_id=saved.get("repository_id")).first()
    site = config.website_connection if config else None
    if (site is None or site.organization_id != organization_id
            or site.github_repo != saved.get("github_repo") or config.github_repo.casefold() != site.github_repo.casefold()
            or site.branch != saved.get("branch") or site.app_root != (saved.get("app_root") or "")
            or saved.get("deletion_epoch", 0) != deletion_epoch(site)
            or str(run.domain or "").casefold() != str(organization.domain or "").casefold()):
        return None, {}
    return site, saved


def visual_for(run, organization):
    """Project only a current-scope capture for the exact candidate of this run."""
    if not _setup_run(run):
        return {}, None
    result = mapping(run.result)
    preview = retained(result)
    if not preview or preview["run_id"] != run.run_id:
        return {}, None
    site, saved = bound_site(run, organization)
    if not site or any(preview[field] != saved.get(field) for field in SCOPED_FIELDS if field != "run_id"):
        return {}, None
    setup = mapping(result.get("article_system_setup"))
    source = saved.get("expected_source_sha") or result.get("source_sha") or setup.get("source_sha")
    if preview["source_sha"] != source:
        return {}, None
    head = candidate_head(result)
    if preview["candidate_sha"] is not None and (head or preview["kind"] == "exact") and preview["candidate_sha"] != head:
        return {}, None
    return preview, site


def _visible_for_approval(run, preview, site):
    from .website_connections import observed_source_sha
    from .website_model_led_setup import reviewed_base

    if not preview or preview["kind"] != "exact" or site is None:
        return False
    if _model_led(mapping(run.result)):
        if reviewed_base(run, preview["candidate_sha"], site, review_pending=True) != preview["source_sha"]:
            return False
    observed = observed_source_sha(site) or site.verified_sha
    return not observed or observed == preview["source_sha"]


def approval_effect(run, site):
    from .website_nested_review import scope_for
    from .website_verified_setup_publication import is_recovered

    if run.workflow == "article_system_setup" and (is_recovered(run) or scope_for(site)):
        return "draft_pr"
    return "publish_workflow"


def editor_available(run, preview):
    return required(run) and recoverable(run) and preview.get("kind") == "exact" and _model_led(mapping(run.result))


# The blockers the founder clears by restarting setup; founder_preview marks them so the app
# can offer the stop control beside the line.
SOURCE_CHANGED_BLOCKER = ("Your website has changed since this preview was made, so it can't be added as it is. "
                          "Stop this setup and start it again to preview your website as it is now.")
# A setup that waits for the founder with only the drawn layout has no real preview behind it,
# and a drawing can never authorize a change to their website. Content Factory lists when this
# still happens (its decision 2026-12-09a, "not covered"). It must say so, not wait in silence.
NO_REAL_PREVIEW_BLOCKER = ("We couldn't make a real preview of your articles page, so there is nothing to approve yet. "
                           "Stop this setup and start it again.")
RESTART_BLOCKERS = frozenset({SOURCE_CHANGED_BLOCKER, NO_REAL_PREVIEW_BLOCKER})


def _approval_blocker(run, preview, site):
    if run.status in {"cancelled", "denied", "failed"}:
        return "This setup is closed. Open the current setup to review new changes."
    if preview["kind"] != "exact":
        from .website_verified_setup_publication import is_recovered

        # While the setup, or a staff recovery of it, is still working, the real pictures replace
        # the drawing when the checks pass.
        if _awaits_owner(run) and not is_recovered(run):
            return NO_REAL_PREVIEW_BLOCKER
        return "The verified website preview is still being prepared."
    if not _visible_for_approval(run, preview, site):
        from .website_connections import observed_source_sha

        observed = site is not None and (observed_source_sha(site) or site.verified_sha)
        if observed and observed != preview["source_sha"]:
            # The preview was built on an older commit of the founder's site.
            return SOURCE_CHANGED_BLOCKER
        # The review moved on for another reason (connection, review state or a setting changed).
        return "This preview can't be added to your website right now. Reload this page to see the current setup."
    return ""


def founder_preview(run, organization):
    from .website_nested_review import deployment_status, publication_enabled

    preview, site = visual_for(run, organization)
    if not preview:
        return None
    blocker = _approval_blocker(run, preview, site)
    from . import website_verified_setup_publication as hosted
    hosted_pull = hosted.approved_pull(site, run) if hosted.is_recovered(run) else None
    hosted_state = hosted.publication_state(site, run, hosted_pull) if hosted_pull else ""
    return {**preview, "approval_eligible": not blocker, "approval_effect": approval_effect(run, site),
            **({"approval_blocked_reason": blocker} if blocker else {}),
            **({"approval_restart_required": True} if blocker in RESTART_BLOCKERS else {}),
            **({"editor_available": True} if editor_available(run, preview) else {}),
            **({"setup_publish_available": True} if hosted_pull or publication_enabled(site) else {}),
            **({"setup_publish_marks_ready": True} if hosted_pull else {}),
            **({"setup_publication_outcome": hosted_state} if hosted_state else {}),
            **deployment_status(site, run), **hosted.deployment_status(site, run)}


def require_reviewed_revision(run, organization, revision, *, verify_source=False):
    """A visual design or a stale review can never authorize setup writes."""
    if not required(run):
        return
    preview, site = visual_for(run, organization)
    if (not _visible_for_approval(run, preview, site)
            or run.status in {"cancelled", "denied", "failed"}):
        raise WebsiteAuthorityError("website_owner_review_required",
            "The verified website preview is still being prepared. Review it before adding articles to your website.")
    if revision != preview["revision"]:
        raise WebsiteAuthorityError("website_run_changed",
            "The website preview changed. Open the current preview before approving.")
    if verify_source:
        from .website_connections import verify_repository_head

        verify_repository_head(site, preview["source_sha"])
    return preview


def editor_approval_error(run, preview, data):
    """Require the currently displayed editor state before accepting its visual approval."""
    from rest_framework.response import Response
    from .article_review_views import check_approval_comments, remote_review

    if not has_editor_assets(preview):
        if (editor_available(run, preview) and getattr(run, "domain", None) == "tthuynh.com.au"
                and preview.get("repository_id") == 1265229176):
            return Response({"detail": "Prepare and open the directory editing tools before approving this setup."}, status=409)
        return None
    # Existing Chat web and desktop submit reviewedRevision for the approval
    # receipt. Both spellings must describe the same reviewed editor state.
    revision = data.get("reviewed_revision", data.get("reviewedRevision"))
    if not isinstance(revision, str) or not revision or data.get("reviewedRevision", revision) != revision:
        return Response({"detail": "Open the current directory editor before approving this setup."}, status=409)
    current = remote_review(run)
    if isinstance(current, Response):
        return current
    if (not isinstance(current, dict) or current.get("revision") != revision
            or current.get("setupPreviewRevision") != preview["revision"] or current.get("previewPending")
            or current.get("pendingUpdate") or current.get("revisionRunId")
            or current.get("latestRunId")):
        return Response({"detail": "The directory changed. Review its latest preview before approving."}, status=409)
    return check_approval_comments(run, data, snapshot=current)


def merge_allowed(run, *, approval=None):
    if not required(run):
        return True
    preview = retained(run.result)
    revision = mapping(approval).get(APPROVED) if approval is not None else mapping(run.result).get(APPROVED)
    return bool(preview and preview["kind"] == "exact" and preview["revision"] == revision
                and preview["candidate_sha"] == candidate_head(run.result))


def retain_owned_preview(run, envelope, ticket):
    """Project only scoped visual evidence beside the authoritative lifecycle."""
    from django.db import transaction
    from organizations.models import Organization
    from workflow_runs.models import ContentFactoryRun
    from .run_ownership import current_execution_ticket
    from .website_model_led_setup import ladder_for, reviewed_base

    if run.workflow not in WORKFLOWS or not isinstance(envelope, dict):
        return
    observation = envelope["body"]["state_projection"]
    incoming = observation["result"]
    visual = retained(incoming)
    if not visual or visual["run_id"] != run.run_id or visual["candidate_sha"] not in {None, candidate_head(incoming)}:
        return
    with transaction.atomic():
        organization = Organization.objects.select_for_update(no_key=True).get(pk=run.organization_id)
        current = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        if (current.run_id != run.run_id or current_execution_ticket(current) != ticket
                or current.approval_state in {"approved", "denied"} or current.status in {"cancelled", "denied"}):
            return
        site, saved = bound_site(current, organization)
        if (site is None or any(visual[field] != saved.get(field) for field in SCOPED_FIELDS if field != "run_id")
                or visual["source_sha"] != saved.get("expected_source_sha")):
            return
        existing = mapping(current.result)
        if retained(existing).get("revision") == visual["revision"]:
            return
        result = dict(existing)
        if visual["kind"] == "exact":
            setup = mapping(incoming.get("article_system_setup"))
            status = "preview_ready"
            if incoming.get("status") != status or setup.get("status") != status:
                return
            candidate = copy(current)
            candidate.status, candidate.approval_state, candidate.result = observation["status"], observation["approval_state"], incoming
            ladder = ladder_for(incoming)
            if _model_led(incoming) and reviewed_base(candidate, visual["candidate_sha"], site, review_pending=True) != visual["source_sha"]:
                return
            review_fields = {"status": status, "source_sha": visual["source_sha"], "branch_commit_sha": visual["candidate_sha"],
                             "setup_run_id": current.run_id, "code_review_only": False}
            if _match(re.compile(r"feature/articles-[A-Za-z0-9_./-]{1,230}"), incoming.get("branch_name")):
                review_fields["branch_name"] = incoming["branch_name"]
            if ladder:
                review_fields["setup_ladder"] = ladder
            result.update(review_fields, article_system_setup={**mapping(existing.get("article_system_setup")), **review_fields})
        result = merge_preview(existing, result, observation=observation, incoming=incoming)
        if retained(result).get("revision") == visual["revision"] and current.result != result:
            current.result = result
            current.save(update_fields=["result"])


def remember_owned_approval(run, organization, revision, acknowledgement):
    """Record approval only after the canonical current owned command accepted it."""
    from django.db import transaction
    from organizations.models import Organization
    from workflow_runs.models import ContentFactoryRun
    from .run_ownership import require_event_execution, require_event_identity

    with transaction.atomic():
        org = Organization.objects.select_for_update(no_key=True).get(pk=organization.pk)
        current = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        require_event_identity(current, acknowledgement)
        require_event_execution(current, acknowledgement, current=True)
        preview, _ = visual_for(current, org)
        if not preview or preview["kind"] != "exact" or preview["revision"] != revision:
            raise WebsiteAuthorityError("website_run_changed", "The website preview changed before approval.")
        if mapping(current.result).get(APPROVED) != revision:
            current.result = {**current.result, APPROVED: revision}
            current.save(update_fields=["result"])
        run.result = current.result


def remember_owner_consent(run, organization, revision):
    """Save the exact preview the owner approved before anything else can lose it.

    The owner's press is the consent. It used to be saved only after Content
    Factory answered the approve, so a slow answer discarded it and no later
    Publish could merge (mlai.au, 10 Dec 2026). The caller has already checked
    the owner and the reviewed revision; this only records it for the preview
    that is current under the row lock. Returns ``(saved, previous)`` so a
    definite refusal can put the earlier value back.
    """
    from django.db import transaction
    from organizations.models import Organization
    from workflow_runs.models import ContentFactoryRun

    with transaction.atomic():
        org = Organization.objects.select_for_update(no_key=True).get(pk=organization.pk)
        current = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        preview, _ = visual_for(current, org)
        if not preview or preview["kind"] != "exact" or preview["revision"] != revision:
            raise WebsiteAuthorityError("website_run_changed", "The website preview changed before approval.")
        previous = mapping(current.result).get(APPROVED)
        if previous != revision:
            current.result = {**mapping(current.result), APPROVED: revision}
            current.save(update_fields=["result"])
        run.result = current.result
        return True, previous


def forget_owner_consent(run, revision, previous):
    """Undo :func:`remember_owner_consent` after a definite refusal of that approve."""
    from django.db import transaction
    from workflow_runs.models import ContentFactoryRun

    with transaction.atomic():
        current = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
        result = dict(mapping(current.result))
        if result.get(APPROVED) != revision or previous == revision:
            return
        if previous is None:
            result.pop(APPROVED, None)
        else:
            result[APPROVED] = previous
        current.result = result
        current.save(update_fields=["result"])
        run.result = current.result


def projection(run, context):
    if not _setup_run(run):
        return {}
    flags = {"setupPreviewRequired": required(run)}
    if getattr(context, "organization", None) is not None:
        if preview := founder_preview(run, context.organization):
            flags["setupPreview"] = preview
    return flags


def strip_raw(value):
    """The private transport snapshot is projected only through the scope check."""
    if isinstance(value, dict):
        return {key: strip_raw(item) for key, item in value.items() if key not in {KEY, STAMP, APPROVED}}
    if isinstance(value, list):
        return [strip_raw(item) for item in value]
    return value


def artifact_for(preview, revision, artifact_id):
    if not preview or revision != preview["revision"] or not _match(IDENTIFIER, artifact_id):
        return None
    for surface in SURFACES:
        if surface not in preview:
            continue
        for viewport in VIEWPORTS:
            artifact = preview[surface][viewport]
            if artifact["artifact_id"] == artifact_id:
                return artifact
            manifest = artifact.get("review_manifest")
            if manifest and manifest["artifact_id"] == artifact_id:
                return {**manifest, "content_type": "application/json"}
    return None
