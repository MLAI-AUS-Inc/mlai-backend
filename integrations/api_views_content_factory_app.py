from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import date

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.actor_ids import actor_ids_for_user, synthetic_actor_id_for_user_id
from core.article_system import (
    article_system_ready,
    best_registry_driven_publish_target,
    recommended_next_action as derive_article_system_next_action,
    registry_target_publish_ready,
    resolve_article_system,
)
from core.content_factory_auth import content_factory_github_connection_state
from core.models import (
    ContentFactoryJob,
    ContentFactoryRun,
    ContentFactoryRunStatus,
    Organization,
    OrganizationContentConfig,
    WebsiteDesignSnapshot,
)
from content_factory.founder_journey_cohort import without_private_keys
from content_factory.portable_drafts import website_preview_delivery_mode
from content_factory.run_status_contract import ACTIVE, AWAITING
from content_factory.service_views import _serialize_content_factory_run, _sync_content_factory_run_snapshot
from content_factory.website_contract import WebsiteAuthorityError, connection_contract
from content_factory.website_connections import (
    authority_guard,
    needs_repository_authority,
    portable_run_update_allowed,
    require_unlocked_remote_call,
    scoped_run_contract,
)
from integrations import http_client as http_requests
from integrations.content_factory_contract import CONTENT_FACTORY_REQUEST_SOURCE
from integrations.services.article_generation import (
    ArticleGenerationError,
    ContentFactoryBackendUnavailableError,
    InsufficientRooPointsError,
    confirm_topic,
    publish_article_as_pr,
    set_article_delivery_mode,
    trigger_article_generation,
)
from integrations.services.daily_discovery import (
    count_enabled_daily_discovery_configs,
    enqueue_scheduled_discovery,
    get_daily_discovery_max_targets,
)
from integrations.services.github_connections import build_github_oauth_url, get_owned_org_configs
from integrations.utils import normalize_domain

logger = logging.getLogger(__name__)


# Runs whose remote record can still change, so reading one refreshes it from
# content-factory: active runs, runs awaiting the owner, and blocked runs
# (a resume reopens them). Blocked counts here on purpose; it is not active.
REMOTE_REFRESH_RUN_STATUSES = ACTIVE | AWAITING | {ContentFactoryRunStatus.BLOCKED.value}


def _ensure_actor_id(user) -> str:
    return synthetic_actor_id_for_user_id(user.pk)


def _serialize_user(user, actor_id: str) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "full_name": user.full_name,
        "avatar_url": user.avatar_url,
        "is_superuser": user.is_superuser,
        "content_factory_actor_id": actor_id,
    }


def _serialize_config(config: OrganizationContentConfig | None) -> dict | None:
    if not config or not getattr(config, "organization", None):
        return None

    org = config.organization
    article_system = resolve_article_system(config)
    registry_target = best_registry_driven_publish_target(config.publish_targets, article_system)
    registry_ready = registry_target_publish_ready(registry_target)
    active_design_snapshot = WebsiteDesignSnapshot.active_for_org(org)
    return {
        "org_id": org.id,
        "org_name": org.name,
        "domain": org.domain,
        "competitors": org.competitors or [],
        "seed_keywords": org.seed_keywords or [],
        "connected_slack_user_id": config.connected_slack_user_id,
        "default_timezone": config.default_timezone or "",
        "daily_discovery_enabled": config.daily_discovery_enabled,
        "daily_discovery_priority": config.daily_discovery_priority,
        "article_template": config.article_template,
        "design_guide": config.design_guide,
        "resource_prompt": config.resource_prompt,
        "company_context": config.company_context,
        "github_repo": config.github_repo,
        "article_delivery_mode": website_preview_delivery_mode(config, config.article_delivery_mode),
        "brand_name": config.brand_name,
        "scan_summary": config.scan_summary,
        "tech_stack": config.tech_stack or {},
        "installed_packages": config.installed_packages or {},
        "pillar_strategy": without_private_keys(config.pillar_strategy) or {},
        "build_healing_hints": config.build_healing_hints or [],
        "repo_execution_contract": config.repo_execution_contract or {},
        "article_path_pattern": config.article_path_pattern,
        "registry_path": config.registry_path,
        "publish_targets": config.publish_targets or [],
        "default_publish_target_id": config.default_publish_target_id,
        "article_system": article_system,
        "article_system_ready": article_system_ready(article_system) or registry_ready,
        "registry_driven_seo_ready": registry_ready,
        "articles_scaffolded": config.articles_scaffolded,
        "articles_scaffold_pr_url": config.articles_scaffold_pr_url,
        "articles_scaffold_preview_url": config.articles_scaffold_preview_url,
        "last_scanned_at": config.last_scanned_at.isoformat() if config.last_scanned_at else None,
        "last_scanned_sha": config.last_scanned_sha,
        "visual_context": config.visual_context or {},
        "renderer_style_profile": config.renderer_style_profile or {},
        "reference_screenshots": config.reference_screenshots or [],
        "directory_style_feedback": config.directory_style_feedback or {},
        "active_design_snapshot": active_design_snapshot.serialize() if active_design_snapshot else None,
    }


def _serialize_github_status(config: OrganizationContentConfig | None, domain: str | None) -> dict:
    connection_state = content_factory_github_connection_state(config)
    return {
        "connected": connection_state == "connected",
        "domain": domain,
        "github_repo": getattr(config, "github_repo", None) if config else None,
        "github_user_name": getattr(config, "github_user_name", None) if config else None,
        "token_valid": connection_state == "connected",
        "connection_state": connection_state,
        "credential_source": "org" if config and getattr(config, "github_token_encrypted", None) else "none",
        "expires_at": (
            config.github_token_expires_at.isoformat()
            if config and config.github_token_expires_at
            else None
        ),
    }


def _serialize_run_summary(run: ContentFactoryRun) -> dict:
    return {
        "run_id": run.run_id,
        "workflow": run.workflow,
        "domain": run.domain,
        "github_repo": run.github_repo,
        "status": run.status,
        "current_step": run.current_step,
        "approval_state": run.approval_state,
        "resume_available": run.resume_available,
        "error": run.error,
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
    }


def _get_config_for_domain(domain: str | None) -> OrganizationContentConfig | None:
    normalized = normalize_domain(domain or "")
    if not normalized:
        return None
    org = Organization.objects.filter(domain=normalized).first()
    return getattr(org, "content_config", None) if org else None


def _assert_domain_access(
    actor_ids: list[str],
    domain: str | None,
    *,
    allow_unowned: bool = False,
):
    normalized = normalize_domain(domain or "")
    if not normalized:
        return None, normalized

    config = _get_config_for_domain(normalized)
    owner = str(getattr(config, "connected_slack_user_id", "") or "").strip() if config else ""
    if owner and owner not in actor_ids:
        return Response(
            {"error": "You do not have access to this Content Factory domain."},
            status=status.HTTP_403_FORBIDDEN,
        ), normalized
    if config is None and not allow_unowned:
        return Response({"error": "Organization not found."}, status=status.HTTP_404_NOT_FOUND), normalized
    return None, normalized


def _content_factory_base_url() -> str:
    base_url = str(getattr(settings, "CONTENT_FACTORY_URL", "") or "").strip()
    if base_url:
        return base_url.rstrip("/")
    if getattr(settings, "IS_LOCAL_ENV", False):
        return "http://localhost:8001"
    raise ArticleGenerationError("CONTENT_FACTORY_URL is not configured.")


def _content_factory_headers() -> dict:
    headers = {"Content-Type": "application/json"}
    api_key = getattr(settings, "CONTENT_FACTORY_API_KEY", None)
    if api_key:
        headers["X-API-KEY"] = api_key
    return headers


def _content_factory_request(method: str, path: str, *, payload: dict | None = None):
    if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        from content_factory.service_capabilities import require_writable
        require_writable()
    require_unlocked_remote_call()
    url = f"{_content_factory_base_url()}{path}"
    request = getattr(http_requests, method.lower())
    kwargs = {"headers": _content_factory_headers(), "timeout": (3, 30)}
    if payload is not None:
        kwargs["json"] = payload
    if method.lower() == "post" and path == "/api/runs/scan" and payload is not None:
        from content_factory.dispatch_admission import post_dispatch, reserve_user_dispatch
        from content_factory.run_ownership import WIRE_REQUEST_KEY, admission_enabled
        if admission_enabled() or WIRE_REQUEST_KEY in payload:
            from content_factory.website_connections import dispatch_contract
            payload.update(dispatch_contract(payload.get("domain"), payload, action="scan"))
            admitted = reserve_user_dispatch(payload=payload, workflow="repo_scan", domain=payload.get("domain"),
                actor_id=payload.get("requested_by_slack_user_id") or payload.get("slack_user_id"))
            return post_dispatch(admitted, request, url, **kwargs)
    return request(url, **kwargs)


def _response_json(response) -> dict:
    if not response.content:
        return {}
    try:
        data = response.json()
    except ValueError:
        return {"error": response.text}
    return data if isinstance(data, dict) else {"data": data}


def _proxy_error(response):
    return Response(_response_json(response), status=response.status_code)


@contextmanager
def _run_projection_scope(run: ContentFactoryRun, payload: dict, *, action: str = "read"):
    """Keep a worker observation under the run's original website consent."""
    original = {**scoped_run_contract(run), "workflow": run.workflow}
    if portable_run_update_allowed(run, payload) or not needs_repository_authority(original):
        yield
    else:
        with authority_guard(original, action=action):
            yield


def _sync_remote_run_payload(run_id: str, payload: dict) -> ContentFactoryRun | None:
    if not isinstance(payload, dict) or not payload.get("workflow") or not payload.get("status"):
        return None

    step_states = payload.get("step_states") or payload.get("steps") or {}
    if not isinstance(step_states, dict):
        step_states = {}

    # A service credential must never turn knowledge of a remote run ID into
    # ownership or import an unknown run into this user's local history.
    run = ContentFactoryRun.objects.filter(run_id=run_id).first()
    if run is None:
        return None
    try:
        generation_aliases = {"article_generation", "direct_generate", "confirmed_topic"}
        if payload["workflow"] != run.workflow and not {payload["workflow"], run.workflow}.issubset(generation_aliases):
            raise WebsiteAuthorityError("website_run_changed", "Run workflow changed.")
        for key in ("domain", "github_repo", "slack_user_id"):
            if payload.get(key) and payload[key] != getattr(run, key):
                raise WebsiteAuthorityError("website_run_changed", "Run identity changed.")
        original_contract = connection_contract(run.run_request or {})
        for source in (payload, payload.get("run_request") or {}):
            if any(original_contract.get(key) != value for key, value in connection_contract(source).items()):
                raise WebsiteAuthorityError("website_run_changed", "Run website connection changed.")
        with _run_projection_scope(run, payload):
            sync_payload = {**payload, "run_id": run_id,
                **{key: getattr(run, key) for key in ("workflow", "domain", "github_repo", "slack_user_id")},
                "run_request": run.run_request}
            run, _created = _sync_content_factory_run_snapshot(
                run_id=run_id, data=sync_payload, step_states=step_states,
            )
    except WebsiteAuthorityError:
        # Revocation and reconnect preserve the historical row. A refresh cannot
        # resurrect it or retrofit the new connection onto its old dispatch.
        run.refresh_from_db()
    return run


def _create_local_run_placeholder(*, run_id: str, workflow: str, domain: str, github_repo: str, actor_id: str, payload: dict):
    run, _created = ContentFactoryRun.objects.update_or_create(
        run_id=run_id,
        defaults={
            "workflow": workflow or payload.get("workflow") or "unknown",
            "domain": domain or payload.get("domain") or "",
            "github_repo": github_repo or payload.get("github_repo") or "",
            "slack_user_id": actor_id,
            "status": payload.get("status") or ContentFactoryRunStatus.QUEUED,
            "current_step": payload.get("current_step") or "",
            "run_request": payload.get("run_request") or {},
            "result": payload,
            "resume_available": bool(payload.get("resume_available")),
        },
    )
    return run


def _create_job_tracking(*, run_id: str, domain: str, actor_id: str, status_value: str, request_meta: dict):
    from content_factory.run_backend_facts import update_or_create_job_facts
    update_or_create_job_facts(
        job_id=run_id,
        defaults={
            "domain": domain,
            "slack_user_id": actor_id,
            "status": status_value or "queued",
            "request_meta": request_meta,
        },
    )


def _list_from_payload(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        raw_items = value
    else:
        raw_items = str(value).replace("\n", ",").split(",")
    return [str(item).strip() for item in raw_items if str(item).strip()]


def _recommended_next_action(config: OrganizationContentConfig | None, github_status: dict) -> str:
    if not config:
        return "save_profile"
    if github_status.get("connection_state") != "connected" or not github_status.get("github_repo"):
        return "connect_github"

    article_system = resolve_article_system(config)
    scan_completed = bool(config.scan_summary or config.last_scanned_at)
    next_action = derive_article_system_next_action(scan_completed, article_system)
    if next_action == "research_article" and not (
        article_system_ready(article_system)
        or registry_target_publish_ready(best_registry_driven_publish_target(config.publish_targets, article_system))
    ):
        return "scaffold"
    return next_action


class ContentFactoryAppBootstrapView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        actor_id = _ensure_actor_id(request.user)
        actor_ids = actor_ids_for_user(request.user)
        requested_domain = normalize_domain(request.query_params.get("domain") or "")

        access_error, normalized_domain = _assert_domain_access(
            actor_ids,
            requested_domain,
            allow_unowned=False,
        )
        if access_error and requested_domain:
            return access_error

        owned_configs = list(get_owned_org_configs(actor_ids))
        active_config = _get_config_for_domain(normalized_domain) if normalized_domain else (
            owned_configs[0] if len(owned_configs) == 1 else None
        )
        active_domain = active_config.organization.domain if active_config else normalized_domain or None
        github_status = _serialize_github_status(active_config, active_domain)

        owned_domains = [_serialize_config(config) for config in owned_configs if getattr(config, "organization", None)]
        run_domain_filter = [config.organization.domain for config in owned_configs if getattr(config, "organization", None)]
        run_filter = Q(slack_user_id__in=actor_ids)
        if run_domain_filter:
            run_filter |= Q(domain__in=run_domain_filter)
        recent_runs = [
            _serialize_run_summary(run)
            for run in ContentFactoryRun.objects.filter(run_filter).order_by("-updated_at")[:10]
        ]

        return Response(
            {
                "user": _serialize_user(request.user, actor_id),
                "actor_id": actor_id,
                "active_domain": active_domain,
                "domains": owned_domains,
                "org_config": _serialize_config(active_config),
                "github_status": github_status,
                "recent_runs": recent_runs,
                "recommended_next_action": _recommended_next_action(active_config, github_status),
            },
            status=status.HTTP_200_OK,
        )


class ContentFactoryAppSettingsView(APIView):
    permission_classes = [IsAuthenticated]

    def put(self, request):
        actor_id = _ensure_actor_id(request.user)
        actor_ids = actor_ids_for_user(request.user)
        data = request.data or {}
        domain = normalize_domain(data.get("domain") or "")
        if not domain:
            return Response({"error": "domain is required"}, status=status.HTTP_400_BAD_REQUEST)

        access_error, normalized_domain = _assert_domain_access(
            actor_ids,
            domain,
            allow_unowned=True,
        )
        if access_error:
            return access_error

        competitors = _list_from_payload(data.get("competitors"))
        seed_keywords = _list_from_payload(data.get("seed_keywords"))
        daily_enabled = bool(data.get("daily_discovery_enabled"))
        article_delivery_mode = str(data.get("article_delivery_mode") or "review_draft").strip()
        if article_delivery_mode not in {"review_draft", "publish_code", "content_only", "publish_webflow"}:
            return Response({"error": "Invalid article_delivery_mode"}, status=status.HTTP_400_BAD_REQUEST)
        if daily_enabled and not (competitors or seed_keywords):
            return Response(
                {"error": "Add at least one competitor or seed keyword before enabling daily generation."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing_config = _get_config_for_domain(normalized_domain)
        if daily_enabled and not getattr(existing_config, "daily_discovery_enabled", False):
            enabled_count = count_enabled_daily_discovery_configs(
                exclude_config_id=getattr(existing_config, "id", None),
            )
            max_targets = get_daily_discovery_max_targets()
            if enabled_count >= max_targets:
                return Response(
                    {"error": f"No more than {max_targets} organizations may have daily generation enabled."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        priority = data.get("daily_discovery_priority", 0)
        try:
            priority = max(0, int(priority or 0))
        except (TypeError, ValueError):
            return Response({"error": "daily_discovery_priority must be an integer"}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            org, _created = Organization.objects.update_or_create(
                domain=normalized_domain,
                defaults={
                    "name": str(data.get("name") or data.get("brand_name") or normalized_domain).strip(),
                    "competitors": competitors,
                    "seed_keywords": seed_keywords,
                },
            )
            config, _created = OrganizationContentConfig.objects.get_or_create(organization=org)
            config.connected_slack_user_id = actor_id
            config.default_timezone = str(data.get("default_timezone") or config.default_timezone or "Australia/Melbourne")
            config.daily_discovery_enabled = daily_enabled
            config.daily_discovery_priority = priority
            config.article_delivery_mode = article_delivery_mode
            config.brand_name = str(data.get("brand_name") or "").strip() or config.brand_name
            config.company_context = str(data.get("company_context") or "").strip() or config.company_context
            github_repo = str(data.get("github_repo") or "").strip()
            if github_repo and github_repo.casefold() != str(config.github_repo or "").casefold():
                from content_factory.website_connections import bind_website
                from content_factory.website_contract import WebsiteAuthorityError
                try:
                    bind_website(config, user=request.user, repo=github_repo, expected=data)
                except WebsiteAuthorityError as exc:
                    transaction.set_rollback(True)
                    return Response(exc.as_dict(), status=exc.status)
            # Apply after any bind above: a connected website always previews,
            # so content_only is stored as review_draft.
            config.article_delivery_mode = website_preview_delivery_mode(config, config.article_delivery_mode)
            config.save()

        return Response(
            {
                "status": "updated",
                "org_config": _serialize_config(config),
                "github_status": _serialize_github_status(config, normalized_domain),
            },
            status=status.HTTP_200_OK,
        )


class ContentFactoryAppGitHubConnectView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        actor_id = _ensure_actor_id(request.user)
        actor_ids = actor_ids_for_user(request.user)
        domain = normalize_domain((request.data or {}).get("domain") or "")
        if not domain:
            return Response({"error": "domain is required"}, status=status.HTTP_400_BAD_REQUEST)

        access_error, normalized_domain = _assert_domain_access(
            actor_ids,
            domain,
            allow_unowned=True,
        )
        if access_error:
            return access_error

        org, _created = Organization.objects.get_or_create(
            domain=normalized_domain,
            defaults={"name": normalized_domain},
        )
        config, _created = OrganizationContentConfig.objects.get_or_create(organization=org)
        if not config.connected_slack_user_id:
            config.connected_slack_user_id = actor_id
            config.save(update_fields=["connected_slack_user_id", "updated_at"])

        return_url = str((request.data or {}).get("return_url") or "").strip() or None
        auth_url = build_github_oauth_url(normalized_domain, actor_id, return_url=return_url)
        return Response(
            {
                "status": "auth_started",
                "auth_url": auth_url,
                "domain": normalized_domain,
                "github_repo": config.github_repo,
                "connection_state": content_factory_github_connection_state(config),
                "credential_source": "org" if config.github_token_encrypted else "none",
            },
            status=status.HTTP_200_OK,
        )


_SCAN_ARTIFACT_FIELDS = (
    "article_template",
    "design_guide",
    "resource_prompt",
    "company_context",
    "tech_stack",
    "installed_packages",
    "pillar_strategy",
    "build_healing_hints",
    "repo_execution_contract",
    "article_path_pattern",
    "registry_path",
    "publish_targets",
    "default_publish_target_id",
    "article_system",
)


def scan_existing_artifacts(config) -> dict:
    """The config's saved artifacts that a scan reuses instead of regenerating.

    The founder-journey keys are backend bookkeeping, not strategy: they never
    reach the worker, and a strategy holding only them counts as empty, so the
    scan still generates pillars for it.
    """
    existing_artifacts = {}
    if not config:
        return existing_artifacts
    for source_field in _SCAN_ARTIFACT_FIELDS:
        value = getattr(config, source_field, None)
        if source_field == "pillar_strategy":
            value = without_private_keys(value)
        if value:
            existing_artifacts[source_field] = value
    return existing_artifacts


class ContentFactoryAppScanView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        actor_id = _ensure_actor_id(request.user)
        actor_ids = actor_ids_for_user(request.user)
        data = request.data or {}
        domain = normalize_domain(data.get("domain") or "")
        if not domain:
            return Response({"error": "domain is required"}, status=status.HTTP_400_BAD_REQUEST)

        access_error, normalized_domain = _assert_domain_access(
            actor_ids,
            domain,
            allow_unowned=False,
        )
        if access_error:
            return access_error

        config = _get_config_for_domain(normalized_domain)
        github_repo = str(data.get("github_repo") or getattr(config, "github_repo", "") or "").strip()
        if not github_repo:
            return Response({"error": "github_repo is required"}, status=status.HTTP_400_BAD_REQUEST)

        existing_artifacts = scan_existing_artifacts(config)

        payload = {
            "domain": normalized_domain,
            "github_repo": github_repo,
            "slack_user_id": actor_id,
            "requested_by_slack_user_id": actor_id,
            "request_source": CONTENT_FACTORY_REQUEST_SOURCE,
            "existing_artifacts": existing_artifacts,
            "scaffold_if_missing": bool(data.get("scaffold_if_missing", True)),
            "generate_components": bool(data.get("generate_components", True)),
            # A manual founder-tools scan is a deliberate user action — force a fresh visual
            # capture + design-snapshot re-synthesis so a website restyle flows into the org's
            # active WebsiteDesignSnapshot (and thus generated articles). force_refresh bypasses
            # the unchanged-repo SHA short-circuit and the visual-capture TTL on the scanner.
            # Automated/daily paths (article generation) don't go through this view, so they
            # stay cheap. Caller-overridable for a lightweight re-scan.
            "force_refresh": bool(data.get("force_refresh", True)),
        }

        try:
            response = _content_factory_request("post", "/api/runs/scan", payload=payload)
        except http_requests.exceptions.RequestException as exc:
            logger.warning("Content Factory scan queue failed for %s: %s", normalized_domain, exc)
            return Response(
                {"error": "Content Factory is unavailable right now.", "detail": str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ArticleGenerationError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        if response.status_code not in {200, 202}:
            return _proxy_error(response)

        result = _response_json(response)
        run_id = str(result.get("run_id") or result.get("job_id") or "").strip()
        if not run_id:
            return Response(
                {"error": "Content Factory did not return a run id."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        _create_job_tracking(
            run_id=run_id,
            domain=normalized_domain,
            actor_id=actor_id,
            status_value=result.get("status") or "queued",
            request_meta={**payload, "type": "scan"},
        )
        run = _create_local_run_placeholder(
            run_id=run_id,
            workflow=result.get("workflow") or "repo_scan",
            domain=normalized_domain,
            github_repo=github_repo,
            actor_id=actor_id,
            payload=result,
        )
        result["run"] = _serialize_run_summary(run)
        return Response(result, status=status.HTTP_202_ACCEPTED)


class ContentFactoryAppDiscoveryView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        actor_id = _ensure_actor_id(request.user)
        actor_ids = actor_ids_for_user(request.user)
        data = request.data or {}
        domain = normalize_domain(data.get("domain") or "")
        access_error, normalized_domain = _assert_domain_access(
            actor_ids,
            domain,
            allow_unowned=False,
        )
        if access_error:
            return access_error

        article_request = {
            "domain": normalized_domain,
            "request_source": CONTENT_FACTORY_REQUEST_SOURCE,
            "requested_by_slack_user_id": actor_id,
            "client_request_id": data.get("client_request_id")
            or f"web-discovery:{actor_id}:{normalized_domain}:{timezone.now().date().isoformat()}:{timezone.now().timestamp()}",
            "user_email": request.user.email,
            "user_first_name": request.user.first_name,
            "user_last_name": request.user.last_name,
            "user_avatar_url": request.user.avatar_url,
        }
        try:
            result = trigger_article_generation(
                actor_id,
                article_request,
                billing_user=request.user,
            )
            return Response(result, status=status.HTTP_202_ACCEPTED)
        except ContentFactoryBackendUnavailableError as exc:
            return Response(exc.payload, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except InsufficientRooPointsError as exc:
            return Response(exc.payload, status=status.HTTP_402_PAYMENT_REQUIRED)
        except ArticleGenerationError as exc:
            payload = getattr(exc, "payload", None)
            if isinstance(payload, dict):
                return Response(payload, status=status.HTTP_412_PRECONDITION_FAILED)
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)


class ContentFactoryAppArticleView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        actor_id = _ensure_actor_id(request.user)
        actor_ids = actor_ids_for_user(request.user)
        data = request.data or {}
        domain = normalize_domain(data.get("domain") or "")
        access_error, normalized_domain = _assert_domain_access(
            actor_ids,
            domain,
            allow_unowned=False,
        )
        if access_error:
            return access_error

        target_keyword = str(data.get("target_keyword") or data.get("confirmed_keyword") or "").strip()
        topic = str(data.get("topic") or data.get("custom_title") or target_keyword).strip()
        if not target_keyword:
            return Response({"error": "target_keyword is required"}, status=status.HTTP_400_BAD_REQUEST)

        source_run_id = str(data.get("source_run_id") or "").strip()
        delivery_mode = str(data.get("delivery_mode") or "review_draft").strip()
        try:
            if source_run_id:
                result = confirm_topic(
                    domain=normalized_domain,
                    confirmed_keyword=target_keyword,
                    slack_user_id=actor_id,
                    requested_by_slack_user_id=actor_id,
                    custom_title=str(data.get("custom_title") or topic or "").strip() or None,
                    skip_alternatives=data.get("skip_alternatives") or [],
                    source_run_id=source_run_id,
                    delivery_mode=delivery_mode,
                    delivery_mode_confirmed=True,
                    request_source=CONTENT_FACTORY_REQUEST_SOURCE,
                    billing_user=request.user,
                    expected_cost_points=data.get("expected_cost_points", data.get("expectedCostPoints")),
                    client_request_id=data.get("client_request_id"),
                )
            else:
                article_request = {
                    "domain": normalized_domain,
                    "topic": topic,
                    "target_keyword": target_keyword,
                    "context": data.get("context") or "",
                    "custom_title": data.get("custom_title") or "",
                    "delivery_mode": delivery_mode,
                    "delivery_mode_confirmed": True,
                    "request_source": CONTENT_FACTORY_REQUEST_SOURCE,
                    "requested_by_slack_user_id": actor_id,
                    "client_request_id": data.get("client_request_id")
                    or f"web-article:{actor_id}:{normalized_domain}:{target_keyword}:{timezone.now().timestamp()}",
                    "user_email": request.user.email,
                    "user_first_name": request.user.first_name,
                    "user_last_name": request.user.last_name,
                    "user_avatar_url": request.user.avatar_url,
                    **{key: data[key] for key in ("expected_cost_points", "expectedCostPoints") if key in data},
                }
                result = trigger_article_generation(
                    actor_id,
                    article_request,
                    billing_user=request.user,
                )
            return Response(result, status=status.HTTP_202_ACCEPTED)
        except ContentFactoryBackendUnavailableError as exc:
            return Response(exc.payload, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except InsufficientRooPointsError as exc:
            return Response(exc.payload, status=status.HTTP_402_PAYMENT_REQUIRED)
        except ArticleGenerationError as exc:
            payload = getattr(exc, "payload", None)
            if isinstance(payload, dict):
                if payload.get("code") in {"roo_points_quote_changed", "company_billing_founder_unavailable"}:
                    return Response(payload, status=status.HTTP_409_CONFLICT)
                return Response(payload, status=status.HTTP_412_PRECONDITION_FAILED)
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)


class ContentFactoryAppRunView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, run_id: str):
        actor_ids = actor_ids_for_user(request.user)
        refresh = str(request.query_params.get("refresh") or "").lower() in {"1", "true", "yes"}
        run = ContentFactoryRun.objects.filter(run_id=run_id).first()

        if run is None or not _run_belongs_to_actor(run, actor_ids):
            return Response({"error": "Run not found"}, status=status.HTTP_404_NOT_FOUND)

        should_fetch_remote = refresh or (run.status in REMOTE_REFRESH_RUN_STATUSES)
        if should_fetch_remote:
            try:
                response = _content_factory_request("get", f"/api/runs/{run_id}")
                if response.status_code == 200:
                    remote_payload = _response_json(response)
                    remote_run = _sync_remote_run_payload(run_id, remote_payload)
                    if remote_run and _run_belongs_to_actor(remote_run, actor_ids):
                        run = remote_run
                elif response.status_code != 404 or run is None:
                    return _proxy_error(response)
            except (http_requests.exceptions.RequestException, ArticleGenerationError) as exc:
                if run is None:
                    return Response(
                        {"error": "Content Factory run is unavailable.", "detail": str(exc)},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE,
                    )

        if not run:
            return Response({"error": "Run not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(_serialize_content_factory_run(run), status=status.HTTP_200_OK)


def _run_belongs_to_actor(run: ContentFactoryRun, actor_ids: list[str]) -> bool:
    if run.slack_user_id in actor_ids:
        return True
    config = _get_config_for_domain(run.domain)
    return bool(config and config.connected_slack_user_id in actor_ids)


class ContentFactoryAppRunArtifactsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, run_id: str):
        actor_ids = actor_ids_for_user(request.user)
        run = ContentFactoryRun.objects.filter(run_id=run_id).first()
        if run is None or not _run_belongs_to_actor(run, actor_ids):
            return Response({"error": "Run not found"}, status=status.HTTP_404_NOT_FOUND)

        try:
            response = _content_factory_request("get", f"/api/runs/{run_id}/artifacts")
            if response.status_code == 200:
                return Response(_response_json(response), status=status.HTTP_200_OK)
            if response.status_code != 404 or run is None:
                return _proxy_error(response)
        except (http_requests.exceptions.RequestException, ArticleGenerationError):
            pass

        if not run:
            return Response({"error": "Run not found"}, status=status.HTTP_404_NOT_FOUND)
        payload = _serialize_content_factory_run(run)
        return Response(
            {
                "run_id": payload["run_id"],
                "workflow": payload["workflow"],
                "artifact_root": payload["artifact_root"],
                "steps": payload["step_states"],
            },
            status=status.HTTP_200_OK,
        )


class ContentFactoryAppRunControlView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, run_id: str, action: str):
        actor_id = _ensure_actor_id(request.user)
        actor_ids = actor_ids_for_user(request.user)
        run = ContentFactoryRun.objects.filter(run_id=run_id).first()
        if run is None or not _run_belongs_to_actor(run, actor_ids):
            return Response({"error": "Run not found"}, status=status.HTTP_404_NOT_FOUND)

        if action == "delivery-mode":
            delivery_mode = str((request.data or {}).get("delivery_mode") or "").strip() or None
            try:
                return Response(set_article_delivery_mode(run_id, delivery_mode), status=status.HTTP_200_OK)
            except ArticleGenerationError as exc:
                return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)

        if action in {"promote-bundle", "publish-pr"}:
            try:
                result = publish_article_as_pr(
                    run_id,
                    slack_user_id=actor_id,
                    requested_by_slack_user_id=actor_id,
                    domain=(run.domain if run else None),
                )
                return Response(result, status=status.HTTP_200_OK)
            except ArticleGenerationError as exc:
                return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)

        if action not in {"approve", "deny", "resume"}:
            return Response({"error": "Unsupported action"}, status=status.HTTP_400_BAD_REQUEST)

        from content_factory.run_ownership import RunOwnershipConflict
        try:
            control_payload = {}
            admitted_child = None
            from content_factory.run_reconciliation import authoritative_run
            if authoritative_run(run) and action in {"approve", "deny"} and (action != "approve" or run.workflow not in {"scan", "repo_scan", "content_factory_scan"}):
                from content_factory.run_execution_control import current_execution_request
                from content_factory.run_ownership import (SCOPE_FIELDS, WIRE_REQUEST_KEY, WIRE_EXECUTION_KEY,
                    current_execution_ticket, owner_receipt, wire_identity)
                current = current_execution_request(run)
                control_payload.update({field: current[field] for field in (*SCOPE_FIELDS,
                    "configuration_revision", "github_installation_id") if field in current})
                control_payload.update({WIRE_REQUEST_KEY: wire_identity(owner_receipt(run)),
                    WIRE_EXECUTION_KEY: current_execution_ticket(run)})
            if action != "deny":
                with _run_projection_scope(run, {}, action="setup"):
                    pass
            if action == "approve":
                from content_factory.run_child_admission import prepare_scan_child_dispatch
                from content_factory.run_ownership import owner_receipt, admission_enabled
                if (owner_receipt(run) is not None or admission_enabled()) and run.workflow in {"scan", "repo_scan", "content_factory_scan"}:
                    admitted_child = prepare_scan_child_dispatch(run=run, user=request.user,
                        actor_id=actor_id, payload=control_payload)
            elif action == "resume":
                from content_factory.run_ownership import owner_receipt
                if (owner_receipt(run) or {}).get("authority", {}).get("event_protocol") == 1:
                    from content_factory.website_connections import scoped_run_contract
                    from content_factory.website_contract import connection_contract
                    if connection_contract(scoped_run_contract(run)):
                        from content_factory.website_operations import advance_workflow_attempt
                        control_payload.update(advance_workflow_attempt(run))
                    from content_factory.run_user_resume import user_resume_payload
                    command_key = request.headers.get("Idempotency-Key") or next((request.data.get(key) for key in
                        ("idempotency_key", "idempotencyKey", "clientRequestId") if request.data.get(key)), None)
                    control_payload = user_resume_payload(run=run, user=request.user,
                        command_key=command_key, payload=control_payload)
            if action == "deny" and authoritative_run(run):
                from content_factory.run_user_stop import record_user_denial
                record_user_denial(run, user=request.user, actor_id=actor_id)
            response = _content_factory_request("post", f"/api/runs/{run_id}/{action}", payload=control_payload)
        except WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=exc.status)
        except RunOwnershipConflict:
            return Response({"error": "The scan approval or current website permission changed."}, status=409)
        except (http_requests.exceptions.RequestException, ArticleGenerationError) as exc:
            return Response({"error": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        if response.status_code not in {200, 202}:
            return _proxy_error(response)

        payload = _response_json(response)
        if admitted_child is not None:
            from content_factory.run_child_admission import accept_scan_child_response
            accept_scan_child_response(admitted_child, payload, status_code=response.status_code)
        from content_factory.run_ownership import owner_receipt
        if (owner_receipt(run) or {}).get("authority", {}).get("event_protocol") == 1:
            # A transport acknowledgement cannot become lifecycle authority.
            # The appended typed events own status/steps and execution clocks.
            if action == "deny":
                from content_factory.run_owned_observations import refresh_owned_run
                refresh_owned_run(run)
            run.refresh_from_db()
            return Response(_serialize_content_factory_run(run), status=status.HTTP_200_OK)
        remote_run = _sync_remote_run_payload(run_id, payload)
        if remote_run:
            return Response(_serialize_content_factory_run(remote_run), status=status.HTTP_200_OK)

        try:
            with _run_projection_scope(run, payload):
                if action == "deny":
                    run.status = ContentFactoryRunStatus.DENIED
                elif action in {"approve", "resume"}:
                    run.status = ContentFactoryRunStatus.RUNNING
                run.resume_available = action == "resume"
                run.save(update_fields=["status", "resume_available", "updated_at"])
        except WebsiteAuthorityError as exc:
            return Response(exc.as_dict(), status=exc.status)

        return Response(payload, status=status.HTTP_200_OK)


class ContentFactoryAppDailyReplayView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        actor_id = _ensure_actor_id(request.user)
        actor_ids = actor_ids_for_user(request.user)
        data = request.data or {}
        domain = normalize_domain(data.get("domain") or "")
        access_error, normalized_domain = _assert_domain_access(
            actor_ids,
            domain,
            allow_unowned=False,
        )
        if access_error:
            return access_error

        local_date = None
        if data.get("local_date"):
            parsed = parse_date(str(data.get("local_date")))
            if not isinstance(parsed, date):
                return Response({"error": "local_date must be YYYY-MM-DD"}, status=status.HTTP_400_BAD_REQUEST)
            local_date = parsed

        result = enqueue_scheduled_discovery(
            slack_user_id=actor_id,
            domain=normalized_domain,
            local_date=local_date,
            force=bool(data.get("force", True)),
        )
        http_status = status.HTTP_202_ACCEPTED if result.get("status") == "queued" else status.HTTP_200_OK
        return Response(result, status=http_status)
