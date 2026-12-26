import json
import logging
import os
import time
from datetime import date as calendar_date, datetime, timedelta, timezone as datetime_timezone
from typing import Any, Optional
from urllib.parse import quote, urlencode

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import OperationalError, connection, transaction
from django.db.models import Q
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.views import View
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from founder_tools.my_startup.links import marketing_delivery_url

from content_factory.article_system import (
    article_system_ready,
    best_registry_driven_publish_target,
    merge_article_system,
    normalize_article_system,
    preserve_registered_publish_targets,
    registry_target_publish_ready,
    resolve_article_system,
)
from content_factory.website_connections import guarded_service_write, contract_for
from content_factory.setup_delivery_parsers import DELIVERY_PARSERS
from content_factory.article_setup_reset import (
    carry_reset_markers,
    clear_article_setup_reset_markers,
    clear_cancelled_article_setup_config,
)
from content_factory.authors import normalize_authors, org_config_author_payload
from content_factory.article_voice import article_voice_for_dispatch
from content_factory.editorial_catalog import EDIT_FIELDS, catalog_payload, merge_strategy, public_strategy
from content_factory.editorial_run_state import EditorialRunConflict, merge_editorial_run_snapshot
from content_factory.editorial_views import service_catalog_update
from content_factory.auth import content_factory_github_connection_state
from content_factory.delivery import (
    build_content_factory_preview_url,
    build_content_ready_blocks,
    build_draft_pr_created_blocks,
    build_progress_update_blocks,
    build_preview_ready_blocks,
    build_content_thread_messages,
    render_content_preview_error_page,
    render_content_preview_page,
    validate_content_factory_preview_signature,
)
from content_factory.article_publish_status import advance_publish_status
from content_factory.dispatch_binding import bind_dispatch_token_run
from content_factory.github_webhook import process_github_event, verify_github_signature
from content_factory.models import (
    ArticlePublishStatus,
    ComponentMapping,
    ContentFactoryHealingRecord,
    ContentFactoryLearningEntry,
    ContentFactoryLearningScope,
    GeneratedComponent,
    OrganizationContentConfig,
    WebsiteBaselineSnapshot,
    WebsiteDesignSnapshot,
)
from content_factory.progress import (
    live_card_summary_for_job,
    maybe_send_still_working_ping,
    upsert_live_progress_card,
)
from content_factory.run_state import (
    execution_version, stale_execution_event, merge_reliability_fields, RELIABILITY_FIELDS,
    ACTIVE_RUN_STATUSES as DURABLE_ACTIVE_RUN_STATUSES,
    ARTICLE_WORKFLOWS,
    active_retry_signal,
    clear_obsolete_active_run_blockers,
)
from content_factory.serializers import (
    ContentFactoryHealingRecordSerializer,
    ContentFactoryLearningEntrySerializer,
    GeneratedComponentListSerializer,
    GeneratedComponentSerializer,
)
from content_factory.topic_metrics import keyword_measurement_defaults, velocity_snapshot_defaults
from core.permissions import HasRooApiKey
from integrations.services.github_connections import get_owned_org_configs
from organizations.models import Organization
from workflow_runs.models import (
    ContentFactoryApprovalState,
    ContentFactoryRun,
    ContentFactoryRunStatus,
    ContentFactoryRunStep,
    ContentFactoryRunStepAttempt,
    ContentFactoryStepStatus,
)
from workflow_runs.serializers import (
    ContentFactoryRunControlSerializer,
    ContentFactoryRunSyncSerializer,
    ContentFactoryRunValleyJobSerializer,
)
from workflow_runs.sanitization import sanitize_json_for_postgres

logger = logging.getLogger(__name__)
User = get_user_model()
VALLEY_META_KEY = "_valley_meta"


def _request_value(data, *keys, default=None):
    """Read a wire field by any of its camelCase/snake_case spellings."""
    if not isinstance(data, dict):
        return default
    for key in keys:
        if key in data:
            return data.get(key)
    return default


def _bool_from_wire(value):
    """Coerce a query-string or JSON flag to a bool."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _normalize_discovery_diagnostics(value):
    if not isinstance(value, dict):
        return {}

    diagnostics = {}
    for key, raw_value in value.items():
        try:
            diagnostics[str(key)] = int(raw_value)
        except (TypeError, ValueError):
            continue
    return diagnostics


def _format_discovery_diagnostics(diagnostics):
    normalized = _normalize_discovery_diagnostics(diagnostics)
    if not normalized:
        return ""

    seed_count = normalized.get("seed_count", 0)
    competitor_count = normalized.get("competitor_count", 0)
    seed_results = (
        normalized.get("keyword_ideas_count", 0)
        + normalized.get("keyword_suggestions_count", 0)
        + normalized.get("related_keywords_count", 0)
        + normalized.get("ai_question_count", 0)
    )
    competitor_candidates = normalized.get("competitor_candidate_count", 0)
    relevance_rejections = (
        normalized.get("keyword_relevance_rejected_count", 0)
        + normalized.get("competitor_relevance_rejected_count", 0)
    )
    already_used = (
        normalized.get("written_exclusion_count", 0)
        + normalized.get("already_used_exclusion_count", 0)
        + normalized.get("semantic_dedup_exclusion_count", 0)
    )
    remaining = normalized.get("remaining_opportunity_count", normalized.get("deduplicated_count", 0))

    lines = []
    if seed_count or competitor_count:
        lines.append(
            f"Checked {seed_count} seed keywords and {competitor_count} competitors."
        )
    if seed_results or competitor_candidates:
        lines.append(
            f"Found {seed_results} seed-derived candidates and {competitor_candidates} competitor candidates."
        )
    if relevance_rejections:
        lines.append(f"Filtered out {relevance_rejections} candidates as irrelevant.")
    if already_used:
        lines.append(f"Excluded {already_used} candidates that were already used or too close to existing topics.")
    lines.append(f"{remaining} viable topics remained.")
    return "\n".join(lines)


def _scan_destination_summary(article_system, publish_targets):
    resolved = normalize_article_system(article_system)
    location = resolved.get("directory_path") or resolved.get("directory_name") or "your content directory"
    targets = [item for item in (publish_targets or []) if isinstance(item, dict)]

    registry_target = best_registry_driven_publish_target(targets, resolved)
    if registry_target:
        strategy = registry_target.get("registration_strategy") if isinstance(registry_target.get("registration_strategy"), dict) else {}
        registry_path = (
            strategy.get("registry_path")
            or registry_target.get("registry_path")
            or registry_target.get("content_source")
            or location
        )
        readiness = registry_target.get("readiness") if isinstance(registry_target.get("readiness"), dict) else {}
        if registry_target_publish_ready(registry_target):
            return (
                f"I found a registry-driven SEO system at `{registry_path}`.\n\n"
                f"Roo can publish new SEO pages by adding typed registry entries through the existing route, metadata, sitemap, and schema structure."
            )

        issues = registry_target.get("diagnostics") or strategy.get("diagnostics") or readiness.get("diagnostics") or {}
        if isinstance(issues, dict):
            issue_items = issues.get("issues") or issues.get("blocking_issues") or []
        else:
            issue_items = []
        issue_text = ""
        if issue_items:
            issue_text = "\n\nCurrent blockers: " + "; ".join(str(item).strip() for item in issue_items[:3] if str(item).strip())
        return (
            f"I found a registry-driven SEO system at `{registry_path}`, but it is not safe to patch automatically yet.{issue_text}\n\n"
            f"Roo can draft content now, or direct publish can be enabled with a resolved registry target or `.content-factory/target.yml`."
        )

    if any(
        str(item.get("kind") or "").strip() == "bundle_only_article_directory"
        or str(item.get("publish_capability") or "").strip() == "bundle_only"
        for item in targets
    ):
        return (
            f"I found a content directory at `{location}`.\n\n"
            f"Roo can draft content for it now, and direct publish can be added later with a supported target or `.content-factory/target.yml`."
        )

    if any(str(item.get("kind") or "").strip() == "hook_publish" for item in targets):
        return (
            f"I found a configured content target at `{location}`.\n\n"
            f"This repo can publish through the existing Content Factory hook configuration."
        )

    if article_system_ready(resolved):
        return (
            f"I found a ready article system at "
            f"`{location}`."
        )

    return ""


def _normalize_content_factory_domain(domain: str) -> str:
    if not domain:
        return ""
    domain = str(domain).lower().strip()
    if domain.startswith('https://'):
        domain = domain[8:]
    elif domain.startswith('http://'):
        domain = domain[7:]
    if domain.startswith('www.'):
        domain = domain[4:]
    if '/' in domain:
        domain = domain.split('/')[0]
    return domain


def _content_factory_github_auth_url(*, slack_user_id: str, domain: Optional[str] = None) -> str:
    from integrations.services.github import build_github_auth_url

    normalized_domain = _normalize_content_factory_domain(domain or "")
    return build_github_auth_url(slack_user_id or "", domain=normalized_domain or None)


def _worker_article_admission_response(request):
    """Fresh action-specific admission for the exact founder and reviewed consent."""
    from core.actor_ids import actor_ids_for_user
    from integrations.services.github_installations import resolve_user_for_actor_id
    from content_factory.activation import article_capabilities, founder_context_for_domain
    from content_factory.portable_drafts import explicit_portable_request
    from content_factory.website_contract import WebsiteAuthorityError, connection_contract
    from content_factory.website_connections import authority_guard, contract_for
    from content_factory.vibe_marketing_views import _article_capabilities_for_context, _get_config
    from founder_tools.startup_team import member_context_for_domain

    data = dict(request.query_params.items())
    domain = _normalize_content_factory_domain(data.get('domain') or '')
    repo = str(data.get('github_repo') or '').strip()
    actor = str(data.get('requested_by_slack_user_id') or data.get('slack_user_id') or '').strip()
    portable = explicit_portable_request(data)
    if not domain or not actor or (not portable and not repo):
        return Response({'code': 'article_admission_scope_required', 'detail': 'Domain, founder actor and repository (except confirmed portable drafts) are required.'}, status=400)
    user = resolve_user_for_actor_id(actor)
    if user is None or actor not in actor_ids_for_user(user):
        return Response({'code': 'article_admission_actor_invalid', 'detail': 'A valid founder actor is required.'}, status=403)
    try:
        context = founder_context_for_domain(user, domain)
    except PermissionError as exc:
        # Who was invited to an older startup may write its articles. Such a draft needs nothing of the website.
        context = member_context_for_domain(user, domain, need='write_articles') if portable else None
        if context is None:
            return Response({'code': 'article_admission_owner_invalid', 'detail': str(exc)}, status=403)
    config = _get_config(context.organization)
    try:
        expected = connection_contract(data)
        if expected or (not portable and config.website_connection_id):
            if not expected:
                # B12: Content Factory sent no identity for a connected site:
                # a protocol fault, never "Reconnect this website".
                raise WebsiteAuthorityError('callback_contract_missing', 'The reviewed connection identity is required.')
            current = config.website_connection
            if current is None or any(connection_contract(contract_for(current)).get(key) != value for key, value in expected.items() if key != 'connection_target_id'):
                raise WebsiteAuthorityError('website_connection_changed', 'The reviewed website connection changed.')
            with authority_guard({**data, 'domain': domain, 'github_repo': repo or current.github_repo}, action='portable' if portable else 'read'):
                pass
        if not portable and str(config.github_repo or '').lower() != repo.lower():
            raise WebsiteAuthorityError('repository_changed', 'This founder does not own the selected website repository.')
    except WebsiteAuthorityError as exc:
        return Response(exc.as_dict(), status=exc.status)
    capabilities = (article_capabilities(config, domain=domain, account={'saved': False, 'owned': False},
        evidence={'verified': False, 'reasonCode': 'integration_required'}) if portable
        else _article_capabilities_for_context(context, config, force=True))
    allowed = capabilities.get('canGeneratePortableDraft' if portable else 'canGenerateArticle')
    body = {'domain': context.organization.domain, 'github_repo': repo if expected else '' if portable else config.github_repo,
            'articleCapabilities': capabilities, 'delivery_mode': 'content_only' if portable else str(data.get('delivery_mode') or ''),
            **expected, 'expected_source_sha': str(data.get('expected_source_sha') or data.get('source_sha') or data.get('repo_head_sha') or '').lower()}
    if not allowed:
        body.update({'code': 'article_system_setup_blocked', 'reasonCode': capabilities.get('reasonCode'), 'detail': capabilities.get('reason')})
    return Response(body, status=200 if allowed else 409, headers={'Cache-Control': 'private, no-store'})


class ContentFactoryOrgConfigView(APIView):
    """
    GET/PUT org config for Content Factory service.
    Used by external Content Factory service to read/write organization templates.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def _normalize_domain(self, domain: str) -> str:
        """
        Strip www., https://, http://, and trailing paths from domain.
        Examples:
            https://www.mlai.au/about → mlai.au
            http://mlai.au → mlai.au
            www.mlai.au → mlai.au
        """
        if not domain:
            return domain
        
        # Remove protocol
        domain = domain.lower().strip()
        if domain.startswith('https://'):
            domain = domain[8:]
        elif domain.startswith('http://'):
            domain = domain[7:]
        
        # Remove www.
        if domain.startswith('www.'):
            domain = domain[4:]
        
        # Remove trailing path (everything after first /)
        if '/' in domain:
            domain = domain.split('/')[0]
        
        return domain

    def get(self, request):
        """
        Lookup org config by domain, github_repo, or slack_user_id query param.
        Returns 404 if organization not found.
        """
        if request.query_params.get('article_admission') == '1':
            return _worker_article_admission_response(request)
        domain = request.query_params.get('domain')
        github_repo = request.query_params.get('github_repo')
        slack_user_id = request.query_params.get('slack_user_id')
        
        org = None

        # 0. Try lookup via explicit owned-domain mapping when only slack_user_id is provided
        if slack_user_id and not github_repo and not domain:
            try:
                owned_configs = list(get_owned_org_configs(slack_user_id))
                if len(owned_configs) == 1:
                    org = owned_configs[0].organization
                elif len(owned_configs) > 1:
                    return Response(
                        {
                            'error': 'Multiple domains found for this Slack user. Please provide a domain.',
                            'requires_domain_selection': True,
                            'connected_domains': [
                                {
                                    'domain': cfg.organization.domain,
                                    'github_repo': cfg.github_repo,
                                }
                                for cfg in owned_configs
                                if cfg.organization
                            ],
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            except Exception as e:
                logger.warning(f"Error looking up owned domains for slack_user_id {slack_user_id}: {e}")

        # 1. Resolve by domain FIRST — it is the authoritative tenant key.
        #    (github_repo used to be tried first, so a stale scan hint or a repo
        #    shared across two of a founder's companies could silently bind a run
        #    to a DIFFERENT company's org, including its GitHub token + publish
        #    target.)
        domain_org = None
        if domain and not org:
            normalized_domain = self._normalize_domain(domain)
            domain_org = Organization.objects.filter(domain=normalized_domain).first()

        # 2. Collect the org(s) this github_repo is configured for. A repo can be
        #    shared by several of a founder's companies (a monorepo), so this is a
        #    set, not a single org.
        repo_org_ids = set()
        repo_org = None
        if github_repo:
            try:
                repo_qs = OrganizationContentConfig.objects.filter(github_repo=github_repo)
                if slack_user_id:
                    scoped = repo_qs.filter(
                        Q(connected_slack_user_id=slack_user_id)
                        | Q(connected_slack_user_id__isnull=True)
                    )
                    repo_qs = scoped if scoped.exists() else repo_qs
                repo_org_ids = set(repo_qs.values_list("organization_id", flat=True))
                # Deterministic pick for the repo-only case (no domain given).
                repo_config = (
                    repo_qs.select_related("organization")
                    .order_by("organization__domain", "organization_id")
                    .first()
                )
                repo_org = repo_config.organization if repo_config else None
            except Exception as e:
                logger.warning(f"Error looking up org by repo {github_repo}: {e}")

        # 3. Reconcile. Domain wins. A github_repo that is registered ONLY to other
        #    companies (its org set excludes the domain's org) is a setup conflict
        #    — a stale scan hint or a mistaken repo link — surfaced as a structured
        #    409 instead of silently switching tenants. When the domain's org is
        #    among the repo's orgs (including a legitimately shared monorepo), the
        #    domain wins with no conflict. Repo-only still resolves for scan/preflight.
        if org is None:
            if domain_org is not None:
                if repo_org_ids and domain_org.id not in repo_org_ids:
                    return Response(
                        {
                            'error': (
                                "This GitHub repository is registered to a different "
                                "company. Reconnect the repository for this website, or "
                                "switch to the company that owns it."
                            ),
                            'code': 'repo_domain_org_conflict',
                            'domain': domain_org.domain,
                            'github_repo': github_repo,
                            'repo_org_domain': repo_org.domain if repo_org else None,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                org = domain_org
            elif repo_org is not None:
                org = repo_org

        if not org:
            return Response(
                {'error': 'Organization not found. Please provide valid domain or github_repo.'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Get config if exists (might have already fetched it, but get fresh ref)
        config = getattr(org, 'content_config', None)
        active_design_snapshot = WebsiteDesignSnapshot.active_for_org(org)
        # Phase 0: surface the org's generated component LIBRARY (names + real import + assembly
        # metadata, NOT the component source which lives in the repo) so content-factory can import +
        # compose the real components for articles instead of inlining generic helpers.
        #
        # Deliberately surfaced under its OWN key (`article_component_library`), NOT `generated_components`:
        # content-factory's render pipeline already has dormant consumers that read
        # org_config["generated_components"][].import_statement (build_component_catalog /
        # _verified_import_entries). Re-using that key would silently activate them before the library
        # assembly machinery is wired (a later phase), risking unresolved/invalid shared imports in
        # otherwise self-contained articles. The library is inert until a phase explicitly reads this key.
        article_component_library = []
        if config is not None:
            for _comp in GeneratedComponent.objects.filter(
                organization_id=config.organization_id
            ).only('name', 'import_statement', 'metadata', 'source'):
                _entry = dict(_comp.metadata) if isinstance(_comp.metadata, dict) else {}
                _entry.update({
                    'name': _comp.name,
                    'import_statement': _comp.import_statement or '',
                    'source': _comp.source,
                })
                article_component_library.append(_entry)

        from founder_articles import learned
        from .content_first_article import own_words
        from .editorial_first_audience import market
        from .incident_guards import safe_template_seed
        from .portable_drafts import website_preview_delivery_mode
        response_data = {
            'org_id': org.id,
            'org_name': org.name,
            'domain': org.domain,
            'competitors': org.competitors,
            'seed_keywords': org.seed_keywords,
            'connected_slack_user_id': config.connected_slack_user_id if config else None,
            'default_timezone': config.default_timezone if config else "",
            'daily_discovery_enabled': config.daily_discovery_enabled if config else False,
            'daily_discovery_priority': config.daily_discovery_priority if config else 0,
            'article_template': safe_template_seed(config.article_template)[0] if config else None,
            'design_guide': safe_template_seed(config.design_guide)[0] if config else None,
            'resource_prompt': safe_template_seed(config.resource_prompt)[0] if config else None,
            'template_status': {field: safe_template_seed(getattr(config, field))[1]
                for field in ('article_template', 'design_guide', 'resource_prompt')} if config else {},
            'company_context': config.company_context if config else None,
            # The founder's own description, apart from the overview above that we make
            # ourselves: content-factory lets an article name what the startup offers with it.
            'startup': own_words(org, config),
            # What the founder wants in every article. They read these rules in the app and can take each one back.
            'editorial_feedback_hints': learned.rules(org),
            # A research of topics asks what people search for there.
            'country': market(org.founder_companies.exclude(location='').values_list('location', flat=True).first(), org.domain),
            'github_repo': config.github_repo if config else None,
            'article_delivery_mode': website_preview_delivery_mode(config, config.article_delivery_mode) if config else None,
            'brand_name': config.brand_name if config else None,
            'scan_summary': config.scan_summary if config else None,
            'tech_stack': config.tech_stack if config else {},
            'installed_packages': config.installed_packages if config else {},
            'pillar_strategy': public_strategy(config.pillar_strategy) if config else {},
            'build_healing_hints': config.build_healing_hints if config else [],
            'repo_execution_contract': config.repo_execution_contract if config else {},
            'article_path_pattern': config.article_path_pattern if config else None,
            'registry_path': config.registry_path if config else None,
            'publish_targets': config.publish_targets if config else [],
            'default_publish_target_id': config.default_publish_target_id if config else None,
            'article_system': resolve_article_system(config),
            # Component-reuse round-trip: feed content-factory's _hydrate_existing_artifacts so
            # the scanner's SHA short-circuit (_maybe_reuse_unchanged_scan) and component reuse
            # decision (_build_article_artifact_reuse_decision) can skip regenerating article
            # components. Lightweight by design: the setup cache carries the inventory
            # (names/paths/fingerprint), not the full component code (which lives in the repo).
            'repo_head_sha': (config.last_scanned_sha if config else None),
            'commit_sha': (config.last_scanned_sha if config else None),
            'scan_completed_at': (
                config.last_scanned_at.isoformat() if config and config.last_scanned_at else None
            ),
            'scan_request_fingerprint': (config.scan_request_fingerprint if config else ''),
            'article_system_setup_cache': (config.article_system_setup_cache if config else {}),
            'scan_artifact_cache': (config.scan_artifact_cache if config else {}),
            'framework_component_specs': (config.framework_component_specs if config else {}),
            # Opt-in gate read by content-factory (_component_library_enabled) to import + compose the
            # real component library for articles instead of inlining generic helpers.
            'use_component_library': (config.use_component_library if config else False),
            # Phase 0: the org's generated component library (names + import_statement + assembly
            # metadata). Surfaced under a dedicated key so it stays inert until article-assembly reads
            # it explicitly (see the note where article_component_library is built above).
            'article_component_library': article_component_library,
            # Live-site visual capture round-trip + first-class design snapshot. content-factory
            # reads these back to apply the target site's look to articles and the directory.
            'visual_context': (config.visual_context if config else {}),
            'renderer_style_profile': (config.renderer_style_profile if config else {}),
            'reference_screenshots': (config.reference_screenshots if config else []),
            'directory_style_feedback': (config.directory_style_feedback if config else {}),
            'active_design_snapshot': (
                active_design_snapshot.serialize() if active_design_snapshot else None
            ),
        }
        # authors + default_author_name/default_author_profile: content-factory re-fetches this
        # per run and the renderer seeds its inline author byline from the default profile.
        response_data.update(org_config_author_payload(config))
        # Read-only fallback for runs whose payload predates the voice; CF cannot write it back.
        response_data["article_voice"] = article_voice_for_dispatch(getattr(config, "pillar_strategy", None))
        response_data.update(catalog_payload(config.pillar_strategy if config else {}))

        # Opt-in heavy payload for the scan hydration path ONLY: the full stored component
        # rows (including source code), so a re-scan at an unchanged repo SHA can replay the
        # prior generation instead of regenerating ~29 components. Kept off the default
        # response — article runs fetch this config too and must stay lean — and kept off
        # `generated_components`, whose dormant render-pipeline consumers must not activate
        # (see the article_component_library note above).
        include_component_reuse = str(
            request.query_params.get('include_component_reuse') or ''
        ).strip().lower() in {'1', 'true', 'yes'}
        if include_component_reuse and config is not None:
            response_data['component_reuse_inventory'] = [
                {
                    'name': comp.name,
                    'content': comp.content,
                    'source': comp.source,
                    'original_path': comp.original_path,
                    'similarity_score': comp.similarity_score,
                    'matched_component': comp.matched_component,
                    'adaptation_notes': comp.adaptation_notes,
                    'import_statement': comp.import_statement or '',
                    'metadata': comp.metadata if isinstance(comp.metadata, dict) else {},
                }
                for comp in GeneratedComponent.objects.filter(
                    organization_id=config.organization_id
                ).order_by('name')
            ]

        if config and config.website_connection_id:
            from .website_setup_merge_proof import worker_publish_targets

            website = config.website_connection
            targets = worker_publish_targets(config)
            response_data["publish_targets"] = targets
            capabilities = website.capabilities
            if any(isinstance(row, dict) and row.get("target_id") == config.default_publish_target_id
                   and row.get("provisional") for row in targets or []):
                # A carried listing check alone cannot certify a provisional writer.
                capabilities = {**(capabilities or {}), "generationReady": False, "publishingReady": False}
            response_data["website_connection"] = {**contract_for(website), "state": website.state, "capabilities": capabilities}
            response_data.update(contract_for(website))
            if (domain and github_repo and self._normalize_domain(domain) == org.domain
                    and github_repo.casefold() == website.github_repo.casefold()):
                from .website_static_setup_review import current_review
                for prefix, tier in (("static_setup", "static_dropin"), ("model_led_setup", "agentic")):
                    merge_sha = request.query_params.get(f"{prefix}_source_sha")
                    if merge_sha and (review := current_review(website, merge_sha, tier=tier)):
                        response_data[f"{prefix}_review"] = review
                recipe_sha = request.query_params.get("model_led_setup_source_sha")
                if recipe_sha and "model_led_setup_review" not in response_data:
                    from .website_model_led_publication import publication_review
                    if publication := publication_review(website, recipe_sha):
                        prior = website.targets.filter(generation=website.generation, adapter="site_recipe_v2",
                            target_key=config.default_publish_target_id, source_sha=publication["prior_verified_sha"]).first()
                        if prior:
                            response_data["model_led_publication_review"] = publication
                            response_data["publish_targets"] = [prior.contract, *[
                                item for item in response_data["publish_targets"] or []
                                if isinstance(item, dict) and item.get("target_id") != prior.target_key]]
            latest_inventory = website.scan_snapshots.filter(generation=website.generation, evidence__has_key="repository_inventory").order_by("-created_at").first()
            response_data["repository_inventory"] = (latest_inventory.evidence or {}).get("repository_inventory") if latest_inventory else None
        return Response(response_data, status=status.HTTP_200_OK)

    @guarded_service_write("config_write", only_repository=True)
    def put(self, request):
        """
        Create org if not exists, then upsert config.
        Supports partial updates (only fields present in request are updated).
        Also handles component generation data:
        - generated_components: array of component objects to upsert
        - component_generation: summary of generation pipeline result
        - component_mapping: dict of component name -> match result
        """
        data = sanitize_json_for_postgres(request.data if isinstance(request.data, dict) else dict(request.data))
        domain = data.get('domain')
        name = data.get('name')
        
        if not domain:
            return Response(
                {'error': 'domain is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        normalized_domain = self._normalize_domain(domain)

        # Policy writes cannot partially update organisation metadata or create
        # an organisation before approval/version validation. Keep this path
        # behind the view's existing HasRooApiKey permission.
        if any(field in data for field in EDIT_FIELDS):
            return service_catalog_update(normalized_domain, data)

        # Get or create organization
        org, org_created = Organization.objects.get_or_create(
            domain=normalized_domain,
            defaults={'name': name or normalized_domain}
        )
        
        # Update org fields if provided
        org_updated = False
        competitors = data.get('competitors')
        seed_keywords = data.get('seed_keywords')

        if not org_created and name and org.name != name:
            org.name = name
            org_updated = True

        if competitors is not None:
            org.competitors = competitors
            org_updated = True

        if seed_keywords is not None:
            org.seed_keywords = seed_keywords
            org_updated = True

        if org_updated:
            org.save()

        existing_config = getattr(org, 'content_config', None)
        current_enabled = bool(getattr(existing_config, 'daily_discovery_enabled', False))
        current_priority = int(getattr(existing_config, 'daily_discovery_priority', 0) or 0)
        current_owner = str(getattr(existing_config, 'connected_slack_user_id', '') or '').strip()
        current_github_repo = str(getattr(existing_config, 'github_repo', '') or '').strip()

        if 'daily_discovery_priority' in data:
            try:
                resulting_priority = int(data.get('daily_discovery_priority'))
            except (TypeError, ValueError):
                return Response(
                    {'error': 'daily_discovery_priority must be an integer'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if resulting_priority < 0:
                return Response(
                    {'error': 'daily_discovery_priority must be 0 or greater'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            resulting_priority = current_priority

        resulting_enabled = bool(data.get('daily_discovery_enabled')) if 'daily_discovery_enabled' in data else current_enabled
        raw_owner = data.get('connected_slack_user_id') if 'connected_slack_user_id' in data else current_owner
        resulting_owner = str(raw_owner or '').strip()
        resulting_github_repo = (
            str(data.get('github_repo') or '').strip()
            if 'github_repo' in data
            else current_github_repo
        )

        from integrations.services.daily_discovery import (
            count_enabled_daily_discovery_configs,
            get_daily_discovery_max_targets,
            infer_daily_discovery_owner,
        )

        inferred_owner = infer_daily_discovery_owner(
            domain=normalized_domain,
            connected_slack_user_id=resulting_owner,
            github_repo=resulting_github_repo,
            config=existing_config,
        )

        if resulting_enabled and not inferred_owner:
            return Response(
                {'error': 'connected_slack_user_id is required when daily_discovery_enabled is true'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if resulting_enabled and not current_enabled:
            enabled_count = count_enabled_daily_discovery_configs(
                exclude_config_id=getattr(existing_config, 'id', None),
            )
            max_targets = get_daily_discovery_max_targets()
            if enabled_count >= max_targets:
                return Response(
                    {'error': f'No more than {max_targets} organizations may have daily_discovery_enabled=true'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Prepare defaults dynamically to allow partial updates
        # Only include fields that are present in the request data
        defaults = {}
        target_fields = [
            'connected_slack_user_id',
            'default_timezone',
            'daily_discovery_enabled',
            'daily_discovery_priority',
            'article_template',
            'design_guide',
            'resource_prompt',
            'company_context',
            'github_repo',
            'article_delivery_mode',
            'brand_name',
            'scan_summary',
            'tech_stack',
            'installed_packages',
            'pillar_strategy',
            'build_healing_hints',
            'repo_execution_contract',
            'article_path_pattern',
            'registry_path',
            'publish_targets',
            'default_publish_target_id',
            # Component-reuse round-trip: persist so an unchanged re-scan can short-circuit
            # and _build_article_artifact_reuse_decision can reuse components instead of
            # regenerating all ~29 on every scan.
            'scan_request_fingerprint',
            'article_system_setup_cache',
            'scan_artifact_cache',
            'framework_component_specs',
            # Opt-in gate for component-library article assembly (default off, enable per org).
            'use_component_library',
            # Live-site visual capture round-trip. Previously dropped here, which broke the
            # design-memory loop (articles/scaffold lost the target site's look).
            'visual_context',
            'renderer_style_profile',
            'reference_screenshots',
            'directory_style_feedback',
            'authors',
            'default_author_id',
        ]

        for field in target_fields:
            if field in data:
                defaults[field] = data[field]

        # Normalize author records to the canonical stored shape so the GET response and the
        # article-generation payload stay consistent regardless of how the caller shaped them.
        if 'authors' in defaults:
            defaults['authors'] = normalize_authors(defaults['authors'])
        if 'default_author_id' in defaults:
            defaults['default_author_id'] = str(defaults['default_author_id'] or '').strip()
        if 'article_delivery_mode' in defaults:
            # A connected website always previews; never store content_only for it.
            from .portable_drafts import website_preview_delivery_mode
            defaults['article_delivery_mode'] = website_preview_delivery_mode(
                existing_config, defaults['article_delivery_mode'])

        scan_head_sha = str(data.get('repo_head_sha') or data.get('commit_sha') or '').strip()
        scan_timestamp = timezone.now()
        if scan_head_sha:
            defaults['last_scanned_sha'] = scan_head_sha
            defaults['last_scanned_at'] = scan_timestamp

        if 'connected_slack_user_id' in defaults:
            defaults['connected_slack_user_id'] = resulting_owner or None
        if resulting_enabled and inferred_owner:
            defaults['connected_slack_user_id'] = inferred_owner
        if 'daily_discovery_priority' in data:
            defaults['daily_discovery_priority'] = resulting_priority

        if 'article_system' in data:
            existing_config = getattr(org, 'content_config', None)
            raw_article_system = getattr(existing_config, 'article_system', None)
            raw_article_system = raw_article_system if isinstance(raw_article_system, dict) else {}
            current_article_system = resolve_article_system(existing_config)
            # An article-setup reset must survive the org-config PUT every scan issues:
            # merge/normalize drop the reset watermark + tombstones, silently un-resetting
            # the wizard (the reset keys only live on the RAW stored dict).
            defaults['article_system'] = carry_reset_markers(
                raw_article_system,
                merge_article_system(current_article_system, data.get('article_system')),
            )
            if scan_head_sha:
                scan_default_branch = str(data.get('default_branch') or data.get('defaultBranch') or '').strip()
                scan_state = {
                    'githubRepo': str(data.get('github_repo') or resulting_github_repo or '').strip(),
                    'github_repo': str(data.get('github_repo') or resulting_github_repo or '').strip(),
                    'defaultBranch': scan_default_branch,
                    'default_branch': scan_default_branch,
                    'defaultBranchSha': scan_head_sha,
                    'default_branch_sha': scan_head_sha,
                    'repoHeadSha': scan_head_sha,
                    'repo_head_sha': scan_head_sha,
                    'status': 'completed',
                    'article_system_readiness': data.get('article_system_readiness') if isinstance(data.get('article_system_readiness'), dict) else {},
                    'publish_targets': data.get('publish_targets') if isinstance(data.get('publish_targets'), list) else [],
                    'completedAt': scan_timestamp.isoformat(),
                    'completed_at': scan_timestamp.isoformat(),
                    'updatedAt': scan_timestamp.isoformat(),
                    'updated_at': scan_timestamp.isoformat(),
                }
                defaults['article_system']['scan'] = {
                    **dict(current_article_system.get('scan') or {}),
                    **{key: value for key, value in scan_state.items() if value not in (None, '')},
                }

        # Mirror the article_system protection above for publish targets. This PUT
        # is a second write path (alongside the scan callback) and a routine scan
        # recomputes an empty publish_targets list when it cannot re-derive the
        # safe target. Without this guard, an empty incoming list silently unlinks
        # publishing — wiping a previously-registered, high-confidence target even
        # though the article surface is still live. Preserve the registered target
        # unless the article system is genuinely no longer ready.
        if 'publish_targets' in defaults:
            existing_config = getattr(org, 'content_config', None)
            resulting_article_system = (
                defaults['article_system']
                if 'article_system' in defaults
                else resolve_article_system(existing_config)
            )
            existing_default_id = getattr(existing_config, 'default_publish_target_id', None)
            incoming_default_id = (
                defaults['default_publish_target_id']
                if 'default_publish_target_id' in defaults
                else existing_default_id
            )
            persisted_targets, persisted_default_id = preserve_registered_publish_targets(
                incoming_targets=defaults.get('publish_targets'),
                incoming_default_id=incoming_default_id,
                existing_targets=getattr(existing_config, 'publish_targets', None),
                existing_default_id=existing_default_id,
                article_system=resulting_article_system,
            )
            if persisted_targets != (defaults.get('publish_targets') or []):
                defaults['publish_targets'] = persisted_targets
                defaults['default_publish_target_id'] = persisted_default_id

        # Serialize policy edits and scan refreshes on the owning organization.
        # The catalog lives with content strategy but generated pillars cannot
        # replace it, including when a scan returns a stale snapshot.
        with transaction.atomic():
            Organization.objects.select_for_update().get(pk=org.pk)
            current_config = OrganizationContentConfig.objects.filter(organization=org).first()
            current_strategy = current_config.pillar_strategy if current_config else {}
            if 'pillar_strategy' in defaults:
                from .research_workspace import GENERATED_STRATEGY_KEYS, research_paused
                if research_paused(current_config):
                    defaults["pillar_strategy"] = {
                        key: value for key, value in (defaults["pillar_strategy"] or {}).items()
                        if key not in GENERATED_STRATEGY_KEYS
                    }
                defaults['pillar_strategy'] = merge_strategy(current_strategy, defaults['pillar_strategy'])
            from .incident_guards import protect_certified_config
            defaults = protect_certified_config(current_config, defaults, sha=scan_head_sha)
            config, config_created = OrganizationContentConfig.objects.update_or_create(
                organization=org, defaults=defaults,
            )
        
        # Handle generated_components array
        generated_components_data = data.get('generated_components', [])
        components_created = 0
        components_updated = 0
        
        for comp_data in generated_components_data:
            comp_name = comp_data.get('name')
            if not comp_name:
                continue
            
            comp_defaults = {
                'content': comp_data.get('content', ''),
                'source': comp_data.get('source', 'generated'),
                'original_path': comp_data.get('original_path'),
                'similarity_score': comp_data.get('similarity_score', 0.0),
                'matched_component': comp_data.get('matched_component'),
                'adaptation_notes': comp_data.get('adaptation_notes', ''),
            }
            # Article-assembly metadata (Phase 0): persist the component's real import + spec so the
            # org-config GET can surface them for library-based article composition. Only (re)write
            # them when the payload actually carries the keys — a reuse-path PUT (SHA unchanged) sends
            # the lightweight inventory without them, and must not clobber a previously-captured library.
            if 'import_statement' in comp_data:
                comp_defaults['import_statement'] = comp_data.get('import_statement') or ''
            if 'metadata' in comp_data:
                comp_defaults['metadata'] = comp_data.get('metadata') or {}

            _, created = GeneratedComponent.objects.update_or_create(
                organization=org,
                name=comp_name,
                defaults=comp_defaults
            )
            
            if created:
                components_created += 1
            else:
                components_updated += 1
        
        # Handle component_generation summary and component_mapping
        component_generation = data.get('component_generation', {})
        component_mapping_data = data.get('component_mapping', {})
        
        if component_generation or component_mapping_data:
            mapping_defaults = {
                'mapping_data': component_mapping_data,
            }
            
            # Extract stats from component_generation
            if component_generation:
                mapping_defaults['generation_status'] = component_generation.get('status')
                mapping_defaults['design_guide_path'] = component_generation.get('design_guide_path')
                mapping_defaults['failed_components'] = component_generation.get('failed_components', [])
                
                # Calculate totals from component_generation
                generated = component_generation.get('components_generated', 0)
                adapted = component_generation.get('components_adapted', 0)
                mapping_defaults['generated_count'] = generated
                mapping_defaults['matched_count'] = adapted
                mapping_defaults['total_components'] = generated + adapted
                
                # Storage info
                storage = component_generation.get('storage', {})
                if storage:
                    mapping_defaults['storage_local_path'] = storage.get('local_path')
                    mapping_defaults['storage_pr_url'] = storage.get('pr_url')
                    mapping_defaults['storage_branch_url'] = storage.get('branch_url')
            
            ComponentMapping.objects.update_or_create(
                organization=org,
                defaults=mapping_defaults
            )

        # Handle a first-class design snapshot: deactivate the prior active snapshot and
        # create a new active one. This is the durable, versioned design contract consumed
        # by article generation and directory scaffolding.
        design_snapshot_data = data.get('design_snapshot')
        if isinstance(design_snapshot_data, dict) and design_snapshot_data:
            captured_raw = design_snapshot_data.get('captured_at')
            captured_at = parse_datetime(captured_raw) if isinstance(captured_raw, str) else None
            try:
                schema_version = int(design_snapshot_data.get('schema_version') or 1)
            except (TypeError, ValueError):
                schema_version = 1
            with transaction.atomic():
                WebsiteDesignSnapshot.objects.filter(
                    organization=org, is_active=True
                ).update(is_active=False, status='superseded')
                WebsiteDesignSnapshot.objects.create(
                    organization=org,
                    is_active=True,
                    status='active',
                    schema_version=schema_version,
                    domain=str(design_snapshot_data.get('domain') or org.domain or '')[:255],
                    github_repo=str(
                        design_snapshot_data.get('github_repo')
                        or resulting_github_repo
                        or ''
                    )[:255],
                    repo_head_sha=str(
                        design_snapshot_data.get('repo_head_sha') or scan_head_sha or ''
                    )[:40],
                    source_urls=design_snapshot_data.get('source_urls') or [],
                    screenshot_urls=design_snapshot_data.get('screenshot_urls') or [],
                    captured_at=captured_at,
                    spec=design_snapshot_data.get('spec') or {},
                    design_spec_md=str(design_snapshot_data.get('design_spec_md') or ''),
                )

        status_text = 'created' if org_created else 'updated'
        
        response_data = {
            'status': status_text,
            'org_id': org.id,
            'org_name': org.name,
            'domain': org.domain,
        }
        
        # Include component stats if components were processed
        if generated_components_data:
            response_data['components'] = {
                'created': components_created,
                'updated': components_updated,
                'total': len(generated_components_data)
            }
        
        return Response(response_data, status=status.HTTP_201_CREATED if org_created else status.HTTP_200_OK)


class ContentFactoryHealingRecordView(APIView):
    """
    GET/POST reusable healing records for Content Factory publish-time verification.
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @staticmethod
    def _normalize_domain(domain: str) -> str:
        if not domain:
            return domain
        domain = domain.lower().strip()
        if domain.startswith('https://'):
            domain = domain[8:]
        elif domain.startswith('http://'):
            domain = domain[7:]
        if domain.startswith('www.'):
            domain = domain[4:]
        if '/' in domain:
            domain = domain.split('/')[0]
        return domain

    def get(self, request):
        records = ContentFactoryHealingRecord.objects.all()
        domain = self._normalize_domain(request.query_params.get("domain") or "")
        github_repo = str(request.query_params.get("github_repo") or "").strip()
        failure_kind = str(request.query_params.get("failure_kind") or "").strip()
        failure_family_key = str(request.query_params.get("failure_family_key") or "").strip()
        framework = str(request.query_params.get("framework") or "").strip()
        promotion_state = str(request.query_params.get("promotion_state") or "").strip()
        limit_raw = str(request.query_params.get("limit") or "").strip()

        if domain:
            records = records.filter(domain=domain)
        if github_repo:
            records = records.filter(github_repo=github_repo)
        if failure_kind:
            records = records.filter(failure_kind=failure_kind)
        if failure_family_key:
            records = records.filter(failure_family_key=failure_family_key)
        if framework:
            records = records.filter(framework=framework)
        if promotion_state:
            records = records.filter(promotion_state=promotion_state)

        limit = 50
        if limit_raw:
            try:
                limit = max(1, min(int(limit_raw), 200))
            except ValueError:
                limit = 50

        serializer = ContentFactoryHealingRecordSerializer(records.order_by("-updated_at")[:limit], many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request):
        payload = dict(request.data or {})
        if "domain" in payload:
            payload["domain"] = self._normalize_domain(payload.get("domain"))

        serializer = ContentFactoryHealingRecordSerializer(data=payload)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        domain = data["domain"]
        github_repo = data.get("github_repo") or ""
        failure_kind = data["failure_kind"]
        failure_family_key = data["failure_family_key"]
        organization = Organization.objects.filter(domain=domain).first()

        defaults = {
            "organization": organization,
            "exact_signature": data.get("exact_signature") or "",
            "summary": data.get("summary") or "",
            "normalized_failure": data.get("normalized_failure") or {},
            "changed_files": data.get("changed_files") or [],
            "patch_manifest": data.get("patch_manifest") or {},
            "validation_results": data.get("validation_results") or {},
            "evidence_artifacts": data.get("evidence_artifacts") or {},
            "snippet_or_rule": data.get("snippet_or_rule") or "",
            "applies_to": data.get("applies_to") or [],
            "promoted_payload": data.get("promoted_payload") or {},
            "promotion_state": data.get("promotion_state") or "candidate",
            "latest_run_id": data.get("latest_run_id") or "",
        }

        record, created = ContentFactoryHealingRecord.objects.update_or_create(
            domain=domain,
            github_repo=github_repo,
            failure_kind=failure_kind,
            failure_family_key=failure_family_key,
            framework=data.get("framework") or "",
            defaults=defaults,
        )
        response_payload = ContentFactoryHealingRecordSerializer(record).data
        response_payload["sync_status"] = "created" if created else "updated"
        return Response(
            response_payload,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class ContentFactoryLearningEntryView(APIView):
    """
    GET/POST entries for Content Factory's durable learning stores
    (error_fix_pairs, build_failures). Entries are opaque payloads keyed by
    (store, scope, repo_name, framework, entry_key); all merge semantics live
    in Content Factory, this endpoint only persists.
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    MAX_BATCH = 200

    def get(self, request):
        store = str(request.query_params.get("store") or "").strip()
        if not store:
            return Response(
                {"error": "store query parameter is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        entries = ContentFactoryLearningEntry.objects.filter(store=store)

        scope = str(request.query_params.get("scope") or "").strip()
        repo_name = str(request.query_params.get("repo_name") or "").strip()
        framework = str(request.query_params.get("framework") or "").strip()
        entry_key = str(request.query_params.get("entry_key") or "").strip()
        limit_raw = str(request.query_params.get("limit") or "").strip()

        if scope:
            entries = entries.filter(scope=scope)
        if repo_name:
            entries = entries.filter(repo_name=repo_name)
        if framework:
            entries = entries.filter(framework=framework)
        if entry_key:
            entries = entries.filter(entry_key=entry_key)

        limit = 200
        if limit_raw:
            try:
                limit = max(1, min(int(limit_raw), 1000))
            except ValueError:
                limit = 200

        serializer = ContentFactoryLearningEntrySerializer(entries.order_by("-updated_at")[:limit], many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        raw_entries = body.get("entries")
        if raw_entries is None:
            raw_entries = [body]
        if not isinstance(raw_entries, list) or not raw_entries:
            return Response(
                {"error": "expected an entry object or {\"entries\": [...]}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(raw_entries) > self.MAX_BATCH:
            return Response(
                {"error": f"batch too large (max {self.MAX_BATCH} entries)"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = ContentFactoryLearningEntrySerializer(data=raw_entries, many=True)
        serializer.is_valid(raise_exception=True)

        results = []
        created_count = 0
        for data in serializer.validated_data:
            payload = data.get("payload") or {}
            try:
                occurrences = int(payload.get("occurrences") or data.get("occurrences") or 1)
            except (TypeError, ValueError):
                occurrences = 1
            record, created = ContentFactoryLearningEntry.objects.update_or_create(
                store=data["store"],
                scope=data.get("scope") or ContentFactoryLearningScope.REPO,
                repo_name=data.get("repo_name") or "",
                framework=data.get("framework") or "",
                entry_key=data["entry_key"],
                defaults={"payload": payload, "occurrences": occurrences},
            )
            if created:
                created_count += 1
            item = ContentFactoryLearningEntrySerializer(record).data
            item["sync_status"] = "created" if created else "updated"
            results.append(item)

        return Response(
            {"results": results, "created": created_count, "updated": len(results) - created_count},
            status=status.HTTP_201_CREATED if created_count else status.HTTP_200_OK,
        )


class ContentFactoryComponentsView(APIView):
    """
    GET components for an organization.
    Path: GET /api/content-factory/org/components?domain=mlai.au
    Optional filters: name (partial match), source (generated/adapted)
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def _normalize_domain(self, domain: str) -> str:
        """Same domain normalization as ContentFactoryOrgConfigView."""
        if not domain:
            return domain
        domain = domain.lower().strip()
        if domain.startswith('https://'):
            domain = domain[8:]
        elif domain.startswith('http://'):
            domain = domain[7:]
        if domain.startswith('www.'):
            domain = domain[4:]
        if '/' in domain:
            domain = domain.split('/')[0]
        return domain

    def get(self, request):
        domain = request.query_params.get('domain')
        name_filter = request.query_params.get('name')
        source_filter = request.query_params.get('source')
        
        if not domain:
            return Response(
                {'error': 'domain query parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        normalized_domain = self._normalize_domain(domain)
        
        try:
            org = Organization.objects.get(domain=normalized_domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': 'Organization not found', 'domain': domain},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Build component queryset with filters
        components = GeneratedComponent.objects.filter(organization=org)
        
        if name_filter:
            components = components.filter(name__icontains=name_filter)
        
        if source_filter:
            components = components.filter(source=source_filter)
        
        # Get mapping stats if exists
        mapping_stats = {
            'matched_count': 0,
            'generated_count': 0,
            'total': 0
        }
        
        try:
            mapping = org.component_mapping
            mapping_stats = {
                'matched_count': mapping.matched_count,
                'generated_count': mapping.generated_count,
                'total': mapping.total_components
            }
        except ComponentMapping.DoesNotExist:
            pass
        
        # Get last updated timestamp from most recently updated component
        last_updated = None
        latest_component = components.order_by('-updated_at').first()
        if latest_component:
            last_updated = latest_component.updated_at.isoformat()
        
        # Serialize components (lightweight, without content)
        serializer = GeneratedComponentListSerializer(components, many=True)
        
        return Response({
            'domain': org.domain,
            'org_id': org.id,
            'component_count': components.count(),
            'last_updated': last_updated,
            'components': serializer.data,
            'mapping': mapping_stats
        }, status=status.HTTP_200_OK)


class ContentFactoryComponentDetailView(APIView):
    """
    GET a single component by name for an organization.
    Path: GET /api/content-factory/org/components/<name>?domain=mlai.au
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def _normalize_domain(self, domain: str) -> str:
        """Same domain normalization as ContentFactoryOrgConfigView."""
        if not domain:
            return domain
        domain = domain.lower().strip()
        if domain.startswith('https://'):
            domain = domain[8:]
        elif domain.startswith('http://'):
            domain = domain[7:]
        if domain.startswith('www.'):
            domain = domain[4:]
        if '/' in domain:
            domain = domain.split('/')[0]
        return domain

    def get(self, request, name):
        domain = request.query_params.get('domain')
        
        if not domain:
            return Response(
                {'error': 'domain query parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        normalized_domain = self._normalize_domain(domain)
        
        try:
            org = Organization.objects.get(domain=normalized_domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': 'Organization not found', 'domain': domain},
                status=status.HTTP_404_NOT_FOUND
            )
        
        try:
            component = GeneratedComponent.objects.get(organization=org, name=name)
        except GeneratedComponent.DoesNotExist:
            return Response(
                {'error': 'Component not found', 'name': name, 'domain': domain},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Serialize with full content
        serializer = GeneratedComponentSerializer(component)
        
        return Response(serializer.data, status=status.HTTP_200_OK)


class ContentFactoryTokenView(APIView):
    """Issue an ephemeral selected-repository token for an exact connection generation.

    GET requires domain, website_connection_id and connection_generation. Write
    credentials additionally require permission_mode=write and a mutation action.
    Legacy OAuth credentials never override a denied or missing website grant.
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def _normalize_domain(self, domain: str) -> str:
        if not domain:
            return domain
        domain = domain.lower().strip()
        if domain.startswith('https://'):
            domain = domain[8:]
        elif domain.startswith('http://'):
            domain = domain[7:]
        if domain.startswith('www.'):
            domain = domain[4:]
        if '/' in domain:
            domain = domain.split('/')[0]
        return domain

    def get(self, request):
        from .website_tokens import issue_website_token
        return issue_website_token(request)


class ContentFactoryGitHubStatusView(APIView):
    """
    Check GitHub connection status for an organization/domain.

    GET /api/content-factory/org/github-status?domain=mlai.au

    Returns:
        {
            "connected": true/false,
            "github_repo": "owner/repo",
            "github_user_name": "username",
            "token_valid": true/false,
            "expires_at": "2024-01-16T12:00:00Z" (optional)
        }
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        domain = request.query_params.get('domain')
        slack_user_id = str(request.query_params.get('slack_user_id') or '').strip()

        if not domain:
            return Response(
                {'error': 'domain query parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        normalized_domain = _normalize_content_factory_domain(domain)

        try:
            org = Organization.objects.get(domain=normalized_domain)
        except Organization.DoesNotExist:
            return Response({
                'connected': False,
                'domain': normalized_domain,
                'message': 'Organization not found. Please set up the organization first.'
            }, status=status.HTTP_200_OK)

        from integrations.services.article_generation import resolve_content_factory_connection_for_domain

        connection_details = resolve_content_factory_connection_for_domain(
            normalized_domain,
            slack_user_id or None,
        )
        config = connection_details.get('config') or getattr(org, 'content_config', None)

        if not config and not connection_details.get('github_repo'):
            return Response({
                'connected': False,
                'domain': normalized_domain,
                'github_repo': None,
                'message': 'No GitHub token configured for this organization.'
            }, status=status.HTTP_200_OK)

        token_valid = not bool(connection_details.get('needs_github_auth'))

        response_data = {
            'connected': token_valid,
            'domain': normalized_domain,
            'github_repo': connection_details.get('github_repo') or getattr(config, 'github_repo', None),
            'github_user_name': getattr(config, 'github_user_name', None),
            'token_valid': token_valid,
            'connection_state': connection_details.get('connection_state'),
            'credential_source': connection_details.get('credential_source') or 'none',
        }

        if config.github_token_expires_at:
            response_data['expires_at'] = config.github_token_expires_at.isoformat()

        return Response(response_data, status=status.HTTP_200_OK)


class ContentFactoryGitHubReconnectView(APIView):
    """
    Start or confirm the Content Factory GitHub reconnect flow for a domain.
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        domain = request.data.get('domain')
        slack_user_id = str(request.data.get('slack_user_id') or '').strip()
        github_repo = str(request.data.get('github_repo') or '').strip() or None
        trigger = str(request.data.get('trigger') or 'manual').strip() or 'manual'
        pending_action = request.data.get('pending_action')

        normalized_domain = _normalize_content_factory_domain(domain)
        if not normalized_domain and not slack_user_id:
            return Response(
                {'error': 'domain or slack_user_id is required'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from integrations.services.article_generation import resolve_content_factory_connection_for_domain

        connection_details = (
            resolve_content_factory_connection_for_domain(
                normalized_domain,
                slack_user_id or None,
            )
            if normalized_domain
            else {
                'github_repo': github_repo,
                'connection_state': 'auth_required',
                'credential_source': 'none',
            }
        )

        resolved_repo = github_repo or (
            str(connection_details.get('github_repo') or '').strip() or None
        )
        connection_state = connection_details.get('connection_state') or 'auth_required'
        auth_url = _content_factory_github_auth_url(
            slack_user_id=slack_user_id,
            domain=normalized_domain or None,
        )

        response_payload = {
            'domain': normalized_domain or None,
            'github_repo': resolved_repo,
            'connection_state': connection_state,
            'credential_source': connection_details.get('credential_source') or 'none',
            'trigger': trigger,
            'pending_action': pending_action,
        }

        if connection_state == 'connected':
            response_payload.update(
                {
                    'status': 'already_connected',
                    'message': f"GitHub is already connected for {normalized_domain}.",
                }
            )
            return Response(response_payload, status=status.HTTP_200_OK)

        if connection_state == 'repo_selection_required':
            message = (
                f"GitHub is connected for {normalized_domain}, but Roo still needs a repository selected."
            )
        elif normalized_domain:
            message = f"GitHub needs to be connected for {normalized_domain} before Roo can continue."
        else:
            message = "GitHub needs to be connected before Roo can continue."

        response_payload.update(
            {
                'status': 'auth_started',
                'auth_url': auth_url,
                'message': message,
            }
        )
        return Response(response_payload, status=status.HTTP_200_OK)


class ScheduledDiscoveryReplayView(APIView):
    """
    Force a scheduled discovery enqueue for a specific user/domain/date.
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        from integrations.services.daily_discovery import enqueue_scheduled_discovery

        domain = request.data.get("domain")
        slack_user_id = request.data.get("slack_user_id")
        local_date_raw = request.data.get("local_date")
        force = bool(request.data.get("force"))

        if not domain or not slack_user_id:
            return Response(
                {"error": "domain and slack_user_id are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        local_date = None
        if local_date_raw:
            try:
                local_date = calendar_date.fromisoformat(str(local_date_raw))
            except ValueError:
                return Response(
                    {"error": "local_date must use YYYY-MM-DD format"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        result = enqueue_scheduled_discovery(
            slack_user_id=slack_user_id,
            domain=domain,
            local_date=local_date,
            force=force,
        )
        result_status = str(result.get("status") or "").strip().lower()
        http_status = status.HTTP_202_ACCEPTED if result_status == "queued" else status.HTTP_200_OK
        return Response(result, status=http_status)


class ResearchAutomationView(APIView):
    """Create or update a scheduled research automation and notification route."""

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        from content_factory.models import NotificationChannelType, NotificationConsentState
        from integrations.services.research_automations import create_or_update_research_automation

        domain = str(request.data.get("domain") or "").strip()
        channel_type = str(request.data.get("channel_type") or "").strip().lower()
        route_id = str(request.data.get("route_id") or request.data.get("email") or request.data.get("phone") or "").strip()
        timezone_name = str(request.data.get("timezone") or "Australia/Melbourne").strip()
        frequency_per_day = request.data.get("frequency_per_day") or request.data.get("frequency") or 1
        local_send_times = request.data.get("local_send_times") or []
        name = str(request.data.get("name") or "").strip()
        consented = bool(request.data.get("consented") or request.data.get("verified"))
        user = None

        if not domain:
            return Response({"error": "domain is required"}, status=status.HTTP_400_BAD_REQUEST)
        if channel_type not in NotificationChannelType.values:
            return Response(
                {"error": "channel_type must be slack, whatsapp, or email"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not route_id:
            return Response({"error": "route_id is required"}, status=status.HTTP_400_BAD_REQUEST)
        if local_send_times is not None and not isinstance(local_send_times, list):
            return Response({"error": "local_send_times must be a list"}, status=status.HTTP_400_BAD_REQUEST)

        user_email = str(request.data.get("user_email") or (route_id if channel_type == "email" else "") or "").strip().lower()
        if user_email:
            UserModel = get_user_model()
            user, _created = UserModel.objects.get_or_create(email=user_email, defaults={"is_active": True})

        try:
            automation = create_or_update_research_automation(
                domain=domain,
                channel_type=channel_type,
                route_id=route_id,
                user=user,
                timezone_name=timezone_name,
                frequency_per_day=int(frequency_per_day),
                local_send_times=local_send_times,
                consent_state=(
                    NotificationConsentState.ACTIVE
                    if consented
                    else NotificationConsentState.PENDING
                ),
                name=name,
            )
        except Organization.DoesNotExist:
            return Response({"error": "Organization not found"}, status=status.HTTP_404_NOT_FOUND)
        except (TypeError, ValueError) as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        channel = automation.notification_channel
        return Response(
            {
                "status": "active" if channel.consent_state == NotificationConsentState.ACTIVE else "pending_consent",
                "automation_id": str(automation.id),
                "channel_id": str(channel.id),
                "channel_type": channel.channel_type,
                "consent_state": channel.consent_state,
                "timezone": automation.timezone,
                "frequency_per_day": automation.frequency_per_day,
                "local_send_times": automation.local_send_times,
            },
            status=status.HTTP_201_CREATED,
        )


class ResearchAutomationActionView(APIView):
    """Public signed action endpoint for email, WhatsApp, and Slack action URLs."""

    authentication_classes = []
    permission_classes = []

    def get(self, request):
        token = self._token(request)
        if not token:
            return Response({"error": "token is required"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            from integrations.services.notification_adapters import preview_automation_action_token

            preview = preview_automation_action_token(token)
        except signing.BadSignature:
            return Response({"error": "Invalid or expired action token"}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.warning("Research automation action preview failed: %s", exc)
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if preview.get("confirmation_required"):
            return render(
                request,
                "content_factory/automation_action_confirm.html",
                {"token": token, **preview},
            )
        return self._handle(request, token=token)

    def post(self, request):
        token = self._token(request)
        if not token:
            return Response({"error": "token is required"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            from integrations.services.notification_adapters import preview_automation_action_token

            preview = preview_automation_action_token(token)
        except signing.BadSignature:
            return Response({"error": "Invalid or expired action token"}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.warning("Research automation action preview failed: %s", exc)
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return self._handle(
            request,
            token=token,
            render_browser_result=bool(preview.get("confirmation_required")),
        )

    @staticmethod
    def _token(request) -> str:
        return str(request.query_params.get("token") or request.data.get("token") or "").strip()

    def _handle(self, request, *, token: str, render_browser_result: bool = False):
        from django.core import signing as django_signing
        from integrations.services.notification_adapters import handle_automation_action_token

        try:
            result = handle_automation_action_token(token)
        except django_signing.BadSignature:
            return Response({"error": "Invalid or expired action token"}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.warning("Research automation action failed: %s", exc)
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if render_browser_result:
            job_id = str(result.get("job_id") or result.get("run_id") or "").strip()
            frontend_base = str(getattr(settings, "FOUNDER_TOOLS_URL", "") or "").rstrip("/")
            if job_id and frontend_base:
                query = urlencode({"automationAction": "started"})
                return HttpResponseRedirect(
                    marketing_delivery_url(f"{frontend_base}/founder-tools/marketing/runs/{job_id}?{query}")
                )
            return render(
                request,
                "content_factory/automation_action_complete.html",
                {"result": result},
            )
        return Response(result, status=status.HTTP_200_OK)


class NotificationChannelEmailVerifyView(APIView):
    """Public signed magic-link endpoint that activates an email channel."""

    authentication_classes = []
    permission_classes = []

    def get(self, request):
        from django.core import signing as django_signing
        from integrations.services.notification_channels import (
            ChannelActionError,
            handle_email_verification_token,
        )

        token = str(request.query_params.get("token") or "").strip()
        result = "invalid"
        if token:
            try:
                handle_email_verification_token(token)
                result = "verified"
            except django_signing.SignatureExpired:
                result = "expired"
            except (django_signing.BadSignature, ChannelActionError):
                result = "invalid"
        frontend_base = ""
        for setting_name in ("FOUNDER_TOOLS_URL", "VIBE_RAISING_URL", "DEFAULT_FRONTEND_URL"):
            value = str(getattr(settings, setting_name, "") or "").strip()
            if value:
                frontend_base = value.rstrip("/")
                break
        if not frontend_base:
            frontend_base = "http://localhost:5173" if getattr(settings, "DEBUG", False) else "https://mlai.au"
        return HttpResponseRedirect(
            marketing_delivery_url(f"{frontend_base}/founder-tools/marketing/settings?emailChannel={result}")
        )


class ResearchAutomationWhatsAppWebhookView(APIView):
    """Twilio WhatsApp inbound-message webhook (topic replies and STOP opt-outs)."""

    authentication_classes = []
    permission_classes = []

    def post(self, request):
        from integrations.services.notification_adapters import (
            handle_whatsapp_webhook,
            verify_whatsapp_webhook_signature,
        )

        # Twilio signs the URL it was configured with. Rebuild it from
        # DEFAULT_BACKEND_URL rather than build_absolute_uri(): behind the
        # reverse proxy the request reassembles as http:// and every
        # signature check would fail.
        base_url = str(getattr(settings, "DEFAULT_BACKEND_URL", "") or "").rstrip("/")
        url = f"{base_url}{request.get_full_path()}" if base_url else request.build_absolute_uri()
        signature = request.headers.get("X-Twilio-Signature", "")
        if not verify_whatsapp_webhook_signature(url=url, params=request.POST, signature=signature):
            return Response({"error": "Invalid signature"}, status=status.HTTP_403_FORBIDDEN)
        result = handle_whatsapp_webhook(request.POST.dict())
        return Response(result, status=status.HTTP_200_OK)


class ContentFactoryOAuthInitiateView(APIView):
    """
    Initiate GitHub OAuth flow for a specific domain.

    POST /api/content-factory/oauth/initiate
    {
        "domain": "mlai.au",
        "slack_user_id": "U12345" (optional, for callback routing)
    }

    Returns:
        {
            "oauth_url": "https://github.com/apps/mlai-tools/installations/new?state=..."
        }
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def _normalize_domain(self, domain: str) -> str:
        if not domain:
            return domain
        domain = domain.lower().strip()
        if domain.startswith('https://'):
            domain = domain[8:]
        elif domain.startswith('http://'):
            domain = domain[7:]
        if domain.startswith('www.'):
            domain = domain[4:]
        if '/' in domain:
            domain = domain.split('/')[0]
        return domain

    def post(self, request):
        import secrets
        import urllib.parse
        from django.conf import settings

        domain = request.data.get('domain')
        slack_user_id = request.data.get('slack_user_id', '')

        if not domain:
            return Response(
                {'error': 'domain is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        normalized_domain = self._normalize_domain(domain)

        # Ensure organization exists (create if needed)
        org, _ = Organization.objects.get_or_create(
            domain=normalized_domain,
            defaults={'name': normalized_domain}
        )

        # Build state: domain::random_token::slack_user_id::type
        # The 'org' type distinguishes this from user-level OAuth
        rand_token = secrets.token_urlsafe(16)
        state = f"{normalized_domain}::{rand_token}::{slack_user_id}::org"

        # Store state in cache for validation (optional but recommended)
        from django.core.cache import cache
        cache.set(f"github_oauth_state:{rand_token}", state, timeout=600)  # 10 min expiry

        # GitHub App installation URL
        app_slug = "mlai-tools"
        install_url = f"https://github.com/apps/{app_slug}/installations/new"

        params = {"state": state}
        oauth_url = install_url + "?" + urllib.parse.urlencode(params)

        return Response({
            'oauth_url': oauth_url,
            'domain': normalized_domain,
            'state': state,
        }, status=status.HTTP_200_OK)


class ContentFactoryConnectGitHubView(APIView):
    """
    Save GitHub credentials for an organization after OAuth completion.

    POST /api/content-factory/org/connect-github
    {
        "domain": "mlai.au",
        "github_token": "ghu_xxx...",
        "github_refresh_token": "ghr_xxx...",
        "github_token_expires_at": "2024-01-16T12:00:00Z",
        "github_user_name": "username",
        "github_repo": "owner/repo",
        "github_installation_id": "12345"
    }

    Called by the OAuth callback to store org-level GitHub credentials.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def _normalize_domain(self, domain: str) -> str:
        if not domain:
            return domain
        domain = domain.lower().strip()
        if domain.startswith('https://'):
            domain = domain[8:]
        elif domain.startswith('http://'):
            domain = domain[7:]
        if domain.startswith('www.'):
            domain = domain[4:]
        if '/' in domain:
            domain = domain.split('/')[0]
        return domain

    def post(self, request):
        from django.utils.dateparse import parse_datetime

        data = request.data
        domain = data.get('domain')
        github_token = data.get('github_token')
        slack_user_id = data.get('slack_user_id')

        if not domain:
            return Response(
                {'error': 'domain is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not github_token:
            return Response(
                {'error': 'github_token is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        normalized_domain = self._normalize_domain(domain)

        # Get or create organization
        org, org_created = Organization.objects.get_or_create(
            domain=normalized_domain,
            defaults={'name': normalized_domain}
        )

        # Get or create config
        config, config_created = OrganizationContentConfig.objects.get_or_create(
            organization=org
        )

        # Update GitHub credentials
        config.github_token_encrypted = github_token

        if 'github_refresh_token' in data:
            config.github_refresh_token_encrypted = data['github_refresh_token']

        if 'github_token_expires_at' in data:
            expires_at = data['github_token_expires_at']
            if isinstance(expires_at, str):
                parsed_expires_at = parse_datetime(expires_at)
                if parsed_expires_at is not None:
                    config.github_token_expires_at = parsed_expires_at
            else:
                config.github_token_expires_at = expires_at

        if 'github_user_name' in data:
            config.github_user_name = data['github_user_name']

        if 'github_repo' in data:
            config.github_repo = data['github_repo']

        if 'github_installation_id' in data:
            config.github_installation_id = data['github_installation_id']

        if 'github_scopes' in data:
            config.github_scopes = data['github_scopes']

        if slack_user_id:
            config.connected_slack_user_id = slack_user_id

        config.save()

        logger.info(f"Connected GitHub for organization {normalized_domain}: repo={config.github_repo}, user={config.github_user_name}")

        return Response({
            'status': 'connected',
            'domain': normalized_domain,
            'github_repo': config.github_repo,
            'github_user_name': config.github_user_name,
        }, status=status.HTTP_200_OK)


def _content_package_from_run(run: Optional[ContentFactoryRun]) -> dict:
    if not run:
        return {}
    result = run.result or {}
    candidates = [
        result.get("content_package"),
        (result.get("result") or {}).get("content_package") if isinstance(result.get("result"), dict) else None,
    ]
    for package in candidates:
        if isinstance(package, dict) and package:
            return package
    return {}


def _load_content_package_for_callback(run_id: str, *, attempts: int = 3, delay_seconds: float = 0.35):
    run = None
    package = {}
    for attempt in range(1, attempts + 1):
        run = ContentFactoryRun.objects.filter(run_id=run_id).first()
        package = _content_package_from_run(run)
        if package:
            return run, package
        if attempt < attempts:
            time.sleep(delay_seconds)
    return run, package


TERMINAL_RUN_STATUSES = {
    ContentFactoryRunStatus.FAILED,
    ContentFactoryRunStatus.BLOCKED,
    ContentFactoryRunStatus.DENIED,
    ContentFactoryRunStatus.CANCELLED,
}
ARTICLE_SYSTEM_SETUP_ACTIVE_STATUSES = {
    "queued",
    "running",
    "processing",
    "pending",
    "starting",
    "in_progress",
    "preview_building",
    "preview_verifying",
    "repair_preview_building",
}
ARTICLE_SYSTEM_SETUP_RETRY_TERMINAL_STATUSES = {"failed", "blocked", "preview_failed", "fallback_ready"}
ARTICLE_SYSTEM_SETUP_FAILURE_METADATA_KEYS = (
    "failure_class",
    "failed_preview_url",
    "failedPreviewUrl",
    "failure_kind",
    "failureKind",
    "failed_step",
    "failedStep",
    "preview_failure_details",
    "previewFailureDetails",
    "directory_quality_gates",
    "directoryQualityGates",
    "directory_browser_repair",
    "directoryBrowserRepair",
    "directory_visual_style_report",
    "directoryVisualStyleReport",
    "directory_visual_repair",
    "directoryVisualRepair",
)


def _is_terminal_run_status(value: str) -> bool:
    return str(value or "").strip() in TERMINAL_RUN_STATUSES


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def _article_system_setup_resume_generation(*payloads) -> int:
    for payload in payloads:
        mapping = _mapping(payload)
        for key in ("resume_generation", "resumeGeneration", "attempt_number", "attemptNumber"):
            value = mapping.get(key)
            if value in (None, ""):
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return 0


def _article_system_setup_current_retry_attempt(*payloads) -> bool:
    for payload in payloads:
        mapping = _mapping(payload)
        if not mapping:
            continue
        setup = _mapping(mapping.get("article_system_setup"))
        queue = _mapping(mapping.get("setup_queue")) or _mapping(setup.get("setup_queue"))
        status_value = str(mapping.get("status") or setup.get("status") or "").strip().lower()
        if mapping.get("is_current_attempt") is True or mapping.get("isCurrentAttempt") is True:
            return True
        if setup.get("is_current_attempt") is True or setup.get("isCurrentAttempt") is True:
            return True
        if queue.get("resumed") is True:
            return True
        if _article_system_setup_resume_generation(mapping, setup) > 0 and status_value in ARTICLE_SYSTEM_SETUP_ACTIVE_STATUSES:
            return True
    return False


def _article_system_setup_snapshot_is_current_retry(*, existing_run, data: dict, raw_payload: dict) -> bool:
    if not existing_run or existing_run.workflow != "article_system_setup":
        return False
    if str(data.get("workflow") or raw_payload.get("workflow") or "").strip() != "article_system_setup":
        return False
    incoming_status = str(data.get("status") or raw_payload.get("status") or "").strip().lower()
    if incoming_status not in ARTICLE_SYSTEM_SETUP_ACTIVE_STATUSES:
        return False
    return _article_system_setup_current_retry_attempt(data, raw_payload, data.get("result"), raw_payload.get("result"))


def _callback_event_emitted_at(data) -> Optional[datetime]:
    """
    Parse the emitted_at stamp content-factory adds to callback payloads.

    Returns None when the field is absent (payloads from older content-factory
    versions) or unparseable, so callers no-op gracefully.
    """
    from django.utils.dateparse import parse_datetime

    raw = str((data or {}).get("emitted_at") or "").strip()
    if not raw:
        return None
    try:
        parsed = parse_datetime(raw)
    except ValueError:
        return None
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, datetime_timezone.utc)
    return parsed


def _callback_event_is_stale(*, existing_run: Optional[ContentFactoryRun], emitted_at: Optional[datetime]) -> bool:
    """
    True when a callback was emitted before the run's last synced event.

    content-factory retries deliveries from a durable outbox, so an old event
    can arrive after a newer one; applying it would roll the run state back.
    Events without emitted_at (or runs without a watermark yet) are never
    considered stale.
    """
    if existing_run is None or emitted_at is None:
        return False
    last_synced = existing_run.last_event_emitted_at
    return bool(last_synced and emitted_at < last_synced)


def _callback_claim_lease_ttl() -> timedelta:
    """
    How long a claimed-but-unprocessed callback claim stays exclusive.

    Must comfortably exceed the longest synchronous handler run (bounded by
    the web worker timeout) so a live handler is never raced by a retry, while
    staying short enough that an event orphaned by a hard process death
    (SIGKILL/OOM/deploy restart) is reprocessed on the sender's next retry
    soon after.
    """
    try:
        seconds = int(getattr(settings, "CONTENT_FACTORY_CALLBACK_CLAIM_TTL_SECONDS", 600) or 600)
    except (TypeError, ValueError):
        seconds = 600
    return timedelta(seconds=seconds)


# Dispositions returned by _claim_callback_event. "claimed" processes the
# delivery; "duplicate" acks it 200 without reprocessing; "pending" answers
# non-2xx so the sender's durable outbox keeps retrying — if the in-flight
# worker finishes, a later retry dedupes to "duplicate", and if it died the
# retry that lands after the lease TTL reclaims and reprocesses. Answering
# 200 for a live claim would ack the outbox permanently and turn a hard
# worker death into a silently dropped event.
CALLBACK_CLAIM_CLAIMED = "claimed"
CALLBACK_CLAIM_DUPLICATE = "duplicate"
CALLBACK_CLAIM_PENDING = "pending"


def _claim_callback_event(*, event_id: str, event_type: str, job_id: str, emitted_at: Optional[datetime]) -> str:
    """
    Atomically claim a callback delivery by its event_id.

    Returns CALLBACK_CLAIM_CLAIMED when this delivery should be processed:
    either the event_id was never seen, or an earlier claim was orphaned by a
    hard process death (claimed, never processed, lease TTL elapsed) and this
    delivery reclaims it. Returns CALLBACK_CLAIM_DUPLICATE when the event was
    already fully processed, and CALLBACK_CLAIM_PENDING while another worker
    holds a live (unexpired) claim. The unique constraint makes the insert
    race-safe across workers; the reclaim is a guarded UPDATE so concurrent
    retries elect exactly one winner. Defers on storage errors: the durable sender retries before any handler can
    perform a state change or external effect.
    """
    from content_factory.models import ContentFactoryCallbackEvent

    max_attempts = 3 if connection.vendor == "sqlite" else 1
    for attempt in range(max_attempts):
        try:
            now = timezone.now()
            _, created = ContentFactoryCallbackEvent.objects.get_or_create(
                event_id=event_id[:100],
                defaults={
                    "job_id": str(job_id or "")[:100],
                    "event_type": str(event_type or "")[:100],
                    "emitted_at": emitted_at,
                    "claimed_at": now,
                },
            )
            if created:
                return CALLBACK_CLAIM_CLAIMED
            # The row exists: processed (duplicate), claimed by a live worker
            # (pending), or orphaned by a hard death (reclaimable once the
            # lease TTL has elapsed). The claimed_at guard means a NULL
            # claimed_at (pre-lease legacy row) never matches a reclaim.
            cutoff = now - _callback_claim_lease_ttl()
            reclaimed = ContentFactoryCallbackEvent.objects.filter(
                event_id=event_id[:100],
                processed_at__isnull=True,
                claimed_at__lt=cutoff,
            ).update(claimed_at=now)
            if reclaimed:
                logger.warning(
                    "Reclaimed orphaned callback claim event_id=%s event=%s job_id=%s; "
                    "a previous worker died before processing completed",
                    event_id,
                    event_type,
                    job_id,
                )
                return CALLBACK_CLAIM_CLAIMED
            row = (
                ContentFactoryCallbackEvent.objects.filter(event_id=event_id[:100])
                .values("claimed_at", "processed_at")
                .first()
            )
            if row is None:
                # Deleted between the lookup and here: the in-flight worker
                # failed and released the claim. The sender's retry will
                # reprocess; tell it to keep retrying.
                return CALLBACK_CLAIM_PENDING
            if row["processed_at"] is None and row["claimed_at"] is not None:
                return CALLBACK_CLAIM_PENDING
            # processed_at set, or a legacy row without lease stamps (only
            # 2xx-acknowledged deliveries left rows behind pre-lease).
            return CALLBACK_CLAIM_DUPLICATE
        except OperationalError as exc:
            if _is_retryable_sqlite_lock(exc) and attempt < max_attempts - 1:
                time.sleep(0.15 * (attempt + 1))
                continue
            logger.warning("Failed to record callback event_id=%s; deferring durable delivery: %s", event_id, exc)
            return CALLBACK_CLAIM_PENDING
        except Exception as exc:
            logger.warning("Failed to record callback event_id=%s; deferring durable delivery: %s", event_id, exc)
            return CALLBACK_CLAIM_PENDING
    return CALLBACK_CLAIM_PENDING


def _mark_callback_event_processed(event_id: str) -> None:
    """
    Stamp a claimed event as fully processed so replays dedupe permanently.

    Without the stamp the claim would look orphaned once the lease TTL
    elapses and a late replay would reprocess it. A failed stamp therefore
    degrades to at-least-once (recoverable), never to dropped.
    """
    from content_factory.models import ContentFactoryCallbackEvent

    try:
        ContentFactoryCallbackEvent.objects.filter(event_id=event_id[:100]).update(
            processed_at=timezone.now()
        )
    except Exception as exc:
        logger.warning(
            "Failed to mark callback event_id=%s processed; a TTL-expired replay may reprocess it: %s",
            event_id,
            exc,
        )


def _release_callback_event(event_id: str) -> None:
    """
    Drop a claimed event_id after processing failed.

    The sender retries non-2xx deliveries; releasing the claim lets the retry
    be reprocessed instead of being treated as a duplicate.
    """
    from content_factory.models import ContentFactoryCallbackEvent

    try:
        ContentFactoryCallbackEvent.objects.filter(event_id=event_id[:100]).delete()
    except Exception as exc:
        logger.warning("Failed to release callback event_id=%s after processing failure: %s", event_id, exc)


def _record_article_admission_attention(data):
    """Record an attempt, not a terminal failure or a replacement run identity."""
    from content_factory.article_admission_notice import notice_for_run, is_older_notice

    run_id = data.get("run_id")
    if not isinstance(run_id, str) or not run_id or len(run_id) > 200:
        return Response({"error": "article_admission_notice_invalid"}, status=status.HTTP_400_BAD_REQUEST)
    with transaction.atomic():
        run = ContentFactoryRun.objects.select_for_update().filter(run_id=run_id).first()
        if run is None:
            # A callback may precede the local row. Keep it in the sender's
            # outbox, without binding a key, creating a phantom run or refunding.
            return Response({"error": "article_admission_run_not_found", "run_id": run_id, "retryable": True}, status=status.HTTP_409_CONFLICT)
        try:
            notice = notice_for_run({"run_id": run.run_id, "workflow": run.workflow,
                                     "domain": run.domain, "github_repo": run.github_repo,
                                     "run_request": run.run_request}, data, _callback_event_emitted_at(data))
        except ValueError:
            # Permanent for this notice. No ``code``: the run itself is not refused.
            return Response({"error": "article_admission_notice_conflict", "run_id": run_id, "retryable": False}, status=status.HTTP_409_CONFLICT)
        result = dict(run.result or {})
        if not is_older_notice(result.get("article_admission_notice"), notice):
            result["article_admission_notice"] = notice
            run.result = result
            run.save(update_fields=["result"])
    # No run/step/job status, event watermark, billing or scheduled retry changes.
    return Response({"status": "received", "run_id": run_id, "message": "Article-start observation recorded; run state unchanged"}, status=status.HTTP_200_OK)


def _sync_generation_callback_to_run(*, data: dict, run_status: str, step_status: str) -> Optional[ContentFactoryRun]:
    run_id = str(data.get("run_id") or data.get("job_id") or "").strip()
    if not run_id:
        return None
    # First signal carrying the real run id: bind any provisional local run
    # still keyed by this callback's dispatch token (lost-response dispatch).
    bind_dispatch_token_run(client_request_id=data.get("client_request_id"), remote_run_id=run_id)

    step_key = str(
        data.get("failed_step")
        or data.get("blocked_step")
        or data.get("current_step")
        or data.get("step")
        or ""
    ).strip()
    existing_run = ContentFactoryRun.objects.filter(run_id=run_id).first()
    # A message that names no workflow is about the run we know: failed research is no failed article.
    workflow = str(data.get("workflow") or getattr(existing_run, "workflow", "") or "").strip() or "direct_generate"
    error_message = str(data.get("error") or data.get("error_message") or "").strip()
    failure = data.get("failure") if isinstance(data.get("failure"), dict) else {}
    from .no_generic_stop import uncoded_failure_code
    error_code = str(data.get("error_code") or failure.get("code") or (uncoded_failure_code() if run_status in {"failed", "blocked"} else "")).strip()
    emitted_at = _callback_event_emitted_at(data)
    if not data.get("_execution_version_validated") and _callback_event_is_stale(existing_run=existing_run, emitted_at=emitted_at):
        logger.info(
            "Ignoring stale generation callback for run %s: emitted_at=%s predates last synced event %s",
            run_id,
            emitted_at.isoformat(),
            existing_run.last_event_emitted_at.isoformat(),
        )
        return existing_run
    # content-factory sends the true resume decision for the failure. A deterministic
    # content shortfall is NOT resumable (re-running the same keyword loops to the same
    # failure), so the wizard must not advertise a blind Resume. Default to resumable
    # only when the field is absent (older content-factory that predates this signal).
    remote_resume_available = data.get("resume_available")
    resume_available = True if remote_resume_available is None else bool(remote_resume_available)
    if failure.get("retryable") is False or data.get("retryable") is False or run_status in {"completed", "cancelled", "denied"}:
        resume_available = False
    if error_code.upper() in {"RUN_BUDGET_EXHAUSTED", "ONBOARDING_MODEL_BUDGET_EXHAUSTED", "SETUP_ATTEMPT_CAP_REACHED"}:
        resume_available = False
        failure = {**failure, "code": error_code, "retryable": False,
            "next_action": "inspect_usage_and_explicitly_raise_limit" if "BUDGET" in error_code.upper() else "write_portable_draft"}
    result = dict((existing_run.result if existing_run else None) or {})
    result.update(
        {
            "status": run_status,
            "run_id": run_id,
            "job_id": str(data.get("job_id") or run_id),
            "workflow": workflow,
            "current_step": step_key,
            "step": step_key,
            "error": error_message,
            "error_code": error_code,
            "resume_available": resume_available,
            "retry_after_seconds": data.get("retry_after_seconds"),
            "next_step": data.get("next_step"),
            "rerunnable_step": data.get("rerunnable_step"),
        }
    )
    if failure:
        result["failure"] = failure
    diagnostics = data.get("diagnostics")
    if isinstance(diagnostics, dict):
        result["diagnostics"] = diagnostics

    if getattr(settings, "ARTICLES_NO_CODELESS_TERMINAL_ENABLED", False):
        if not data.get("error_code") and not failure.get("code"):
            result.pop("error_code", None)
            result.pop("failure", None)
        guarded = {"run_id": run_id, "status": run_status, "result": result}
        _guard_p2_terminal_snapshot(guarded)
        result = guarded["result"]

    step_order = list((existing_run.step_order if existing_run else None) or [])
    if step_key and step_key not in step_order:
        step_order.append(step_key)

    run, _created = ContentFactoryRun.objects.update_or_create(
        run_id=run_id,
        defaults={
            "workflow": workflow,
            "domain": str(data.get("domain") or (existing_run.domain if existing_run else "") or ""),
            "github_repo": str(data.get("github_repo") or (existing_run.github_repo if existing_run else "") or ""),
            "slack_user_id": str(data.get("slack_user_id") or (existing_run.slack_user_id if existing_run else "") or ""),
            "status": run_status,
            "current_step": step_key or (existing_run.current_step if existing_run else ""),
            "approval_state": (existing_run.approval_state if existing_run else ContentFactoryApprovalState.NOT_REQUIRED),
            "artifact_root": (existing_run.artifact_root if existing_run else ""),
            "step_order": step_order,
            "acceptance_summary": (existing_run.acceptance_summary if existing_run else {}),
            "verification_summary": diagnostics if isinstance(diagnostics, dict) else (existing_run.verification_summary if existing_run else {}),
            "run_request": (existing_run.run_request if existing_run else {}),
            "result": result,
            "error": error_message,
            "resume_available": resume_available,
            "last_event_emitted_at": emitted_at or (existing_run.last_event_emitted_at if existing_run else None),
        },
    )

    if step_key:
        display_order = step_order.index(step_key) if step_key in step_order else len(step_order)
        ContentFactoryRunStep.objects.update_or_create(
            run=run,
            step_key=step_key,
            defaults={
                "display_order": display_order,
                "required": True,
                "status": step_status,
                "attempts": 1,
                "message": error_message,
                "completed_at": timezone.now(),
                "error": error_message,
                "artifacts": data.get("failure_artifacts") or [],
            },
        )
    _alert_generic_stop(run)
    _settle_p2_run(run)
    return run


def _alert_generic_stop(run):
    """B10: staff hear about a generic stop when it arrives, not on the next sweep."""
    from .no_generic_stop import alert_generic_stop
    alert_generic_stop(run)


def _sync_scan_callback_to_run(*, data: dict, approval_required: bool) -> Optional[ContentFactoryRun]:
    run_id = str(data.get("run_id") or data.get("job_id") or "").strip()
    if not run_id:
        return None
    bind_dispatch_token_run(client_request_id=data.get("client_request_id"), remote_run_id=run_id)

    existing_run = ContentFactoryRun.objects.filter(run_id=run_id).first()
    emitted_at = _callback_event_emitted_at(data)
    if not data.get("_execution_version_validated") and _callback_event_is_stale(existing_run=existing_run, emitted_at=emitted_at):
        logger.info(
            "Ignoring stale scan callback for run %s: emitted_at=%s predates last synced event %s",
            run_id,
            emitted_at.isoformat(),
            existing_run.last_event_emitted_at.isoformat(),
        )
        return existing_run
    if existing_run and existing_run.status in {ContentFactoryRunStatus.CANCELLED, ContentFactoryRunStatus.DENIED}:
        logger.info(
            "Ignoring scan callback for terminal local run: run_id=%s status=%s",
            run_id,
            existing_run.status,
        )
        return existing_run

    scaffold_status = str(data.get("scaffold_status") or "").strip()
    readiness = data.get("article_system_readiness") if isinstance(data.get("article_system_readiness"), dict) else {}
    readiness_status = str(readiness.get("status") or "").strip()
    # An audit-only inventory scan never proposes a scaffold, so a `manual_blocked`
    # readiness there only means "no articles route exists yet / one can't be
    # auto-derived" — expected at this stage, not a failure. Block on readiness only
    # when the scan actually attempted setup. (`scaffold_status == "manual_blocked"`
    # is the explicit hint-unmatched block and always applies.)
    scan_purpose = str(data.get("scan_purpose") or "").strip().lower()
    audit_only_scan = scan_purpose == "inventory" or scaffold_status == "not_needed"
    if approval_required:
        run_status = ContentFactoryRunStatus.AWAITING_CONFIRMATION
        approval_state = ContentFactoryApprovalState.APPROVAL_REQUIRED
        result_status = "awaiting_confirmation"
    elif scaffold_status == "queued":
        run_status = ContentFactoryRunStatus.RUNNING
        approval_state = ContentFactoryApprovalState.APPROVED
        result_status = "article_system_setup_queued"
    elif scaffold_status == "manual_blocked" or (readiness_status == "manual_blocked" and not audit_only_scan):
        run_status = ContentFactoryRunStatus.BLOCKED
        approval_state = ContentFactoryApprovalState.NOT_REQUIRED
        result_status = "manual_blocked"
    else:
        run_status = ContentFactoryRunStatus.COMPLETED
        approval_state = ContentFactoryApprovalState.NOT_REQUIRED
        result_status = "completed"

    result = dict((existing_run.result if existing_run else None) or {})
    result.update(
        {
            "status": result_status,
            "run_id": run_id,
            "job_id": str(data.get("job_id") or run_id),
            "workflow": str(data.get("workflow") or "repo_scan"),
            "domain": str(data.get("domain") or (existing_run.domain if existing_run else "") or ""),
            "github_repo": str(data.get("github_repo") or (existing_run.github_repo if existing_run else "") or ""),
            "default_branch": str(data.get("default_branch") or data.get("defaultBranch") or "").strip(),
            "repo_head_sha": str(data.get("repo_head_sha") or data.get("commit_sha") or "").strip(),
            "commit_sha": str(data.get("commit_sha") or data.get("repo_head_sha") or "").strip(),
            "scan_completed_at": str(data.get("scan_completed_at") or "").strip(),
            "requested_action": data.get("requested_action"),
            "scaffold_required": bool(data.get("scaffold_required")),
            "scaffold_status": scaffold_status,
            "scaffold_plan": data.get("scaffold_plan") if isinstance(data.get("scaffold_plan"), dict) else {},
            "article_system": data.get("article_system") if isinstance(data.get("article_system"), dict) else {},
            "article_system_readiness": readiness,
            "article_system_setup": data.get("article_system_setup") if isinstance(data.get("article_system_setup"), dict) else {},
            "tech_stack": data.get("tech_stack") if isinstance(data.get("tech_stack"), dict) else {},
            "repo_profile": data.get("repo_profile") if isinstance(data.get("repo_profile"), dict) else {},
            "repository_classification": (
                data.get("repository_classification")
                if isinstance(data.get("repository_classification"), dict)
                else {}
            ),
            "article_surface_hint": data.get("article_surface_hint") if isinstance(data.get("article_surface_hint"), dict) else {},
            "article_surface_hint_status": str(data.get("article_surface_hint_status") or "ignored").strip(),
            "article_surface_mode": str(data.get("article_surface_mode") or "").strip(),
            "scan_purpose": str(data.get("scan_purpose") or "").strip(),
            "article_surface_resolution": data.get("article_surface_resolution") if isinstance(data.get("article_surface_resolution"), dict) else {},
            "matched_article_surface": data.get("matched_article_surface"),
            "publish_targets": data.get("publish_targets") if isinstance(data.get("publish_targets"), list) else [],
            "default_publish_target_id": data.get("default_publish_target_id"),
            "approve_url": data.get("approve_url"),
            "deny_url": data.get("deny_url"),
            "scaffold_queued": bool(data.get("scaffold_queued")),
            "scaffold_job_id": data.get("scaffold_job_id"),
            "setup_run_id": data.get("setup_run_id"),
            "preview_url": data.get("preview_url"),
            "pr_url": data.get("pr_url"),
            "live_preview_url": data.get("live_preview_url"),
            "components_generated": bool(data.get("components_generated")),
            "components_count": data.get("components_count") or 0,
            "component_names": data.get("component_names") if isinstance(data.get("component_names"), list) else [],
            "scaffold_reason": str(data.get("scaffold_reason") or "").strip(),
        }
    )
    detected_candidates = data.get("detected_candidates")
    if not isinstance(detected_candidates, list):
        scaffold_plan = result.get("scaffold_plan") if isinstance(result.get("scaffold_plan"), dict) else {}
        detected_candidates = scaffold_plan.get("detected_candidates")
    if isinstance(detected_candidates, list):
        result["detected_candidates"] = detected_candidates

    step_order = list((existing_run.step_order if existing_run else None) or [])
    if not step_order:
        step_order = ["load_repo_context", "scan_structure", "extract_components", "persist_org_config", "finalize"]

    run, _created = ContentFactoryRun.objects.update_or_create(
        run_id=run_id,
        defaults={
            "workflow": str(data.get("workflow") or "repo_scan"),
            "domain": result["domain"],
            "github_repo": result["github_repo"],
            "slack_user_id": str(data.get("slack_user_id") or (existing_run.slack_user_id if existing_run else "") or ""),
            "status": run_status,
            "current_step": str(data.get("current_step") or (existing_run.current_step if existing_run else "") or "finalize"),
            "approval_state": approval_state,
            "artifact_root": (existing_run.artifact_root if existing_run else ""),
            "step_order": step_order,
            "acceptance_summary": (existing_run.acceptance_summary if existing_run else {}),
            "verification_summary": (existing_run.verification_summary if existing_run else {}),
            "run_request": (existing_run.run_request if existing_run else {}),
            "result": result,
            "error": "" if run_status != ContentFactoryRunStatus.BLOCKED else result.get("scaffold_reason") or readiness.get("reason") or "",
            "resume_available": bool(existing_run.resume_available if existing_run else False),
            "last_event_emitted_at": emitted_at or (existing_run.last_event_emitted_at if existing_run else None),
        },
    )
    setup_run_id = str(result.get("setup_run_id") or "").strip()
    if setup_run_id:
        setup_result = dict(result.get("article_system_setup") or {})
        setup_result.setdefault("setup_run_id", setup_run_id)
        setup_result.setdefault("parent_run_id", run_id)
        existing_setup = ContentFactoryRun.objects.filter(run_id=setup_run_id).first()
        if not existing_setup:
            ContentFactoryRun.objects.create(
                run_id=setup_run_id,
                workflow="article_system_setup",
                domain=result["domain"],
                github_repo=result["github_repo"],
                slack_user_id=str(data.get("slack_user_id") or (existing_run.slack_user_id if existing_run else "") or ""),
                status=ContentFactoryRunStatus.RUNNING,
                current_step="queued",
                approval_state=ContentFactoryApprovalState.NOT_REQUIRED,
                step_order=["load_context", "validate_plan", "prepare_branch", "create_pull_request", "start_hosted_preview", "await_review"],
                run_request={
                    "workflow": "article_system_setup",
                    "domain": result["domain"],
                    "github_repo": result["github_repo"],
                    "parent_run_id": run_id,
                    "scan_run_id": run_id,
                },
                result=setup_result,
                error="",
            )
    return run


def _update_pending_article_system_setup_for_domain(domain: str, *, expected_setup_run_id=None, **updates) -> None:
    domain = str(domain or "").strip()
    if not domain:
        return
    updates = sanitize_json_for_postgres(updates)
    try:
        org = Organization.objects.filter(domain=domain).first()
        if not org:
            return
        config = (
            OrganizationContentConfig.objects.select_for_update().get(organization=org)
            if expected_setup_run_id else org.content_config
        )
        article_system = sanitize_json_for_postgres(dict(config.article_system or {}))
        pending = sanitize_json_for_postgres(dict(article_system.get("pending_article_system_setup") or {}))
        selected = pending.get("setup_run_id") or pending.get("setupRunId")
        if expected_setup_run_id and selected and selected != expected_setup_run_id:
            return
        clearable_empty_keys = {
            "error",
            "errorCode",
            "error_code",
            "approveUrl",
            "approve_url",
            "denyUrl",
            "deny_url",
            "previewRuntimeUnsupported",
            "preview_runtime_unsupported",
            "previewUnsupportedReason",
            "preview_unsupported_reason",
            "livePreview",
            "live_preview",
            "stale",
            "staleReason",
            "stale_reason",
            "failureStep",
            "failure_step",
            "failedStep",
            "failed_step",
            "failedPreviewUrl",
            "failed_preview_url",
            "failureKind",
            "failure_kind",
            "previewFailureDetails",
            "preview_failure_details",
            "directoryQualityGates",
            "directory_quality_gates",
            "directoryBrowserRepair",
            "directory_browser_repair",
            "directoryVisualStyleReport",
            "directory_visual_style_report",
            "directoryVisualRepair",
            "directory_visual_repair",
        }
        explicit_empty_value_keys = {
            "previewUrl",
            "preview_url",
            "fallbackPreviewUrl",
            "fallback_preview_url",
        }
        for key, value in updates.items():
            if value not in (None, "") or (value == "" and key in explicit_empty_value_keys):
                pending[key] = value
            elif key in clearable_empty_keys:
                pending.pop(key, None)
            elif value is None and key in explicit_empty_value_keys:
                pending.pop(key, None)
        if not pending:
            return
        pending["updatedAt"] = timezone.now().isoformat()
        pending["updated_at"] = pending["updatedAt"]
        article_system["pending_article_system_setup"] = pending
        config.article_system = sanitize_json_for_postgres(article_system)
        config.save(update_fields=["article_system", "updated_at"])
    except Exception as exc:
        logger.warning("Failed to update pending article system setup for %s: %s", domain, exc)


def _mark_article_system_setup_generation_ready_for_domain(domain: str, *, pr_url="", preview_url="") -> None:
    domain = str(domain or "").strip()
    if not domain:
        return
    try:
        org = Organization.objects.filter(domain=domain).first()
        if not org:
            return
        config = org.content_config
        article_system = sanitize_json_for_postgres(dict(config.article_system or {}))
        pending = sanitize_json_for_postgres(dict(article_system.get("pending_article_system_setup") or {}))
        now = timezone.now().isoformat()
        pending.update(
            {
                "status": "merged",
                "setupStatus": "merged",
                "setup_status": "merged",
                "mergeStatus": "merged",
                "merge_status": "merged",
                "generationReady": True,
                "generation_ready": True,
                "updatedAt": now,
                "updated_at": now,
            }
        )
        if pr_url:
            pending["prUrl"] = pr_url
            pending["pr_url"] = pr_url
        if preview_url:
            pending["previewUrl"] = preview_url
            pending["preview_url"] = preview_url
        article_system["pending_article_system_setup"] = pending
        article_system["generationReady"] = True
        article_system["generation_ready"] = True
        article_system.setdefault("generationReadySource", "setup_pr_merged")
        article_system.setdefault("generation_ready_source", "setup_pr_merged")
        article_system.setdefault("generationReadyAt", now)
        article_system.setdefault("generation_ready_at", now)
        if str(article_system.get("state") or "").strip() not in {
            "existing",
            "ready",
            "detected",
            "registry_driven_seo_ready",
            "article_system_ready",
            "roo_scaffolded",
        }:
            article_system["state"] = "roo_scaffolded"
            article_system["source"] = article_system.get("source") or "setup_pr_merge"
            article_system["confidence"] = article_system.get("confidence") or "high"

        # A merged setup is an explicit exit from any prior reset — drop the watermark.
        clear_article_setup_reset_markers(article_system)
        update_fields = ["article_system"]
        config.article_system = sanitize_json_for_postgres(article_system)
        if pr_url and config.articles_scaffold_pr_url != pr_url:
            config.articles_scaffold_pr_url = pr_url
            update_fields.append("articles_scaffold_pr_url")
        if preview_url and config.articles_scaffold_preview_url != preview_url:
            config.articles_scaffold_preview_url = preview_url
            update_fields.append("articles_scaffold_preview_url")
        update_fields.append("updated_at")
        config.save(update_fields=update_fields)
    except Exception as exc:
        logger.warning("Failed to mark article system setup ready for %s: %s", domain, exc)


def _setup_review_action(run_id) -> str:
    frontend = str(getattr(settings, "FOUNDER_TOOLS_URL", "") or "").rstrip("/")
    if not frontend or not run_id:
        return "Open website setup in My Startup"
    url = marketing_delivery_url(f"{frontend}/founder-tools/marketing/runs/{quote(str(run_id), safe='')}")
    return f"<{url}|Open website setup>"


def _scaffold_callback_is_superseded(*, pending, data, job_id, parent_run_id, organization_id) -> bool:
    selected = pending.get("setup_run_id") or pending.get("setupRunId")
    source = pending.get("source_scan_run_id") or pending.get("sourceScanRunId")
    if selected == job_id or not (selected or source):
        return False
    if not selected and parent_run_id:
        return source != parent_run_id
    if selected:
        runs = dict(ContentFactoryRun.objects.filter(
            organization_id=organization_id, run_id__in=(selected, job_id),
        ).values_list("run_id", "created_at"))
        if selected in runs and job_id in runs:
            return runs[job_id] < runs[selected]
    boundary = _callback_event_emitted_at({
        "emitted_at": pending.get("updated_at") or pending.get("updatedAt")
        or pending.get("saved_at") or pending.get("savedAt"),
    })
    emitted = _callback_event_emitted_at(data)
    return not (emitted and boundary and emitted > boundary)


def _article_system_setup_common_callback_fields(*, data: dict, setup_payload: dict, result: dict) -> dict:
    resume_generation = _article_system_setup_resume_generation(data, setup_payload, result)
    fields = {
        "setup_run_id": str(data.get("setup_run_id") or data.get("run_id") or data.get("job_id") or "").strip(),
        "workflow": str(data.get("workflow") or "article_system_setup"),
        "current_step": data.get("current_step") or setup_payload.get("current_step") or result.get("current_step"),
        "failure_step": data.get("failure_step") or setup_payload.get("failure_step") or result.get("failure_step"),
        "resume_generation": resume_generation,
        "is_current_attempt": data.get("is_current_attempt") if data.get("is_current_attempt") is not None else True,
        "updated_at": data.get("updated_at") or setup_payload.get("updated_at") or timezone.now().isoformat(),
    }
    for key in (
        "diagnostics",
        "step_states",
        "directory_dependency_report",
        "directory_static_report",
        "directory_build_report",
        "repair_status",
        "worker_queue",
        "failure_kind",
        "failure_class",
        "failed_preview_url",
        "failedPreviewUrl",
        "failed_step",
        "failedStep",
        "preview_failure_details",
        "previewFailureDetails",
        "directory_quality_gates",
        "directoryQualityGates",
        "directory_browser_repair",
        "directoryBrowserRepair",
        "directory_visual_style_report",
        "directoryVisualStyleReport",
        "directory_visual_repair",
        "directoryVisualRepair",
        "directory_build_verification",
        "baseline_build_blocked",
        "baselineBuildBlocked",
        "code_review_only",
        "codeReviewOnly",
        "code_review_reason",
        "codeReviewReason",
        "preview_runtime_unsupported",
        "previewRuntimeUnsupported",
        "preview_unsupported_reason",
        "previewUnsupportedReason",
        "verifier_receipt_sha256",
        "hosted_setup_verified_candidate_sha256",
        "output_excerpt",
    ):
        value = data.get(key)
        if value is None and isinstance(setup_payload, dict):
            value = setup_payload.get(key)
        if value is None and isinstance(result, dict):
            value = result.get(key)
        if value not in (None, "", {}, []):
            fields[key] = value
    return sanitize_json_for_postgres(fields)


def _sync_article_system_setup_callback_to_run(*, data: dict, event_type: str) -> Optional[ContentFactoryRun]:
    from . import website_setup_preview as setup_visual

    data = sanitize_json_for_postgres(data if isinstance(data, dict) else {})
    event_type = str(sanitize_json_for_postgres(event_type) or "")
    run_id = str(data.get("run_id") or data.get("job_id") or "").strip()
    if not run_id:
        return None
    bind_dispatch_token_run(client_request_id=data.get("client_request_id"), remote_run_id=run_id)

    existing_run = ContentFactoryRun.objects.filter(run_id=run_id).first()
    emitted_at = _callback_event_emitted_at(data)
    if not data.get("_execution_version_validated") and _callback_event_is_stale(existing_run=existing_run, emitted_at=emitted_at):
        logger.info(
            "Ignoring stale article_system_setup callback for run %s: event=%s emitted_at=%s predates last synced event %s",
            run_id,
            event_type,
            emitted_at.isoformat(),
            existing_run.last_event_emitted_at.isoformat(),
        )
        return existing_run
    setup_payload = sanitize_json_for_postgres(
        data.get("article_system_setup") if isinstance(data.get("article_system_setup"), dict) else {}
    )
    live_preview = sanitize_json_for_postgres(
        data.get("live_preview") if isinstance(data.get("live_preview"), dict) else {}
    )
    result = sanitize_json_for_postgres(dict((existing_run.result if existing_run else None) or {}))
    incoming_generation = _article_system_setup_resume_generation(data, setup_payload)
    existing_generation = _article_system_setup_resume_generation(
        result,
        result.get("article_system_setup") if isinstance(result.get("article_system_setup"), dict) else {},
    )
    if existing_generation and incoming_generation < existing_generation:
        logger.info(
            "article_system_setup_callback_ignored_stale_attempt run_id=%s event=%s incoming_generation=%s current_generation=%s",
            run_id,
            event_type,
            incoming_generation,
            existing_generation,
        )
        return existing_run
    # Retain the worker rung across sparse preview/merge callbacks. A merge of a
    # wiring-only PR or an unverified static section cannot mint a ready website.
    incoming_ladder = setup_payload.get("setup_ladder") or data.get("setup_ladder")
    if isinstance(incoming_ladder, dict):
        result["setup_ladder"] = incoming_ladder
    if data.get("setup_cache_approved") is False or setup_payload.get("setup_cache_approved") is False:
        result["setup_cache_approved"] = False
    common_fields = _article_system_setup_common_callback_fields(data=data, setup_payload=setup_payload, result=result)
    preview_url_value = str(data.get("preview_url") or setup_payload.get("preview_url") or "").strip()
    fallback_preview_url_value = str(
        data.get("fallback_preview_url")
        or setup_payload.get("fallback_preview_url")
        or live_preview.get("fallbackPreviewUrl")
        or live_preview.get("fallback_preview_url")
        or ""
    ).strip()
    live_preview_url_value = str(data.get("live_preview_url") or setup_payload.get("live_preview_url") or "").strip()
    failed_preview_url_value = str(
        data.get("failed_preview_url")
        or data.get("failedPreviewUrl")
        or setup_payload.get("failed_preview_url")
        or setup_payload.get("failedPreviewUrl")
        or live_preview.get("failedPreviewUrl")
        or live_preview.get("failed_preview_url")
        or result.get("failed_preview_url")
        or result.get("failedPreviewUrl")
        or ""
    ).strip()
    failure_kind_value = str(
        data.get("failure_kind")
        or data.get("failureKind")
        or setup_payload.get("failure_kind")
        or setup_payload.get("failureKind")
        or live_preview.get("failureKind")
        or live_preview.get("failure_kind")
        or result.get("failure_kind")
        or result.get("failureKind")
        or ""
    ).strip()
    failed_step_value = str(
        data.get("failed_step")
        or data.get("failedStep")
        or setup_payload.get("failed_step")
        or setup_payload.get("failedStep")
        or live_preview.get("failedPhase")
        or live_preview.get("failed_phase")
        or result.get("failed_step")
        or result.get("failedStep")
        or ""
    ).strip()
    preview_failure_details = (
        data.get("preview_failure_details")
        or data.get("previewFailureDetails")
        or setup_payload.get("preview_failure_details")
        or setup_payload.get("previewFailureDetails")
        or result.get("preview_failure_details")
        or result.get("previewFailureDetails")
    )
    directory_quality_gates = (
        data.get("directory_quality_gates")
        or data.get("directoryQualityGates")
        or setup_payload.get("directory_quality_gates")
        or setup_payload.get("directoryQualityGates")
        or result.get("directory_quality_gates")
        or result.get("directoryQualityGates")
    )
    new_attempt = int(data.get("resume_generation") or data.get("generation") or 0) > int(result.get("resume_generation") or result.get("generation") or 0)
    if new_attempt:
        for source in (setup_payload, result):
            source.pop("directory_browser_repair", None)
            source.pop("directoryBrowserRepair", None)
    latest_failure = data.get("failure") if isinstance(data.get("failure"), dict) else {}
    if latest_failure.get("code") and not (data.get("directory_browser_repair") or data.get("directoryBrowserRepair")):
        data = {**data, "directory_browser_repair": {"status": "rejected", "code": latest_failure["code"],
            "message": latest_failure.get("message") or data.get("error") or "", "source": "current_failure"}}
    directory_browser_repair = (
        data.get("directory_browser_repair")
        or data.get("directoryBrowserRepair")
        or setup_payload.get("directory_browser_repair")
        or setup_payload.get("directoryBrowserRepair")
        or result.get("directory_browser_repair")
        or result.get("directoryBrowserRepair")
    )
    directory_visual_style_report = (
        data.get("directory_visual_style_report")
        or data.get("directoryVisualStyleReport")
        or setup_payload.get("directory_visual_style_report")
        or setup_payload.get("directoryVisualStyleReport")
        or result.get("directory_visual_style_report")
        or result.get("directoryVisualStyleReport")
    )
    directory_visual_repair = (
        data.get("directory_visual_repair")
        or data.get("directoryVisualRepair")
        or setup_payload.get("directory_visual_repair")
        or setup_payload.get("directoryVisualRepair")
        or result.get("directory_visual_repair")
        or result.get("directoryVisualRepair")
    )
    current_step_value = str(
        data.get("current_step")
        or data.get("step")
        or setup_payload.get("current_step")
        or setup_payload.get("currentStep")
        or (existing_run.current_step if existing_run else "")
        or "queued"
    ).strip()
    resume_generation = _article_system_setup_resume_generation(data, setup_payload, result)
    live_preview_exact = bool(live_preview.get("exactRender") or live_preview.get("exact_render"))
    if not live_preview_exact and not fallback_preview_url_value:
        candidate_preview = str(live_preview.get("previewUrl") or live_preview.get("preview_url") or "").strip()
        if candidate_preview and (
            live_preview.get("fullSiteBuildSkipped")
            or live_preview.get("full_site_build_skipped")
            or str(live_preview.get("renderConfidence") or live_preview.get("render_confidence") or "").strip().lower() == "fallback"
        ):
            fallback_preview_url_value = candidate_preview
    result.update(
        {
            "status": str(data.get("status") or setup_payload.get("status") or event_type).strip(),
            "event": event_type,
            "run_id": run_id,
            "job_id": str(data.get("job_id") or run_id),
            "workflow": str(data.get("workflow") or "article_system_setup"),
            "domain": str(data.get("domain") or (existing_run.domain if existing_run else "") or ""),
            "github_repo": str(data.get("github_repo") or (existing_run.github_repo if existing_run else "") or ""),
            "parent_run_id": data.get("parent_run_id"),
            "scan_run_id": data.get("scan_run_id") or data.get("parent_run_id"),
            "setup_run_id": run_id,
            "source_setup_run_id": data.get("source_setup_run_id") or data.get("setup_run_id") or run_id,
            "rescan_run_id": data.get("rescan_run_id") or setup_payload.get("rescan_run_id"),
            "merge_status": data.get("merge_status") or setup_payload.get("merge_status"),
            "article_system_setup": setup_payload,
            "pr_url": data.get("pr_url") or setup_payload.get("pr_url"),
            "pr_number": data.get("pr_number") or data.get("prNumber") or setup_payload.get("pr_number") or setup_payload.get("prNumber"),
            "preview_url": preview_url_value,
            "fallback_preview_url": fallback_preview_url_value,
            "failed_preview_url": failed_preview_url_value,
            "failure_kind": failure_kind_value,
            "failed_step": failed_step_value,
            "preview_failure_details": preview_failure_details,
            "directory_quality_gates": directory_quality_gates,
            "directory_browser_repair": directory_browser_repair,
            "directory_visual_style_report": directory_visual_style_report,
            "directory_visual_repair": directory_visual_repair,
            "live_preview_url": live_preview_url_value,
            "approve_url": data.get("approve_url") or setup_payload.get("approve_url"),
            "deny_url": data.get("deny_url") or setup_payload.get("deny_url"),
            "feedback_batch_id": data.get("feedback_batch_id") or result.get("feedback_batch_id"),
            "review_comments_path": data.get("review_comments_path") or result.get("review_comments_path"),
            "livePreview": live_preview,
            "live_preview": live_preview,
            "error_code": data.get("error_code") or setup_payload.get("error_code") or result.get("error_code"),
            "builder_run_url": data.get("builder_run_url") or live_preview.get("builderRunUrl") or live_preview.get("builder_run_url") or result.get("builder_run_url"),
            "failed_phase": data.get("failed_phase") or live_preview.get("failedPhase") or live_preview.get("failed_phase") or result.get("failed_phase"),
            "failed_command": data.get("failed_command") or live_preview.get("failedCommand") or live_preview.get("failed_command") or result.get("failed_command"),
            "log_excerpt": data.get("log_excerpt") or live_preview.get("logExcerpt") or live_preview.get("log_excerpt") or result.get("log_excerpt"),
            "retryable": (
                data.get("retryable")
                if data.get("retryable") is not None
                else setup_payload.get("retryable", result.get("retryable"))
            ),
            "retry_available": (
                data.get("retry_available")
                if data.get("retry_available") is not None
                else setup_payload.get("retry_available", result.get("retry_available"))
            ),
            "stale": data.get("stale") if data.get("stale") is not None else result.get("stale"),
            "stale_reason": data.get("stale_reason") or result.get("stale_reason"),
            "queue_name": data.get("queue_name") or setup_payload.get("queue_name") or result.get("queue_name"),
            "queued_at": data.get("queued_at") or setup_payload.get("queued_at") or result.get("queued_at"),
            "setup_queue": data.get("setup_queue") or result.get("setup_queue"),
            **common_fields,
            "current_step": current_step_value,
            "currentStep": current_step_value,
            "resume_generation": data.get("resume_generation") or setup_payload.get("resume_generation") or result.get("resume_generation"),
            "resumeGeneration": data.get("resumeGeneration") or setup_payload.get("resumeGeneration") or result.get("resumeGeneration"),
            "is_current_attempt": data.get("is_current_attempt") if data.get("is_current_attempt") is not None else setup_payload.get("is_current_attempt", result.get("is_current_attempt")),
            "isCurrentAttempt": data.get("isCurrentAttempt") if data.get("isCurrentAttempt") is not None else setup_payload.get("isCurrentAttempt", result.get("isCurrentAttempt")),
        }
    )

    if event_type == "article_system_setup_progress":
        setup_payload = dict(setup_payload)
        setup_status = str(data.get("status") or setup_payload.get("status") or "running").strip() or "running"
        if setup_status in {"processing", "in_progress"}:
            setup_status = "running"
        result = _clear_article_system_setup_retry_state(
            result,
            current_step=current_step_value,
            resume_generation=resume_generation or None,
        )
        setup_payload.update(common_fields)
        setup_payload["status"] = setup_status
        setup_payload["setup_run_id"] = run_id
        setup_payload["source_setup_run_id"] = result.get("source_setup_run_id") or run_id
        setup_payload["current_step"] = current_step_value
        setup_payload["currentStep"] = current_step_value
        setup_payload["retry_available"] = False
        setup_payload["retryAvailable"] = False
        setup_payload["retryable"] = False
        setup_payload["is_current_attempt"] = True
        setup_payload["isCurrentAttempt"] = True
        setup_payload.pop("error", None)
        setup_payload.pop("error_code", None)
        for key in ARTICLE_SYSTEM_SETUP_FAILURE_METADATA_KEYS:
            setup_payload.pop(key, None)
        result.update(common_fields)
        result["status"] = setup_status
        result["message"] = data.get("message") or result.get("message")
        result["article_system_setup"] = setup_payload
        result.pop("error", None)
        result.pop("error_code", None)
        result.pop("errors", None)
        result.pop("livePreview", None)
        result.pop("live_preview", None)
        for key in ARTICLE_SYSTEM_SETUP_FAILURE_METADATA_KEYS:
            result.pop(key, None)
        result["retry_available"] = False
        result["retryable"] = False
        run_status = ContentFactoryRunStatus.QUEUED if setup_status == "queued" else ContentFactoryRunStatus.RUNNING
        approval_state = ContentFactoryApprovalState.NOT_REQUIRED
        current_step = current_step_value
        error = ""
    elif event_type == "article_system_setup_cancelled":
        setup_payload = dict(setup_payload)
        setup_payload.update(common_fields)
        setup_payload.update(
            {
                "status": "cancelled",
                "setup_run_id": run_id,
                "source_setup_run_id": result.get("source_setup_run_id") or run_id,
                "current_step": "cancelled",
                "currentStep": "cancelled",
                "cancelled": True,
                "cancelled_at": data.get("cancelled_at") or timezone.now().isoformat(),
                "approve_url": None,
                "deny_url": None,
                "requested_action": None,
                "retry_available": False,
                "retryable": False,
                "cleanup": data.get("cleanup") if isinstance(data.get("cleanup"), dict) else {},
            }
        )
        result.update(
            {
                "status": "cancelled",
                "setup_status": "cancelled",
                "setupStatus": "cancelled",
                "cancelled": True,
                "cancelled_at": setup_payload["cancelled_at"],
                "current_step": "cancelled",
                "currentStep": "cancelled",
                "approve_url": None,
                "deny_url": None,
                "requested_action": None,
                "retry_available": False,
                "retryable": False,
                "cleanup": setup_payload["cleanup"],
                "article_system_setup": setup_payload,
            }
        )
        run_status = ContentFactoryRunStatus.CANCELLED
        approval_state = ContentFactoryApprovalState.NOT_REQUIRED
        current_step = "cancelled"
        error = ""
    elif event_type == "article_system_setup_completed":
        setup_payload = dict(setup_payload)
        setup_payload.update(common_fields)
        setup_payload["status"] = "merged_verifying"
        setup_payload["setup_run_id"] = run_id
        setup_payload["source_setup_run_id"] = result.get("source_setup_run_id") or run_id
        setup_payload["merge_status"] = result.get("merge_status") or "merged"
        if result.get("rescan_run_id"):
            setup_payload["rescan_run_id"] = result.get("rescan_run_id")
        result["status"] = "completed"
        result["merge_status"] = setup_payload["merge_status"]
        result["article_system_setup"] = setup_payload
        run_status = ContentFactoryRunStatus.COMPLETED
        approval_state = ContentFactoryApprovalState.APPROVED
        current_step = "completed"
        error = ""
    elif event_type == "article_system_setup_pr_created":
        setup_payload = dict(setup_payload)
        setup_payload.update(common_fields)
        setup_payload["status"] = "pr_created"
        setup_payload["setup_status"] = "pr_created"
        setup_payload["setupStatus"] = "pr_created"
        setup_payload["setup_run_id"] = run_id
        setup_payload["source_setup_run_id"] = result.get("source_setup_run_id") or run_id
        setup_payload["merge_status"] = result.get("merge_status") or "not_merged"
        setup_payload["mergeStatus"] = setup_payload["merge_status"]
        setup_payload["current_step"] = "create_pull_request"
        setup_payload["currentStep"] = "create_pull_request"
        if result.get("pr_url"):
            setup_payload["pr_url"] = result.get("pr_url")
            setup_payload["prUrl"] = result.get("pr_url")
        if result.get("pr_number") not in (None, ""):
            setup_payload["pr_number"] = result.get("pr_number")
            setup_payload["prNumber"] = result.get("pr_number")
        result["status"] = "setup_pr_created"
        result["setup_status"] = "pr_created"
        result["setupStatus"] = "pr_created"
        result["merge_status"] = setup_payload["merge_status"]
        result["mergeStatus"] = setup_payload["mergeStatus"]
        result["current_step"] = "create_pull_request"
        result["currentStep"] = "create_pull_request"
        result["article_system_setup"] = setup_payload
        run_status = ContentFactoryRunStatus.COMPLETED
        approval_state = ContentFactoryApprovalState.APPROVED
        current_step = "create_pull_request"
        error = ""
    elif event_type == "article_system_setup_pr_create_failed":
        previous = existing_run.result if existing_run and isinstance(existing_run.result, dict) else {}
        if not existing_run or existing_run.workflow != "article_system_setup":
            return existing_run
        previous_setup = previous.get("article_system_setup")
        previous_setup = previous_setup if isinstance(previous_setup, dict) else {}
        if (existing_run.status in {ContentFactoryRunStatus.CANCELLED, ContentFactoryRunStatus.COMPLETED,
                                    ContentFactoryRunStatus.DENIED}
                or existing_run.approval_state == ContentFactoryApprovalState.DENIED
                or any(row.get(key) for row in (previous, previous_setup)
                       for key in ("pr_url", "prUrl", "pr_number", "prNumber"))):
            return existing_run
        setup_payload = {**previous_setup, **setup_payload}
        reason = data.get("reason")
        if reason not in ("github_context_missing", "github_pr_verification_pending"):
            reason = "github_pr_create_failed"
        error = {
            "github_context_missing": "The setup repository, branch or GitHub authorisation is missing.",
            "github_pr_verification_pending": "Verify the setup pull request's current revision in GitHub before continuing.",
            "github_pr_create_failed": "GitHub could not create the setup pull request after approval.",
        }[reason]
        failure = {
            "code": "setup_verification_required",
            "reason": reason,
            "provider_status": data.get("provider_status") if type(data.get("provider_status")) is int else None,
            "candidate_pr_number": data.get("candidate_pr_number") if type(data.get("candidate_pr_number")) is int else None,
            "branch_name": data.get("branch_name") or setup_payload.get("branch_name"),
            "base_branch": data.get("base_branch") or setup_payload.get("base_branch"),
            "reviewed_head_sha": data.get("reviewed_head_sha") or setup_payload.get("head_sha"),
            "reviewed_base_sha": data.get("reviewed_base_sha") or setup_payload.get("source_sha"),
        }
        setup_payload.update(
            status="setup_pr_create_failed", setup_status="setup_pr_create_failed",
            setupStatus="setup_pr_create_failed", current_step="create_pull_request",
            error_code="setup_verification_required", pr_creation_failure=failure,
        )
        for key in ("parent_run_id", "scan_run_id", "preview_url", "fallback_preview_url",
                    "live_preview_url", "livePreview", "live_preview"):
            if not result.get(key) and key in previous:
                result[key] = previous[key]
        result.update(
            status="setup_pr_create_failed", error_code="setup_verification_required",
            current_step="create_pull_request", currentStep="create_pull_request",
            article_system_setup=setup_payload, pr_creation_failure=failure,
            retry_available=data.get("retry_available") is True, retryable=data.get("retry_available") is True,
        )
        data = {**data, "resume_available": result["retry_available"]}
        run_status = ContentFactoryRunStatus.BLOCKED
        approval_state = ContentFactoryApprovalState.APPROVED
        current_step = "create_pull_request"
    elif event_type in {"article_system_setup_preview_failed", "article_system_setup_failed"}:
        setup_payload = dict(setup_payload)
        setup_payload.update(common_fields)
        setup_payload["status"] = "preview_failed"
        setup_payload["setup_run_id"] = run_id
        error_code = (
            data.get("error_code")
            or setup_payload.get("error_code")
            or live_preview.get("errorCode")
            or live_preview.get("error_code")
        )
        preview_error = str(
            data.get("error")
            or setup_payload.get("error")
            or live_preview.get("error")
            or "Articles setup preview could not be prepared."
        ).strip()
        setup_payload["error"] = preview_error
        setup_payload["error_code"] = error_code
        if failed_preview_url_value:
            setup_payload["failed_preview_url"] = failed_preview_url_value
            setup_payload["failedPreviewUrl"] = failed_preview_url_value
        if failure_kind_value:
            setup_payload["failure_kind"] = failure_kind_value
            setup_payload["failureKind"] = failure_kind_value
        if failed_step_value:
            setup_payload["failed_step"] = failed_step_value
            setup_payload["failedStep"] = failed_step_value
        if isinstance(preview_failure_details, dict):
            setup_payload["preview_failure_details"] = preview_failure_details
            setup_payload["previewFailureDetails"] = preview_failure_details
        if isinstance(directory_quality_gates, dict):
            setup_payload["directory_quality_gates"] = directory_quality_gates
            setup_payload["directoryQualityGates"] = directory_quality_gates
        if isinstance(directory_browser_repair, dict):
            setup_payload["directory_browser_repair"] = directory_browser_repair
            setup_payload["directoryBrowserRepair"] = directory_browser_repair
        if isinstance(directory_visual_style_report, dict):
            setup_payload["directory_visual_style_report"] = directory_visual_style_report
            setup_payload["directoryVisualStyleReport"] = directory_visual_style_report
        if isinstance(directory_visual_repair, dict):
            setup_payload["directory_visual_repair"] = directory_visual_repair
            setup_payload["directoryVisualRepair"] = directory_visual_repair
        setup_payload.pop("approve_url", None)
        setup_payload.pop("deny_url", None)
        if live_preview:
            live_preview = dict(live_preview)
            live_preview.setdefault("error", preview_error)
            if error_code:
                live_preview.setdefault("errorCode", error_code)
            if failed_preview_url_value:
                live_preview.setdefault("failedPreviewUrl", failed_preview_url_value)
                live_preview.setdefault("failed_preview_url", failed_preview_url_value)
            if failure_kind_value:
                live_preview.setdefault("failureKind", failure_kind_value)
                live_preview.setdefault("failure_kind", failure_kind_value)
            if failed_step_value:
                live_preview.setdefault("failedPhase", failed_step_value)
                live_preview.setdefault("failed_phase", failed_step_value)
        from .website_failure_classes import failure_class
        classification = failure_class(error_code, {**data, "article_system_setup": setup_payload},
            retryable=data.get("retryable", setup_payload.get("retryable", live_preview.get("retryable", False))))
        setup_payload["failure_class"] = classification
        setup_payload["retryable"] = classification == "transient"
        setup_payload["retry_available"] = bool(
            data.get("retry_available")
            if data.get("retry_available") is not None
            else setup_payload.get("retryable", True)
        )
        result["status"] = "preview_failed"
        result["error_code"] = error_code
        result["failure_class"] = classification
        result["article_system_setup"] = setup_payload
        result["preview_url"] = ""
        result.pop("approve_url", None)
        result.pop("deny_url", None)
        result["error"] = preview_error
        result["error_code"] = setup_payload.get("error_code")
        if failed_preview_url_value:
            result["failed_preview_url"] = failed_preview_url_value
            result["failedPreviewUrl"] = failed_preview_url_value
        if failure_kind_value:
            result["failure_kind"] = failure_kind_value
            result["failureKind"] = failure_kind_value
        if failed_step_value:
            result["failed_step"] = failed_step_value
            result["failedStep"] = failed_step_value
        if isinstance(preview_failure_details, dict):
            result["preview_failure_details"] = preview_failure_details
            result["previewFailureDetails"] = preview_failure_details
        if isinstance(directory_quality_gates, dict):
            result["directory_quality_gates"] = directory_quality_gates
            result["directoryQualityGates"] = directory_quality_gates
        if isinstance(directory_browser_repair, dict):
            result["directory_browser_repair"] = directory_browser_repair
            result["directoryBrowserRepair"] = directory_browser_repair
        if isinstance(directory_visual_style_report, dict):
            result["directory_visual_style_report"] = directory_visual_style_report
            result["directoryVisualStyleReport"] = directory_visual_style_report
        if isinstance(directory_visual_repair, dict):
            result["directory_visual_repair"] = directory_visual_repair
            result["directoryVisualRepair"] = directory_visual_repair
        result["livePreview"] = live_preview
        result["live_preview"] = live_preview
        result["retryable"] = bool(setup_payload.get("retryable", True))
        result["retry_available"] = bool(setup_payload.get("retry_available", True))
        run_status = ContentFactoryRunStatus.BLOCKED
        approval_state = ContentFactoryApprovalState.NOT_REQUIRED
        current_step = "preview_failed"
        error = preview_error
        if event_type == "article_system_setup_failed":
            setup_payload["status"] = result["status"] = "failed"
            run_status = ContentFactoryRunStatus.FAILED
            current_step = "failed"
    elif (event_type == "article_system_setup_preview_ready"
            and (record := setup_visual.retained(data)) and record["run_id"] == run_id
            and (data.get("status") in ("preview_ready", "design_preview_ready")
                 or setup_payload.get("status") in ("preview_ready", "design_preview_ready"))
            and (record["candidate_sha"] is None or record["candidate_sha"] == setup_visual.candidate_head({**result, **data}))):
        # A retained capture can be reviewed when its sandbox has closed and
        # there is no interactive URL. The exact action still verifies scope.
        review_status = "preview_ready" if record["kind"] == "exact" else "design_preview_ready"
        setup_payload = {**setup_payload, **common_fields, "status": review_status,
            "setup_run_id": run_id, "source_sha": record["source_sha"], "code_review_only": False}
        result.update(status=review_status, article_system_setup=setup_payload,
                      source_sha=record["source_sha"], code_review_only=False)
        for key in ARTICLE_SYSTEM_SETUP_FAILURE_METADATA_KEYS:
            result.pop(key, None)
            setup_payload.pop(key, None)
        run_status = ContentFactoryRunStatus.AWAITING_APPROVAL
        approval_state = ContentFactoryApprovalState.APPROVAL_REQUIRED
        current_step = "await_review"
        error = ""
    elif event_type == "article_system_setup_code_review_ready":
        # Server-rendered stacks (FastAPI/Django/Rails/...) have no hosted preview
        # shape, so Content Factory hands review to the setup branch diff instead.
        # Unlike a URL-less preview_ready (which means "still building"), this state
        # is reviewable NOW: approval affordances must survive.
        setup_payload = dict(setup_payload)
        setup_payload.update(common_fields)
        setup_payload["status"] = "code_review_ready"
        setup_payload["setup_run_id"] = run_id
        setup_payload["source_setup_run_id"] = result.get("source_setup_run_id") or run_id
        setup_payload["live_preview_url"] = live_preview_url_value
        setup_payload["preview_url"] = ""
        baseline_build_blocked = bool(
            data.get("baseline_build_blocked")
            or data.get("baselineBuildBlocked")
            or setup_payload.get("baseline_build_blocked")
            or result.get("baseline_build_blocked")
        )
        preview_runtime_unsupported = bool(
            data.get("preview_runtime_unsupported")
            or data.get("previewRuntimeUnsupported")
            or setup_payload.get("preview_runtime_unsupported")
            or result.get("preview_runtime_unsupported")
        ) and not baseline_build_blocked
        code_review_reason = str(
            data.get("code_review_reason")
            or data.get("codeReviewReason")
            or setup_payload.get("code_review_reason")
            or result.get("code_review_reason")
            or ""
        ).strip()
        setup_payload["baseline_build_blocked"] = baseline_build_blocked
        setup_payload["code_review_only"] = True
        setup_payload["code_review_reason"] = code_review_reason
        setup_payload["preview_runtime_unsupported"] = preview_runtime_unsupported
        setup_payload["preview_unsupported_reason"] = str(
            data.get("preview_unsupported_reason") or setup_payload.get("preview_unsupported_reason") or ""
        )
        setup_payload["approve_url"] = str(data.get("approve_url") or setup_payload.get("approve_url") or "")
        setup_payload["deny_url"] = str(data.get("deny_url") or setup_payload.get("deny_url") or "")
        for key in ARTICLE_SYSTEM_SETUP_FAILURE_METADATA_KEYS:
            result.pop(key, None)
            setup_payload.pop(key, None)
        result["status"] = "code_review_ready"
        result["preview_url"] = ""
        result["approve_url"] = setup_payload["approve_url"]
        result["deny_url"] = setup_payload["deny_url"]
        result["baseline_build_blocked"] = baseline_build_blocked
        result["code_review_only"] = True
        result["code_review_reason"] = code_review_reason
        result["preview_runtime_unsupported"] = preview_runtime_unsupported
        result["preview_unsupported_reason"] = setup_payload["preview_unsupported_reason"]
        result["article_system_setup"] = setup_payload
        result["livePreview"] = live_preview
        result["live_preview"] = live_preview
        run_status = ContentFactoryRunStatus.AWAITING_APPROVAL
        approval_state = ContentFactoryApprovalState.APPROVAL_REQUIRED
        current_step = "await_review"
        error = ""
    elif event_type == "article_system_setup_preview_ready" and not preview_url_value:
        setup_payload = dict(setup_payload)
        setup_payload.update(common_fields)
        setup_payload["status"] = "preview_building"
        setup_payload["setup_run_id"] = run_id
        setup_payload["source_setup_run_id"] = result.get("source_setup_run_id") or run_id
        setup_payload["live_preview_url"] = live_preview_url_value
        setup_payload.pop("preview_url", None)
        setup_payload.pop("approve_url", None)
        setup_payload.pop("deny_url", None)
        for key in ARTICLE_SYSTEM_SETUP_FAILURE_METADATA_KEYS:
            result.pop(key, None)
            setup_payload.pop(key, None)
        result["status"] = "preview_building"
        result["preview_url"] = ""
        result.pop("approve_url", None)
        result.pop("deny_url", None)
        result["article_system_setup"] = setup_payload
        result["livePreview"] = live_preview
        result["live_preview"] = live_preview
        run_status = ContentFactoryRunStatus.RUNNING
        approval_state = ContentFactoryApprovalState.NOT_REQUIRED
        current_step = "start_hosted_preview"
        error = ""
    elif event_type == "article_system_setup_preview_fallback_ready" or (
        event_type == "article_system_setup_preview_ready" and preview_url_value and not live_preview_exact
    ):
        fallback_preview_url_value = fallback_preview_url_value or preview_url_value
        setup_payload = dict(setup_payload)
        setup_payload.update(common_fields)
        setup_payload["status"] = "fallback_ready"
        setup_payload["setup_run_id"] = run_id
        setup_payload["source_setup_run_id"] = result.get("source_setup_run_id") or run_id
        setup_payload["preview_url"] = ""
        setup_payload["fallback_preview_url"] = fallback_preview_url_value
        setup_payload["live_preview_url"] = live_preview_url_value
        setup_payload.pop("approve_url", None)
        setup_payload.pop("deny_url", None)
        for key in ARTICLE_SYSTEM_SETUP_FAILURE_METADATA_KEYS:
            result.pop(key, None)
            setup_payload.pop(key, None)
        warning = str(
            data.get("error")
            or setup_payload.get("error")
            or "Exact articles setup preview is unavailable; the hosted URL is a route-scoped fallback and cannot be approved."
        ).strip()
        setup_payload["error"] = warning
        setup_payload["error_code"] = data.get("error_code") or setup_payload.get("error_code") or "article_system_setup_preview_not_exact"
        from .website_failure_classes import failure_class
        classification = failure_class(setup_payload["error_code"], {**data, "article_system_setup": setup_payload},
            retryable=data.get("retryable", setup_payload.get("retryable", False)))
        setup_payload["failure_class"] = classification
        setup_payload["retryable"] = classification == "transient"
        result["failure_class"] = classification
        result["status"] = "fallback_ready"
        result["preview_url"] = ""
        result.pop("approve_url", None)
        result.pop("deny_url", None)
        result["fallback_preview_url"] = fallback_preview_url_value
        result["article_system_setup"] = setup_payload
        result["livePreview"] = live_preview
        result["live_preview"] = live_preview
        result["error"] = warning
        result["error_code"] = setup_payload["error_code"]
        result["retryable"] = bool(setup_payload.get("retryable", True))
        result["retry_available"] = bool(setup_payload.get("retryable", True))
        run_status = ContentFactoryRunStatus.BLOCKED
        approval_state = ContentFactoryApprovalState.NOT_REQUIRED
        current_step = "fallback_ready"
        error = warning
    elif event_type == "article_system_setup_manual_merge_required":
        setup_payload = dict(setup_payload)
        setup_payload.update(common_fields)
        setup_payload["status"] = "manual_merge_required"
        setup_payload["setup_run_id"] = run_id
        setup_payload["source_setup_run_id"] = result.get("source_setup_run_id") or run_id
        setup_payload["merge_status"] = result.get("merge_status") or "manual_required"
        result["status"] = "manual_merge_required"
        result["merge_status"] = setup_payload["merge_status"]
        result["article_system_setup"] = setup_payload
        run_status = ContentFactoryRunStatus.BLOCKED
        approval_state = ContentFactoryApprovalState.APPROVED
        current_step = "manual_merge_required"
        error = str(data.get("message") or "Manual merge is required for this article system setup.")
    else:
        setup_payload = dict(setup_payload)
        setup_payload.update(common_fields)
        setup_payload["status"] = setup_payload.get("status") or "preview_ready"
        setup_payload["setup_run_id"] = run_id
        setup_payload["source_setup_run_id"] = result.get("source_setup_run_id") or run_id
        for key in ARTICLE_SYSTEM_SETUP_FAILURE_METADATA_KEYS:
            result.pop(key, None)
            setup_payload.pop(key, None)
        result["article_system_setup"] = setup_payload
        run_status = ContentFactoryRunStatus.AWAITING_APPROVAL
        approval_state = ContentFactoryApprovalState.APPROVAL_REQUIRED
        current_step = "await_review"
        error = ""

    result = setup_visual.merge_preview(existing_run.result if existing_run else {}, result, observation=data, incoming=data)
    result = sanitize_json_for_postgres(result)
    setup_payload = sanitize_json_for_postgres(setup_payload)
    live_preview = sanitize_json_for_postgres(live_preview)
    error = str(sanitize_json_for_postgres(error) or "")
    run_defaults = sanitize_json_for_postgres(
        {
            "workflow": "article_system_setup",
            "domain": result["domain"],
            "github_repo": result["github_repo"],
            "slack_user_id": str(data.get("slack_user_id") or (existing_run.slack_user_id if existing_run else "") or ""),
            "status": run_status,
            "current_step": current_step,
            "approval_state": approval_state,
            "artifact_root": (existing_run.artifact_root if existing_run else ""),
            "step_order": (existing_run.step_order if existing_run else []) or ["load_context", "validate_plan", "prepare_branch", "create_pull_request", "start_hosted_preview", "await_review"],
            "acceptance_summary": (existing_run.acceptance_summary if existing_run else {}),
            "verification_summary": (existing_run.verification_summary if existing_run else {}),
            "run_request": (existing_run.run_request if existing_run else {}) or {
                "workflow": "article_system_setup",
                "domain": result["domain"],
                "github_repo": result["github_repo"],
                "parent_run_id": data.get("parent_run_id"),
                "scan_run_id": data.get("scan_run_id") or data.get("parent_run_id"),
            },
            "result": result,
            "error": error,
            "resume_available": bool(data["resume_available"]) if data.get("resume_available") is not None
                else bool(result.get("retry_available") or (existing_run.resume_available if existing_run else False)),
            # Datetime watermark; passes through sanitize_json_for_postgres untouched.
            "last_event_emitted_at": emitted_at or (existing_run.last_event_emitted_at if existing_run else None),
        }
    )
    setup_request = _legacy_setup_review_worker_request(run_id, data)
    if setup_request:
        saved_request = run_defaults["run_request"]
        if all(key not in saved_request or saved_request[key] == value for key, value in setup_request.items()):
            run_defaults["run_request"] = {**saved_request, **setup_request}

    run, _created = ContentFactoryRun.objects.update_or_create(
        run_id=run_id,
        defaults=run_defaults,
    )

    parent_run_id = str(data.get("parent_run_id") or data.get("scan_run_id") or "").strip()
    if parent_run_id:
        parent = ContentFactoryRun.objects.filter(run_id=parent_run_id).first()
        if parent:
            parent_result = sanitize_json_for_postgres(dict(parent.result or {}))
            parent_setup = sanitize_json_for_postgres(dict(parent_result.get("article_system_setup") or {}))
            parent_setup.update(setup_payload)
            parent_setup["setup_run_id"] = run_id
            parent_result.update(
                {
                    "setup_run_id": run_id,
                    "source_setup_run_id": result.get("source_setup_run_id") or run_id,
                    "rescan_run_id": result.get("rescan_run_id"),
                    "merge_status": result.get("merge_status"),
                    "article_system_setup": parent_setup,
                    "preview_url": result.get("preview_url"),
                    "fallback_preview_url": result.get("fallback_preview_url"),
                    "failed_preview_url": result.get("failed_preview_url"),
                    "failure_kind": result.get("failure_kind"),
                    "failed_step": result.get("failed_step"),
                    "preview_failure_details": result.get("preview_failure_details"),
                    "directory_quality_gates": result.get("directory_quality_gates"),
                    "directory_browser_repair": result.get("directory_browser_repair"),
                    "directory_visual_style_report": result.get("directory_visual_style_report"),
                    "directory_visual_repair": result.get("directory_visual_repair"),
                    "pr_url": result.get("pr_url"),
                    "pr_number": result.get("pr_number"),
                    "live_preview_url": result.get("live_preview_url"),
                }
            )
            parent.result = sanitize_json_for_postgres(parent_result)
            if event_type == "article_system_setup_cancelled":
                parent_result.update(
                    {
                        "status": "article_system_setup_cancelled",
                        "scaffold_status": "cancelled",
                        "requested_action": None,
                        "approve_url": None,
                        "deny_url": None,
                    }
                )
                parent.result = sanitize_json_for_postgres(parent_result)
                if parent.status in {
                    ContentFactoryRunStatus.QUEUED,
                    ContentFactoryRunStatus.RUNNING,
                    ContentFactoryRunStatus.AWAITING_CONFIRMATION,
                    ContentFactoryRunStatus.AWAITING_APPROVAL,
                    ContentFactoryRunStatus.BLOCKED,
                }:
                    parent.status = ContentFactoryRunStatus.COMPLETED
                parent.current_step = "finalize"
                parent.approval_state = ContentFactoryApprovalState.NOT_REQUIRED
                parent.error = ""
            elif parent.status in {ContentFactoryRunStatus.QUEUED, ContentFactoryRunStatus.RUNNING}:
                parent.status = ContentFactoryRunStatus.COMPLETED
                parent.current_step = (
                    "article_system_setup_preview_failed"
                    if event_type == "article_system_setup_preview_failed"
                    else "article_system_setup_preview_fallback_ready"
                    if event_type == "article_system_setup_preview_fallback_ready"
                    else "article_system_setup_pr_created"
                    if event_type == "article_system_setup_pr_created"
                    else "article_system_setup_preview"
                )
            parent.save(
                update_fields=[
                    "status",
                    "result",
                    "current_step",
                    "approval_state",
                    "error",
                    "updated_at",
                ]
            )

    if event_type == "article_system_setup_cancelled":
        config = OrganizationContentConfig.objects.filter(
            organization__domain__iexact=result["domain"]
        ).first()
        if config is not None:
            clear_cancelled_article_setup_config(config, setup_run_id=run_id)
        return run

    _update_pending_article_system_setup_for_domain(
        result["domain"],
        **({"expected_setup_run_id": run_id} if event_type == "article_system_setup_pr_create_failed" else {}),
        setupRunId=run_id,
        setup_run_id=run_id,
        status=setup_payload.get("status") or result.get("status"),
        setupStatus=setup_payload.get("status") or result.get("status"),
        setup_status=setup_payload.get("status") or result.get("status"),
        currentStep=current_step,
        current_step=current_step,
        setupCurrentStep=current_step,
        setup_current_step=current_step,
        resumeGeneration=result.get("resume_generation"),
        resume_generation=result.get("resume_generation"),
        isCurrentAttempt=result.get("is_current_attempt"),
        is_current_attempt=result.get("is_current_attempt"),
        retryAvailable=result.get("retry_available"),
        retry_available=result.get("retry_available"),
        error=error,
        errorCode=result.get("error_code") if event_type != "article_system_setup_progress" else "",
        error_code=result.get("error_code") if event_type != "article_system_setup_progress" else "",
        livePreview=result.get("livePreview") if event_type != "article_system_setup_progress" else "",
        live_preview=result.get("live_preview") if event_type != "article_system_setup_progress" else "",
        rescanRunId=result.get("rescan_run_id"),
        rescan_run_id=result.get("rescan_run_id"),
        prUrl=result.get("pr_url"),
        pr_url=result.get("pr_url"),
        prNumber=result.get("pr_number"),
        pr_number=result.get("pr_number"),
        previewUrl=result.get("preview_url"),
        preview_url=result.get("preview_url"),
        fallbackPreviewUrl=result.get("fallback_preview_url"),
        fallback_preview_url=result.get("fallback_preview_url"),
        failedPreviewUrl=result.get("failed_preview_url"),
        failed_preview_url=result.get("failed_preview_url"),
        failureKind=result.get("failure_kind"),
        failure_kind=result.get("failure_kind"),
        failedStep=result.get("failed_step"),
        failed_step=result.get("failed_step"),
        previewFailureDetails=result.get("preview_failure_details"),
        preview_failure_details=result.get("preview_failure_details"),
        directoryQualityGates=result.get("directory_quality_gates"),
        directory_quality_gates=result.get("directory_quality_gates"),
        directoryBrowserRepair=result.get("directory_browser_repair"),
        directory_browser_repair=result.get("directory_browser_repair"),
        directoryVisualStyleReport=result.get("directory_visual_style_report"),
        directory_visual_style_report=result.get("directory_visual_style_report"),
        directoryVisualRepair=result.get("directory_visual_repair"),
        directory_visual_repair=result.get("directory_visual_repair"),
        livePreviewUrl=result.get("live_preview_url"),
        live_preview_url=result.get("live_preview_url"),
        mergeStatus=result.get("merge_status"),
        merge_status=result.get("merge_status"),
        approveUrl=result.get("approve_url"),
        approve_url=result.get("approve_url"),
        denyUrl=result.get("deny_url"),
        deny_url=result.get("deny_url"),
        previewRuntimeUnsupported=result.get("preview_runtime_unsupported"),
        preview_runtime_unsupported=result.get("preview_runtime_unsupported"),
        previewUnsupportedReason=result.get("preview_unsupported_reason"),
        preview_unsupported_reason=result.get("preview_unsupported_reason"),
        baselineBuildBlocked=result.get("baseline_build_blocked"),
        baseline_build_blocked=result.get("baseline_build_blocked"),
        codeReviewOnly=result.get("code_review_only"),
        code_review_only=result.get("code_review_only"),
        codeReviewReason=result.get("code_review_reason"),
        code_review_reason=result.get("code_review_reason"),
    )
    from .website_content_files import requires_independent_verification
    if (event_type == "article_system_setup_completed" and str(result.get("merge_status") or "").strip().lower() == "merged"
            and not requires_independent_verification(result)):
        _mark_article_system_setup_generation_ready_for_domain(
            result["domain"],
            pr_url=result.get("pr_url") or setup_payload.get("pr_url") or "",
            preview_url=result.get("preview_url") or setup_payload.get("preview_url") or "",
        )
    if event_type == "article_system_setup_completed":
        from .website_readiness import shadow_for_run as readiness_shadow_for_run
        readiness_shadow_for_run(run, "setup_completed", detail={"setup_run_id": run_id})
    return run


def _clear_article_system_setup_retry_state(result, *, current_step="", resume_generation=None):
    cleaned = dict(result or {})
    updated_at = timezone.now().isoformat()
    failure_keys = (
        "livePreview",
        "live_preview",
        "error",
        "error_code",
        "errorCode",
        "errors",
        "stale",
        "stale_reason",
        "staleReason",
        "failure_step",
        "failureStep",
        "failed_step",
        "failedStep",
        "failed_phase",
        "failedPhase",
        "failed_command",
        "failedCommand",
        "log_excerpt",
        "logExcerpt",
        "builder_run_url",
        "builderRunUrl",
        *ARTICLE_SYSTEM_SETUP_FAILURE_METADATA_KEYS,
    )
    for key in failure_keys:
        cleaned.pop(key, None)
    if str(cleaned.get("status") or "").strip().lower() in ARTICLE_SYSTEM_SETUP_RETRY_TERMINAL_STATUSES:
        cleaned["status"] = "queued"
    if current_step:
        cleaned["current_step"] = current_step
        cleaned["currentStep"] = current_step
    if resume_generation not in (None, ""):
        cleaned["resume_generation"] = resume_generation
        cleaned["resumeGeneration"] = resume_generation
    cleaned["retry_available"] = False
    cleaned["retryAvailable"] = False
    cleaned["retryable"] = False
    cleaned["is_current_attempt"] = True
    cleaned["isCurrentAttempt"] = True
    cleaned["updated_at"] = updated_at
    cleaned["updatedAt"] = updated_at
    setup_payload = cleaned.get("article_system_setup") if isinstance(cleaned.get("article_system_setup"), dict) else {}
    if setup_payload:
        setup_payload = dict(setup_payload)
        for key in failure_keys:
            setup_payload.pop(key, None)
        if str(setup_payload.get("status") or "").strip().lower() in ARTICLE_SYSTEM_SETUP_RETRY_TERMINAL_STATUSES:
            setup_payload["status"] = "queued"
        if current_step:
            setup_payload["current_step"] = current_step
            setup_payload["currentStep"] = current_step
        if resume_generation not in (None, ""):
            setup_payload["resume_generation"] = resume_generation
            setup_payload["resumeGeneration"] = resume_generation
        setup_payload["retry_available"] = False
        setup_payload["retryAvailable"] = False
        setup_payload["retryable"] = False
        setup_payload["is_current_attempt"] = True
        setup_payload["isCurrentAttempt"] = True
        setup_payload["updated_at"] = updated_at
        setup_payload["updatedAt"] = updated_at
        cleaned["article_system_setup"] = setup_payload
    nested_result = cleaned.get("result") if isinstance(cleaned.get("result"), dict) else {}
    if nested_result:
        cleaned["result"] = _clear_article_system_setup_retry_state(
            nested_result,
            current_step=current_step,
            resume_generation=resume_generation,
        )
    return cleaned


class ContentFactoryGitHubWebhookView(APIView):
    """Receive GitHub webhooks and update article publish state immediately.

    POST /api/content-factory/github/webhook

    Verifies the X-Hub-Signature-256 HMAC against GITHUB_WEBHOOK_SECRET, then
    applies `pull_request` (PR / merged / on-main) and `push`-to-default-branch
    (on-main via content path) events. Authenticated solely by the signature, so
    it never trusts an unsigned request.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        # Read the raw body before any request.data access so the HMAC is
        # computed over exactly what GitHub signed.
        body = request.body
        secret = getattr(settings, "GITHUB_WEBHOOK_SECRET", "") or ""
        signature = request.META.get("HTTP_X_HUB_SIGNATURE_256", "")
        if not verify_github_signature(secret, body, signature):
            return Response({"detail": "invalid signature"}, status=status.HTTP_401_UNAUTHORIZED)
        try:
            payload = json.loads(body or b"{}")
        except (ValueError, TypeError):
            return Response({"detail": "invalid json"}, status=status.HTTP_400_BAD_REQUEST)
        event_type = request.META.get("HTTP_X_GITHUB_EVENT", "")
        try:
            from website_adapter import heard_from_github

            heard_from_github(event_type, payload)
            summary = process_github_event(event_type, payload)
        except Exception:
            logger.exception("github_webhook_failed event=%s", event_type)
            return Response({"detail": "processing error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response({"ok": True, **summary})


class ContentFactoryServiceConfigView(APIView):
    """
    Hands centrally managed credentials to the content-factory producer.

    GET /api/content-factory/service/config

    Keys live in this repo's environment (one place to set and rotate); the
    producer fetches them over the same authenticated service channel it uses
    for callbacks instead of keeping its own copies.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        return Response(
            {
                "pagespeedApiKey": str(getattr(settings, "PAGESPEED_API_KEY", "") or ""),
            },
            status=status.HTTP_200_OK,
        )


class ContentFactoryCallbackView(APIView):
    """
    Receives callbacks from content-factory for various pipeline events.

    POST /api/content-factory/callback
    
    Event types:
    - topic_selection: Research complete, topic selected, awaiting confirmation
    - scan_progress: Non-terminal repository scan milestone update
    - discovery_progress: Non-terminal discovery milestone update
    - article_progress: Non-terminal article milestone update
    - generation_blocked: Non-terminal capacity or verifier block update
    - article_admission_attention: Non-terminal article-start observation, no refund/retry decision
    - generation_pr_opened: Draft PR opened as the terminal reviewable outcome
    - article_complete: Article generated and published successfully
    - publish_bundle_ready: Delivery bundle packaged and ready
    - error: Pipeline failed with error
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]
    parser_classes = DELIVERY_PARSERS

    def post(self, request):
        if isinstance(request.data, dict) and request.data.get("event") == "run_events_v2":
            return self._post_admitted_events(request.data)
        from .run_owned_observations import maybe_receive_owned_observation
        observation = maybe_receive_owned_observation(request.data, expected_kind="setup_callback")
        if observation is not None:
            return observation
        from .setup_delivery_receiver import is_setup_delivery, receive_setup_delivery
        if not isinstance(request.data, dict) or is_setup_delivery(request.data):
            return receive_setup_delivery(request.data, expected_kind="setup_callback")
        from .run_events import is_run_events, receive_run_events
        if is_run_events(request.data):
            # Observation only: events append to the run's own log and never
            # change its status, billing, approval or repository. The receiver
            # checks the run's saved binding instead of the config-write fence.
            return receive_run_events(request.data)
        return self._post_legacy(request)

    def _post_admitted_events(self, data):
        """Validate the complete batch before binding its existing admission."""
        from .run_event_authority import (
            RunEventInvalid, receive_authoritative_run_events, validate_authoritative_envelope,
        )
        from .run_ownership import (
            RunOwnershipConflict, admitted_run_for_key, bind_admitted_run,
            current_execution_ticket, require_event_execution, require_event_identity,
        )
        try:
            batch = validate_authoritative_envelope(data)
        except RunEventInvalid:
            return Response({"error": "run_event_invalid", "retryable": False}, status=400)
        try:
            with transaction.atomic():
                run = admitted_run_for_key(batch.admission["dispatch_key"], lock=True)
                if run is None:
                    return Response({"error": "run_admission_unavailable", "retryable": True}, status=409)
                require_event_identity(run, data)
                require_event_execution(run, data, generation=batch.execution["generation"])
                current = current_execution_ticket(run)
                if batch.execution["execution_id"] == current["execution_id"]:
                    bind_admitted_run(run, batch.run_id)
                elif run.run_id != batch.run_id:
                    # A retained old ticket may append history only to its
                    # already bound canonical Run; it cannot claim an alias.
                    raise RunOwnershipConflict("A retained execution cannot bind a worker identity.")
                response = receive_authoritative_run_events(data)
                if not 200 <= response.status_code < 300:
                    # A digest/ledger conflict must also roll back the earlier
                    # callback-first binding and provisional transport release.
                    transaction.set_rollback(True)
                return response
        except RunOwnershipConflict:
            return Response({"error": "run_admission_mismatch", "retryable": False}, status=409)

    @guarded_service_write("config_write", only_repository=True, portable=True)
    def _post_legacy(self, request):
        data = request.data.copy()
        # WhatsApp/email research has no Slack delivery route. JSON null must
        # not reach the non-null job column or block notification callbacks.
        if data.get("slack_user_id") is None:
            data["slack_user_id"] = ""
        event_type = data.get('event_type') or data.get('event')
        job_id = data.get('job_id')
        domain = data.get('domain', '')

        if not event_type:
            return Response(
                {'error': 'event_type is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not job_id:
            return Response(
                {'error': 'job_id is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        logger.info(f"Content Factory callback received: event={event_type}, job_id={job_id}, domain={domain}")

        # content-factory stamps each delivery with a unique event_id and
        # retries non-2xx responses from a durable outbox. Claim the event_id
        # before processing so a replay of an already-processed event returns
        # 200 without reprocessing, while a delivery racing a live claim gets
        # a retryable 409 — if that claim's worker dies without processing
        # (SIGKILL/OOM/deploy restart), the retry that lands after the lease
        # TTL reclaims the event instead of being falsely acked as a
        # duplicate. Payloads from older content-factory versions have no
        # event_id and skip the guard.
        event_id = str(data.get('event_id') or '').strip()
        if event_id:
            claim = _claim_callback_event(
                event_id=event_id,
                event_type=str(event_type),
                job_id=str(job_id),
                emitted_at=_callback_event_emitted_at(data),
            )
            if claim == CALLBACK_CLAIM_DUPLICATE:
                logger.info(
                    "Duplicate content-factory callback ignored: event=%s, job_id=%s, event_id=%s",
                    event_type,
                    job_id,
                    event_id,
                )
                return Response(
                    {
                        'status': 'duplicate',
                        'message': f'{event_type} callback already processed',
                        'job_id': job_id,
                        'event_id': event_id,
                    },
                    status=status.HTTP_200_OK,
                )
            if claim == CALLBACK_CLAIM_PENDING:
                logger.info(
                    "Content-factory callback claim held by an in-flight delivery; deferring retry: "
                    "event=%s, job_id=%s, event_id=%s",
                    event_type,
                    job_id,
                    event_id,
                )
                return Response(
                    {
                        'status': 'pending',
                        'message': (
                            f'{event_type} callback is being processed by another delivery; retry later'
                        ),
                        'job_id': job_id,
                        'event_id': event_id,
                        'retryable': True,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        try:
            response = self._dispatch_ordered_callback(data, event_type=event_type, job_id=job_id)
        except Exception as e:
            logger.exception(f"Error processing callback: {e}")
            if event_id:
                _release_callback_event(event_id)
            return Response(
                {'error': 'Internal server error processing callback'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        if event_id:
            if 200 <= response.status_code < 300:
                # Only now is the claim a durable ack: a claim without this
                # stamp is treated as orphaned (worker died mid-processing)
                # and becomes reclaimable after the lease TTL.
                _mark_callback_event_processed(event_id)
            else:
                # Non-2xx tells the sender to retry; release the claim so the
                # retry is reprocessed instead of deduped.
                _release_callback_event(event_id)
        return response

    def _dispatch_ordered_callback(self, data, *, event_type, job_id):
        # Order before *any* handler can mutate state, refund or notify. Use the
        # existing run JSON and row lock; no schema migration is required.
        run_id = str(data.get("run_id") or job_id)
        if event_type in {"topic_selection", "discovery_progress", "research_empty"}:
            from .research_workspace import accepts_research_write, research_config
            organization = Organization.objects.filter(domain=data.get("domain") or "").first()
            if organization and not accepts_research_write(research_config(organization), run_id):
                return Response({"status": "ignored_retired_research", "run_id": run_id})
        from .run_reconciliation import authoritative_run
        if authoritative_run(ContentFactoryRun.objects.filter(run_id=run_id).first()):
            return Response({"error": "owned_callback_requires_observation_boundary", "retryable": True}, status=409)
        from .run_ownership import RunOwnershipConflict, prepare_owned_callback
        try:
            owned = prepare_owned_callback(data, run_id)
        except RunOwnershipConflict:
            return Response({"error": "run_admission_mismatch", "retryable": True}, status=409)
        if authoritative_run(owned):
            return Response({"error": "owned_callback_requires_observation_boundary", "retryable": True}, status=409)
        bind_dispatch_token_run(client_request_id=data.get("client_request_id"), remote_run_id=run_id)
        try:
            version = execution_version(data)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=400)
        with transaction.atomic():
            if version is not None:
                ContentFactoryRun.objects.get_or_create(run_id=run_id, defaults={
                    "workflow": data.get("workflow") or "direct_generate",
                    "domain": data.get("domain") or "",
                    "github_repo": data.get("github_repo") or "",
                })
            run = ContentFactoryRun.objects.select_for_update().filter(run_id=run_id).first()
            if run and stale_execution_event(run.result, data, saved_status=run.status):
                return Response({"status": "ignored_stale_execution", "run_id": run_id}, status=200)
            data["_execution_version_validated"] = version is not None
            response = self._dispatch_callback_event(data, event_type=event_type, job_id=job_id)
            if 200 <= response.status_code < 300 and run and version is not None:
                run.refresh_from_db()
                run.result = merge_reliability_fields(run.result, data)
                run.save(update_fields=["result", "updated_at"])
            return response

    def _dispatch_callback_event(self, data, *, event_type, job_id):
        if event_type == 'topic_selection':
            return self._handle_topic_selection(data)
        elif event_type == 'article_complete':
            return self._handle_article_complete(data)
        elif event_type == 'error':
            return self._handle_error(data)
        elif event_type == 'auth_required':
            return self._handle_auth_required(data)
        elif event_type == 'scan_complete':
            return self._handle_scan_complete(data)
        elif event_type in {
            'article_system_setup_progress',
            'article_system_setup_preview_ready',
            'article_system_setup_code_review_ready',
            'article_system_setup_preview_fallback_ready',
            'article_system_setup_revision_ready',
            'article_system_setup_preview_failed',
            'article_system_setup_failed',
            'article_system_setup_cancelled',
            'article_system_setup_completed',
            'article_system_setup_pr_created',
            'article_system_setup_pr_create_failed',
            'article_system_setup_manual_merge_required',
        }:
            synced_run = _sync_article_system_setup_callback_to_run(data=data, event_type=event_type)
            if event_type == 'article_system_setup_revision_ready' and data.get('review_update_operation_id'):
                from content_factory.article_review_callbacks import reconcile_setup_review_outcomes
                reconcile_setup_review_outcomes(data, synced_run)
            return Response(
                {'status': 'received', 'message': f'{event_type} callback processed', 'job_id': job_id},
                status=status.HTTP_200_OK,
            )
        elif event_type == 'website_baseline_complete':
            return self._handle_website_baseline_complete(data)
        elif event_type == 'generation_failed':
            return self._handle_generation_failed(data)
        elif event_type == 'article_admission_attention':
            return _record_article_admission_attention(data)
        elif event_type == 'generation_blocked':
            return self._handle_generation_blocked(data)
        elif event_type == 'generation_pr_opened':
            return self._handle_generation_pr_opened(data)
        elif event_type == 'scaffold_complete':
            return self._handle_scaffold_complete(data)
        elif event_type == 'delivery_mode_required':
            return self._handle_delivery_mode_required(data)
        elif event_type == 'draft_pr_created':
            return self._handle_draft_pr_created(data)
        elif event_type == 'preview_ready':
            return self._handle_preview_ready(data)
        elif event_type == 'content_ready':
            return self._handle_content_ready(data)
        elif event_type == 'publish_bundle_ready':
            return self._handle_publish_bundle_ready(data)
        elif event_type == 'article_review_ready':
            return self._handle_article_review_ready(data)
        elif event_type in {
            'article_review_preview_failed',
            'article_review_preview_fallback_ready',
            'article_review_preview_not_available',
        }:
            return self._handle_article_review_preview_event(data, event_type)
        elif event_type == 'discovery_progress':
            return self._handle_discovery_progress(data)
        elif event_type == 'research_empty':
            return self._handle_research_empty(data)
        elif event_type == 'article_progress':
            return self._handle_article_progress(data)
        elif event_type == 'scan_progress':
            return self._handle_scan_progress(data)
        else:
            logger.warning(f"Unknown event_type: {event_type}")
            return Response(
                {'status': 'ignored', 'message': f'Unknown event_type: {event_type}'},
                status=status.HTTP_200_OK
            )

    def _update_content_factory_job(self, *, job_id, domain, slack_user_id, status_value, error_message=None):
        from content_factory.run_backend_facts import save_job_facts, update_or_create_job_facts
        from content_factory.models import ContentFactoryJob

        defaults = {
            'domain': domain or '',
            'slack_user_id': slack_user_id or '',
            'status': status_value,
        }
        if error_message is not None:
            defaults['error_message'] = error_message

        requested_by_slack_user_id = str((self.request.data or {}).get('requested_by_slack_user_id') or '').strip()
        try:
            from integrations.services.notification_adapters import (
                normalize_notification_context,
                resolve_automation_run,
            )

            notification_context = normalize_notification_context((self.request.data or {}).get('notification_context'))
        except Exception:
            notification_context = {}
        max_attempts = 3 if connection.vendor == 'sqlite' else 1
        last_error = None
        for attempt in range(max_attempts):
            try:
                job, _ = update_or_create_job_facts(
                    job_id=job_id,
                    defaults=defaults,
                )
                if requested_by_slack_user_id:
                    request_meta = dict(job.request_meta or {})
                    if request_meta.get('requested_by_slack_user_id') != requested_by_slack_user_id:
                        request_meta['requested_by_slack_user_id'] = requested_by_slack_user_id
                        job.request_meta = request_meta
                        save_job_facts(job, update_fields=['request_meta', 'updated_at'])
                if notification_context:
                    request_meta = dict(job.request_meta or {})
                    request_meta["notification_context"] = notification_context
                    try:
                        automation_run = resolve_automation_run(notification_context)
                    except Exception:
                        automation_run = None
                    if automation_run:
                        request_meta.setdefault("trigger_source", "research_automation")
                        request_meta["automation_id"] = str(automation_run.automation_id)
                        request_meta["automation_run_id"] = str(automation_run.id)
                        if automation_run.request_payload:
                            request_meta.update(
                                {
                                    key: value
                                    for key, value in automation_run.request_payload.items()
                                    if key in {"user_email", "recipient_user_id"}
                                }
                            )
                    job.request_meta = request_meta
                    save_job_facts(job, update_fields=['request_meta', 'updated_at'])
                return job
            except OperationalError as exc:
                last_error = exc
                if not _is_retryable_sqlite_lock(exc) or attempt == max_attempts - 1:
                    raise
                time.sleep(0.15 * (attempt + 1))
        raise last_error

    def _resolve_job_thread_context(self, *, job, data):
        channel_id = (job.slack_channel_id if job else None) or data.get('slack_channel_id') or ''
        root_message_ts = (
            (job.slack_root_message_ts if job else None)
            or data.get('slack_root_message_ts')
            or data.get('root_message_ts')
            or ''
        )
        thread_ts = (job.slack_thread_ts if job else None) or data.get('slack_thread_ts') or root_message_ts or ''
        if not root_message_ts:
            root_message_ts = thread_ts or ''
        return channel_id, root_message_ts, thread_ts

    def _callback_requested_by_slack_user_id(self, *, job, data):
        request_meta = dict(getattr(job, 'request_meta', {}) or {}) if job else {}
        return str(
            data.get('requested_by_slack_user_id')
            or request_meta.get('requested_by_slack_user_id')
            or ''
        ).strip()

    def _callback_recipient_slack_user_id(self, *, job, data, fallback_slack_user_id=None):
        requested_by_slack_user_id = self._callback_requested_by_slack_user_id(job=job, data=data)
        if requested_by_slack_user_id:
            return requested_by_slack_user_id
        return str(fallback_slack_user_id or '').strip()

    def _send_job_message(self, *, job, data, slack_user_id, text, blocks=None, allow_dm_fallback=True):
        from integrations.services.slack import SlackService

        channel_id, _root_message_ts, thread_ts = self._resolve_job_thread_context(job=job, data=data)
        recipient_slack_user_id = self._callback_recipient_slack_user_id(
            job=job,
            data=data,
            fallback_slack_user_id=slack_user_id,
        )

        if channel_id and thread_ts:
            SlackService.send_message(channel_id, text, blocks=blocks, thread_ts=thread_ts)
            return True
        if allow_dm_fallback and recipient_slack_user_id:
            SlackService.send_dm(recipient_slack_user_id, text, blocks=blocks)
            return True
        return False

    def _callback_dedupe_key(self, data, *, event_name):
        raw_key = str(data.get('dedupe_key') or '').strip()
        if raw_key:
            return raw_key
        pr_token = str(data.get('pr_number') or data.get('pr_url') or data.get('job_id') or 'unknown').strip()
        preview_token = str(data.get('preview_url') or '').strip() or 'no-preview'
        return f"{event_name}:{pr_token}:{preview_token}"

    def _callback_marker_present(self, *, job, bucket, event_name, dedupe_key):
        request_meta = dict(job.request_meta or {})
        bucket_payload = request_meta.get(bucket) or {}
        marker_list = bucket_payload.get(event_name) or []
        return dedupe_key in marker_list

    def _record_callback_marker(self, *, job, bucket, event_name, dedupe_key, extra_request_meta=None):
        from content_factory.run_backend_facts import save_job_facts
        request_meta = dict(job.request_meta or {})
        bucket_payload = dict(request_meta.get(bucket) or {})
        marker_list = [str(item) for item in (bucket_payload.get(event_name) or []) if str(item).strip()]
        if dedupe_key not in marker_list:
            marker_list.append(dedupe_key)
        bucket_payload[event_name] = marker_list[-25:]
        request_meta[bucket] = bucket_payload
        if extra_request_meta:
            request_meta.update(extra_request_meta)
        job.request_meta = request_meta
        save_job_facts(job, update_fields=['request_meta', 'updated_at'])

    def _store_publish_callback_state(self, *, job, data, publish_stage, status_value):
        from content_factory.run_backend_facts import save_job_facts
        request_meta = dict(job.request_meta or {})
        request_meta['publish_stage'] = publish_stage
        for field in (
            'route_path',
            'intended_route_path',
            'preview_url',
            'artifact_preview_url',
            'preview_screenshot_urls',
            'preview_surface_kind',
            'preview_content_verified',
            'repo_preview_candidate_url',
            'preview_failure_reason',
            'primary_action',
            'primary_action_url',
            'primary_action_label',
            'primary_action_kind',
            'primary_action_verified',
            'primary_review_url',
            'primary_review_label',
            'review_surfaces',
            'review_surface_kind',
            'bundle_primary_path',
        ):
            if field in data:
                value = data.get(field)
                if field in {'preview_content_verified', 'primary_action_verified'}:
                    request_meta[field] = bool(value)
                elif field in {'preview_screenshot_urls', 'review_surfaces'}:
                    if field == 'preview_screenshot_urls':
                        normalized_values = [
                            str(item).strip()
                            for item in (value or [])
                            if str(item).strip()
                        ]
                    else:
                        normalized_values = [
                            item
                            for item in (value or [])
                            if isinstance(item, dict) and str(item.get('url') or '').strip()
                        ]
                    if normalized_values:
                        request_meta[field] = normalized_values
                    else:
                        request_meta.pop(field, None)
                elif field == 'primary_action':
                    if isinstance(value, dict) and str(value.get('url') or '').strip():
                        request_meta[field] = value
                    else:
                        request_meta.pop(field, None)
                elif value:
                    request_meta[field] = value
                else:
                    request_meta.pop(field, None)
        if 'route_is_live' in data:
            request_meta['route_is_live'] = bool(data.get('route_is_live'))
        if data.get('resolved_delivery_mode'):
            request_meta['resolved_delivery_mode'] = data.get('resolved_delivery_mode')
        if data.get('publish_resolution'):
            request_meta['publish_resolution'] = data.get('publish_resolution')

        update_fields = ['updated_at']
        if job.status != status_value:
            job.status = status_value
            update_fields.append('status')
        if data.get('pr_url') and job.pr_url != data.get('pr_url'):
            job.pr_url = data.get('pr_url')
            update_fields.append('pr_url')
        if job.error_message:
            job.error_message = ''
            update_fields.append('error_message')
        if request_meta != (job.request_meta or {}):
            job.request_meta = request_meta
            update_fields.append('request_meta')
        if len(update_fields) > 1:
            save_job_facts(job, update_fields=update_fields)

    def _enrich_review_preview_payload(self, data):
        payload = dict(data or {})
        run_id = str(payload.get('run_id') or payload.get('job_id') or '').strip()
        pr_url = str(payload.get('pr_url') or '').strip()
        preview_url = str(payload.get('preview_url') or '').strip()
        artifact_preview_url = str(payload.get('artifact_preview_url') or '').strip()
        route_path = str(payload.get('route_path') or '').strip()
        intended_route_path = str(payload.get('intended_route_path') or '').strip()
        route_is_live = bool(payload.get('route_is_live')) if payload.get('route_is_live') is not None else bool(preview_url)
        preview_surface_kind = str(payload.get('preview_surface_kind') or '').strip()
        review_surface_kind = str(payload.get('review_surface_kind') or '').strip()
        primary_action_url = str(payload.get('primary_action_url') or '').strip()
        primary_action_label = str(payload.get('primary_action_label') or '').strip()
        primary_action_kind = str(payload.get('primary_action_kind') or '').strip()
        primary_review_url = str(payload.get('primary_review_url') or '').strip()
        primary_review_label = str(payload.get('primary_review_label') or '').strip()
        review_bundle_surface_kinds = {'fallback_bundle', 'patch_bundle', 'content_bundle'}
        is_review_bundle = review_surface_kind in review_bundle_surface_kinds

        def _surface_purpose(kind: str) -> str:
            normalized_kind = str(kind or '').strip()
            if normalized_kind in {'pull_request', 'review_pr'}:
                return 'code_review'
            if normalized_kind == 'remote_preview':
                return 'rendered_article_preview'
            if normalized_kind == 'repo_preview_candidate':
                return 'candidate_rendered_preview'
            if normalized_kind == 'artifact_preview':
                return 'preview_evidence'
            if normalized_kind == 'article':
                return 'published_article'
            if normalized_kind == 'intended_article':
                return 'intended_article_url'
            return 'review_surface'

        surfaces_by_key: dict[tuple[str, str], dict[str, Any]] = {}

        def _add_surface(
            *,
            kind: str,
            url: str,
            label: str,
            verified: bool,
            primary: bool = False,
            purpose: str = "",
        ) -> None:
            normalized_url = str(url or '').strip()
            normalized_kind = str(kind or '').strip()
            normalized_label = str(label or '').strip()
            if not normalized_url or not normalized_kind or not normalized_label:
                return
            key = (normalized_kind, normalized_url)
            payload_item = {
                'kind': normalized_kind,
                'label': normalized_label,
                'url': normalized_url,
                'verified': bool(verified),
                'primary': bool(primary),
                'purpose': str(purpose or '').strip() or _surface_purpose(normalized_kind),
            }
            existing = surfaces_by_key.get(key)
            if existing is None:
                surfaces_by_key[key] = payload_item
                return
            existing.update(
                {
                    'label': existing.get('label') or payload_item['label'],
                    'verified': bool(existing.get('verified') or payload_item['verified']),
                    'primary': bool(existing.get('primary') or payload_item['primary']),
                    'purpose': existing.get('purpose') or payload_item['purpose'],
                }
            )

        for item in (payload.get('review_surfaces') or []):
            if not isinstance(item, dict):
                continue
            _add_surface(
                kind=item.get('kind'),
                url=item.get('url'),
                label=item.get('label'),
                verified=bool(item.get('verified')),
                primary=bool(item.get('primary')),
                purpose=item.get('purpose'),
            )

        if not primary_action_url and primary_review_url:
            primary_action_url = primary_review_url
            primary_action_label = primary_action_label or primary_review_label

        is_content_factory_artifact_preview = (
            '/api/content-factory/runs/' in preview_url and '/preview' in preview_url
        )
        if not preview_surface_kind and preview_url and is_content_factory_artifact_preview:
            preview_surface_kind = 'artifact_preview'
        elif not preview_surface_kind and preview_url:
            preview_surface_kind = 'repo_preview'

        preview_content_verified_raw = payload.get('preview_content_verified')
        preview_content_verified = (
            bool(preview_content_verified_raw)
            if preview_content_verified_raw is not None
            else bool(preview_url) and preview_surface_kind == 'artifact_preview'
        )
        primary_action_verified_raw = payload.get('primary_action_verified')
        primary_action_verified = (
            bool(primary_action_verified_raw)
            if primary_action_verified_raw is not None
            else bool(primary_action_url)
        )

        if preview_url and preview_surface_kind == 'artifact_preview':
            artifact_preview_url = artifact_preview_url or preview_url
            preview_url = ''
            route_is_live = False
            if route_path and not intended_route_path:
                intended_route_path = route_path
            route_path = ''
        elif preview_url and preview_surface_kind == 'repo_preview' and preview_content_verified and not is_review_bundle:
            _add_surface(
                kind='remote_preview',
                url=preview_url,
                label='Open Preview',
                verified=True,
                purpose='rendered_article_preview',
            )
        elif preview_url and (is_review_bundle or (preview_surface_kind == 'repo_preview' and not preview_content_verified)):
            candidate_url = str(payload.get('repo_preview_candidate_url') or preview_url).strip()
            if candidate_url:
                payload['repo_preview_candidate_url'] = candidate_url
                _add_surface(
                    kind='repo_preview_candidate',
                    url=candidate_url,
                    label='Open Candidate Preview',
                    verified=False,
                    purpose='candidate_rendered_preview',
                )
            preview_url = ''
            preview_content_verified = False
            route_is_live = False
            if route_path and not intended_route_path:
                intended_route_path = route_path
            route_path = ''

        if not artifact_preview_url:
            for surface in surfaces_by_key.values():
                if surface.get('kind') == 'artifact_preview':
                    artifact_preview_url = str(surface.get('url') or '').strip()
                    break

        if run_id and not artifact_preview_url:
            run, content_package = _load_content_package_for_callback(run_id)
            if run and content_package:
                try:
                    artifact_preview_url = build_content_factory_preview_url(
                        request=self.request,
                        run_id=run.run_id,
                    )
                except Exception as exc:
                    logger.warning("Failed to build artifact preview URL for %s: %s", run_id, exc)

        if artifact_preview_url:
            _add_surface(
                kind='artifact_preview',
                url=artifact_preview_url,
                label='Open Evidence Preview',
                verified=True,
                purpose='preview_evidence',
            )
            if not preview_surface_kind:
                preview_surface_kind = 'artifact_preview'

        if pr_url:
            _add_surface(
                kind='review_pr' if is_review_bundle else 'pull_request',
                url=pr_url,
                label='Open review PR' if is_review_bundle else 'Open PR',
                verified=True,
                purpose='code_review',
            )

        if preview_url:
            _add_surface(
                kind='remote_preview',
                url=preview_url,
                label='Open Preview',
                verified=bool(preview_content_verified),
                purpose='rendered_article_preview',
            )

        repo_preview_candidate_url = str(payload.get('repo_preview_candidate_url') or '').strip()
        if primary_action_url and pr_url:
            if repo_preview_candidate_url and primary_action_url == repo_preview_candidate_url:
                primary_action_url = pr_url
                primary_action_label = 'Open review PR' if is_review_bundle else 'Open PR'
                primary_action_kind = 'review_pr' if is_review_bundle else 'pull_request'
                primary_action_verified = True
            elif artifact_preview_url and primary_action_url == artifact_preview_url and not preview_url:
                primary_action_url = pr_url
                primary_action_label = 'Open review PR' if is_review_bundle else 'Open PR'
                primary_action_kind = 'review_pr' if is_review_bundle else 'pull_request'
                primary_action_verified = True

        if not primary_action_url:
            if preview_url and preview_content_verified and not is_review_bundle:
                primary_action_url = preview_url
                primary_action_label = primary_action_label or 'Open Preview'
                primary_action_kind = primary_action_kind or 'remote_preview'
                primary_action_verified = True
            elif pr_url:
                primary_action_url = pr_url
                primary_action_label = primary_action_label or ('Open review PR' if is_review_bundle else 'Open PR')
                primary_action_kind = primary_action_kind or ('review_pr' if is_review_bundle else 'pull_request')
                primary_action_verified = True
            elif artifact_preview_url:
                primary_action_url = artifact_preview_url
                primary_action_label = primary_action_label or 'Open Evidence Preview'
                primary_action_kind = primary_action_kind or 'artifact_preview'
                primary_action_verified = True
        elif not primary_action_kind:
            if preview_url and primary_action_url == preview_url:
                primary_action_kind = 'remote_preview'
            elif artifact_preview_url and primary_action_url == artifact_preview_url:
                primary_action_kind = 'artifact_preview'
            elif pr_url and primary_action_url == pr_url:
                primary_action_kind = 'review_pr' if is_review_bundle else 'pull_request'
            else:
                primary_action_kind = review_surface_kind or 'review_surface'

        if primary_action_url:
            _add_surface(
                kind=primary_action_kind or 'review_surface',
                url=primary_action_url,
                label=primary_action_label or 'Open Review',
                verified=bool(primary_action_verified),
                primary=True,
            )

        review_surfaces = sorted(
            surfaces_by_key.values(),
            key=lambda item: (
                0 if item.get('primary') else 1,
                0 if item.get('verified') else 1,
                item.get('kind') or '',
                item.get('url') or '',
            ),
        )

        primary_action = {
            'url': primary_action_url,
            'label': primary_action_label or 'Open Review',
            'kind': primary_action_kind or 'review_surface',
            'verified': bool(primary_action_verified),
        } if primary_action_url else None

        payload['preview_url'] = preview_url
        payload['artifact_preview_url'] = artifact_preview_url
        payload['preview_surface_kind'] = preview_surface_kind
        payload['preview_content_verified'] = bool(preview_content_verified)
        payload['route_is_live'] = bool(route_is_live)
        payload['route_path'] = route_path
        payload['intended_route_path'] = intended_route_path
        payload['primary_action'] = primary_action
        payload['primary_action_url'] = primary_action_url
        payload['primary_action_label'] = primary_action_label or ('Open Review' if primary_action_url else '')
        payload['primary_action_kind'] = primary_action_kind or ('review_surface' if primary_action_url else '')
        payload['primary_action_verified'] = bool(primary_action_verified) if primary_action_url else False
        payload['primary_review_url'] = payload['primary_action_url']
        payload['primary_review_label'] = payload['primary_action_label']
        payload['review_surfaces'] = review_surfaces
        return payload

    def _handle_progress_callback(self, data, *, event_name, status_value, stage_titles, response_message):
        from content_factory.run_backend_facts import save_job_facts
        job_id = data.get('job_id')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        milestone_key = data.get('milestone_key', '')
        progress_id = data.get('progress_id') or f"{job_id}:{milestone_key}"
        message = data.get('message') or 'Progress update received.'

        try:
            milestone_index = int(data.get('milestone_index') or 0)
        except (TypeError, ValueError):
            milestone_index = 0
        try:
            milestone_count = int(data.get('milestone_count') or 0)
        except (TypeError, ValueError):
            milestone_count = 0

        # Decide whether this observation is new before writing Job facts. The
        # execution dispatcher holds the existing Run lock around this handler.
        # Updating first would let an ignored replay reopen a cancelled Job,
        # replace its owner and refresh its timestamps (including the mirror).
        from content_factory.models import ContentFactoryJob
        job = ContentFactoryJob.objects.filter(job_id=job_id).first()
        posted_progress_ids = list(job.posted_progress_ids or []) if job else []
        if progress_id in posted_progress_ids:
            logger.info("Ignoring duplicate %s callback for %s (%s)", event_name, job_id, progress_id)
            return Response(
                {
                    'status': 'ignored',
                    'reason': 'duplicate_progress_id',
                    'job_id': job_id,
                    'progress_id': progress_id,
                },
                status=status.HTTP_200_OK,
            )

        if job and milestone_index and milestone_index <= int(job.last_progress_milestone_index or 0):
            logger.info(
                "Ignoring stale %s callback for %s (%s <= %s)",
                event_name,
                job_id,
                milestone_index,
                job.last_progress_milestone_index,
            )
            return Response(
                {
                    'status': 'ignored',
                    'reason': 'stale_milestone',
                    'job_id': job_id,
                    'progress_id': progress_id,
                },
                status=status.HTTP_200_OK,
            )

        job = self._update_content_factory_job(
            job_id=job_id,
            domain=domain,
            slack_user_id=slack_user_id,
            status_value=status_value,
        )

        channel_id, _root_message_ts, thread_ts = self._resolve_job_thread_context(job=job, data=data)
        if not channel_id or not thread_ts:
            logger.warning("Unable to route %s callback for %s: missing Slack thread context", event_name, job_id)
            return Response(
                {
                    'status': 'ignored',
                    'reason': 'missing_thread_context',
                    'job_id': job_id,
                    'progress_id': progress_id,
                },
                status=status.HTTP_200_OK,
            )

        stage_title = stage_titles.get(milestone_key, 'Progress update')
        fallback_text = f"{stage_title}: {message}"
        summary_text = message
        progress_blocks = build_progress_update_blocks(
            domain=domain,
            stage_title=stage_title,
            message=message,
            milestone_index=milestone_index or None,
            milestone_count=milestone_count or None,
        )

        try:
            job.last_progress_milestone_key = milestone_key
            job.last_progress_updated_at = timezone.now()
            job.still_working_pinged_at = None
            self._send_job_message(
                job=job,
                data=data,
                slack_user_id=slack_user_id,
                text=fallback_text,
                blocks=progress_blocks,
                allow_dm_fallback=False,
            )
            upsert_live_progress_card(
                job,
                data=data,
                summary_text=summary_text,
            )
        except Exception as exc:
            logger.warning("Failed to send %s notification for %s: %s", event_name, job_id, exc)
            return Response(
                {
                    'status': 'processed_with_error',
                    'job_id': job_id,
                    'progress_id': progress_id,
                    'message': str(exc),
                },
                status=status.HTTP_200_OK,
            )

        job.posted_progress_ids = posted_progress_ids + [progress_id]
        if milestone_index:
            job.last_progress_milestone_index = milestone_index
        save_job_facts(job,
            update_fields=[
                'posted_progress_ids',
                'last_progress_milestone_index',
                'last_progress_milestone_key',
                'last_progress_updated_at',
                'still_working_pinged_at',
                'updated_at',
            ]
        )

        return Response(
            {
                'status': 'received',
                'message': response_message,
                'job_id': job_id,
                'progress_id': progress_id,
            },
            status=status.HTTP_200_OK,
        )

    def _handle_article_progress(self, data):
        return self._handle_progress_callback(
            data,
            event_name='article_progress',
            status_value='generating',
            stage_titles={
                'research_locked': 'Research locked',
                'draft_grounded': 'Draft grounded',
                'finishing_pass': 'Finishing pass',
            },
            response_message='Article progress callback processed',
        )

    def _handle_discovery_progress(self, data):
        return self._handle_progress_callback(
            data,
            event_name='discovery_progress',
            status_value='researching',
            stage_titles={
                'research_started': 'Research started',
                'candidate_pool_ready': 'Candidate pool ready',
            },
            response_message='Discovery progress callback processed',
        )

    def _handle_scan_progress(self, data):
        return self._handle_progress_callback(
            data,
            event_name='scan_progress',
            status_value='researching',
            stage_titles={
                'repo_analysis': 'Inspecting repository',
                'template_generation': 'Generating guidance',
                'finalizing': 'Finalizing scan',
            },
            response_message='Scan progress callback processed',
        )

    def _handle_delivery_mode_required(self, data):
        from content_factory.run_backend_facts import save_job_facts
        from integrations.services.notification_adapters import (
            normalize_notification_context,
            send_delivery_mode_required,
        )

        job_id = data.get('job_id')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        job = self._update_content_factory_job(
            job_id=job_id,
            domain=domain,
            slack_user_id=slack_user_id,
            status_value='awaiting_delivery_mode',
        )
        request_meta = dict(job.request_meta or {})
        if data.get('recommended_delivery_mode'):
            request_meta['recommended_delivery_mode'] = data.get('recommended_delivery_mode')
        requested_by_slack_user_id = self._callback_requested_by_slack_user_id(job=job, data=data)
        if requested_by_slack_user_id:
            request_meta['requested_by_slack_user_id'] = requested_by_slack_user_id
        if request_meta != (job.request_meta or {}):
            job.request_meta = request_meta
            save_job_facts(job, update_fields=['request_meta', 'updated_at'])
        if normalize_notification_context(data.get("notification_context")):
            send_delivery_mode_required(data)

        return Response(
            {
                'status': 'processed',
                'job_id': job_id,
                'delivery_mode': None,
                'recommended_delivery_mode': data.get('recommended_delivery_mode'),
                'auto_selected': False,
            },
            status=status.HTTP_200_OK,
        )

    def _handle_draft_pr_created(self, data):
        data = self._enrich_review_preview_payload(data)
        job_id = data.get('job_id')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        pr_url = str(data.get('pr_url') or '').strip()
        pr_number = data.get('pr_number')
        route_path = str(data.get('route_path') or '').strip()
        preview_url = str(data.get('preview_url') or '').strip()
        preview_screenshot_urls = [
            str(item).strip()
            for item in (data.get('preview_screenshot_urls') or [])
            if str(item).strip()
        ]
        artifact_preview_url = str(data.get('artifact_preview_url') or '').strip()
        review_surface_kind = str(data.get('review_surface_kind') or '').strip()
        primary_action_url = str(data.get('primary_action_url') or '').strip()
        primary_action_label = str(data.get('primary_action_label') or '').strip()
        primary_action_kind = str(data.get('primary_action_kind') or '').strip()
        primary_action_verified = bool(data.get('primary_action_verified')) if data.get('primary_action_verified') is not None else bool(primary_action_url)
        primary_review_url = str(data.get('primary_review_url') or '').strip()
        primary_review_label = str(data.get('primary_review_label') or '').strip()
        review_surfaces = [
            item
            for item in (data.get('review_surfaces') or [])
            if isinstance(item, dict) and str(item.get('url') or '').strip()
        ]
        intended_route_path = str(data.get('intended_route_path') or '').strip()
        bundle_primary_path = str(data.get('bundle_primary_path') or '').strip()
        route_is_live = bool(data.get('route_is_live')) if data.get('route_is_live') is not None else bool(preview_url)
        dedupe_key = self._callback_dedupe_key(data, event_name='draft_pr_created')

        job = self._update_content_factory_job(
            job_id=job_id,
            domain=domain,
            slack_user_id=slack_user_id,
            status_value='generating',
        )
        self._store_publish_callback_state(
            job=job,
            data=data,
            publish_stage='awaiting_preview',
            status_value='generating',
        )

        if self._callback_marker_present(
            job=job,
            bucket='callback_notifications',
            event_name='draft_pr_created',
            dedupe_key=dedupe_key,
        ):
            logger.info("Ignoring duplicate draft_pr_created callback for %s (%s)", job_id, dedupe_key)
            return Response(
                {
                    'status': 'ignored',
                    'reason': 'duplicate_notification',
                    'job_id': job_id,
                    'dedupe_key': dedupe_key,
                },
                status=status.HTTP_200_OK,
            )

        slack_sent = False
        if pr_url:
            blocks = build_draft_pr_created_blocks(
                domain=domain,
                pr_url=pr_url,
                pr_number=pr_number,
                route_path=route_path,
                preview_url=preview_url,
                artifact_preview_url=artifact_preview_url,
                review_surface_kind=review_surface_kind,
                primary_action_url=primary_action_url,
                primary_action_label=primary_action_label,
                primary_action_kind=primary_action_kind,
                primary_action_verified=primary_action_verified,
                primary_review_url=primary_review_url,
                primary_review_label=primary_review_label,
                review_surfaces=review_surfaces,
                route_is_live=route_is_live,
                intended_route_path=intended_route_path,
                bundle_primary_path=bundle_primary_path,
                preview_screenshot_urls=preview_screenshot_urls,
            )
            try:
                slack_sent = self._send_job_message(
                    job=job,
                    data=data,
                    slack_user_id=slack_user_id,
                    text=(
                        f"Review bundle preview ready for {domain}: {primary_action_url or primary_review_url}"
                        if review_surface_kind in {'fallback_bundle', 'patch_bundle', 'content_bundle'} and preview_url and (primary_action_url or primary_review_url)
                        else f"Preview ready for {domain}: {primary_action_url or primary_review_url}"
                        if preview_url and (primary_action_url or primary_review_url)
                        else f"Draft PR ready for {domain}: {pr_url}"
                    ),
                    blocks=blocks,
                    allow_dm_fallback=True,
                )
            except Exception as exc:
                logger.warning("Failed to send draft_pr_created notification for %s: %s", job_id, exc)

        if slack_sent:
            self._record_callback_marker(
                job=job,
                bucket='callback_notifications',
                event_name='draft_pr_created',
                dedupe_key=dedupe_key,
            )

        return Response(
            {
                'status': 'processed',
                'job_id': job_id,
                'pr_url': pr_url or None,
                'slack_sent': slack_sent,
            },
            status=status.HTTP_200_OK,
        )

    def _handle_generation_pr_opened(self, data):
        from content_factory.run_backend_facts import save_job_facts
        data = self._enrich_review_preview_payload(data)
        job_id = data.get('job_id')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        pr_url = str(data.get('pr_url') or '').strip()
        pr_number = data.get('pr_number')
        route_path = str(data.get('route_path') or '').strip()
        preview_url = str(data.get('preview_url') or '').strip()
        preview_screenshot_urls = [
            str(item).strip()
            for item in (data.get('preview_screenshot_urls') or [])
            if str(item).strip()
        ]
        artifact_preview_url = str(data.get('artifact_preview_url') or '').strip()
        review_surface_kind = str(data.get('review_surface_kind') or '').strip()
        primary_action_url = str(data.get('primary_action_url') or '').strip()
        primary_action_label = str(data.get('primary_action_label') or '').strip()
        primary_action_kind = str(data.get('primary_action_kind') or '').strip()
        primary_action_verified = bool(data.get('primary_action_verified')) if data.get('primary_action_verified') is not None else bool(primary_action_url)
        primary_review_url = str(data.get('primary_review_url') or '').strip()
        primary_review_label = str(data.get('primary_review_label') or '').strip()
        review_surfaces = [
            item
            for item in (data.get('review_surfaces') or [])
            if isinstance(item, dict) and str(item.get('url') or '').strip()
        ]
        intended_route_path = str(data.get('intended_route_path') or '').strip()
        bundle_primary_path = str(data.get('bundle_primary_path') or '').strip()
        route_is_live = bool(data.get('route_is_live')) if data.get('route_is_live') is not None else bool(preview_url)
        verification_state = str(data.get('verification_state') or '').strip()
        reason_code = str(data.get('reason_code') or '').strip()
        review_required = bool(data.get('review_required', True))
        dedupe_key = self._callback_dedupe_key(data, event_name='generation_pr_opened')
        status_value = 'needs_review' if review_required else 'pr_opened'
        publish_stage = 'needs_review' if review_required else 'pr_opened'
        review_summary = (
            "Review bundle PR opened and ready for human review."
            if review_surface_kind in {'fallback_bundle', 'patch_bundle', 'content_bundle'}
            else "Draft PR opened and ready for human review."
            if review_required
            else "Draft PR opened."
        )

        job = self._update_content_factory_job(
            job_id=job_id,
            domain=domain,
            slack_user_id=slack_user_id,
            status_value=status_value,
            error_message='',
        )
        self._store_publish_callback_state(
            job=job,
            data=data,
            publish_stage=publish_stage,
            status_value=status_value,
        )

        request_meta = dict(job.request_meta or {})
        request_meta.update(
            {
                'review_required': review_required,
                'verification_state': verification_state,
                'reason_code': reason_code,
            }
        )
        if data.get('artifact_links') is not None:
            request_meta['artifact_links'] = data.get('artifact_links')
        if request_meta != (job.request_meta or {}):
            job.request_meta = request_meta
            save_job_facts(job, update_fields=['request_meta', 'updated_at'])

        upsert_live_progress_card(
            job,
            data=data,
            summary_text=review_summary,
            failed=False,
        )

        if self._callback_marker_present(
            job=job,
            bucket='callback_notifications',
            event_name='generation_pr_opened',
            dedupe_key=dedupe_key,
        ):
            logger.info("Ignoring duplicate generation_pr_opened callback for %s (%s)", job_id, dedupe_key)
            return Response(
                {
                    'status': 'ignored',
                    'reason': 'duplicate_notification',
                    'job_id': job_id,
                    'dedupe_key': dedupe_key,
                },
                status=status.HTTP_200_OK,
            )

        from integrations.services.notification_adapters import (
            resolve_automation_run_for_callback,
            send_review_ready,
        )

        slack_sent = False
        # Automation-driven runs route through their notification channels; the
        # Slack job-thread message below is the legacy manual-run path. Gate on
        # whether an automation run resolves (by context, or — when the deferred
        # preview callback omits the context — by article job id), not on
        # whether a channel was reachable, so an automation whose channels are
        # all opted out still doesn't fall back to the manual Slack message.
        if resolve_automation_run_for_callback(data) is not None:
            send_review_ready(data)
        elif pr_url:
            blocks = build_draft_pr_created_blocks(
                domain=domain,
                pr_url=pr_url,
                pr_number=pr_number,
                route_path=route_path,
                preview_url=preview_url,
                artifact_preview_url=artifact_preview_url,
                review_surface_kind=review_surface_kind,
                primary_action_url=primary_action_url,
                primary_action_label=primary_action_label,
                primary_action_kind=primary_action_kind,
                primary_action_verified=primary_action_verified,
                primary_review_url=primary_review_url,
                primary_review_label=primary_review_label,
                review_surfaces=review_surfaces,
                route_is_live=route_is_live,
                intended_route_path=intended_route_path,
                bundle_primary_path=bundle_primary_path,
                preview_screenshot_urls=preview_screenshot_urls,
            )
            try:
                slack_sent = self._send_job_message(
                    job=job,
                    data=data,
                    slack_user_id=slack_user_id,
                    text=(
                        f"Review bundle preview ready for {domain}: {primary_action_url or primary_review_url}"
                        if review_surface_kind in {'fallback_bundle', 'patch_bundle', 'content_bundle'} and preview_url and (primary_action_url or primary_review_url)
                        else f"Review bundle ready for {domain}: {pr_url}"
                        if review_surface_kind in {'fallback_bundle', 'patch_bundle', 'content_bundle'}
                        else f"Preview ready for review for {domain}: {primary_action_url or primary_review_url}"
                        if preview_url and (primary_action_url or primary_review_url)
                        else f"Draft PR ready for review for {domain}: {pr_url}"
                        if review_required
                        else f"Draft PR opened for {domain}: {pr_url}"
                    ),
                    blocks=blocks,
                    allow_dm_fallback=True,
                )
            except Exception as exc:
                logger.warning("Failed to send generation_pr_opened notification for %s: %s", job_id, exc)

        if slack_sent:
            self._record_callback_marker(
                job=job,
                bucket='callback_notifications',
                event_name='generation_pr_opened',
                dedupe_key=dedupe_key,
            )

        return Response(
            {
                'status': 'processed',
                'job_id': job_id,
                'pr_url': pr_url or None,
                'review_required': review_required,
                'job_status': status_value,
                'slack_sent': slack_sent,
            },
            status=status.HTTP_200_OK,
        )

    def _handle_preview_ready(self, data):
        from content_factory.run_backend_facts import save_job_facts
        from integrations.services.article_generation import ArticleGenerationError, publish_article

        data = self._enrich_review_preview_payload(data)
        job_id = data.get('job_id')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        pr_url = str(data.get('pr_url') or '').strip()
        preview_url = str(data.get('preview_url') or '').strip()
        preview_screenshot_urls = [
            str(item).strip()
            for item in (data.get('preview_screenshot_urls') or [])
            if str(item).strip()
        ]
        pr_number = data.get('pr_number')
        route_path = str(data.get('route_path') or '').strip()
        artifact_preview_url = str(data.get('artifact_preview_url') or '').strip()
        primary_action_url = str(data.get('primary_action_url') or '').strip()
        primary_action_label = str(data.get('primary_action_label') or '').strip()
        primary_action_kind = str(data.get('primary_action_kind') or '').strip()
        primary_action_verified = bool(data.get('primary_action_verified')) if data.get('primary_action_verified') is not None else bool(primary_action_url)
        primary_review_url = str(data.get('primary_review_url') or '').strip()
        primary_review_label = str(data.get('primary_review_label') or '').strip()
        review_surfaces = [
            item
            for item in (data.get('review_surfaces') or [])
            if isinstance(item, dict) and str(item.get('url') or '').strip()
        ]
        route_is_live = bool(data.get('route_is_live')) if data.get('route_is_live') is not None else bool(preview_url)
        dedupe_key = self._callback_dedupe_key(data, event_name='preview_ready')

        job = self._update_content_factory_job(
            job_id=job_id,
            domain=domain,
            slack_user_id=slack_user_id,
            status_value='awaiting_approval',
        )
        self._store_publish_callback_state(
            job=job,
            data=data,
            publish_stage='preview_ready',
            status_value='awaiting_approval',
        )

        notification_sent = False
        if not self._callback_marker_present(
            job=job,
            bucket='callback_notifications',
            event_name='preview_ready',
            dedupe_key=dedupe_key,
        ) and pr_url and preview_url:
            blocks = build_preview_ready_blocks(
                domain=domain,
                pr_url=pr_url,
                preview_url=preview_url,
                pr_number=pr_number,
                route_path=route_path,
                primary_action_url=primary_action_url,
                primary_action_label=primary_action_label,
                primary_action_kind=primary_action_kind,
                primary_action_verified=primary_action_verified,
                primary_review_url=primary_review_url,
                primary_review_label=primary_review_label,
                review_surfaces=review_surfaces,
                artifact_preview_url=artifact_preview_url,
                route_is_live=route_is_live,
                preview_screenshot_urls=preview_screenshot_urls,
            )
            try:
                notification_sent = self._send_job_message(
                    job=job,
                    data=data,
                    slack_user_id=slack_user_id,
                    text=f"Preview ready for {domain}: {primary_action_url or primary_review_url or preview_url}",
                    blocks=blocks,
                    allow_dm_fallback=True,
                )
            except Exception as exc:
                logger.warning("Failed to send preview_ready notification for %s: %s", job_id, exc)
            if notification_sent:
                self._record_callback_marker(
                    job=job,
                    bucket='callback_notifications',
                    event_name='preview_ready',
                    dedupe_key=dedupe_key,
                )

        if self._callback_marker_present(
            job=job,
            bucket='callback_actions',
            event_name='preview_ready_auto_approve',
            dedupe_key=dedupe_key,
        ):
            update_fields = ['updated_at']
            if job.status != 'generating':
                job.status = 'generating'
                update_fields.append('status')
            if job.error_message:
                job.error_message = ''
                update_fields.append('error_message')
            request_meta = dict(job.request_meta or {})
            if request_meta.get('publish_stage') != 'auto_approved':
                request_meta['publish_stage'] = 'auto_approved'
                job.request_meta = request_meta
                update_fields.append('request_meta')
            if len(update_fields) > 1:
                save_job_facts(job, update_fields=update_fields)
            logger.info("Ignoring duplicate preview_ready auto-approve for %s (%s)", job_id, dedupe_key)
            return Response(
                {
                    'status': 'processed',
                    'job_id': job_id,
                    'auto_approved': True,
                    'deduped_auto_approve': True,
                    'slack_sent': notification_sent,
                },
                status=status.HTTP_200_OK,
            )

        from .website_connections import queue_website_followup
        operation = queue_website_followup("publish_article", data={**data, "dedupe_key": dedupe_key},
            arguments={"job_id": job_id, "slack_user_id": slack_user_id, "domain": domain})
        return Response({
            "status": "queued", "job_id": job_id, "auto_approval_queued": True,
            "operation_id": str(operation.pk), "slack_sent": notification_sent,
        }, status=status.HTTP_200_OK)

    def _handle_content_ready(self, data):
        from content_factory.run_backend_facts import save_job_facts
        from integrations.services.notification_adapters import (
            normalize_notification_context,
            send_content_ready,
        )
        from integrations.services.slack import SlackService

        job_id = data.get('job_id')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        title = data.get('title') or data.get('topic') or 'Untitled article'

        job = self._update_content_factory_job(
            job_id=job_id,
            domain=domain,
            slack_user_id=slack_user_id,
            status_value='completed',
            error_message='',
        )
        request_meta = dict(job.request_meta or {})
        request_meta['publish_stage'] = 'content_ready'
        request_meta['publish_pr_url'] = reverse('content_job_publish_pr', args=[job_id])
        if data.get('promote_bundle_url'):
            request_meta['promote_bundle_url'] = data.get('promote_bundle_url')
        if data.get('publish_pr_url'):
            request_meta['source_publish_pr_url'] = data.get('publish_pr_url')
        if request_meta != (job.request_meta or {}):
            job.request_meta = request_meta
            save_job_facts(job, update_fields=['request_meta', 'updated_at'])

        logger.info("Content-only article complete for job %s (%s)", job_id, domain)

        upsert_live_progress_card(
            job,
            data=data,
            summary_text="Article content is ready.",
        )

        callback_content_package = data.get("content_package")
        run = None
        content_package = callback_content_package if isinstance(callback_content_package, dict) else None
        if not content_package:
            run, content_package = _load_content_package_for_callback(job_id)
        preview_url = ""
        if content_package and not run:
            run = ContentFactoryRun.objects.filter(run_id=job_id).first()
        if content_package and run:
            try:
                preview_url = build_content_factory_preview_url(
                    request=self.request,
                    run_id=(run.run_id if run else job_id),
                )
            except Exception as exc:
                logger.warning("Failed to build preview URL for %s: %s", job_id, exc)
        else:
            logger.warning(
                "Content-only article ready for %s but durable content_package was unavailable after retries.",
                job_id,
            )
            content_package = {
                "title": title,
                "meta_description": data.get("meta_description") or "",
                "hero_image": data.get("hero_image") or {},
                "inline_images": data.get("inline_images") or [],
                "references": [],
                "article_json": {},
            }

        recipient_slack_user_id = self._callback_recipient_slack_user_id(
            job=job,
            data=data,
            fallback_slack_user_id=slack_user_id,
        )
        requested_by_slack_user_id = self._callback_requested_by_slack_user_id(job=job, data=data)
        notification_context = normalize_notification_context(data.get("notification_context"))

        if notification_context:
            send_content_ready(data)
        elif recipient_slack_user_id:
            channel_id, _root_message_ts, thread_ts = self._resolve_job_thread_context(job=job, data=data)
            publish_button_value = None
            if job_id and channel_id and thread_ts:
                publish_button_value = {
                    "job_id": job_id,
                    "domain": domain,
                    "slack_user_id": slack_user_id,
                    "requested_by_slack_user_id": requested_by_slack_user_id or recipient_slack_user_id,
                    "channel_id": channel_id,
                    "thread_ts": thread_ts,
                }
            blocks = build_content_ready_blocks(
                domain=domain,
                content_package=content_package,
                preview_url=preview_url,
                publish_button_value=publish_button_value,
            )
            fallback_text = f"Article content ready for {domain}"
            try:
                if channel_id and thread_ts:
                    sent, _message_ts = SlackService.send_message(
                        channel_id,
                        fallback_text,
                        blocks=blocks,
                        thread_ts=thread_ts,
                    )
                    if sent and content_package:
                        for message in build_content_thread_messages(content_package):
                            SlackService.send_message(
                                channel_id,
                                message["text"],
                                blocks=message.get("blocks"),
                                thread_ts=thread_ts,
                            )
                else:
                    SlackService.send_dm(
                        recipient_slack_user_id,
                        fallback_text,
                        blocks=blocks,
                    )
            except Exception as exc:
                logger.warning(f"Failed to send content_ready notification to {recipient_slack_user_id}: {exc}")

        return Response(
            {
                'status': 'received',
                'message': 'Content ready callback processed',
                'job_id': job_id,
            },
            status=status.HTTP_200_OK,
        )

    def _handle_publish_bundle_ready(self, data):
        job_id = data.get('job_id')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        title = data.get('title') or data.get('topic') or 'Untitled article'
        publish_resolution = data.get('publish_resolution') or 'publish_bundle'
        suggested_target_path = (
            data.get('suggested_target_path')
            or data.get('primary_artifact_path')
            or data.get('article_markdown_path')
        )
        route_path = data.get('route_path')
        manual_apply_guidance = data.get('manual_apply_guidance') or []

        job = self._update_content_factory_job(
            job_id=job_id,
            domain=domain,
            slack_user_id=slack_user_id,
            status_value='completed',
            error_message='',
        )

        logger.info("Publish bundle ready for job %s (%s)", job_id, domain)

        upsert_live_progress_card(
            job,
            data=data,
            summary_text="Publish bundle is ready.",
        )

        if slack_user_id:
            details = []
            if route_path:
                details.append(f"*Route:* `{route_path}`")
            if suggested_target_path:
                details.append(f"*Target path:* `{suggested_target_path}`")
            if manual_apply_guidance:
                details.append(
                    "*Next step:* " + " ".join(str(item).strip() for item in manual_apply_guidance[:2] if str(item).strip())
                )
            details_text = "\n".join(details)
            if details_text:
                details_text = f"\n\n{details_text}"

            text = (
                f"✅ *Publish bundle ready* for {domain}\n\n"
                f"*{title}*\n\n"
                f"The article is packaged for `{publish_resolution}` delivery.{details_text}"
            )
            try:
                self._send_job_message(
                    job=job,
                    data=data,
                    slack_user_id=slack_user_id,
                    text=f"Publish bundle ready for {domain}",
                    blocks=[
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": text,
                            },
                        }
                    ],
                )
            except Exception as exc:
                logger.warning(f"Failed to send publish_bundle_ready notification to {slack_user_id}: {exc}")

        return Response(
            {
                'status': 'received',
                'message': 'Publish bundle ready callback processed',
                'job_id': job_id,
            },
            status=status.HTTP_200_OK,
        )

    def _handle_article_review_ready(self, data):
        from content_factory.run_backend_facts import save_job_facts
        from integrations.services.notification_adapters import send_review_ready

        # Keep the pre-enrichment payload for channel fan-out: this event only
        # fires after the hosted preview passed the exact-ready gate, but the
        # enrichment pass doesn't know that surface kind and would demote the
        # verified preview_url to an unlinkable "candidate".
        raw_payload = dict(data or {})
        data = self._enrich_review_preview_payload(data)
        job_id = data.get('job_id')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')

        job = self._update_content_factory_job(
            job_id=job_id,
            domain=domain,
            slack_user_id=slack_user_id,
            status_value='completed',
            error_message='',
        )
        request_meta = dict(job.request_meta or {})
        request_meta['publish_stage'] = 'article_review_ready'
        for field in (
            'live_preview_url',
            'component_manifest_path',
            'article_component_manifest_path',
            'route_path',
            'primary_artifact_path',
        ):
            if data.get(field):
                request_meta[field] = data.get(field)
        if request_meta != (job.request_meta or {}):
            job.request_meta = request_meta
            save_job_facts(job, update_fields=['request_meta', 'updated_at'])

        # Automation-driven runs notify their channels with the review link.
        # send_review_ready resolves the run by context, or falls back to the
        # article job id when content-factory's deferred preview callback omits
        # the routing context, and no-ops (with a log) for non-automation runs.
        send_review_ready(raw_payload)

        logger.info("Article review draft ready for job %s (%s)", job_id, domain)
        return Response(
            {
                'status': 'received',
                'message': 'Article review ready callback processed',
                'job_id': job_id,
            },
            status=status.HTTP_200_OK,
        )

    def _handle_auth_required(self, data):
        """
        Handle 'auth_required' event: notify user to re-authenticate.
        Attempts automatic token refresh first.
        """
        from content_factory.run_backend_facts import save_job_facts, update_or_create_job_facts
        from content_factory.models import ContentFactoryJob
        from integrations.services.github import refresh_github_token
        from integrations.services.article_generation import trigger_article_generation, confirm_topic

        job_id = data.get('job_id')
        slack_user_id = data.get('slack_user_id')
        domain = data.get('domain')
        error_message = data.get('message') or data.get('error_message') or data.get('error')
        github_repo = data.get('github_repo')
        reason_code = data.get('reason_code')
        workflow = data.get('workflow')

        logger.info(
            "Received auth_required callback for job %s (user %s, workflow=%s, repo=%s, reason=%s)",
            job_id,
            slack_user_id,
            workflow,
            github_repo,
            reason_code,
        )

        # Update job status
        job, created = update_or_create_job_facts(
            job_id=job_id,
            defaults={
                'domain': domain,
                'slack_user_id': slack_user_id,
                'status': 'auth_required',
                'error_message': error_message,
            }
        )
        requested_by_slack_user_id = self._callback_requested_by_slack_user_id(job=job, data=data)
        recipient_slack_user_id = self._callback_recipient_slack_user_id(
            job=job,
            data=data,
            fallback_slack_user_id=slack_user_id,
        )
        if requested_by_slack_user_id:
            request_meta = dict(job.request_meta or {})
            if request_meta.get('requested_by_slack_user_id') != requested_by_slack_user_id:
                request_meta['requested_by_slack_user_id'] = requested_by_slack_user_id
                job.request_meta = request_meta
                save_job_facts(job, update_fields=['request_meta', 'updated_at'])

        # 1. Attempt Automatic Token Refresh
        refreshed = False
        if slack_user_id:
            try:
                logger.info(f"Attempting automatic GitHub token refresh for {slack_user_id}")
                refresh_github_token(slack_user_id)
                logger.info(f"Successfully refreshed GitHub token for {slack_user_id}")
                refreshed = True
            except Exception as e:
                logger.warning(f"Automatic token refresh failed for {slack_user_id}: {e}")

        # 2. Retry the Job if Refreshed
        if refreshed:
            try:
                # Scenario A: Initial Generation (Phase 1)
                if job.request_meta:
                    logger.info(f"Retrying article generation for job {job_id}")
                    # Reuse request_meta which contains the original article_request
                    from .website_connections import queue_website_followup
                    queue_website_followup("trigger_article_generation", data=data,
                        arguments={"slack_user_id": slack_user_id, "article_request": job.request_meta})
                    return Response({
                        'status': 'retried', 
                        'job_id': job_id, 
                        'message': 'Token refreshed and job retried'
                    }, status=status.HTTP_200_OK)
                
                # Scenario B: Topic Confirmation (Phase 2)
                elif job.selected_keyword:
                     logger.info(f"Retrying topic confirmation for job {job_id}")
                     from .website_connections import queue_website_followup
                     queue_website_followup("confirm_topic", data=data, arguments={
                         "domain": domain, "confirmed_keyword": job.selected_keyword,
                         "slack_user_id": slack_user_id, "requested_by_slack_user_id": requested_by_slack_user_id or None,
                         "slack_channel_id": job.slack_channel_id, "slack_thread_ts": job.slack_thread_ts,
                         "slack_root_message_ts": job.slack_root_message_ts or job.slack_thread_ts,
                     })
                     return Response({
                         'status': 'retried', 
                         'job_id': job_id, 
                         'message': 'Token refreshed and job retried'
                     }, status=status.HTTP_200_OK)
                
                else:
                    logger.warning(f"Could not retry job {job_id} - no request metadata found")
                    # If we can't retry, we still notify the user, 
                    # but maybe we should update status to 'auth_refreshed_manual_retry_needed'?
                    
            except Exception as e:
                logger.error(f"Failed to retry job {job_id} after token refresh: {e}")
                # Fallthrough to manual notification
        
        # 3. Fallback: Notify user via Slack (Manual Re-auth)
        try:
             self._send_auth_required_notification(
                 recipient_slack_user_id,
                 domain,
                 error_message,
                 job_id,
                 effective_slack_user_id=slack_user_id,
                 github_repo=github_repo,
                 reason_code=reason_code,
             )
        except Exception as e:
             logger.error(f"Failed to send auth_required notification: {e}")
             # Return success anyway to avoid crashing the caller (Content Factory)
             # The job status is already updated in DB so we can track it.
             return Response({'status': 'processed_with_error', 'error': str(e)}, status=status.HTTP_200_OK)

        return Response({'status': 'processed', 'job_id': job_id}, status=status.HTTP_200_OK)

    def _send_auth_required_notification(
        self,
        slack_user_id,
        domain,
        error_message,
        job_id,
        *,
        effective_slack_user_id=None,
        github_repo=None,
        reason_code=None,
    ):
        from integrations.services.slack import SlackService

        try:
            recipient_slack_user_id = str(slack_user_id or '').strip()
            effective_slack_user_id = str(effective_slack_user_id or recipient_slack_user_id or '').strip()
            delegated_request = bool(
                recipient_slack_user_id
                and effective_slack_user_id
                and recipient_slack_user_id != effective_slack_user_id
            )
            if delegated_request:
                text = (
                    f"GitHub auth for <@{effective_slack_user_id}> isn't available for {domain}. "
                    "Ask them to reconnect GitHub, then retry the delegated run."
                )
                SlackService.send_dm(recipient_slack_user_id, text)
                return

            auth_url = _content_factory_github_auth_url(
                slack_user_id=recipient_slack_user_id,
                domain=domain,
            )

            text = f"⚠️ GitHub Authentication Failed for {domain}"
            repo_line = f"\n*Repository:* `{github_repo}`" if github_repo else ""
            reason_line = f"\n*Reason:* {reason_code}" if reason_code else ""
            blocks = [
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": "⚠️ GitHub Authentication Failed",
                        "emoji": True
                    }
                },
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": (
                            f"The content pipeline could not access your repository for *{domain}*."
                            f"{repo_line}{reason_line}\n\n*Error:* {error_message}"
                        ),
                    }
                },
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "text": {
                                "type": "plain_text",
                                "text": "🔐 Re-authenticate GitHub",
                                "emoji": True
                            },
                            "style": "primary",
                            "url": auth_url
                        },
                        {
                            "type": "button",
                            "text": {
                                "type": "plain_text",
                                "text": "❌ Cancel",
                                "emoji": True
                            },
                            "style": "danger",
                            "action_id": "cancel_auth_required", # We might not handle this yet, but good practice
                            "value": job_id
                        }
                    ]
                }
            ]

            SlackService.send_dm(recipient_slack_user_id, text, blocks=blocks)
            
        except Exception as e:
            logger.error(f"Error constructing/sending Slack notification: {e}")
            raise

    def _handle_website_baseline_complete(self, data):
        """Persist website_baseline callback results for Vibe Marketing bootstrap."""
        job_id = str(data.get("run_id") or data.get("job_id") or "").strip()
        domain = str(data.get("domain") or "").strip().lower().removeprefix("www.")
        baseline = data.get("baseline") if isinstance(data.get("baseline"), dict) else {}
        organization = Organization.objects.filter(domain__iexact=domain).first()
        if not organization and domain:
            organization = Organization.objects.filter(domain__iendswith=domain).first()
        if not organization:
            return Response(
                {"status": "ignored", "message": "No organization matched website baseline domain."},
                status=status.HTTP_200_OK,
            )

        run, _created = ContentFactoryRun.objects.update_or_create(
            run_id=job_id or f"website-baseline-{organization.id}-{int(time.time())}",
            defaults={
                "workflow": "website_baseline",
                "domain": organization.domain,
                "github_repo": "",
                "slack_user_id": data.get("slack_user_id") or "",
                "status": ContentFactoryRunStatus.COMPLETED,
                "current_step": "finalize",
                "run_request": data.get("request") or {},
                "result": {
                    "status": "completed",
                    "workflow": "website_baseline",
                    "domain": organization.domain,
                    "baseline": baseline,
                    "warnings": data.get("warnings") or [],
                },
                "error": "",
            },
        )
        collected_at = _parse_optional_datetime(baseline.get("collectedAt") or baseline.get("collected_at")) or timezone.now()
        summary = baseline.get("summary") or ""
        if not isinstance(summary, dict):
            summary = {"text": str(summary or "")}
        try:
            overall_score = int(baseline.get("overallScore")) if baseline.get("overallScore") is not None else None
        except (TypeError, ValueError):
            overall_score = None
        WebsiteBaselineSnapshot.objects.update_or_create(
            organization=organization,
            run_id=run.run_id,
            defaults={
                "domain": organization.domain,
                "status": "completed",
                "collected_at": collected_at,
                "overall_score": overall_score,
                "summary": summary,
                "metrics": baseline.get("metrics") if isinstance(baseline.get("metrics"), dict) else {},
                "source_status": baseline.get("sourceStatus") if isinstance(baseline.get("sourceStatus"), dict) else {},
                "recommendations": baseline.get("recommendations") if isinstance(baseline.get("recommendations"), list) else [],
                "raw_payload": baseline,
            },
        )
        return Response({"status": "success", "message": "Website baseline callback processed"}, status=status.HTTP_200_OK)

    def _handle_scan_complete(self, data):
        """Handle scan_complete event from content-factory."""
        from content_factory.run_backend_facts import save_job_facts
        import json as _json
        from content_factory.models import ContentFactoryJob, OrganizationContentConfig
        from organizations.models import Organization
        from integrations.services.slack import SlackService

        job_id = data.get('job_id')
        run_id = data.get('run_id') or job_id
        workflow = data.get('workflow') or 'repo_scan'
        scaffold_queued = bool(data.get('scaffold_queued'))
        scaffold_job_id = data.get('scaffold_job_id') or ''
        requested_action = str(data.get('requested_action') or '').strip()
        scaffold_status = str(data.get('scaffold_status') or '').strip()
        approve_url = str(data.get('approve_url') or '').strip()
        deny_url = str(data.get('deny_url') or '').strip()
        approval_required = (
            requested_action == 'scaffold_publish_route'
            and scaffold_status == 'approval_required'
        )
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        components_generated = data.get('components_generated', False)
        components_count = data.get('components_count', 0)
        component_names = data.get('component_names', [])
        pillar_count = data.get('pillar_count', 0)
        pillar_names = data.get('pillar_names', [])
        publish_targets = data.get('publish_targets') if isinstance(data.get('publish_targets'), list) else []
        default_publish_target_id = data.get('default_publish_target_id')

        # Update job record if one exists
        job = ContentFactoryJob.objects.filter(job_id=job_id).first()
        if job:
            if job.status in {'cancelled', 'denied'}:
                logger.info(
                    "Ignoring scan_complete job update for terminal job: job_id=%s status=%s",
                    job_id,
                    job.status,
                )
                _sync_scan_callback_to_run(data=data, approval_required=approval_required)
                return Response(
                    {"status": "ignored", "message": "Scan run is terminal locally."},
                    status=status.HTTP_200_OK,
                )

            request_meta = dict(job.request_meta or {})
            request_meta.update(
                {
                    'type': request_meta.get('type') or 'scan',
                    'run_id': run_id,
                    'requested_action': requested_action,
                    'scaffold_status': scaffold_status,
                    'approve_url': approve_url,
                    'deny_url': deny_url,
                    'scaffold_plan': data.get('scaffold_plan') or request_meta.get('scaffold_plan'),
                    'tech_stack': data.get('tech_stack') or request_meta.get('tech_stack') or {},
                    'repo_profile': data.get('repo_profile') or request_meta.get('repo_profile') or {},
                    'repository_classification': (
                        data.get('repository_classification')
                        or request_meta.get('repository_classification')
                        or {}
                    ),
                }
            )
            job.status = 'awaiting_confirmation' if approval_required else 'completed'
            job.request_meta = request_meta
            save_job_facts(job, update_fields=['status', 'request_meta', 'updated_at'])

        _sync_scan_callback_to_run(data=data, approval_required=approval_required)

        channel_id, _root_message_ts, thread_ts = self._resolve_job_thread_context(job=job, data=data)

        logger.info(
            "Scan complete for %s: run_id=%s workflow=%s components_generated=%s count=%s pillars=%s scaffold_queued=%s scaffold_job_id=%s",
            domain,
            run_id,
            workflow,
            components_generated,
            components_count,
            pillar_count,
            scaffold_queued,
            scaffold_job_id,
        )

        # Persist and resolve article-system readiness for messaging and auto-resume.
        has_pillars = False
        article_system = normalize_article_system(data.get('article_system'))
        setup_pending_after_scan = False
        try:
            from integrations.utils import normalize_domain

            org = Organization.objects.get(domain=normalize_domain(domain))
            config = org.content_config
            has_pillars = bool((config.pillar_strategy or {}).get('pillars'))
            raw_article_system = dict(config.article_system or {})
            pending_setup = dict(raw_article_system.get('pending_article_system_setup') or {})
            scan_head_sha = str(data.get('repo_head_sha') or data.get('commit_sha') or '').strip()
            scan_default_branch = str(data.get('default_branch') or data.get('defaultBranch') or '').strip()
            scan_completed_at = _parse_optional_datetime(data.get('scan_completed_at')) or timezone.now()
            scan_state = {
                'githubRepo': str(data.get('github_repo') or config.github_repo or '').strip(),
                'github_repo': str(data.get('github_repo') or config.github_repo or '').strip(),
                'defaultBranch': scan_default_branch,
                'default_branch': scan_default_branch,
                'defaultBranchSha': scan_head_sha,
                'default_branch_sha': scan_head_sha,
                'repoHeadSha': scan_head_sha,
                'repo_head_sha': scan_head_sha,
                'scanRunId': str(run_id or '').strip(),
                'scan_run_id': str(run_id or '').strip(),
                'status': 'completed',
                'article_system_readiness': data.get('article_system_readiness') if isinstance(data.get('article_system_readiness'), dict) else {},
                'publish_targets': data.get('publish_targets') if isinstance(data.get('publish_targets'), list) else [],
                'completedAt': scan_completed_at.isoformat(),
                'completed_at': scan_completed_at.isoformat(),
                'updatedAt': timezone.now().isoformat(),
                'updated_at': timezone.now().isoformat(),
            }
            scan_state = {key: value for key, value in scan_state.items() if value not in (None, '')}
            pending_rescan_run_id = str(
                pending_setup.get('rescanRunId') or pending_setup.get('rescan_run_id') or ''
            ).strip()
            is_setup_verification_scan = bool(pending_rescan_run_id and str(run_id) == pending_rescan_run_id)
            if data.get('article_system') is not None:
                current_article_system = resolve_article_system(config)
                incoming_article_system = normalize_article_system(data.get('article_system'))
                if incoming_article_system.get('source') == 'scan':
                    if (
                        current_article_system.get('source') == 'manual_confirmed'
                        and current_article_system.get('state') in {'existing', 'roo_scaffolded'}
                        and incoming_article_system.get('state') in {'missing', 'ambiguous'}
                    ):
                        merged_article_system = current_article_system
                    elif (
                        current_article_system.get('state') == 'roo_scaffolded'
                        and incoming_article_system.get('state') == 'missing'
                        and incoming_article_system.get('confidence') == 'low'
                    ):
                        merged_article_system = current_article_system
                    else:
                        merged_article_system = incoming_article_system
                else:
                    merged_article_system = merge_article_system(current_article_system, incoming_article_system)

                update_fields = []
                verification_published = bool(
                    is_setup_verification_scan
                    and (article_system_ready(merged_article_system) or bool(publish_targets))
                )
                if pending_setup:
                    if verification_published:
                        merged_article_system.pop('pending_article_system_setup', None)
                        if pending_setup.get('prUrl') or pending_setup.get('pr_url'):
                            config.articles_scaffold_pr_url = pending_setup.get('prUrl') or pending_setup.get('pr_url')
                            update_fields.append('articles_scaffold_pr_url')
                        if pending_setup.get('previewUrl') or pending_setup.get('preview_url'):
                            config.articles_scaffold_preview_url = pending_setup.get('previewUrl') or pending_setup.get('preview_url')
                            update_fields.append('articles_scaffold_preview_url')
                    else:
                        merged_article_system['pending_article_system_setup'] = pending_setup
                if scan_state:
                    merged_article_system['scan'] = {
                        **dict(raw_article_system.get('scan') or {}),
                        **scan_state,
                    }
                # Preserve the article-setup reset watermark + tombstone across a routine
                # re-scan. normalize/merge_article_system drops these keys, so without this
                # a scan silently un-resets the articles setup and stale failed setup runs
                # resurface in the wizard.
                carry_reset_markers(raw_article_system, merged_article_system)
                if merged_article_system != (config.article_system or {}):
                    config.article_system = merged_article_system
                    update_fields.append('article_system')
                # A scan that finds no publish target must not erase a target the
                # scaffold previously registered while the surface is still live.
                persist_targets, persist_default_id = preserve_registered_publish_targets(
                    incoming_targets=publish_targets,
                    incoming_default_id=default_publish_target_id,
                    existing_targets=config.publish_targets,
                    existing_default_id=config.default_publish_target_id,
                    article_system=merged_article_system,
                )
                from .incident_guards import protect_certified_config
                protected = protect_certified_config(config, {"publish_targets": persist_targets, "default_publish_target_id": persist_default_id})
                persist_targets, persist_default_id = protected["publish_targets"], protected.get("default_publish_target_id", persist_default_id)
                if persist_targets != (config.publish_targets or []):
                    config.publish_targets = persist_targets
                    update_fields.append('publish_targets')
                normalized_default_target_id = str(persist_default_id or '').strip() or None
                if normalized_default_target_id != config.default_publish_target_id:
                    config.default_publish_target_id = normalized_default_target_id
                    update_fields.append('default_publish_target_id')
                if scan_head_sha and scan_head_sha != str(config.last_scanned_sha or '').strip():
                    config.last_scanned_sha = scan_head_sha
                    update_fields.append('last_scanned_sha')
                if scan_completed_at and config.last_scanned_at != scan_completed_at:
                    config.last_scanned_at = scan_completed_at
                    update_fields.append('last_scanned_at')
                if update_fields:
                    update_fields.append('updated_at')
                    config.save(update_fields=update_fields)
                article_system = merged_article_system
            else:
                update_fields = []
                next_article_system = dict(config.article_system or {})
                if pending_setup and is_setup_verification_scan and publish_targets:
                    next_article_system.pop('pending_article_system_setup', None)
                if scan_state:
                    next_article_system['scan'] = {
                        **dict(next_article_system.get('scan') or {}),
                        **scan_state,
                    }
                if next_article_system != (config.article_system or {}):
                    config.article_system = next_article_system
                    update_fields.append('article_system')
                # A scan that finds no publish target must not erase a target the
                # scaffold previously registered while the surface is still live.
                persist_targets, persist_default_id = preserve_registered_publish_targets(
                    incoming_targets=publish_targets,
                    incoming_default_id=default_publish_target_id,
                    existing_targets=config.publish_targets,
                    existing_default_id=config.default_publish_target_id,
                    article_system=next_article_system,
                )
                from .incident_guards import protect_certified_config
                protected = protect_certified_config(config, {"publish_targets": persist_targets, "default_publish_target_id": persist_default_id})
                persist_targets, persist_default_id = protected["publish_targets"], protected.get("default_publish_target_id", persist_default_id)
                if persist_targets != (config.publish_targets or []):
                    config.publish_targets = persist_targets
                    update_fields.append('publish_targets')
                normalized_default_target_id = str(persist_default_id or '').strip() or None
                if normalized_default_target_id != config.default_publish_target_id:
                    config.default_publish_target_id = normalized_default_target_id
                    update_fields.append('default_publish_target_id')
                if scan_head_sha and scan_head_sha != str(config.last_scanned_sha or '').strip():
                    config.last_scanned_sha = scan_head_sha
                    update_fields.append('last_scanned_sha')
                if scan_completed_at and config.last_scanned_at != scan_completed_at:
                    config.last_scanned_at = scan_completed_at
                    update_fields.append('last_scanned_at')
                if update_fields:
                    update_fields.append('updated_at')
                    config.save(update_fields=update_fields)
                article_system = resolve_article_system(config)
            setup_pending_after_scan = bool((config.article_system or {}).get('pending_article_system_setup'))
        except (Organization.DoesNotExist, OrganizationContentConfig.DoesNotExist):
            pass

        article_system_state = article_system.get('state', 'missing')
        from .activation import integration_evidence
        scan_can_generate = bool(locals().get('config') and integration_evidence(config).get('verified'))
        destination_summary = _scan_destination_summary(article_system, publish_targets) if scan_can_generate else None
        blocks = None

        if not slack_user_id:
            return Response({'status': 'received', 'job_id': job_id}, status=status.HTTP_200_OK)

        try:
            pending_resumed = False
            if slack_user_id and destination_summary and not approval_required and not scaffold_queued and not setup_pending_after_scan:
                try:
                    from integrations.models import UserIntegration
                    from integrations.services.article_generation import trigger_article_generation

                    integration = UserIntegration.objects.filter(slack_user_id=slack_user_id).first()
                    if integration and integration.pending_intent:
                        intent = integration.pending_intent
                        article_req = intent.get('article_request') or {}
                        if (
                            intent.get('type') == 'write_article'
                            and normalize_domain(article_req.get('domain', '')) == normalize_domain(domain)
                        ):
                            from .website_connections import queue_website_followup
                            queue_website_followup("trigger_article_generation", data=data,
                                arguments={"slack_user_id": slack_user_id, "article_request": article_req})
                            integration.pending_intent = None
                            integration.save(update_fields=['pending_intent'])
                            pending_resumed = True
                            logger.info(f"Auto-resumed pending article intent after scan for {slack_user_id}/{domain}")
                except Exception as e:
                    logger.warning(f"Failed to auto-resume pending intent after scan for {domain}: {e}")

            if components_generated and components_count > 0:
                component_list = "\n".join(f"  • {name}" for name in component_names[:8])
                if len(component_names) > 8:
                    component_list += f"\n  • ...and {len(component_names) - 8} more"

                # Build pillar summary line
                pillar_line = ""
                if pillar_count and pillar_names:
                    pillar_display = ", ".join(pillar_names[:6])
                    if len(pillar_names) > 6:
                        pillar_display += f", +{len(pillar_names) - 6} more"
                    pillar_line = f"\n\n*{pillar_count} content pillars:* {pillar_display}"
                elif pillar_count:
                    pillar_line = f"\n\n*{pillar_count} content pillars* identified"

                if approval_required:
                    text_body = (
                        f"✅ *Scan complete for {domain}!*\n\n"
                        f"I've analysed your codebase and generated "
                        f"*{components_count} article components* "
                        f"matched to your website's design:\n"
                        f"{component_list}{pillar_line}\n\n"
                        f"The next step is to create an articles directory in your repo. "
                        f"This will set up content pillar directories, article components, "
                        f"an index page, and a demo article — submitted as a PR for your review."
                    )
                    blocks = [
                        {
                            "type": "section",
                            "text": {"type": "mrkdwn", "text": text_body}
                        },
                        {
                            "type": "actions",
                            "block_id": f"scaffold_confirm_{domain}",
                            "elements": [
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Create Articles Directory"},
                                    "style": "primary",
                                    "action_id": "scaffold_confirm",
                                    "value": _json.dumps({
                                        "domain": domain,
                                        "slack_user_id": slack_user_id,
                                        "channel_id": channel_id,
                                        "thread_ts": thread_ts,
                                        "scan_run_id": run_id,
                                    })
                                },
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Skip for now"},
                                    "action_id": "scaffold_skip",
                                    "value": _json.dumps({
                                        "domain": domain,
                                        "slack_user_id": slack_user_id,
                                        "channel_id": channel_id,
                                        "thread_ts": thread_ts,
                                        "scan_run_id": run_id,
                                    })
                                }
                            ]
                        }
                    ]
                    fallback_text = f"✅ Scan complete for {domain}! Generated {components_count} components."
                elif destination_summary:
                    text_body = (
                        f"✅ *Scan complete for {domain}!*\\n\\n"
                        f"I've analysed your codebase and generated "
                        f"*{components_count} article components* "
                        f"matched to your website's design:\\n"
                        f"{component_list}{pillar_line}\\n\\n"
                        f"{destination_summary}"
                    )
                    if pending_resumed:
                        text_body += "\\n\\n🔄 *Resuming your article request automatically!* You'll get a notification shortly."
                    else:
                        text_body += "\\n\\nYou can now ask me to research or write an article."
                    fallback_text = text_body
                    blocks = None
                elif article_system_state == 'ambiguous':
                    detected_location = article_system.get('directory_path') or article_system.get('directory_name') or 'an existing content directory'
                    fallback_text = (
                        f"✅ *Scan complete for {domain}!*\\n\\n"
                        f"I found what looks like an article system at `{detected_location}`, "
                        f"but the detection confidence is low.\\n\\n"
                        f"You can tell me to use the detected system, rescan the repo, or scaffold a new articles directory."
                    )
                    blocks = None
                elif scaffold_queued:
                    text_body = (
                        f"✅ *Scan complete for {domain}!*\n\n"
                        f"I've analysed your codebase and generated "
                        f"*{components_count} article components* "
                        f"matched to your website's design:\n"
                        f"{component_list}{pillar_line}\n\n"
                        f"I've already queued article-directory setup in your repo, and I'll update you again when that PR is ready."
                    )
                    fallback_text = text_body
                    blocks = None
                elif has_pillars:
                    fallback_text = (
                        f"✅ *Scan complete for {domain}!*\n\n"
                        f"I've analysed your codebase and generated "
                        f"*{components_count} article components* "
                        f"matched to your website's design:\n"
                        f"{component_list}{pillar_line}\n\n"
                        f"This scan did not include scaffold approval metadata. Please run a fresh scan before creating the articles directory."
                    )
                    blocks = None
                else:
                    fallback_text = (
                        f"✅ *Scan complete for {domain}!*\n\n"
                        f"I've analysed your codebase and generated "
                        f"*{components_count} article components* "
                        f"matched to your website's design:\n{component_list}\n\n"
                        f"These components will be used to create articles that look native to your site.\n\n"
                        f"Would you like me to write your first article? Just say:\n"
                        f"  `@Roo write me an article about [topic]`"
                    )
                    blocks = None
            else:
                if approval_required:
                    fallback_text = (
                        f"✅ *Scan complete for {domain}!*\n\n"
                        f"I've analysed your repository and the next step is to create an articles directory in your repo.\n\n"
                        f"This will set up the safe publish route as a PR for your review."
                    )
                    blocks = [
                        {
                            "type": "section",
                            "text": {"type": "mrkdwn", "text": fallback_text}
                        },
                        {
                            "type": "actions",
                            "block_id": f"scaffold_confirm_{domain}",
                            "elements": [
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Create Articles Directory"},
                                    "style": "primary",
                                    "action_id": "scaffold_confirm",
                                    "value": _json.dumps({
                                        "domain": domain,
                                        "slack_user_id": slack_user_id,
                                        "channel_id": channel_id,
                                        "thread_ts": thread_ts,
                                        "scan_run_id": run_id,
                                    })
                                },
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Skip for now"},
                                    "action_id": "scaffold_skip",
                                    "value": _json.dumps({
                                        "domain": domain,
                                        "slack_user_id": slack_user_id,
                                        "channel_id": channel_id,
                                        "thread_ts": thread_ts,
                                        "scan_run_id": run_id,
                                    })
                                }
                            ]
                        }
                    ]
                elif destination_summary:
                    fallback_text = (
                        f"✅ *Scan complete for {domain}!*\n\n"
                        f"{destination_summary}\n\n"
                        f"You can now ask me to research or write an article."
                    )
                    if pending_resumed:
                        fallback_text += "\n\n🔄 *Resuming your article request automatically!* You'll get a notification shortly."
                elif article_system_state == 'ambiguous':
                    fallback_text = (
                        f"✅ *Scan complete for {domain}!*\n\n"
                        f"I found what looks like an existing article system, but I’m not fully confident.\n\n"
                        f"You can tell me to use the detected system, rescan the repo, or scaffold a new articles directory."
                    )
                else:
                    fallback_text = (
                        f"✅ *Scan complete for {domain}!*\n\n"
                        f"Repository inventory is saved. Verify the article integration before native website generation. "
                        f"You can research topics or write a portable draft now."
                    )
                    blocks = None

            # Reply in-thread if we have context, fall back to DM
            if channel_id and thread_ts:
                SlackService.send_message(channel_id, fallback_text, blocks=blocks, thread_ts=thread_ts)
            else:
                SlackService.send_dm(slack_user_id, fallback_text, blocks=blocks)
        except Exception as e:
            logger.warning(f"Failed to send scan_complete notification to {slack_user_id}: {e}")

        return Response({
            'status': 'received',
            'message': 'Scan complete callback processed',
            'job_id': job_id,
        }, status=status.HTTP_200_OK)

    def _handle_generation_failed(self, data):
        """Handle generation_failed event from content-factory."""
        from content_factory.run_backend_facts import update_or_create_job_facts
        from content_factory.models import ContentFactoryJob
        from integrations.services.article_generation import (
            maybe_auto_refund_terminal_failure,
        )
        from integrations.services.daily_discovery import (
            is_scheduled_daily_job,
            mark_scheduled_dispatch_failed,
        )
        from integrations.services.notification_adapters import (
            normalize_notification_context,
            send_error,
        )
        from integrations.services.slack import SlackService

        job_id = data.get('job_id')
        run_id = data.get('run_id') or job_id
        workflow = data.get('workflow') or 'unknown'
        error_message = data.get('error', data.get('error_message', 'Unknown error'))
        from .no_generic_stop import uncoded_failure_code
        error_code = data.get('error_code') or (data.get('failure') or {}).get('code') or uncoded_failure_code()
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        diagnostics = _normalize_discovery_diagnostics(data.get('diagnostics'))
        diagnostics_text = _format_discovery_diagnostics(diagnostics)
        try:
            refund_points = int(data.get('refund_points') or 0)
        except (TypeError, ValueError):
            refund_points = 0
        auto_refunded = bool(data.get('auto_refunded'))

        # Update job record
        job, created = update_or_create_job_facts(
            job_id=job_id,
            defaults={
                'domain': domain,
                'slack_user_id': slack_user_id,
                'status': 'error',
                'error_message': f"[{error_code}] {error_message}",
            }
        )
        synced_run = _sync_generation_callback_to_run(
            data=data,
            run_status=ContentFactoryRunStatus.FAILED,
            step_status=ContentFactoryStepStatus.FAILED,
        )
        if workflow == 'unknown' and getattr(synced_run, 'workflow', '') == 'auto_discovery':
            workflow = 'auto_discovery'
        # ARTICLES_READINESS_RECHECK_RULES_ENABLED: a delivery/publish failure for a
        # changed source queues one verify-only check per commit (never a setup).
        from .website_readiness_rules import queue_after_run_failure
        queue_after_run_failure(synced_run, error_code)
        scheduled_daily_job = is_scheduled_daily_job(job)

        channel_id, _root_message_ts, thread_ts = self._resolve_job_thread_context(job=job, data=data)

        logger.error(
            "Generation failed for job %s run %s workflow=%s (%s): [%s] %s",
            job_id,
            run_id,
            workflow,
            domain,
            error_code,
            error_message,
        )

        upsert_live_progress_card(
            job,
            data=data,
            summary_text=f"Run failed: {error_message}",
            failed=True,
        )

        if getattr(settings, "ARTICLES_REGISTRY_REFUNDS_ENABLED", False):
            from .no_delivery_refunds import refund_decision, apply_refund_decision
            local_run = ContentFactoryRun.objects.filter(run_id=run_id, domain__iexact=domain).first()
            if local_run is not None:
                points = apply_refund_decision(local_run, refund_decision(local_run))
                auto_refunded = points.get("state") == "refunded"
                refund_points = points.get("points", 0) if auto_refunded else 0
        elif workflow in {'auto_discovery', 'direct_generate', 'confirmed_topic'} and not auto_refunded:
            auto_refunded, refund_points = maybe_auto_refund_terminal_failure(
                job,
                error_code=error_code,
                error_message=error_message,
                refundable=bool(data.get('refundable')),
            )

        mark_scheduled_dispatch_failed(
            job_id=job_id,
            error_message=f"[{error_code}] {error_message}",
        )

        if scheduled_daily_job:
            return Response({
                'status': 'received',
                'message': 'Generation failed callback processed',
                'job_id': job_id,
                'scheduled_daily_suppressed': True,
            }, status=status.HTTP_200_OK)

        from .startup_first_profile import is_first_topics
        if normalize_notification_context(data.get("notification_context")):
            send_error(data)
        elif slack_user_id and not is_first_topics(synced_run):
            try:
                if error_code == 'PREREQUISITE_MISSING':
                    missing_step = data.get('missing_step', 'unknown')
                    if missing_step == 'scan':
                        message = (
                            f"⚠️ *{domain} needs to be scanned first.*\n\n"
                            f"{error_message}\n\n"
                            f"Say: `@Roo scan my codebase {domain}`"
                        )
                    elif missing_step == 'scaffold':
                        message = (
                            f"⚠️ *{domain} needs article scaffolding first.*\n\n"
                            f"{error_message}\n\n"
                            f"Say: `@Roo scaffold articles for {domain}`"
                        )
                    else:
                        message = (
                            f"⚠️ *Prerequisite missing for {domain}*\n\n"
                            f"{error_message}"
                        )
                elif error_code == 'MISSING_CONFIG':
                    message = (
                        f"❌ *Failed for {domain}*\n\n"
                        f"{error_message}\n\n"
                        f"Please make sure this domain is registered in the system."
                    )
                elif error_code == 'ARTICLE_SYSTEM_ACTION_REQUIRED':
                    recommended_action = data.get('recommended_action', 'scaffold')
                    if recommended_action == 'confirm_article_system':
                        message = (
                            f"⚠️ *{domain} needs article-system confirmation first.*\n\n"
                            f"{error_message}\n\n"
                            f"I found what may already be the right article directory, but I need confirmation before writing into it."
                        )
                    else:
                        message = (
                            f"⚠️ *{domain} needs an article system before writing.*\n\n"
                            f"{error_message}\n\n"
                            f"Ask me to scaffold articles for {domain}, or confirm the detected structure if one already exists."
                        )
                elif error_code == 'PUBLISH_TARGET_ACTION_REQUIRED':
                    message = (
                        f"⚠️ *{domain} needs a supported publish target before direct publish can continue.*\n\n"
                        f"{error_message}\n\n"
                        f"Roo stopped before changing the repository. You can retry in content-only mode, or add a supported publish target such as `.content-factory/target.yml`."
                    )
                elif error_code == 'CATALOG_MISSING_REQUIRED_COMPONENTS':
                    message = (
                        f"⚠️ *{domain} needs its article component catalog refreshed.*\n\n"
                        f"{error_message}\n\n"
                        f"Open the Connect repo & articles location step and run the repository scan again."
                    )
                elif error_code in ('INVALID_CREDENTIALS', 'REPO_NOT_FOUND'):
                    message = (
                        f"❌ *Failed for {domain}*\n\n"
                        f"{error_message}\n\n"
                        f"Please reconnect your GitHub account by saying:\n"
                        f"  `@Roo connect to my domain {domain}`"
                    )
                elif workflow == 'auto_discovery' and error_code == 'NO_OPPORTUNITIES':
                    message = (
                        f"⚠️ *Research for {domain} didn't find viable topics yet*\n\n"
                        f"{error_message}"
                    )
                    if diagnostics_text:
                        message += f"\n\n{diagnostics_text}"
                    message += (
                        "\n\nYou can still ask Roo to write about a specific topic, for example:\n"
                        f"  `@Roo write an article for {domain} about [topic]`\n\n"
                        f"This doesn't affect any scan or scaffold work already in progress."
                    )
                elif workflow == 'auto_discovery':
                    # The worker's own words only where they say what to add (plan F7).
                    reason = error_message if error_code == 'VALIDATION_ERROR' else (
                        "Something went wrong on our side. You can start the research again.")
                    message = (
                        f"❌ *Research failed for {domain}*\n\n"
                        f"{reason}\n\n"
                        f"This doesn't affect any scan or scaffold work already in progress."
                    )
                elif workflow == 'repo_scan':
                    message = (
                        f"❌ *Scan failed for {domain}*\n\n"
                        f"{error_message}\n\n"
                        f"If this keeps happening, please contact support."
                    )
                elif workflow in {'scaffold', 'article_system_setup'} or error_code == "sandbox_session_expired":
                    action = _setup_review_action(run_id or job_id)
                    message = (
                        f"❌ Articles directory setup paused for {domain}\n\n"
                        f"{error_message}\n\n"
                        f"{action} to see the recovery options. If the setup asks for staff help, share this run: "
                        f"`{run_id or job_id}`."
                    )
                else:
                    # Plan F7: never forward raw worker text (budget or usage
                    # instructions meant for us). Staff get the run's own alert.
                    message = (
                        f"⚠️ *Roo couldn't finish this for {domain}.*\n\n"
                        "Our team has been told and will look at it. You don't need to do anything."
                    )
                if workflow in {'auto_discovery', 'direct_generate', 'confirmed_topic'}:
                    if auto_refunded and refund_points > 0:
                        message += f"\n\nYour {refund_points} Roo points were refunded automatically."
                    else:
                        manual_refund_points = int(getattr(job, "billing_amount", 0) or 0)
                        if manual_refund_points > 0:
                            message += (
                                f"\n\nIf you'd like your {manual_refund_points} Roo points back for this run, "
                                "reply here and our team will refund them."
                            )
                # Reply in-thread if we have context, fall back to DM
                if channel_id and thread_ts:
                    SlackService.send_message(channel_id, message, thread_ts=thread_ts)
                else:
                    SlackService.send_dm(slack_user_id, message)
            except Exception as e:
                logger.warning(f"Failed to send generation_failed notification to {slack_user_id}: {e}")

        return Response({
            'status': 'received',
            'message': 'Generation failed callback processed',
            'job_id': job_id,
        }, status=status.HTTP_200_OK)

    def _handle_article_review_preview_event(self, data, event_type):
        """Handle article review preview lifecycle events from content-factory.

        Three events cover the hosted review preview after generation:
        - article_review_preview_fallback_ready: the exact build failed but a
          fallback render is reviewable; comments work, publish stays gated on
          the exact preview (policy enforced by content-factory's approve API),
          unless the callback carries ``approval_basis`` (``stand_in_preview``
          or ``article_text``): then the run is approvable and the founder's CI
          on the publish PR builds the site.
        - article_review_preview_failed: no preview at all; the run is blocked
          with a classified reason (failure kind, failing file, attribution).
        - article_review_preview_not_available: the run cannot produce a
          preview in its current state (e.g. content-only delivery).
        """
        from content_factory.run_backend_facts import update_or_create_job_facts
        from content_factory.models import ContentFactoryJob

        job_id = data.get('job_id')
        run_id = data.get('run_id') or job_id
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        error_message = str(data.get('error') or '').strip()
        error_code = str(data.get('error_code') or '').strip()
        fallback_preview_url = str(data.get('fallback_preview_url') or '').strip()
        next_required_step = str(
            data.get('next_required_step') or data.get('nextRequiredStep') or ''
        ).strip()
        title = str(data.get('title') or '').strip()
        article_label = f' for "{title}"' if title else ''

        approval_basis = str(data.get('approval_basis') or '').strip()
        if event_type == 'article_review_preview_fallback_ready':
            job_status = 'needs_review'
            if approval_basis == 'stand_in_preview':
                summary_text = 'Stand-in preview ready for approval. The website\'s own checks build the real page.'
            elif approval_basis == 'article_text':
                summary_text = 'Article text ready for approval. The website\'s own checks build the real page.'
            else:
                summary_text = 'Fallback preview ready for review; publish requires the exact build.'
            stored_error = ''
        elif event_type == 'article_review_preview_not_available':
            job_status = 'blocked'
            summary_text = error_message or 'Article preview is not available for this run.'
            stored_error = f"[{error_code}] {summary_text}" if error_code else summary_text
        else:
            job_status = 'blocked'
            summary_text = error_message or 'Hosted article review preview failed.'
            stored_error = f"[{error_code}] {summary_text}" if error_code else summary_text

        job, _created = update_or_create_job_facts(
            job_id=job_id,
            defaults={
                'domain': domain,
                'slack_user_id': slack_user_id,
                'status': job_status,
                'error_message': stored_error,
            },
        )

        try:
            upsert_live_progress_card(
                job,
                data=data,
                summary_text=summary_text,
                failed=event_type != 'article_review_preview_fallback_ready',
            )
        except Exception as exc:
            logger.warning(
                "Failed to update live progress card for %s callback on %s: %s",
                event_type,
                job_id,
                exc,
            )

        if event_type == 'article_review_preview_fallback_ready' and approval_basis in {
            'stand_in_preview', 'article_text',
        }:
            surface = 'stand-in preview' if approval_basis == 'stand_in_preview' else 'article text'
            text = (
                f":mag: *Ready for approval from the {surface}{article_label}* ({domain})\n"
                "The website's own preview build did not finish. Approve it and we will open a pull "
                "request; the website's own checks then build the real page."
            )
            if fallback_preview_url:
                text += f"\nPreview: {fallback_preview_url}"
        elif event_type == 'article_review_preview_fallback_ready':
            text = (
                f":mag: *Fallback preview ready for review{article_label}* ({domain})\n"
                "The exact site build is unavailable, so this preview uses a fallback render. "
                "You can read and comment on the article now; approving and publishing require "
                "the exact preview."
            )
            if fallback_preview_url:
                text += f"\nPreview: {fallback_preview_url}"
        elif event_type == 'article_review_preview_not_available':
            text = f":no_entry_sign: *Article preview unavailable{article_label}* ({domain})\n{summary_text}"
            if next_required_step:
                text += f"\nNext step: `{next_required_step}`"
        else:
            text = (
                f":warning: *Article preview failed{article_label}* ({domain})\n{summary_text}\n"
                "Retry the preview from the run page, or regenerate the article if the failure "
                "is in the generated bundle."
            )

        try:
            self._send_job_message(job=job, data=data, slack_user_id=slack_user_id, text=text)
        except Exception as exc:
            logger.warning(
                "Failed to send %s notification for %s: %s",
                event_type,
                job_id,
                exc,
            )

        logger.info(
            "Article review preview event for job %s run %s (%s): %s [%s]",
            job_id,
            run_id,
            domain,
            event_type,
            error_code or 'no-code',
        )

        return Response({
            'status': 'received',
            'message': f'{event_type} callback processed',
            'job_id': job_id,
        }, status=status.HTTP_200_OK)

    def _handle_generation_blocked(self, data):
        """Handle generation_blocked event from content-factory."""
        from content_factory.run_backend_facts import update_or_create_job_facts
        from content_factory.models import ContentFactoryJob
        from integrations.services.article_generation import sync_blocked_job_state

        job_id = data.get('job_id')
        run_id = data.get('run_id') or job_id
        workflow = data.get('workflow') or 'unknown'
        error_message = data.get('error', data.get('error_message', 'Generation is blocked waiting for capacity.'))
        error_code = data.get('error_code', 'verifier_capacity_unavailable')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        blocked_step = data.get('blocked_step') or 'verify_build'
        preferred_queue = data.get('preferred_queue') or ''
        fallback_policy = data.get('fallback_policy') or ''
        retry_after_seconds = data.get('retry_after_seconds')

        job, _created = update_or_create_job_facts(
            job_id=job_id,
            defaults={
                'domain': domain,
                'slack_user_id': slack_user_id,
                'status': 'blocked',
                'error_message': f"[{error_code}] {error_message}",
            }
        )
        _sync_generation_callback_to_run(
            data=data,
            run_status=ContentFactoryRunStatus.BLOCKED,
            step_status=ContentFactoryStepStatus.BLOCKED,
        )
        sync_blocked_job_state(job, data, update_card=True, allow_visible_notification=True)

        logger.warning(
            "Generation blocked for job %s run %s workflow=%s (%s): [%s] %s",
            job_id,
            run_id,
            workflow,
            domain,
            error_code,
            error_message,
        )

        return Response({
            'status': 'received',
            'message': 'Generation blocked callback processed',
            'job_id': job_id,
        }, status=status.HTTP_200_OK)

    def _handle_scaffold_complete(self, data):
        """Handle scaffold_complete event from content-factory."""
        from content_factory.run_backend_facts import save_job_facts
        from content_factory.models import ContentFactoryJob, OrganizationContentConfig
        from organizations.models import Organization
        from integrations.services.slack import SlackService
        from integrations.utils import normalize_domain

        job_id = data.get('job_id')
        parent_run_id = data.get('parent_run_id') or ''
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        pr_url = data.get('pr_url')
        pillar_count = data.get('pillar_count', 0)
        component_count = data.get('component_count', 0)
        files_created = data.get('files_created', 0)
        already_exists = data.get('already_exists', False)
        error = data.get('error')
        setup_payload = data.get('article_system_setup') if isinstance(data.get('article_system_setup'), dict) else {}
        preview_url = str(data.get('preview_url') or setup_payload.get('preview_url') or '').strip()
        live_preview_url = str(data.get('live_preview_url') or setup_payload.get('live_preview_url') or '').strip()
        setup_status = str(
            data.get('setup_status')
            or setup_payload.get('status')
            or ('preview_ready' if preview_url else 'preview_building' if data.get('preview_dispatched') else 'preview_unavailable')
        ).strip() or 'preview_unavailable'
        build_verified = data.get('build_verified', False)

        # Update job record
        job = ContentFactoryJob.objects.filter(job_id=job_id).first()
        if job:
            if error:
                job.status = 'error'
                job.error_message = error
            else:
                job.status = 'completed'
                if pr_url:
                    job.pr_url = pr_url
            fields = ["status", "updated_at"]
            if error:
                fields.append("error_message")
            elif pr_url:
                fields.append("pr_url")
            save_job_facts(job, update_fields=fields, legacy_full_save=True)

        parent_job = ContentFactoryJob.objects.filter(job_id=parent_run_id).first() if parent_run_id else None

        # Resolve thread context: scaffold job first, then parent scan job, then callback payload.
        channel_id = (
            (job.slack_channel_id if job else None)
            or (parent_job.slack_channel_id if parent_job else None)
            or data.get('slack_channel_id')
            or ''
        )
        thread_ts = (
            (job.slack_thread_ts if job else None)
            or (parent_job.slack_thread_ts if parent_job else None)
            or (parent_job.slack_root_message_ts if parent_job else None)
            or data.get('slack_thread_ts')
            or data.get('slack_root_message_ts')
            or ''
        )

        def _send(text, blocks=None):
            if channel_id and thread_ts:
                SlackService.send_message(channel_id, text, blocks=blocks, thread_ts=thread_ts)
            elif slack_user_id:
                SlackService.send_dm(slack_user_id, text, blocks=blocks)

        if error:
            logger.error(f"Scaffold failed for {domain}: {error}")
            try:
                _send(
                    f"Note: Could not set up article directories for *{domain}*: {error}\n"
                    f"This won't affect article generation -- directories will be created as needed."
                )
            except Exception as e:
                logger.warning(f"Failed to send scaffold error notification: {e}")
            return Response({
                'status': 'received',
                'message': 'Scaffold error processed',
                'job_id': job_id,
            }, status=status.HTTP_200_OK)

        # Persist scaffold PR/preview metadata. A newly created setup PR is not
        # a usable articles surface until it is merged and a verification scan
        # sees the article system on the default branch.
        normalized_domain = ''
        try:
            normalized_domain = normalize_domain(domain)
            org = Organization.objects.get(domain=normalized_domain)
            config = OrganizationContentConfig.objects.select_for_update().get(organization=org)
            article_system_payload = dict(config.article_system or {})
            pending = dict(article_system_payload.get('pending_article_system_setup') or {})
            if _scaffold_callback_is_superseded(
                pending=pending, data=data, job_id=job_id, parent_run_id=parent_run_id, organization_id=org.pk,
            ):
                return Response({'status': 'ignored_stale_setup', 'job_id': job_id}, status=status.HTTP_200_OK)
            if already_exists:
                existing_system = resolve_article_system(config)
                existing_system.update(
                    {
                        'state': 'existing',
                        'source': existing_system.get('source') or 'scan',
                    }
                )
                next_article_system = carry_reset_markers(
                    article_system_payload, normalize_article_system(existing_system)
                )
                next_article_system.pop('pending_article_system_setup', None)
                config.article_system = next_article_system
            else:
                same_setup = job_id and job_id == (pending.get("setup_run_id") or pending.get("setupRunId"))
                later_status = pending.get("status") in {
                    "preview_ready", "code_review_ready", "fallback_ready", "preview_failed",
                    "setup_pr_create_failed", "pr_created", "merged_verifying",
                }
                if same_setup and not pr_url and later_status:
                    # The detailed setup callback may have arrived first.
                    setup_status = pending["status"]
                else:
                    pending.update({
                        'status': setup_status,
                        'setupStatus': setup_status,
                        'setup_status': setup_status,
                        'setupRunId': job_id,
                        'setup_run_id': job_id,
                        'sourceScanRunId': parent_run_id or pending.get('sourceScanRunId') or pending.get('source_scan_run_id') or '',
                        'source_scan_run_id': parent_run_id or pending.get('source_scan_run_id') or pending.get('sourceScanRunId') or '',
                        'prUrl': pr_url,
                        'pr_url': pr_url,
                        'previewUrl': preview_url,
                        'preview_url': preview_url,
                        'livePreviewUrl': live_preview_url,
                        'live_preview_url': live_preview_url,
                        'buildVerified': bool(build_verified),
                        'build_verified': bool(build_verified),
                        'updatedAt': timezone.now().isoformat(),
                        'updated_at': timezone.now().isoformat(),
                    })
                article_system_payload['pending_article_system_setup'] = pending
                config.article_system = article_system_payload
            if pr_url:
                config.articles_scaffold_pr_url = pr_url
            if preview_url:
                config.articles_scaffold_preview_url = preview_url
            config.save()
            logger.info(f"Updated article setup metadata for {domain} after scaffold callback")
        except (Organization.DoesNotExist, OrganizationContentConfig.DoesNotExist) as e:
            logger.warning(f"Could not update article setup metadata for {domain}: {e}")

        # Check for pending article intent to auto-resume
        pending_resumed = False
        if slack_user_id and already_exists:
            try:
                from integrations.models import UserIntegration
                integration = UserIntegration.objects.filter(slack_user_id=slack_user_id).first()
                if integration and integration.pending_intent:
                    intent = integration.pending_intent
                    if intent.get('type') == 'write_article' and intent.get('article_request'):
                        article_req = intent['article_request']
                        # Only resume if intent is for the same domain
                        intent_domain = normalize_domain(article_req.get('domain', ''))
                        if intent_domain == normalized_domain:
                            # Queue idempotently before clearing the durable intent.
                            # Auto-trigger article generation
                            from integrations.services.article_generation import trigger_article_generation
                            from .website_connections import queue_website_followup
                            queue_website_followup("trigger_article_generation", data=data,
                                arguments={"slack_user_id": slack_user_id, "article_request": article_req})
                            integration.pending_intent = None
                            integration.save(update_fields=['pending_intent'])
                            pending_resumed = True
                            logger.info(f"Auto-resumed pending article intent for {slack_user_id}/{domain}")
            except Exception as e:
                logger.warning(f"Failed to resume pending intent after scaffold: {e}")

        # Send Slack notification
        try:
            import json as _json

            if already_exists:
                details = []
                if pr_url:
                    details.append(f"🔗 *PR:* {pr_url}")
                if preview_url:
                    details.append(f"🔗 *Preview:* {preview_url}")
                detail_block = "\n\n".join(details)
                detail_suffix = f"{detail_block}\n\n" if detail_block else ""
                if pending_resumed:
                    _send(
                        f"📁 Articles directory already exists for *{domain}*.\n\n"
                        f"{detail_suffix}"
                        f"🔄 *Resuming your article request automatically!* You'll get a notification shortly."
                    )
                else:
                    _send(
                        f"📁 Articles directory already exists for *{domain}*.\n\n"
                        f"{detail_suffix}"
                        f"You're all set! To write your first article, say:\n"
                        f"  `@Roo write me an article about [topic]`"
                    )
            elif pr_url:
                preview_line = ""
                if preview_url:
                    preview_line = f"\n\n🔗 *Preview:* {preview_url}"
                build_status = "✅ Build passed" if build_verified else "⏳ Build pending"
                change_line = (
                    f"  • {files_created} total files\n"
                    if files_created
                    else "  • Reused the existing scaffold branch/PR\n"
                )
                text_body = (
                    f"📁 *Articles directory created for {domain}!*\n\n"
                    f"I've set up your content structure with:\n"
                    f"  • {pillar_count} content pillar directories\n"
                    f"  • {component_count} article components\n"
                    f"{change_line}"
                    f"  • {build_status}\n\n"
                    f"*Review the PR:* {pr_url}{preview_line}"
                )
                text_body += "\n\nReview this setup PR in GitHub. Topic research will unlock after it is merged and verified on the default branch."
                _send(
                    text_body,
                    blocks=[
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": text_body,
                            },
                        }
                    ],
                )
            else:
                action = _setup_review_action(job_id)
                if setup_status in {"pr_created", "merged_verifying", "setup_pr_create_failed"}:
                    # The detailed callback has already advanced past this notice.
                    pass
                elif setup_status in {"preview_ready", "code_review_ready", "fallback_ready"}:
                    _send(f"📁 Your articles directory is ready for review for *{domain}*. {action} to review it.")
                else:
                    _send(f"📁 The articles directory is prepared for *{domain}*. {action} to check its review status.")
        except Exception as e:
            logger.warning(f"Failed to send scaffold_complete notification: {e}")

        return Response({
            'status': 'received',
            'message': 'Scaffold complete callback processed',
            'job_id': job_id,
        }, status=status.HTTP_200_OK)

    def _generate_topic_explanation(self, option_data, company_context=None, competitors=None):
        """Generate a user-friendly explanation for why this topic was chosen."""
        volume = option_data.get('volume', 0)
        difficulty = option_data.get('difficulty')
        difficulty_source = option_data.get('difficulty_source') or option_data.get('difficultySource') or 'missing'
        tier = option_data.get('tier', 'tier_4_discard')
        opportunity_index = option_data.get('opportunity_index', 0.0)
        
        parts = []
        
        # Volume assessment
        try:
            volume_val = int(volume)
        except (ValueError, TypeError):
            volume_val = 0
            
        if volume_val >= 2000:
            parts.append(f"High search volume ({volume_val:,}/mo)")
        elif volume_val >= 500:
            parts.append(f"Moderate search volume ({volume_val:,}/mo)")
        else:
            parts.append(f"Niche search volume ({volume_val:,}/mo)")
        
        # Difficulty assessment
        try:
            diff_val = int(difficulty)
        except (ValueError, TypeError):
            diff_val = None

        if difficulty_source not in {'dataforseo_labs', 'dataforseo_bulk'} or diff_val is None:
            parts.append("Difficulty is still being verified.")
        elif diff_val <= 20:
            parts.append("Very approachable; strong content could start getting traction in a few months.")
        elif diff_val <= 40:
            parts.append("Achievable with strong content and a realistic 4-6 month ranking window.")
        elif diff_val <= 60:
            parts.append("Moderate difficulty; likely needs a strong article, internal links, and time, often 6-9+ months.")
        elif diff_val <= 80:
            parts.append("Hard difficulty; usually needs authority, supporting content, and backlinks.")
        else:
            parts.append("Very hard difficulty; treat this as a long-term authority play.")
        
        # Tier-based reasoning
        tier_reasons = {
            'tier_1_blue_ocean': "This is an untapped opportunity where AI overviews haven't saturated the search results.",
            'tier_2_authority': "This topic helps establish your authority in the space.",
            'tier_3_long_tail': "A focused long-tail opportunity that can drive targeted traffic.",
        }
        if tier in tier_reasons:
            parts.append(tier_reasons[tier])
        
        # Company relevance (if context available)
        if company_context and len(str(company_context)) > 10:
            parts.append("This aligns with your company's focus areas.")
        
        # Competitor gap (if competitors listed)
        if competitors and isinstance(competitors, list) and len(competitors) > 0:
            existing_presence = False
            # Check if competitors are targeting this (simplified check based on provided competitor list in option, if any)
            # But here we just mention the competitors context generally if we knew more.
            # Since content factory returns specific competitor data per keyword, we could use that if available.
            # For now, just a generic statement if it's a gap analysis result
            pass
        
        return " ".join(parts)

    def _handle_topic_selection(self, data):
        """Handle topic_selection event from content-factory."""
        from content_factory.run_backend_facts import save_job_facts, update_or_create_job_facts
        from content_factory.models import ContentFactoryJob, ScheduledDiscoveryDispatch
        from organizations.models import Organization
        from integrations.services.article_generation import (
            CONTENT_FACTORY_BILLING_STATUS_DEFERRED,
            SCHEDULED_DAILY_TRIGGER_SOURCE,
        )
        from integrations.services.daily_discovery import (
            get_daily_discovery_schedule_channel_name,
            is_scheduled_daily_job,
            mark_scheduled_dispatch_failed,
            mark_scheduled_dispatch_topic_selection_sent,
        )
        from integrations.services.notification_adapters import (
            normalize_notification_context,
            resolve_automation_run,
            send_topic_selection,
        )
        from integrations.services.slack import SlackService
        from integrations.utils import normalize_domain
        
        job_id = data.get('job_id')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')
        selection = data.get('selection', {})
        
        # Extract options (or wrap single selection if new format not sent)
        options = selection.get('options', [])
        if not options and selection.get('selected_keyword'):
            # Backwards compatibility
            options = [selection.copy()]
            selection['options'] = options
            
        # Limit to top 4 options
        options = options[:4]
        
        # Get or create job tracking record
        job, created = update_or_create_job_facts(
            job_id=job_id,
            defaults={
                'domain': domain,
                'slack_user_id': slack_user_id,
                'status': 'awaiting_confirmation',
                'selected_keyword': selection.get('selected_keyword', ''),
                'selection_reason': selection.get('selection_reason', ''),
                'selection_data': selection,
            }
        )
        requested_by_slack_user_id = self._callback_requested_by_slack_user_id(job=job, data=data)
        if requested_by_slack_user_id:
            request_meta = dict(job.request_meta or {})
            if request_meta.get('requested_by_slack_user_id') != requested_by_slack_user_id:
                request_meta['requested_by_slack_user_id'] = requested_by_slack_user_id
                job.request_meta = request_meta
                save_job_facts(job, update_fields=['request_meta', 'updated_at'])
        job.last_progress_milestone_key = 'awaiting_confirmation'
        job.last_progress_updated_at = timezone.now()
        job.still_working_pinged_at = None
        save_job_facts(job, update_fields=['last_progress_milestone_key', 'last_progress_updated_at', 'still_working_pinged_at', 'updated_at'])
        notification_context = normalize_notification_context(data.get("notification_context"))
        if notification_context:
            request_meta = dict(job.request_meta or {})
            request_meta["notification_context"] = notification_context
            automation_run = resolve_automation_run(notification_context)
            if automation_run:
                request_meta.setdefault("trigger_source", "research_automation")
                request_meta["automation_id"] = str(automation_run.automation_id)
                request_meta["automation_run_id"] = str(automation_run.id)
                if automation_run.request_payload:
                    request_meta.update(
                        {
                            key: value
                            for key, value in automation_run.request_payload.items()
                            if key in {"user_email", "recipient_user_id"}
                        }
                    )
            job.request_meta = request_meta
            save_job_facts(job, update_fields=["request_meta", "updated_at"])
        dispatch = ScheduledDiscoveryDispatch.objects.filter(content_factory_job_id=job_id).first()
        scheduled_daily_job = is_scheduled_daily_job(job) or bool(dispatch)
        if scheduled_daily_job:
            request_meta = dict(job.request_meta or {})
            update_fields = []
            if request_meta.get("trigger_source") != SCHEDULED_DAILY_TRIGGER_SOURCE:
                request_meta["trigger_source"] = SCHEDULED_DAILY_TRIGGER_SOURCE
                update_fields.append("request_meta")
            if not job.billing_status:
                job.billing_status = CONTENT_FACTORY_BILLING_STATUS_DEFERRED
                update_fields.append("billing_status")
            if update_fields:
                job.request_meta = request_meta
                update_fields.append("updated_at")
                save_job_facts(job, update_fields=update_fields)

        logger.info(f"Topic selection recorded for job {job_id}: {len(options)} options found")

        if not options and selection.get('selected_keyword'):
            # Backwards compatibility
            options = [selection.copy()]
            selection['options'] = options

        # Limit to top 4 options
        options = options[:4]

        # Get or create job tracking record
        job, created = update_or_create_job_facts(
            job_id=job_id,
            defaults={
                'domain': domain,
                'slack_user_id': slack_user_id,
                'status': 'awaiting_confirmation',
                'selected_keyword': selection.get('selected_keyword', ''),
                'selection_reason': selection.get('selection_reason', ''),
                'selection_data': selection,
            }
        )
        requested_by_slack_user_id = self._callback_requested_by_slack_user_id(job=job, data=data)
        if requested_by_slack_user_id:
            request_meta = dict(job.request_meta or {})
            if request_meta.get('requested_by_slack_user_id') != requested_by_slack_user_id:
                request_meta['requested_by_slack_user_id'] = requested_by_slack_user_id
                job.request_meta = request_meta
                save_job_facts(job, update_fields=['request_meta', 'updated_at'])
        job.last_progress_milestone_key = 'awaiting_confirmation'
        job.last_progress_updated_at = timezone.now()
        job.still_working_pinged_at = None
        save_job_facts(job, update_fields=['last_progress_milestone_key', 'last_progress_updated_at', 'still_working_pinged_at', 'updated_at'])
        notification_context = normalize_notification_context(data.get("notification_context"))
        if notification_context:
            request_meta = dict(job.request_meta or {})
            request_meta["notification_context"] = notification_context
            automation_run = resolve_automation_run(notification_context)
            if automation_run:
                request_meta.setdefault("trigger_source", "research_automation")
                request_meta["automation_id"] = str(automation_run.automation_id)
                request_meta["automation_run_id"] = str(automation_run.id)
                if automation_run.request_payload:
                    request_meta.update(
                        {
                            key: value
                            for key, value in automation_run.request_payload.items()
                            if key in {"user_email", "recipient_user_id"}
                        }
                    )
            job.request_meta = request_meta
            save_job_facts(job, update_fields=["request_meta", "updated_at"])
        dispatch = ScheduledDiscoveryDispatch.objects.filter(content_factory_job_id=job_id).first()
        scheduled_daily_job = is_scheduled_daily_job(job) or bool(dispatch)
        if scheduled_daily_job:
            request_meta = dict(job.request_meta or {})
            update_fields = []
            if request_meta.get("trigger_source") != SCHEDULED_DAILY_TRIGGER_SOURCE:
                request_meta["trigger_source"] = SCHEDULED_DAILY_TRIGGER_SOURCE
                update_fields.append("request_meta")
            if not job.billing_status:
                job.billing_status = CONTENT_FACTORY_BILLING_STATUS_DEFERRED
                update_fields.append("billing_status")
            if update_fields:
                job.request_meta = request_meta
                update_fields.append("updated_at")
                save_job_facts(job, update_fields=update_fields)

        logger.info(f"Topic selection recorded for job {job_id}: {len(options)} options found")

        if not options and (job.request_meta or {}).get('roo_points_action') == 'content_island_topic_generation':
            from integrations.services.article_generation import maybe_auto_refund_terminal_failure
            maybe_auto_refund_terminal_failure(job, error_code='EMPTY_RESEARCH_RESULT',
                error_message='Research completed without usable topic options.', refundable=True)
            job.status = 'error'
            job.error_message = 'Research completed without usable topic options.'
            save_job_facts(job, update_fields=['status', 'error_message', 'updated_at'])
            if notification_context:
                automation_run = resolve_automation_run(notification_context)
                if automation_run and normalize_domain(automation_run.automation.organization.domain) == normalize_domain(domain):
                    automation_run.status = 'failed'
                    automation_run.last_error = job.error_message
                    automation_run.save(update_fields=['status', 'last_error', 'updated_at'])
            return Response({'status': 'received', 'job_id': job_id, 'awaiting_confirmation': False,
                             'error_code': 'EMPTY_RESEARCH_RESULT'}, status=200)

        if notification_context and options:
            upsert_live_progress_card(
                job,
                data=data,
                summary_text="Research complete. Choose one of the topic options below to continue.",
            )
            send_topic_selection(data)
        elif slack_user_id and options:
            # Fetch organization context for explanations
            company_context = None
            competitors = []
            org = None
            try:
                # Simple normalization (should ideally match what other views do)
                normalized_domain = domain.lower().strip()
                if normalized_domain.startswith('https://'): normalized_domain = normalized_domain[8:]
                if normalized_domain.startswith('http://'): normalized_domain = normalized_domain[7:]
                if normalized_domain.startswith('www.'): normalized_domain = normalized_domain[4:]
                if '/' in normalized_domain: normalized_domain = normalized_domain.split('/')[0]
                
                org = Organization.objects.filter(domain__icontains=normalized_domain).first()
                if org:
                    config = getattr(org, 'content_config', None)
                    if config:
                        company_context = config.company_context
                    competitors = org.competitors or []
            except Exception as e:
                logger.warning(f"Could not fetch org context for explanations: {e}")

            blocks = [
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": "📊 Article Topics Selected",
                        "emoji": True
                    }
                },
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"I've researched content opportunities for *{domain}* and found {len(options)} great topics. Choose one to write:"
                    }
                }
            ]
            
            # Action buttons accumulator
            action_elements = []
            
            for idx, option in enumerate(options):
                keyword = option.get('keyword', option.get('selected_keyword', 'Unknown Topic'))
                display_title = option.get('suggested_title') or keyword
                volume = option.get('volume', 'N/A')
                difficulty = option.get('difficulty', 'N/A')
                score = option.get('opportunity_index', 'N/A')
                
                # Format score
                try:
                    score_val = float(score)
                    score_str = f"{score_val:.1f}"
                except (ValueError, TypeError):
                    score_str = str(score)

                # Use provided explanation or generate one
                explanation = option.get('explanation')
                if not explanation:
                    explanation = self._generate_topic_explanation(option, company_context, competitors)
                
                # Add section for this option
                blocks.append({
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"*{idx + 1}. {display_title}*\n"
                                f"`{keyword}`\n"
                                f"📈 {volume}/mo • 🎯 Difficulty: {difficulty}/100 • Score: {score_str}\n"
                                f"_{explanation}_"
                    }
                })
                
                # Create button for this option
                action_elements.append({
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": f"Op {idx + 1}: {keyword[:15]}..." if len(keyword) > 18 else f"Op {idx + 1}: {keyword}",
                        "emoji": True
                    },
                    "value": f"confirm_topic:{job_id}:{idx}",  # Include index in value
                    "action_id": f"confirm_topic_btn_{idx}"
                })

            # Add buttons row
            # Split into chunks of 5 if cleaner, but Slack allows 5 buttons per action block.
            # We add cancel at the end.
            
            # Add Cancel button
            action_elements.append({
                "type": "button",
                "text": {
                    "type": "plain_text",
                    "text": "❌ Cancel",
                    "emoji": True
                },
                "style": "danger",
                "value": f"cancel_topic:{job_id}",
                "action_id": "cancel_topic_btn"
            })
            
            # Add action block
            blocks.append({
                "type": "actions",
                "elements": action_elements
            })

            if scheduled_daily_job:
                owner_slack_user_id = str(
                    getattr(getattr(org, 'content_config', None), 'connected_slack_user_id', '') or slack_user_id
                ).strip()
                if owner_slack_user_id:
                    blocks.insert(
                        1,
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": f"<@{owner_slack_user_id}> your scheduled research for *{domain}* is ready.",
                            },
                        },
                    )

                channel_name = get_daily_discovery_schedule_channel_name()
                channel_id = SlackService.get_channel_id_by_name(channel_name)
                if not channel_id:
                    error_message = (
                        f"Scheduled discovery could not post to Slack because #{channel_name} could not be resolved."
                    )
                    mark_scheduled_dispatch_failed(job_id=job_id, error_message=error_message)
                    job.status = 'error'
                    job.error_message = error_message
                    save_job_facts(job, update_fields=['status', 'error_message', 'updated_at'])
                    return Response(
                        {
                            'status': 'processed_with_error',
                            'message': error_message,
                            'job_id': job_id,
                        },
                        status=status.HTTP_200_OK,
                    )

                sent, message_ts = SlackService.send_message(
                    channel_id,
                    f"Scheduled topic selection ready for {domain}",
                    blocks=blocks,
                )
                if not sent or not message_ts:
                    error_message = (
                        f"Scheduled discovery could not post the topic selection card into #{channel_name}."
                    )
                    mark_scheduled_dispatch_failed(job_id=job_id, error_message=error_message)
                    job.status = 'error'
                    job.error_message = error_message
                    save_job_facts(job, update_fields=['status', 'error_message', 'updated_at'])
                    return Response(
                        {
                            'status': 'processed_with_error',
                            'message': error_message,
                            'job_id': job_id,
                        },
                        status=status.HTTP_200_OK,
                    )

                job.slack_channel_id = channel_id
                job.slack_root_message_ts = message_ts
                job.slack_thread_ts = message_ts
                save_job_facts(job,
                    update_fields=[
                        'slack_channel_id',
                        'slack_root_message_ts',
                        'slack_thread_ts',
                        'updated_at',
                    ]
                )
                mark_scheduled_dispatch_topic_selection_sent(
                    job_id=job_id,
                    slack_channel_id=channel_id,
                    slack_message_ts=message_ts,
                    slack_thread_ts=message_ts,
                )
            else:
                channel_id, _root_message_ts, thread_ts = self._resolve_job_thread_context(job=job, data=data)
                mark_scheduled_dispatch_topic_selection_sent(
                    job_id=job_id,
                    slack_channel_id=channel_id,
                    slack_thread_ts=thread_ts,
                )
                upsert_live_progress_card(
                    job,
                    data=data,
                    summary_text="Research complete. Choose one of the topic options below to continue.",
                )
                self._send_job_message(
                    job=job,
                    data=data,
                    slack_user_id=slack_user_id,
                    text="Topic selection ready for review",
                    blocks=blocks,
                )
        
        return Response({
            'status': 'received',
            'message': 'Topic selection callback processed',
            'job_id': job_id,
            'awaiting_confirmation': True,
        }, status=status.HTTP_200_OK)

    def _handle_article_complete(self, data):
        """Handle article_complete event from content-factory."""
        from content_factory.run_backend_facts import update_or_create_job_facts
        from content_factory.models import ContentFactoryJob
        from integrations.services.notification_adapters import (
            normalize_notification_context,
            send_content_ready,
        )
        from integrations.services.slack import SlackService

        job_id = data.get('job_id')
        article_url = data.get('article_url')
        pr_url = data.get('pr_url')
        article_title = data.get('article_title', '')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')

        # Update or create job record
        job, created = update_or_create_job_facts(
            job_id=job_id,
            defaults={
                'domain': domain,
                'slack_user_id': slack_user_id,
                'status': 'completed',
                'article_url': article_url,
                'pr_url': pr_url,
            }
        )

        # Resolve thread context: job first, then callback payload
        channel_id = (job.slack_channel_id if job else None) or data.get('slack_channel_id') or ''
        thread_ts = (job.slack_thread_ts if job else None) or data.get('slack_thread_ts') or ''

        logger.info(f"Article complete for job {job_id}: pr_url={pr_url}, title={article_title}")

        upsert_live_progress_card(
            job,
            data=data,
            summary_text="Article published and ready for review.",
        )

        if normalize_notification_context(data.get("notification_context")):
            send_content_ready(data)
        elif slack_user_id:
            title_line = f"*{article_title}*\n\n" if article_title else ""
            blocks = [
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": (
                            f"✅ *Article Published!* for {domain}\n\n"
                            f"{title_line}"
                            f"The article has been generated and a Pull Request is ready.\n\n"
                            f"📄 *<{article_url}|View Article>*\n"
                            f"🔗 *<{pr_url}|View Pull Request>*"
                        )
                    }
                }
            ]
            fallback_text = f"Article generation complete for {domain}!"
            try:
                self._send_job_message(
                    job=job,
                    data=data,
                    slack_user_id=slack_user_id,
                    text=fallback_text,
                    blocks=blocks,
                )
            except Exception as e:
                logger.warning(f"Failed to send article_complete notification to {slack_user_id}: {e}")

        return Response({
            'status': 'received',
            'message': 'Article complete callback processed',
            'job_id': job_id,
        }, status=status.HTTP_200_OK)

    def _handle_research_empty(self, data):
        """A scheduled research night that found nothing new (B23).

        Content Factory completed the run empty. The paid slot gets its points
        back, the automation run completes, and no failure or alert is raised.
        Only a run the backend scheduled can arrive here; a founder-started run
        still fails as their ask.
        """
        from content_factory.run_backend_facts import save_job_facts
        from content_factory.models import ContentFactoryJob
        from integrations.services.article_generation import maybe_auto_refund_terminal_failure
        from integrations.services.notification_adapters import (
            research_empty_applies, resolve_automation_run, send_research_empty)
        from integrations.utils import normalize_domain

        job_id = str(data.get('job_id') or data.get('run_id') or '')
        run = resolve_automation_run(data.get('notification_context'))
        # Check before refunding: a late empty callback for a night that already
        # delivered topics, or for another job, must not credit anything back.
        if (not research_empty_applies(run, data)
                or normalize_domain(run.automation.organization.domain) != normalize_domain(data.get('domain') or '')):
            return Response({'status': 'ignored', 'reason': 'no_scheduled_automation_run', 'job_id': job_id})
        job = ContentFactoryJob.objects.filter(job_id=job_id).first() if job_id else None
        refunded, refund_points = False, 0
        if job is not None:
            refunded, refund_points = maybe_auto_refund_terminal_failure(
                job, error_code='NO_OPPORTUNITIES',
                error_message='Research found nothing new.', refundable=True)
            job.status = 'completed'
            job.error_message = ''
            save_job_facts(job, update_fields=['status', 'error_message', 'updated_at'])
        deliveries = send_research_empty(data)
        logger.info('research_empty job=%s automation_run=%s reason=%s refunded=%s',
                    job_id, run.id, data.get('empty_reason'), refunded)
        return Response({'status': 'received', 'job_id': job_id, 'outcome': 'empty',
                         'refunded_points': refund_points if refunded else 0,
                         'notified': bool(deliveries)}, status=status.HTTP_200_OK)

    def _handle_error(self, data):
        """Handle error event from content-factory."""
        from content_factory.run_backend_facts import update_or_create_job_facts
        from content_factory.models import ContentFactoryJob
        from integrations.services.notification_adapters import (
            normalize_notification_context,
            send_error,
        )
        from integrations.services.slack import SlackService

        job_id = data.get('job_id')
        error_message = data.get('error_message', 'Unknown error')
        domain = data.get('domain', '')
        slack_user_id = data.get('slack_user_id', '')

        # Update or create job record
        job, created = update_or_create_job_facts(
            job_id=job_id,
            defaults={
                'domain': domain,
                'slack_user_id': slack_user_id,
                'status': 'error',
                'error_message': error_message,
            }
        )

        logger.error(f"Error callback for job {job_id}: {error_message}")

        # Notify user via the routed channel, falling back to Slack for legacy jobs.
        if normalize_notification_context(data.get("notification_context")):
            send_error(data)
        elif slack_user_id:
            try:
                blocks = [
                    {
                        "type": "header",
                        "text": {
                            "type": "plain_text",
                            "text": "❌ Content Pipeline Failed",
                            "emoji": True
                        }
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f"The article generation pipeline encountered an error for *{domain}*.\n\n*Error:* {error_message}"
                        }
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": "You can try again by requesting a new article."
                        }
                    }
                ]
                refund_points = int(getattr(job, "billing_amount", 0) or 0)
                if refund_points > 0:
                    blocks.append(
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": (
                                    f"If this run failed and you want your {refund_points} Roo points back, "
                                    "message Dr Sam on Slack."
                                )
                            },
                        }
                    )
                self._send_job_message(
                    job=job,
                    data=data,
                    slack_user_id=slack_user_id,
                    text=f"Content pipeline error for {domain}",
                    blocks=blocks,
                )
                logger.info(f"Sent error notification to {slack_user_id} for job {job_id}")
            except Exception as e:
                logger.warning(f"Failed to send error notification to {slack_user_id}: {e}")

        return Response({
            'status': 'received',
            'message': 'Error callback processed',
            'job_id': job_id,
        }, status=status.HTTP_200_OK)


# =============================================================================
# SEO Research API Views
# =============================================================================

from content_factory.models import (
    ResearchedKeyword, KeywordVelocity, AISaturation, PAQuestion,
    SemanticCluster, ClusterMembership, WrittenArticle,
    KeywordStatus, TopicFeedback,
    ContentIsland, ContentIslandKeyword, ContentIslandOrigin,
    ContentIslandRefreshDispatch, ContentIslandRefreshDispatchStatus,
    ContentIslandSnapshot, ContentIslandStatus,
)
from content_factory.content_islands import (
    ISLAND_NAME_MAX_LENGTH,
    ISLAND_PILLAR_KEYWORD_MAX_LENGTH,
    normalize_color_key,
    normalize_icon_key,
    rebuild_island_edges,
    rebuild_island_regions,
    seed_islands_from_bootstrap_pillars,
    unique_island_slug,
)
from content_factory.serializers import (
    ResearchedKeywordListSerializer, ResearchedKeywordDetailSerializer,
    KeywordBulkUpsertSerializer, SemanticClusterSerializer,
    ClusterBulkUpsertSerializer, WrittenArticleSerializer,
    WrittenArticleCreateSerializer,
    KeywordStatusUpdateSerializer,
    ResearchFeedbackSerializer, TopicFeedbackRequestSerializer,
    ContentIslandSerializer,
)
from content_factory.topic_feedback import (
    list_topic_feedback,
    record_topic_feedback,
    restore_topic_feedback,
    serialize_topic_feedback,
)


class SEOKeywordListView(APIView):
    """
    GET /api/seo/keywords/?domain=example.com&status=pending&tier=tier_1_blue_ocean

    List keywords with filtering and sorting.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        domain = request.query_params.get('domain')
        if not domain:
            return Response(
                {'error': 'domain query parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': 'Organization not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        qs = ResearchedKeyword.objects.filter(
            organization=org
        ).prefetch_related(
            'velocity_snapshots', 'ai_saturation_snapshots', 'paa_questions'
        )

        # Apply filters
        status_filter = request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)

        tier_filter = request.query_params.get('tier')
        if tier_filter:
            qs = qs.filter(tier=tier_filter)

        source_filter = request.query_params.get('source')
        if source_filter:
            qs = qs.filter(source=source_filter)

        # Sorting
        sort_by = request.query_params.get('sort', '-opportunity_index')
        qs = qs.order_by(sort_by)

        # Limit
        limit = request.query_params.get('limit', 100)
        try:
            limit = int(limit)
        except ValueError:
            limit = 100

        offset = request.query_params.get('offset', 0)
        try:
            offset = int(offset)
        except ValueError:
            offset = 0

        qs = qs[offset:offset + limit]

        serializer = ResearchedKeywordListSerializer(qs, many=True)
        return Response({
            'domain': domain,
            'count': len(serializer.data),
            'keywords': serializer.data
        }, status=status.HTTP_200_OK)


class SEOKeywordDetailView(APIView):
    """
    GET /api/seo/keywords/<uuid>/

    Get detailed keyword data including velocity/saturation history.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request, pk):
        try:
            keyword = ResearchedKeyword.objects.prefetch_related(
                'velocity_snapshots', 'ai_saturation_snapshots',
                'paa_questions', 'cluster_memberships__cluster'
            ).get(pk=pk)
        except ResearchedKeyword.DoesNotExist:
            return Response(
                {'error': 'Keyword not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = ResearchedKeywordDetailSerializer(keyword)
        return Response(serializer.data, status=status.HTTP_200_OK)


def _ai_search_keyword_defaults(kw_data):
    """
    Build the AI-search update fields for one bulk-upsert keyword entry.

    Only keys actually present in the payload are returned, so a run that did
    not measure AI search volume leaves the stored columns untouched.
    """
    defaults = {}

    ai_search_volume = _request_value(kw_data, 'ai_search_volume', 'aiSearchVolume')
    if ai_search_volume is not None:
        try:
            defaults['ai_search_volume'] = int(ai_search_volume)
        except (TypeError, ValueError):
            pass

    ai_monthly_searches = _request_value(kw_data, 'ai_monthly_searches', 'aiMonthlySearches')
    if isinstance(ai_monthly_searches, list):
        defaults['ai_monthly_searches'] = ai_monthly_searches

    aeo_score = _request_value(kw_data, 'aeo_score', 'aeoScore')
    if aeo_score is not None:
        try:
            defaults['aeo_score'] = float(aeo_score)
        except (TypeError, ValueError):
            pass

    query_type = _request_value(kw_data, 'query_type', 'queryType')
    if query_type is not None:
        defaults['query_type'] = str(query_type).strip()[:32]

    return defaults


def _retired_research_result(organization, run_id):
    from .research_workspace import accepts_research_write, research_config
    Organization.objects.select_for_update().get(pk=organization.pk)
    return not accepts_research_write(research_config(organization), run_id)


def _research_result_retired():
    return Response({"detail": "This result belongs to a previous research workspace.", "retryable": False}, status=409)


class SEOKeywordBulkUpsertView(APIView):
    """
    POST /api/seo/keywords/bulk/

    Bulk upsert keywords from content-factory research results.
    This is the main endpoint called by content-factory after research.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        serializer = KeywordBulkUpsertSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        domain = serializer.validated_data['domain']
        keywords_data = serializer.validated_data['keywords']

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': f'Organization not found for domain: {domain}'},
                status=status.HTTP_404_NOT_FOUND
            )

        created_count = 0
        updated_count = 0

        with transaction.atomic():
            if _retired_research_result(org, serializer.validated_data.get("session_id")):
                return _research_result_retired()
            for kw_data in keywords_data:
                keyword_text = kw_data.get('keyword', '').strip()
                if not keyword_text:
                    continue

                keyword_normalized = keyword_text.lower().strip()
                related_keywords = kw_data.get('related_keywords') or kw_data.get('relatedKeywords') or []

                defaults = {
                    'keyword': keyword_text,
                    'volume': kw_data.get('volume', 0),
                    'intent': kw_data.get('intent', 'informational'),
                    'tier': kw_data.get('tier', 'tier_4_discard'),
                    'opportunity_index': kw_data.get('opportunity_index', 0.0),
                    'source': kw_data.get('source', 'seed'),
                    'source_detail': kw_data.get('source_detail'),
                    'competitor_urls': kw_data.get('competitor_urls', []),
                    'related_keywords': related_keywords if isinstance(related_keywords, list) else [],
                    'cluster_fingerprint': kw_data.get('cluster_fingerprint', ''),
                }
                # AI-search research is only computed behind the cf GEO flags and
                # only for the top candidates of a run, so an absent key means
                # "not measured this time" and must never clobber a stored value.
                defaults.update(_ai_search_keyword_defaults(kw_data))
                # Absent/unavailable provider measurements must not overwrite
                # previously verified difficulty or dated search history.
                defaults.update(keyword_measurement_defaults(kw_data))
                create_defaults = {
                    'difficulty_source': 'missing' if 'difficulty_source' in kw_data or 'difficultySource' in kw_data else 'legacy_default',
                    **defaults,
                }

                keyword_obj, created = ResearchedKeyword.objects.update_or_create(
                    organization=org,
                    keyword_normalized=keyword_normalized,
                    defaults=defaults,
                    create_defaults=create_defaults,
                )

                if created:
                    created_count += 1
                else:
                    updated_count += 1

                # Create velocity snapshot if provided
                velocity = velocity_snapshot_defaults(kw_data)
                if velocity:
                    KeywordVelocity.objects.create(
                        keyword=keyword_obj,
                        **velocity,
                    )

                # Create AI saturation snapshot if provided
                ai_sat = kw_data.get('ai_saturation')
                if ai_sat:
                    AISaturation.objects.create(
                        keyword=keyword_obj,
                        domain=domain,
                        ai_overview_present=ai_sat.get('ai_overview_present', False),
                        ai_overview_quality=ai_sat.get('ai_overview_quality', 'none'),
                        featured_snippet_present=ai_sat.get('featured_snippet_present', False),
                        video_carousel_present=ai_sat.get('video_carousel_present', False),
                        knowledge_panel_present=ai_sat.get('knowledge_panel_present', False),
                        saturation_score=ai_sat.get('saturation_score', 0.0),
                        hostility_score=ai_sat.get('hostility_score', 0.0),
                        hostility_recommendation=ai_sat.get('hostility_recommendation', 'high_priority'),
                        serp_features=ai_sat.get('serp_features', []),
                    )

                # Create PAA questions if provided
                paa_questions = kw_data.get('paa_questions', [])
                for i, paa in enumerate(paa_questions):
                    question_text = paa.get('question', '').strip()
                    if not question_text:
                        continue
                    PAQuestion.objects.get_or_create(
                        keyword=keyword_obj,
                        question_normalized=question_text.lower().strip()[:500],
                        defaults={
                            'question': question_text,
                            'domain': domain,
                            'answer_snippet': paa.get('answer_snippet', ''),
                            'source_url': paa.get('source_url'),
                            'depth': paa.get('depth', 1),
                            'has_ai_overview': paa.get('has_ai_overview', False),
                            'order': i,
                        }
                    )

        return Response({
            'created': created_count,
            'updated': updated_count,
            'total': len(keywords_data)
        }, status=status.HTTP_200_OK)


class SEOKeywordStatusUpdateView(APIView):
    """
    PATCH /api/seo/keywords/<uuid>/status/

    Update keyword status (pending -> approved -> written, etc.)
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def patch(self, request, pk):
        try:
            keyword = ResearchedKeyword.objects.get(pk=pk)
        except ResearchedKeyword.DoesNotExist:
            return Response(
                {'error': 'Keyword not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = KeywordStatusUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        new_status = serializer.validated_data['status']
        written_article_id = serializer.validated_data.get('written_article_id')

        keyword.status = new_status
        keyword.status_changed_at = timezone.now()

        if written_article_id:
            try:
                article = WrittenArticle.objects.get(pk=written_article_id)
                keyword.written_article = article
            except WrittenArticle.DoesNotExist:
                pass

        keyword.save()

        return Response({
            'id': str(keyword.id),
            'status': keyword.status,
            'updated_at': keyword.status_changed_at
        }, status=status.HTTP_200_OK)


class SEOKeywordResearchFeedbackView(APIView):
    """
    POST /api/seo/keywords/research-feedback/

    Persist research exposure, selection, and temporary rejections without
    changing the keyword lifecycle status.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        serializer = ResearchFeedbackSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        domain = serializer.validated_data['domain']
        shown_keywords = serializer.validated_data.get('shown_keywords', [])
        selected_keyword = serializer.validated_data.get('selected_keyword')
        rejected_keywords = serializer.validated_data.get('rejected_keywords', [])

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': f'Organization not found for domain: {domain}'},
                status=status.HTTP_404_NOT_FOUND
            )

        cooldown_days = int(os.environ.get("RESEARCH_TOPIC_COOLDOWN_DAYS", "7"))
        now = timezone.now()
        shown_count = 0
        selected_count = 0
        rejected_count = 0

        with transaction.atomic():
            if _retired_research_result(org, serializer.validated_data.get("session_id")):
                return _research_result_retired()
            for keyword_text in shown_keywords:
                keyword = ResearchedKeyword.objects.filter(
                    organization=org,
                    keyword_normalized=keyword_text.lower().strip()
                ).first()
                if not keyword:
                    continue
                keyword.times_shown += 1
                keyword.last_shown_at = now
                keyword.save(update_fields=['times_shown', 'last_shown_at'])
                shown_count += 1

            if selected_keyword:
                keyword = ResearchedKeyword.objects.filter(
                    organization=org,
                    keyword_normalized=selected_keyword.lower().strip()
                ).first()
                if keyword:
                    keyword.times_selected += 1
                    keyword.last_selected_at = now
                    keyword.save(update_fields=['times_selected', 'last_selected_at'])
                    selected_count = 1

            for keyword_text in rejected_keywords:
                keyword = ResearchedKeyword.objects.filter(
                    organization=org,
                    keyword_normalized=keyword_text.lower().strip()
                ).first()
                if not keyword:
                    continue
                keyword.times_rejected += 1
                keyword.last_rejected_at = now
                keyword.cooldown_until = now + timezone.timedelta(days=cooldown_days)
                keyword.save(update_fields=['times_rejected', 'last_rejected_at', 'cooldown_until'])
                rejected_count += 1

        if selected_keyword:
            from integrations.services.daily_research_policy import record_engagement
            record_engagement(org, resume=True)
        return Response({
            'shown_updated': shown_count,
            'selected_updated': selected_count,
            'rejected_updated': rejected_count,
            'cooldown_days': cooldown_days,
        }, status=status.HTTP_200_OK)


class SEOTopicFeedbackView(APIView):
    """
    GET/POST /api/seo/topic-feedback/

    Persist explicit startup/domain-scoped topic feedback independently from
    researched keyword lifecycle status.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        domain = str(request.query_params.get('domain') or '').strip()
        if not domain:
            return Response({'error': 'domain query parameter is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response({'error': f'Organization not found for domain: {domain}'}, status=status.HTTP_404_NOT_FOUND)

        feedback_type = str(request.query_params.get('feedback_type') or 'declined').strip() or 'declined'
        include_restored = str(request.query_params.get('include_restored') or '').lower() in {'1', 'true', 'yes'}
        try:
            limit = max(1, min(int(request.query_params.get('limit', 100)), 500))
        except (TypeError, ValueError):
            limit = 100
        try:
            offset = max(0, int(request.query_params.get('offset', 0)))
        except (TypeError, ValueError):
            offset = 0

        feedback = list_topic_feedback(
            org,
            feedback_type=feedback_type,
            include_restored=include_restored,
            limit=limit,
            offset=offset,
        )
        return Response(
            {
                'domain': domain,
                'count': len(feedback),
                'feedback': [serialize_topic_feedback(item) for item in feedback],
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        serializer = TopicFeedbackRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        domain = str(serializer.validated_data.get('domain') or '').strip()
        if not domain:
            return Response({'error': 'domain is required'}, status=status.HTTP_400_BAD_REQUEST)

        keyword = str(serializer.validated_data['keyword'] or '').strip()
        if not keyword:
            return Response({'error': 'keyword is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response({'error': f'Organization not found for domain: {domain}'}, status=status.HTTP_404_NOT_FOUND)

        with transaction.atomic():
            if _retired_research_result(org, serializer.validated_data.get("session_id")):
                return _research_result_retired()
            feedback, created = record_topic_feedback(
                org,
                keyword=keyword,
                feedback_type=serializer.validated_data.get('feedback_type') or 'declined',
                reason_code=serializer.validated_data.get('reason_code') or 'not_appropriate',
                reason_text=serializer.validated_data.get('reason_text'),
                decline_scope=serializer.validated_data.get('decline_scope') or 'similar',
                source=serializer.validated_data.get('source') or 'homepage_topic_card',
                session_id=serializer.validated_data.get('session_id'),
            )
        return Response(
            {**serialize_topic_feedback(feedback), 'created': created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class SEOTopicFeedbackRestoreView(APIView):
    """POST /api/seo/topic-feedback/<uuid>/restore/"""
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request, pk):
        try:
            feedback = TopicFeedback.objects.select_related('organization').get(pk=pk)
        except TopicFeedback.DoesNotExist:
            return Response({'error': 'Topic feedback not found'}, status=status.HTTP_404_NOT_FOUND)

        restored = restore_topic_feedback(feedback)
        return Response({**serialize_topic_feedback(restored), 'restored': True}, status=status.HTTP_200_OK)


class SEOClusterListView(APIView):
    """
    GET /api/seo/clusters/?domain=example.com

    List semantic clusters for an organization.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        domain = request.query_params.get('domain')
        if not domain:
            return Response(
                {'error': 'domain query parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': 'Organization not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        clusters = SemanticCluster.objects.filter(
            organization=org
        ).prefetch_related('member_keywords__keyword')

        serializer = SemanticClusterSerializer(clusters, many=True)
        return Response({
            'domain': domain,
            'count': len(serializer.data),
            'clusters': serializer.data
        }, status=status.HTTP_200_OK)


class SEOClusterBulkUpsertView(APIView):
    """
    POST /api/seo/clusters/bulk/

    Bulk create/update clusters from content-factory topic map.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        serializer = ClusterBulkUpsertSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        domain = serializer.validated_data['domain']
        clusters_data = serializer.validated_data['clusters']

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': f'Organization not found for domain: {domain}'},
                status=status.HTTP_404_NOT_FOUND
            )

        created_count = 0
        updated_count = 0

        with transaction.atomic():
            if _retired_research_result(org, serializer.validated_data.get("session_id")):
                return _research_result_retired()
            for cluster_data in clusters_data:
                cluster_id = cluster_data.get('cluster_id')
                pillar_keyword = cluster_data.get('pillar_keyword', '')
                member_keywords = cluster_data.get('keywords', [])

                if cluster_id is None:
                    continue

                defaults = {
                    'pillar_keyword': pillar_keyword,
                    'average_similarity': cluster_data.get('average_similarity', 0.0),
                    'total_volume': cluster_data.get('total_volume', 0),
                    'avg_difficulty': cluster_data.get('avg_difficulty', 0.0),
                    'avg_velocity': cluster_data.get('avg_velocity', 0.0),
                    'topic_tier': cluster_data.get('topic_tier', 'tier_4_discard'),
                }

                cluster_obj, created = SemanticCluster.objects.update_or_create(
                    organization=org,
                    cluster_id=cluster_id,
                    defaults=defaults
                )

                if created:
                    created_count += 1
                else:
                    updated_count += 1

                # Link member keywords to cluster
                for kw_text in member_keywords:
                    keyword_normalized = kw_text.lower().strip()
                    try:
                        keyword_obj = ResearchedKeyword.objects.get(
                            organization=org,
                            keyword_normalized=keyword_normalized
                        )
                        ClusterMembership.objects.update_or_create(
                            keyword=keyword_obj,
                            cluster=cluster_obj,
                            defaults={
                                'is_pillar': keyword_normalized == pillar_keyword.lower().strip(),
                            }
                        )
                    except ResearchedKeyword.DoesNotExist:
                        # Keyword not found, skip membership creation
                        pass

        return Response({
            'created': created_count,
            'updated': updated_count,
            'total': len(clusters_data)
        }, status=status.HTTP_200_OK)


def _island_captured_on(value):
    if isinstance(value, calendar_date) and not isinstance(value, datetime):
        return value
    parsed = parse_date(str(value or "").strip()) if value else None
    return parsed or timezone.localdate()


def _island_int(value, default=0):
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _island_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


_ISLAND_METRIC_FIELDS = (
    ('keyword_count', ('keyword_count', 'keywordCount'), _island_int),
    ('total_volume', ('total_volume', 'totalVolume'), _island_int),
    ('avg_difficulty', ('avg_difficulty', 'avgDifficulty'), _island_float),
    ('opportunity_score', ('opportunity_score', 'opportunityScore'), _island_float),
    ('ai_search_volume', ('ai_search_volume', 'aiSearchVolume'), _island_int),
)


def _island_metrics_from_entry(entry, *, fallback):
    """
    Read one island's metrics, accepting them nested under ``metrics`` or flat.

    An absent metric keeps its ``fallback`` value: an entry that only re-affirms
    a match must never zero out what the last full refresh measured.
    """
    metrics = _request_value(entry, 'metrics', default=None)
    if not isinstance(metrics, dict):
        metrics = {}

    def _pick(*keys):
        value = _request_value(metrics, *keys, default=None)
        if value is None:
            value = _request_value(entry, *keys, default=None)
        return value

    resolved = {}
    for field, keys, caster in _ISLAND_METRIC_FIELDS:
        raw = _pick(*keys)
        resolved[field] = fallback[field] if raw is None else caster(raw, default=fallback[field])
    return resolved


def _island_centroid_from_entry(entry):
    centroid = _request_value(entry, 'centroid_embedding', 'centroidEmbedding', default=None)
    if isinstance(centroid, list):
        return [value for value in centroid if isinstance(value, (int, float))]
    return []


def _replace_island_members(island, organization, members_payload):
    """
    Replace the island's membership set from the payload.

    Keywords the sync has not landed yet are counted and skipped - mlai_client's
    keyword upsert is soft, so rows are never guaranteed.
    """
    requested = {}
    for member in members_payload:
        if isinstance(member, dict):
            raw_keyword = _request_value(
                member, 'keyword_normalized', 'keywordNormalized', 'keyword', default=''
            )
            similarity = _island_float(
                _request_value(member, 'similarity_score', 'similarityScore', default=0.0)
            )
            is_centroid = bool(_request_value(member, 'is_centroid', 'isCentroid', default=False))
        else:
            raw_keyword = member
            similarity = 0.0
            is_centroid = False
        keyword_normalized = str(raw_keyword or '').lower().strip()
        if not keyword_normalized:
            continue
        requested[keyword_normalized] = {
            'similarity_score': similarity,
            'is_centroid': is_centroid,
        }

    resolved = {
        keyword.keyword_normalized: keyword
        for keyword in ResearchedKeyword.objects.filter(
            organization=organization,
            keyword_normalized__in=list(requested.keys()),
        )
    }
    skipped = len(requested) - len(resolved)

    ContentIslandKeyword.objects.filter(island=island).exclude(
        keyword_id__in=[keyword.id for keyword in resolved.values()]
    ).delete()
    for keyword_normalized, keyword in resolved.items():
        ContentIslandKeyword.objects.update_or_create(
            island=island,
            keyword=keyword,
            defaults=requested[keyword_normalized],
        )
    return len(resolved), skipped


def _island_articles_written(island):
    return (
        ResearchedKeyword.objects.filter(
            island_memberships__island=island,
            written_article__isnull=False,
        )
        .values('written_article_id')
        .distinct()
        .count()
    )


def _promote_eligible_islands(organization, now):
    """Promote emerging islands by opportunity rank while visible slots remain."""
    min_keywords = int(getattr(settings, 'CONTENT_ISLANDS_PROMOTION_MIN_KEYWORDS', 5) or 0)
    min_volume = int(getattr(settings, 'CONTENT_ISLANDS_PROMOTION_MIN_VOLUME', 200) or 0)
    max_visible = int(getattr(settings, 'CONTENT_ISLANDS_MAX_VISIBLE', 12) or 0)

    visible_count = ContentIsland.objects.filter(
        organization=organization, status=ContentIslandStatus.VISIBLE
    ).count()
    promoted = []
    candidates = ContentIsland.objects.filter(
        organization=organization,
        status=ContentIslandStatus.EMERGING,
        keyword_count__gte=min_keywords,
        total_volume__gte=min_volume,
    ).order_by('-opportunity_score', 'slug')
    for island in candidates:
        if max_visible and visible_count >= max_visible:
            break
        island.status = ContentIslandStatus.VISIBLE
        island.promoted_at = now
        island.save(update_fields=['status', 'promoted_at', 'updated_at'])
        promoted.append(island.slug)
        visible_count += 1
    return promoted


class SEOContentIslandListView(APIView):
    """
    GET /api/seo/islands/?domain=example.com[&seed=1]

    Non-archived islands for an organization, centroids included so
    content-factory can re-match its clusters run after run. ``seed=1`` creates
    the org's first islands from the pillar list the dashboard already serves.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        domain = str(request.query_params.get('domain') or '').strip()
        if not domain:
            return Response(
                {'error': 'domain query parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': 'Organization not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        seeded = False
        if _bool_from_wire(request.query_params.get('seed')):
            with transaction.atomic():
                if not ContentIsland.objects.filter(organization=org).exists():
                    seeded = bool(seed_islands_from_bootstrap_pillars(org))

        islands = ContentIsland.objects.filter(organization=org).exclude(
            status=ContentIslandStatus.ARCHIVED
        )
        serializer = ContentIslandSerializer(islands, many=True)
        from .island_selection import dynamic_scopes
        return Response({
            'dynamic_scopes': dynamic_scopes(org),
            'domain': domain,
            'count': len(serializer.data),
            'islands': serializer.data,
            'seeded': seeded,
        }, status=status.HTTP_200_OK)


class SEOContentIslandBulkSyncView(APIView):
    """
    POST /api/seo/islands/bulk/

    Full-state island sync from one content-factory refresh run. The whole
    lifecycle - birth, update, miss, archive, promotion, cap, articles_written,
    edges, snapshots, dispatch completion - lives here so the state machine has
    exactly one home. The payload carries no edges: those are recomputed
    server-side from stored centroids.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        payload = request.data if isinstance(request.data, dict) else {}
        domain = str(_request_value(payload, 'domain', default='') or '').strip()
        if not domain:
            return Response(
                {'error': 'domain is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        islands_payload = _request_value(payload, 'islands', default=None)
        if not isinstance(islands_payload, list):
            return Response(
                {'error': 'islands must be a list'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': f'Organization not found for domain: {domain}'},
                status=status.HTTP_404_NOT_FOUND
            )

        entries = [entry for entry in islands_payload if isinstance(entry, dict)]
        captured_on = _island_captured_on(
            _request_value(payload, 'captured_on', 'capturedOn', default=None)
        )
        run_id = str(_request_value(payload, 'run_id', 'runId', default='') or '').strip()
        expanded_slugs = {
            str(slug or '').strip()
            for slug in (_request_value(payload, 'expanded', 'expanded_slugs', 'expandedSlugs', default=[]) or [])
            if str(slug or '').strip()
        }

        existing_by_slug = {
            island.slug: island
            for island in ContentIsland.objects.filter(organization=org)
        }

        # Every stored island must be matchable, so a birth without a centroid is
        # rejected before anything is written.
        for entry in entries:
            entry_slug = str(_request_value(entry, 'slug', default='') or '').strip()
            if entry_slug and entry_slug in existing_by_slug:
                continue
            if not _island_centroid_from_entry(entry):
                return Response(
                    {
                        'error': 'centroid_embedding is required for a new island',
                        'slug': entry_slug or None,
                        'name': str(_request_value(entry, 'name', default='') or ''),
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

        now = timezone.now()
        created_slugs = []
        updated_slugs = []
        archived_slugs = []
        skipped_keywords = 0
        expanded_applied = []

        with transaction.atomic():
            if _retired_research_result(org, run_id):
                return _research_result_retired()
            existing_by_slug = {island.slug: island for island in ContentIsland.objects.filter(organization=org)}
            from .island_selection import selection_runs, STATE_KEY
            managed_slugs = {slug for run in selection_runs(org)
                for slug in run.result[STATE_KEY].get("managed_slugs", [])}
            taken_slugs = set(existing_by_slug.keys())
            used_color_keys = [island.color_key for island in existing_by_slug.values()]
            touched_slugs = set()
            from .island_removal import removed_island_centroids, suppressed_by_removed_island
            removed_centroids = removed_island_centroids(existing_by_slug.values())
            suppressed = []

            for entry in entries:
                entry_slug = str(_request_value(entry, 'slug', default='') or '').strip()
                if entry_slug in managed_slugs:
                    continue  # only a revision-checked evolution may change a managed theme
                island = existing_by_slug.get(entry_slug) if entry_slug else None
                name = str(_request_value(entry, 'name', default='') or '').strip()[:ISLAND_NAME_MAX_LENGTH]
                description = str(_request_value(entry, 'description', default='') or '').strip()
                pillar_keyword = str(
                    _request_value(entry, 'pillar_keyword', 'pillarKeyword', default='') or ''
                ).strip()[:ISLAND_PILLAR_KEYWORD_MAX_LENGTH]
                centroid = _island_centroid_from_entry(entry)
                matched = bool(_request_value(entry, 'matched', default=bool(island)))

                # The founder removed this theme; neither revive it nor re-create it.
                if (island is not None and island.removed_at is not None) or (
                    island is None and suppressed_by_removed_island(centroid, removed_centroids)
                ):
                    suppressed.append(entry_slug or name or pillar_keyword)
                    continue

                if island is None:
                    origin = str(_request_value(entry, 'origin', default='') or '').strip()
                    if origin not in ContentIslandOrigin.values:
                        origin = ContentIslandOrigin.CLUSTER_BIRTH
                    slug = unique_island_slug(
                        entry_slug or name or pillar_keyword,
                        taken_slugs,
                        fallback='island',
                    )
                    color_key = normalize_color_key(
                        _request_value(entry, 'color_key', 'colorKey'),
                        used_color_keys=used_color_keys,
                    )
                    island = ContentIsland.objects.create(
                        organization=org,
                        slug=slug,
                        name=name or slug,
                        description=description,
                        pillar_keyword=pillar_keyword or name or slug,
                        icon_key=normalize_icon_key(_request_value(entry, 'icon_key', 'iconKey')),
                        color_key=color_key,
                        status=ContentIslandStatus.EMERGING,
                        origin=origin,
                        centroid_embedding=centroid,
                        first_seen_at=now,
                        last_matched_at=now,
                        last_refreshed_at=now,
                    )
                    taken_slugs.add(slug)
                    used_color_keys.append(color_key)
                    existing_by_slug[slug] = island
                    created_slugs.append(slug)
                else:
                    # Visuals are stamped at creation and never reassigned.
                    if island.origin != ContentIslandOrigin.MANUAL:
                        if name:
                            island.name = name
                        if description:
                            island.description = description
                        if pillar_keyword:
                            island.pillar_keyword = pillar_keyword
                    if centroid:
                        island.centroid_embedding = centroid
                    island.consecutive_misses = 0
                    island.last_refreshed_at = now
                    if matched:
                        island.last_matched_at = now
                    updated_slugs.append(island.slug)

                members_payload = _request_value(entry, 'members', default=None)
                member_count = island.keyword_count
                if isinstance(members_payload, list):
                    member_count, entry_skipped = _replace_island_members(island, org, members_payload)
                    skipped_keywords += entry_skipped

                metrics_fallback = {
                    'keyword_count': member_count,
                    'total_volume': island.total_volume,
                    'avg_difficulty': island.avg_difficulty,
                    'opportunity_score': island.opportunity_score,
                    'ai_search_volume': island.ai_search_volume,
                }
                for field, value in _island_metrics_from_entry(entry, fallback=metrics_fallback).items():
                    setattr(island, field, value)

                if island.slug in expanded_slugs or _bool_from_wire(
                    _request_value(entry, 'expanded', default=False)
                ):
                    island.last_expanded_on = max(island.last_expanded_on or captured_on, captured_on)
                    expanded_applied.append(island.slug)

                island.articles_written = _island_articles_written(island)
                island.save()
                touched_slugs.add(island.slug)

            archive_after = int(getattr(settings, 'CONTENT_ISLANDS_ARCHIVE_AFTER_MISSES', 5) or 0)
            missed_islands = ContentIsland.objects.filter(organization=org).exclude(
                status=ContentIslandStatus.ARCHIVED
            ).exclude(slug__in=touched_slugs).exclude(origin=ContentIslandOrigin.MANUAL)
            for island in missed_islands:
                island.articles_written = _island_articles_written(island)
                if island.last_missed_on == captured_on:
                    island.save(update_fields=['articles_written', 'updated_at'])
                    continue
                island.consecutive_misses += 1
                island.last_missed_on = captured_on
                # A founder's published work stays on the map for good.
                if (
                    archive_after
                    and island.consecutive_misses >= archive_after
                    and island.articles_written == 0
                ):
                    island.status = ContentIslandStatus.ARCHIVED
                    island.archived_at = now
                    archived_slugs.append(island.slug)
                island.save()

            # Managed islands travel in dynamic_scopes, not the normal entry list.
            # Advance their expansion cursor even when a topology is awaiting confirmation.
            expanded_islands = ContentIsland.objects.filter(organization=org, slug__in=expanded_slugs)
            expanded_applied = sorted(set(expanded_applied) | set(expanded_islands.values_list("slug", flat=True)))
            expanded_islands.filter(Q(last_expanded_on__isnull=True) | Q(last_expanded_on__lt=captured_on)).update(
                last_expanded_on=captured_on)
            from .island_selection import apply_evolution
            evolution = apply_evolution(org, payload.get('dynamic_scopes'), captured_on, now)
            promoted_slugs = _promote_eligible_islands(org, now)
            edge_count = rebuild_island_edges(org)
            rebuild_island_regions(org)

            snapshot_islands = ContentIsland.objects.filter(organization=org).filter(
                Q(slug__in=archived_slugs) | ~Q(status=ContentIslandStatus.ARCHIVED)
            )
            for island in snapshot_islands:
                ContentIslandSnapshot.objects.update_or_create(
                    island=island,
                    captured_on=captured_on,
                    defaults={
                        'keyword_count': island.keyword_count,
                        'total_volume': island.total_volume,
                        'avg_difficulty': island.avg_difficulty,
                        'opportunity_score': island.opportunity_score,
                        'ai_search_volume': island.ai_search_volume,
                        'status': island.status,
                    },
                )

            if run_id:
                dispatch = ContentIslandRefreshDispatch.objects.filter(
                    organization=org, content_factory_run_id=run_id
                ).first()
                if dispatch and dispatch.status != ContentIslandRefreshDispatchStatus.COMPLETED:
                    dispatch.status = ContentIslandRefreshDispatchStatus.COMPLETED
                    dispatch.save(update_fields=['status', 'updated_at'])

        return Response({
            'domain': domain,
            'created': len(created_slugs),
            'updated': len(updated_slugs),
            'created_slugs': created_slugs,
            'promoted': promoted_slugs,
            'archived': archived_slugs,
            'expanded': expanded_applied,
            'skipped_keywords': skipped_keywords,
            'suppressed': suppressed,
            'evolution': evolution,
            'edges': edge_count,
        }, status=status.HTTP_200_OK)


class SEOWrittenArticleCreateView(APIView):
    """
    GET/POST /api/seo/articles/

    List or create written article records and update keyword status.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        domain = request.query_params.get('domain')
        if not domain:
            return Response(
                {'error': 'domain query parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': f'Organization not found for domain: {domain}'},
                status=status.HTTP_404_NOT_FOUND
            )

        try:
            limit = max(1, min(int(request.query_params.get('limit', 100)), 1000))
        except (TypeError, ValueError):
            limit = 100
        try:
            offset = max(0, int(request.query_params.get('offset', 0)))
        except (TypeError, ValueError):
            offset = 0

        qs = WrittenArticle.objects.filter(organization=org).order_by('-created_at')
        for field in ('audience_id', 'offer_id'):
            if request.query_params.get(field):
                qs = qs.filter(**{field: request.query_params[field]})
        total_count = qs.count()
        serializer = WrittenArticleSerializer(qs[offset:offset + limit], many=True)
        return Response({
            'domain': domain,
            'count': len(serializer.data),
            'total_count': total_count,
            'articles': serializer.data,
        }, status=status.HTTP_200_OK)

    def post(self, request):
        serializer = WrittenArticleCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        domain = serializer.validated_data['domain']
        primary_keyword = serializer.validated_data['primary_keyword']

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': f'Organization not found for domain: {domain}'},
                status=status.HTTP_404_NOT_FOUND
            )

        # Get job reference if provided
        job = None
        job_id = serializer.validated_data.get('job_id')
        if job_id:
            from content_factory.models import ContentFactoryJob
            try:
                job = ContentFactoryJob.objects.get(job_id=job_id, domain=org.domain)
            except ContentFactoryJob.DoesNotExist:
                pass

        defaults = {
            'title': serializer.validated_data['title'],
            'category': serializer.validated_data['category'],
            'primary_keyword': primary_keyword,
            'article_url': serializer.validated_data.get('article_url'),
            'pr_url': serializer.validated_data.get('pr_url'),
            'canonical_url': serializer.validated_data.get('canonical_url', ''),
            'canonical_path': serializer.validated_data.get('canonical_path', ''),
            'job': job,
            'published_at': timezone.now(),
            'publish_status': ArticlePublishStatus.PR_OPEN if serializer.validated_data.get('pr_url') else ArticlePublishStatus.WRITTEN,
        }
        from .job_mirror import dual_write_enabled, run_for_job_id
        if job is not None and dual_write_enabled():
            # R7 job/run merge: link the article to its run as well as its Job.
            linked_run = run_for_job_id(job.job_id)
            if linked_run is not None:
                defaults['run'] = linked_run
        from .article_editorial import upsert_written_article, ArticleEditorialConflict
        try:
            article, created = upsert_written_article(
                organization=org, slug=serializer.validated_data['slug'], defaults=defaults,
                source_run_id=serializer.validated_data.get('source_run_id'),
                analytics_id=serializer.validated_data.get('analytics_id'),
                incoming_admission=serializer.validated_data.get('editorial_admission'),
            )
        except ArticleEditorialConflict as exc:
            return Response({'error': 'article_editorial_conflict', 'detail': str(exc)}, status=409)

        # Update keyword status to written if it exists
        keyword_normalized = primary_keyword.lower().strip()
        try:
            keyword = ResearchedKeyword.objects.get(
                organization=org,
                keyword_normalized=keyword_normalized
            )
            keyword.status = KeywordStatus.WRITTEN
            keyword.written_article = article
            keyword.status_changed_at = timezone.now()
            keyword.save()
        except ResearchedKeyword.DoesNotExist:
            pass

        return Response({
            'id': str(article.id),
            'slug': article.slug,
            'status': 'created' if created else 'updated'
        }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class SEODashboardView(APIView):
    """
    GET /api/seo/dashboard/?domain=example.com

    Aggregate dashboard data for SEO research.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        domain = request.query_params.get('domain')
        if not domain:
            return Response(
                {'error': 'domain query parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            org = Organization.objects.get(domain=domain)
        except Organization.DoesNotExist:
            return Response(
                {'error': 'Organization not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        keywords = ResearchedKeyword.objects.filter(organization=org)

        data = {
            'domain': domain,
            'total_keywords': keywords.count(),
            'by_status': {
                'pending': keywords.filter(status='pending').count(),
                'approved': keywords.filter(status='approved').count(),
                'in_progress': keywords.filter(status='in_progress').count(),
                'written': keywords.filter(status='written').count(),
                'skipped': keywords.filter(status='skipped').count(),
            },
            'by_tier': {
                'blue_ocean': keywords.filter(tier='tier_1_blue_ocean').count(),
                'authority': keywords.filter(tier='tier_2_authority').count(),
                'long_tail': keywords.filter(tier='tier_3_long_tail').count(),
                'discard': keywords.filter(tier='tier_4_discard').count(),
            },
            'top_opportunities': ResearchedKeywordListSerializer(
                keywords.filter(status='pending').order_by('-opportunity_index')[:10],
                many=True
            ).data,
            'clusters': SemanticCluster.objects.filter(organization=org).count(),
            'articles_written': WrittenArticle.objects.filter(organization=org).count(),
        }

        return Response(data, status=status.HTTP_200_OK)


class ContentFactoryOrgDomainsView(APIView):
    """
    Return known organization domains for fuzzy matching.

    GET /api/content-factory/orgs/domains
    GET /api/content-factory/orgs/domains?slack_user_id=<id>

    With ``slack_user_id``, returns ONLY the domains that user owns (via their
    connected org configs). content-factory scopes its fuzzy domain matching to
    this set so a typo/variant of one founder's domain can never resolve to a
    DIFFERENT tenant's org (and its GitHub repo/token). Without the hint the
    global list is returned for backwards compatibility.
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        from django.core.cache import cache
        from integrations.utils import normalize_domain

        slack_user_id = str(request.query_params.get('slack_user_id') or '').strip()
        if slack_user_id:
            owned = get_owned_org_configs(slack_user_id)
            domains = sorted({
                normalize_domain(cfg.organization.domain)
                for cfg in owned
                if cfg.organization and cfg.organization.domain
            })
            return Response(domains, status=status.HTTP_200_OK)

        cache_key = "content_factory_org_domains"
        domains = cache.get(cache_key)

        if domains is None:
            raw_domains = Organization.objects.values_list('domain', flat=True).distinct()
            domains = sorted({normalize_domain(d) for d in raw_domains if d})
            cache.set(cache_key, domains, 300)  # 5-minute cache

        return Response(domains, status=status.HTTP_200_OK)


def _parse_optional_datetime(value):
    from django.utils.dateparse import parse_datetime

    if not value:
        return None
    if hasattr(value, "tzinfo"):
        return value
    return parse_datetime(value)


def _content_factory_run_result_payload(run: ContentFactoryRun) -> dict:
    payload = run.result or {}
    return payload if isinstance(payload, dict) else {}


def _content_factory_run_meta(run: ContentFactoryRun) -> dict:
    meta = _content_factory_run_result_payload(run).get(VALLEY_META_KEY) or {}
    return meta if isinstance(meta, dict) else {}


def _set_content_factory_run_meta(run: ContentFactoryRun, meta: dict) -> None:
    payload = dict(_content_factory_run_result_payload(run))
    payload[VALLEY_META_KEY] = dict(meta or {})
    run.result = payload


def _serialize_content_factory_run(run: ContentFactoryRun, *, include_admission=False) -> dict:
    from .run_ownership import public_run_value
    from .setup_status_projection import terminal_setup_projection
    run = terminal_setup_projection(run)
    steps = {}
    for step in run.steps.order_by("display_order", "id"):
        attempts = []
        for attempt in step.attempt_history.order_by("attempt"):
            attempts.append(
                {
                    "attempt": attempt.attempt,
                    "status": attempt.status,
                    "message": attempt.message or None,
                    "started_at": attempt.started_at.isoformat() if attempt.started_at else None,
                    "completed_at": attempt.completed_at.isoformat() if attempt.completed_at else None,
                    "artifacts": attempt.artifacts or [],
                    "error": attempt.error or None,
                    "input_path": attempt.input_path or None,
                    "output_path": attempt.output_path or None,
                    "notes_path": attempt.notes_path or None,
                    "status_path": attempt.status_path or None,
                }
            )
        steps[step.step_key] = {
            "name": step.step_key,
            "required": step.required,
            "status": step.status,
            "attempts": step.attempts,
            "message": step.message or None,
            "started_at": step.started_at.isoformat() if step.started_at else None,
            "completed_at": step.completed_at.isoformat() if step.completed_at else None,
            "artifacts": step.artifacts or [],
            "error": step.error or None,
            "latest_attempt_path": step.latest_attempt_path or None,
            "attempt_history": attempts,
        }
    from .run_events import event_progress
    progress = event_progress(run, steps)
    return {
        **({"event_progress": progress} if progress is not None else {}),
        "run_id": run.run_id,
        "workflow": run.workflow,
        "domain": run.domain,
        "github_repo": run.github_repo,
        "slack_user_id": run.slack_user_id,
        "status": run.status,
        "current_step": run.current_step,
        "artifact_root": run.artifact_root,
        "step_order": run.step_order or [],
        "acceptance_summary": run.acceptance_summary or {},
        "verification_summary": run.verification_summary or {},
        "approval_state": run.approval_state,
        "resume_available": run.resume_available,
        "error": run.error or None,
        "result": public_run_value(run.result or {}),
        "run_request": (run.run_request or {}) if include_admission else public_run_value(run.run_request or {}),
        "step_states": steps,
        **{key: run.result[key] for key in RELIABILITY_FIELDS if key in (run.result or {})},
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
    }


def _serialize_content_factory_run_ack(run):
    """Serialize sync control fields without result or step/attempt traversal."""
    from .setup_status_projection import terminal_setup_projection
    run = terminal_setup_projection(run)
    return {
        "run_id": run.run_id,
        "workflow": run.workflow,
        "domain": run.domain,
        "status": run.status,
        "current_step": run.current_step,
        "step_order": run.step_order or [],
        "run_request": run.run_request or {},
        "error": run.error or None,
        "resume_available": run.resume_available,
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
    }


def _is_retryable_sqlite_lock(exc: Exception) -> bool:
    return connection.vendor == "sqlite" and "database is locked" in str(exc).lower()


_DJANGO_OWNED_RUN_RESULT_KEYS = frozenset(
    {
        "startup_update_completion",
        "release_observations",
        "island_research_refunded",
        "island_research_selection",
        "refunded_points",
        "article_admission_notice",
        "article_system_review_comments",
        "article_image_billing",
        "article_review_approval",
        "article_review_updates",
        "approval_blocker",
        "daily_automation_channel_warning",
        "latest_article_system_revision_response",
        "merge_blocked_reason",
        "merge_response",
        "merge_status",
        "publish_merge_intent",
        "merged_at",
        "pr_number",
        "pr_url",
        "promoted_publish_job_id",
        "ops_alerts",
        "cancellation_reason",
        "cancelled_by",
        "draft_deleted_at",
    }
)
_DJANGO_OWNED_RUN_RESULT_PREFIXES = (
    "component_feedback_",
    "publish_auto_merge",
    "publish_child_",
    "publish_handoff_",
)


def _merge_django_owned_run_result(existing_result, incoming_result):
    """Keep local orchestration state that Content Factory cannot reproduce.

    Content Factory sends authoritative snapshots for its own result fields. Django
    augments those snapshots with review lineage, publish-child, and merge state.
    Replacing the whole JSON object on every PUT silently severed revision chains;
    preserve known Django-owned keys when the incoming snapshot omits them.
    Approval and billing receipts remain authoritative even when reflected back.
    """

    from django.conf import settings
    from content_factory.article_publication_evidence import SETTLEMENT_RESULT_KEYS
    from .p2_foundation import P2_BACKEND_RESULT_KEYS
    from .run_ownership import R3_BACKEND_RESULT_KEYS
    from .website_setup_preview import APPROVED, merge_preview
    existing = existing_result if isinstance(existing_result, dict) else {}
    incoming = incoming_result if isinstance(incoming_result, dict) else {}
    backend_merge_keys = {"publish_merge_intent", "merge_response", "merge_status", "merged_at", "article_review_updates", "delivery_v1",
        "article_cancellation_v1", *SETTLEMENT_RESULT_KEYS, *P2_BACKEND_RESULT_KEYS, *R3_BACKEND_RESULT_KEYS,
        # R7 backend records (snapshot drift counter, run event log).
        "snapshot_drift_v1", "run_events_v1", "sweep_redrive_attempted", "sweep_redrive_version", APPROVED}
    if getattr(settings, "ARTICLES_NO_CODELESS_TERMINAL_ENABLED", False):
        backend_merge_keys.update({"cancellation_reason", "cancelled_by"})
    # Backend-authored receipts a worker snapshot never replaces: a non-empty local
    # value always wins (founder-journey alert receipts, cancellation reason/actor).
    local_wins_keys = {"ops_alerts", "cancellation_reason", "cancelled_by"}
    merged = {key: value for key, value in incoming.items() if key not in backend_merge_keys or key in existing}
    for key, value in existing.items():
        if key == "delivery_v1":
            merged[key] = value
            continue
        django_owned = key in backend_merge_keys or key in _DJANGO_OWNED_RUN_RESULT_KEYS or key.startswith(
            _DJANGO_OWNED_RUN_RESULT_PREFIXES
        )
        if not django_owned:
            continue
        authoritative = key in local_wins_keys and value not in (None, "", {}, [])
        if authoritative or key in backend_merge_keys | {"article_review_approval", "approval_blocker", "article_image_billing"} or (merged.get(key) in (None, "", {}, []) and value not in (None, "", {}, [])):
            merged[key] = value
    # Older/untyped worker snapshots cannot erase a recorded publishing intent.
    # A setup receipt may explain a legacy setup link, but cannot downgrade an
    # article effect or an uncertain publication attempt into refund authority.
    def protected_publication(value):
        receipts = value if isinstance(value, list) else [value]
        return value is not None and any(not isinstance(item, dict) or item.get("purpose") != "setup"
            or item.get("state") != "observed" for item in receipts)
    incoming_publication = merged.get("publication_evidence_v1")
    for surface in (existing, existing.get("result"), existing.get("latest_control_response")):
        if not isinstance(surface, dict):
            continue
        saved = surface.get("publication_evidence_v1")
        if saved is not None and (incoming_publication is None or
                (protected_publication(saved) and not protected_publication(incoming_publication))):
            merged["publication_evidence_v1"] = saved
            incoming_publication = saved
    # A worker's initialized zero cannot erase a recorded manual intervention.
    counts = [value for value in (existing.get("user_action_count"), incoming.get("user_action_count"))
              if type(value) is int and value >= 0]
    if counts:
        merged["user_action_count"] = max(counts)
    saved_setup = existing.get("article_system_setup")
    incoming_setup = merged.get("article_system_setup")
    if (existing.get("merge_status") == "merged" and existing.get("merged_at")
            and isinstance(saved_setup, dict) and isinstance(incoming_setup, dict)):
        setup_id = saved_setup.get("setup_run_id") or saved_setup.get("setupRunId")
        incoming_id = incoming_setup.get("setup_run_id") or incoming_setup.get("setupRunId")
        if setup_id and incoming_id == setup_id:
            # The worker's PR-created checkpoint predates Django's GitHub merge
            # observation. Keep that history consistent in the nested UI view,
            # without promoting integration or publishing readiness.
            merged["article_system_setup"] = {**incoming_setup,
                "merge_status": "merged", "mergeStatus": "merged",
                "merged_at": existing["merged_at"]}
    return merge_preview(existing, merged, observation=incoming)


_SETUP_REVIEW_OWNED_REQUEST_FIELDS = frozenset({"setup_review_candidate_v1", "source_run_id", "source_setup_run_id",
    "feedback_batch_id", "review_update_operation_id", "configuration_revision"})


def _legacy_setup_review_worker_request(run_id, data):
    """Recover first-callback review lineage from the exact reserved website operation."""
    if not run_id.startswith("setup-review-"):
        return {}
    from uuid import UUID
    from .reconciliation import _setup_review_dispatch
    from .website_models import WebsiteConnectionOperation

    request = data.get("run_request")
    provided = {**data, **(request if isinstance(request, dict) else {})}
    if provided.get("workflow") != "article_system_setup" or not provided.get("operation_id"):
        return {}
    try:
        operation_id = UUID(str(provided["operation_id"]))
    except ValueError:
        return {}
    operation = WebsiteConnectionOperation.objects.select_related("connection__organization").filter(
        pk=operation_id, action="workflow", payload__workflow="article_system_setup",
        payload__review_update_operation_id__isnull=False, state__in=("pending", "running", "completed"),
    ).first()
    dispatch = _setup_review_dispatch(operation) if operation is not None else None
    if dispatch is None:
        return {}
    source, _, child_id, fields = dispatch
    transport = ("website_connection_id", "connection_generation", "repository_id", "operation_id",
                 "operation_attempt", "deletion_epoch", "client_request_id")
    if (run_id != child_id or data.get("domain") != source.domain or data.get("github_repo") != source.github_repo
            or any(provided.get(key) != fields[key] for key in transport)):
        return {}
    from .website_verified_setup_publication import descendant_markers
    return {**fields, **descendant_markers(source, child_id, fields, data)}


def _merge_django_owned_run_request(existing_request, incoming_request, *, drift=None, backend_result=None):
    """Retain backend billing and approval history across worker snapshots.

    Mirrors cannot replace a recorded charge or introduce new authorisation.
    This changes request metadata only; the ledger and job billing stay owned by
    their existing backend paths. A ``drift`` list compares by meaning: rails
    still refuse a real change, other saved fields are kept and noted there.
    """
    from copy import deepcopy
    from .editorial_run_state import EditorialRunConflict
    from .article_publication_evidence import SCOPE_FIELDS
    from .website_failure_contract import canonical_bytes
    from .snapshot_meaning import refuses
    from .p2_foundation import P2_BACKEND_REQUEST_KEYS
    from .run_ownership import R3_BACKEND_REQUEST_KEYS
    immutable = set(SCOPE_FIELDS) | {"strategy_goal_id", "goal_budget", "delivery_mode", "requested_delivery_mode", "delivery_mode_confirmed"}
    existing = existing_request if isinstance(existing_request, dict) else {}
    incoming = incoming_request if isinstance(incoming_request, dict) else {}
    incoming = {key: value for key, value in incoming.items() if key not in P2_BACKEND_REQUEST_KEYS | R3_BACKEND_REQUEST_KEYS}
    if isinstance(existing.get("setup_review_candidate_v1"), dict):
        immutable.update(key for key in _SETUP_REVIEW_OWNED_REQUEST_FIELDS if key in existing)
    else:
        incoming.pop("setup_review_candidate_v1", None)
    existing = deepcopy(existing)
    saved_result = backend_result if isinstance(backend_result, dict) else {}
    publish_approval = saved_result.get("article_approval_v1")
    publish_owned = set()
    if isinstance(publish_approval, dict) and publish_approval.get("source") == "publish_reviewed":
        # Preserve a retired destination as refusal/history evidence. A worker
        # omission must not turn an old hosted approval into repository consent.
        publish_owned = {"approved_body", "approved_body_sha256", "body_format", "approval", "new_run_id", "run_id",
            "source_run_id", "source_revision", "hosted_site_id", "original_billing_source_run_id"}
        for field in publish_owned:
            if field in existing and field in incoming and incoming[field] != existing[field]:
                conflict = EditorialRunConflict("Worker snapshots cannot change the approved publish body or destination")
                conflict.guard_field = field
                raise conflict
        incoming = {key: value for key, value in incoming.items() if key not in publish_owned}
    receipt = (backend_result if isinstance(backend_result, dict) else {}).get("re_pin_v1")
    if receipt and "expected_source_sha" in existing:
        try:
            from .source_repin import validated_history
        except ImportError:
            validated_history = lambda value: None
        history = validated_history(receipt)
        if history:
            allowed = {item[field] for item in history["history"] for field in ("from_sha", "to_sha")}
            proposed = incoming.get("expected_source_sha", existing["expected_source_sha"])
            if proposed not in allowed or existing["expected_source_sha"] not in allowed:
                raise EditorialRunConflict("Worker snapshots cannot leave the approved source chain")
            existing["expected_source_sha"] = history["last_to_sha"]
            incoming["expected_source_sha"] = history["last_to_sha"]
    merged = {key: deepcopy(value) for key, value in incoming.items()
              if (not existing or key not in immutable or key in existing)
              and (key not in {"setup_delivery_v1","article_delivery_v1","workflow_order_v1"} or key in existing)}
    merged = {key: value for key, value in merged.items()
              if not (key.startswith("roo_points_") or key in {"article_publish_approval_receipt", "article_publish_approval_revoked", "website_access_lost", "first_article_goal_operation_id", "first_article_goal_id"}) or key in existing}
    def unset_as_none(value):
        # A content-only draft is saved with github_repo "" and the worker
        # reports the same absent repository as null.
        return None if value == "" else value

    for key, value in existing.items():
        if key in immutable:
            if key in incoming and (refuses(key, value, incoming[key], drift, path="run_request.") if drift is not None
                                    else canonical_bytes(unset_as_none(incoming[key])) != canonical_bytes(unset_as_none(value))):
                conflict = EditorialRunConflict("Worker snapshots cannot change original article identity or delivery consent")
                # The field's name (never its value) for the refused-snapshot log.
                conflict.guard_field = key
                raise conflict
            merged[key] = deepcopy(value)
            continue
        if key in {"setup_delivery_v1","article_delivery_v1","workflow_order_v1"} | P2_BACKEND_REQUEST_KEYS | R3_BACKEND_REQUEST_KEYS | publish_owned:
            merged[key] = deepcopy(value)
            continue
        if not (key.startswith("roo_points_") or key in {"article_publish_approval_receipt", "article_publish_approval_revoked", "website_access_lost", "first_article_goal_operation_id", "first_article_goal_id"}):
            continue
        if key in incoming and (refuses(key, value, incoming[key], drift, path="run_request.") if drift is not None
                                else incoming[key] != value):
            raise EditorialRunConflict("Worker snapshots cannot change backend billing or approval history")
        merged[key] = deepcopy(value)
    return merged


def _run_fields(data):
    """Map a validated snapshot to the existing persisted run fields."""
    return {
        "workflow": data["workflow"],
        "domain": data.get("domain") or "",
        "github_repo": data.get("github_repo") or "",
        "slack_user_id": data.get("slack_user_id") or "",
        "status": data["status"],
        "current_step": data.get("current_step") or "",
        "approval_state": data.get("approval_state") or ContentFactoryApprovalState.NOT_REQUIRED,
        "artifact_root": data.get("artifact_root") or "",
        "step_order": data.get("step_order") or [],
        "acceptance_summary": data.get("acceptance_summary") or {},
        "verification_summary": data.get("verification_summary") or {},
        "run_request": data.get("run_request") or {},
        "result": data.get("result") or {},
        "error": data.get("error") or "",
        "resume_available": bool(data.get("resume_available")),
    }


def _step_fields(index, state_payload, *, pulse=False, existing_step=None):
    """Map step fields identically for comparison and persistence."""
    artifacts = state_payload.get("artifacts") or []
    if pulse:
        from startup_updates.stage_progress import merge_stage_progress_artifact, stage_progress_marker

        marker = stage_progress_marker(existing_step.artifacts) if existing_step else None
        artifacts = merge_stage_progress_artifact(artifacts, marker)
    return {
        "display_order": index,
        "required": bool(state_payload.get("required", True)),
        "status": state_payload.get("status", ContentFactoryStepStatus.PENDING),
        "attempts": int(state_payload.get("attempts", 0)),
        "message": state_payload.get("message") or "",
        "started_at": _parse_optional_datetime(state_payload.get("started_at")),
        "completed_at": _parse_optional_datetime(state_payload.get("completed_at")),
        "error": state_payload.get("error") or "",
        "latest_attempt_path": state_payload.get("latest_attempt_path") or "",
        "artifacts": artifacts,
    }


def _attempt_fields(attempt_payload):
    """Map attempt fields identically for comparison and persistence."""
    return {
        "status": attempt_payload.get("status", ContentFactoryStepStatus.PENDING),
        "message": attempt_payload.get("message") or "",
        "started_at": _parse_optional_datetime(attempt_payload.get("started_at")),
        "completed_at": _parse_optional_datetime(attempt_payload.get("completed_at")),
        "artifacts": attempt_payload.get("artifacts") or [],
        "error": attempt_payload.get("error") or "",
        "input_path": attempt_payload.get("input_path") or "",
        "output_path": attempt_payload.get("output_path") or "",
        "notes_path": attempt_payload.get("notes_path") or "",
        "status_path": attempt_payload.get("status_path") or "",
    }


def _assign_changed_fields(instance, fields):
    """Assign only values that differ, returning their model field names."""
    changed = []
    for field, value in fields.items():
        if getattr(instance, field) != value:
            setattr(instance, field, value)
            changed.append(field)
    return changed


def _content_factory_run_snapshot_unchanged(run: ContentFactoryRun, *, data: dict, step_states: dict) -> bool:
    core_fields = _run_fields(data)
    for field, expected in core_fields.items():
        if getattr(run, field) != expected:
            return False

    ordered_steps = data.get("step_order") or list(step_states.keys())
    existing_steps = {step.step_key: step for step in run.steps.all()}
    if set(existing_steps) != set(ordered_steps):
        return False
    for index, step_key in enumerate(ordered_steps):
        step = existing_steps.get(step_key)
        if step is None:
            return False
        state_payload = dict(step_states.get(step_key) or {"name": step_key})
        expected_step = _step_fields(
            index, state_payload, pulse=run.workflow == "startup_monthly_update", existing_step=step,
        )
        for field, expected in expected_step.items():
            if getattr(step, field) != expected:
                return False

        attempts = {attempt.attempt: attempt for attempt in step.attempt_history.all()}
        incoming_attempts = {
            int(attempt_payload.get("attempt", 0)): attempt_payload
            for attempt_payload in state_payload.get("attempt_history", [])
        }
        if set(attempts) != set(incoming_attempts):
            return False
        for attempt_number, attempt_payload in incoming_attempts.items():
            attempt = attempts.get(attempt_number)
            if attempt is None:
                return False
            expected_attempt = _attempt_fields(attempt_payload)
            for field, expected in expected_attempt.items():
                if getattr(attempt, field) != expected:
                    return False
    return True


def _sync_content_factory_run_snapshot(*, run_id: str, data: dict, step_states: dict):
    from django.conf import settings
    data = sanitize_json_for_postgres(data if isinstance(data, dict) else {})
    data["run_id"] = run_id
    setup_request = _legacy_setup_review_worker_request(run_id, data)
    step_states = sanitize_json_for_postgres(step_states if isinstance(step_states, dict) else {})
    with transaction.atomic():
        locked_runs = (
            ContentFactoryRun.objects.select_for_update()
            .prefetch_related("steps", "steps__attempt_history")
        )
        existing_run = locked_runs.filter(run_id=run_id).first()
        from .run_reconciliation import authoritative_run
        if authoritative_run(existing_run):
            return existing_run, False
        created = False
        if existing_run is None:
            # A missing-row lock does not reserve a run id. Validate before
            # insertion, then merge again with the row returned by get_or_create
            # in case another callback created it first. The locking queryset
            # also locks that existing/race-winning row before reconciliation.
            data = merge_editorial_run_snapshot(None, data)
            data["run_request"] = _merge_django_owned_run_request({}, data.get("run_request"))
            existing_run, created = locked_runs.get_or_create(
                run_id=run_id,
                defaults={
                    "workflow": data["workflow"], "domain": data.get("domain") or "",
                    "status": data["status"], "run_request": {**data["run_request"], **setup_request},
                },
            )
        if existing_run.workflow == "startup_monthly_update":
            from startup_updates.execution import validate_execution
            validate_execution(existing_run, data.get("pulse_execution_token"))
            if existing_run.run_request:
                from copy import deepcopy
                data["run_request"] = deepcopy(existing_run.run_request)
            for key in ("source_preflight", "source_discovery", "event_source_progress"):
                if key in (existing_run.result or {}):
                    data.setdefault("result", {})[key] = existing_run.result[key]
            if isinstance(data.get("result"), dict) and "_pulse_execution" in (existing_run.result or {}):
                data["result"]["_pulse_execution"] = existing_run.result["_pulse_execution"]
        original_request = existing_run.run_request if isinstance(existing_run.run_request, dict) else {}
        if setup_request and all(key not in original_request or original_request[key] == value for key, value in setup_request.items()):
            original_request = {**original_request, **setup_request}
        previous_pr_url = (existing_run.result if isinstance(existing_run.result, dict) else {}).get("pr_url")
        from .portable_drafts import portable_run_update_allowed
        from .website_contract import connection_contract
        if original_request.get("delivery_mode") == "content_only" and not connection_contract(original_request):
            if not portable_run_update_allowed(existing_run, data):
                raise EditorialRunConflict("A portable draft snapshot cannot acquire repository authority")
            # Only a previously confirmed original reaches this branch. Sparse
            # worker snapshots cannot erase that consent and strand later
            # callbacks or revision resumes; worker claims never create it.
            # An answer about the state of a run repeats nothing of its order, so
            # the topic, the title and the author stay as they are saved.
            data["run_request"] = {**(data.get("run_request") or original_request),
                                   "delivery_mode": "content_only", "delivery_mode_confirmed": True}
            data["domain"] = existing_run.domain
        # Worker observations may omit request fields. The known reader/offer
        # decision is immutable history, not a field a sparse callback can clear.
        from .snapshot_meaning import record_drift
        drift = []
        data = merge_editorial_run_snapshot(
            {
                "workflow": existing_run.workflow,
                "domain": existing_run.domain,
                "run_request": existing_run.run_request,
            } if existing_run is not None else None,
            data,
            drift=drift,
        )
        data["run_request"] = _merge_django_owned_run_request(original_request, data.get("run_request"), drift=drift, backend_result=existing_run.result)
        if existing_run and stale_execution_event(existing_run.result, data, saved_status=existing_run.status):
            existing_run._content_factory_sync_unchanged = True
            return existing_run, False
        active_snapshot = str(data.get("status") or "").strip().lower() in DURABLE_ACTIVE_RUN_STATUSES
        if active_snapshot:
            data["error"] = ""
        incoming_result = data.get("result")
        data["result"] = _merge_django_owned_run_result(
            existing_run.result if existing_run is not None else {},
            incoming_result,
        )
        if data["workflow"] in {"article_system_setup", "scaffold_articles"}:
            from .website_setup_preview import merge_snapshot_preview
            data["result"] = merge_snapshot_preview(existing_run.result, data["result"],
                                                    envelope=data, incoming_result=incoming_result)
        if existing_run is not None and existing_run.workflow == "startup_monthly_update":
            # Worker checkpoints cannot replace source receipts, approval inputs,
            # connector authority or founder choices with a stale local copy.
            data["run_request"] = existing_run.run_request
            result = dict(data.get("result") or {})
            for key in ("source_evidence", "update_candidates", "_cancel_backups"):
                if key in (existing_run.result or {}):
                    result[key] = existing_run.result[key]
            from startup_updates.ops_recovery import preserve_scheduler_decisions
            preserve_scheduler_decisions(existing_run.result, result)
            data["result"] = result
            if data.get("status") == "blocked" and result.get("review_required"):
                # A saved draft waiting for the founder's factual review is
                # finished work, not an open run that blocks the next draft.
                data["status"], data["resume_available"] = "completed", False
                active_snapshot = False
        if active_snapshot:
            # Clean after the Django-owned merge as a final invariant: no local
            # augmentation may reintroduce a blocker into an active snapshot.
            data["result"] = clear_obsolete_active_run_blockers(
                data.get("result"),
                active_status=data["status"],
                current_step=data.get("current_step") or "",
            )
            if isinstance(data["result"], dict):
                # A deleted draft's kept attempt that the worker revives is live
                # work again, so it shows (run_cancellation.DRAFT_DELETED_AT_KEY).
                data["result"].pop("draft_deleted_at", None)
        data["result"] = merge_reliability_fields(data.get("result"), data)
        if drift:
            data["result"] = record_drift(data.get("result"), drift, run_id=run_id)
        if getattr(settings, "ARTICLES_NO_CODELESS_TERMINAL_ENABLED", False):
            _guard_p2_terminal_snapshot(data)
        if not created and _content_factory_run_snapshot_unchanged(existing_run, data=data, step_states=step_states):
            existing_run._content_factory_sync_unchanged = True
            from .island_research import refund_empty_or_failed_research
            refund_empty_or_failed_research(existing_run)
            if (getattr(settings, "ARTICLES_REGISTRY_REFUNDS_ENABLED", False)
                    or getattr(settings, "ARTICLES_NO_CODELESS_TERMINAL_ENABLED", False)):
                _settle_p2_run(existing_run)
            return existing_run, False

        defaults = _run_fields(data)
        if created:
            run, _ = ContentFactoryRun.objects.update_or_create(run_id=run_id, defaults=defaults)
        else:
            run = existing_run
            changed = _assign_changed_fields(run, defaults)
            run.save(update_fields=[*changed, "updated_at"])

        existing_steps = {step.step_key: step for step in existing_run.steps.all()}
        seen_steps = set()
        ordered_steps = data.get("step_order") or list(step_states.keys())
        for index, step_key in enumerate(ordered_steps):
            state_payload = dict(step_states.get(step_key) or {"name": step_key})
            step = existing_steps.get(step_key)
            fields = _step_fields(
                index, state_payload, pulse=run.workflow == "startup_monthly_update", existing_step=step,
            )
            if step is None:
                step = ContentFactoryRunStep.objects.create(run=run, step_key=step_key, **fields)
                attempts = {}
            else:
                attempts = {attempt.attempt: attempt for attempt in step.attempt_history.all()}
                changed = _assign_changed_fields(step, fields)
                if changed:
                    step.save(update_fields=changed)
            seen_steps.add(step_key)
            existing_steps[step_key] = step

            for attempt_payload in state_payload.get("attempt_history", []):
                number = int(attempt_payload.get("attempt", 0))
                fields = _attempt_fields(attempt_payload)
                attempt = attempts.get(number)
                if attempt is None:
                    attempt = ContentFactoryRunStepAttempt.objects.create(step=step, attempt=number, **fields)
                    attempts[number] = attempt
                else:
                    changed = _assign_changed_fields(attempt, fields)
                    if changed:
                        attempt.save(update_fields=changed)

        if seen_steps:
            ContentFactoryRunStep.objects.filter(run=run).exclude(step_key__in=seen_steps).delete()
        # The locked instance was prefetched before these writes. Full legacy
        # replies must reload newly created/deleted steps and attempt histories;
        # ack replies never traverse this relation and pay no extra query cost.
        getattr(run, "_prefetched_objects_cache", {}).pop("steps", None)

    from .island_research import refund_empty_or_failed_research
    refund_empty_or_failed_research(run)
    from .no_generic_stop import alert_generic_stop
    alert_generic_stop(run)  # B10: staff hear about a generic stop at once.
    if getattr(settings, "ARTICLES_SELF_HEAL_POLICY_ENABLED", False):
        _record_p2_pull_request(run, previous_pr_url)
    if (getattr(settings, "ARTICLES_REGISTRY_REFUNDS_ENABLED", False)
            or getattr(settings, "ARTICLES_NO_CODELESS_TERMINAL_ENABLED", False)):
        _settle_p2_run(run)
    return run, created


def _settle_p2_run(run):
    from .article_publication_evidence import registry_refund_outcome
    if _mapping(run.result).get("error_code") == "TERMINAL_CODE_MISSING" and run.organization_id:
        from .founder_journey_alerts import queue_founder_journey_alert
        queue_founder_journey_alert(organization=run.organization, alert_reason="codeless_terminal", run=run)
    registry_refund_outcome(run)


def _guard_p2_terminal_snapshot(data):
    from . import registry_policy
    if not getattr(settings, "ARTICLES_NO_CODELESS_TERMINAL_ENABLED", False):
        return
    if data.get("status") not in {"failed", "blocked", "stopped", "denied", "cancelled"}:
        return
    result = dict(data.get("result") or {})
    if (data.get("status") == "cancelled"
            and result.get("cancellation_reason") in {"owner_cancelled", "draft_deleted", "article_discarded"}):
        return
    cause = _mapping(result.get("failure")).get("code") or result.get("error_code")
    if data.get("workflow") == "startup_monthly_update":
        from startup_updates.execution import PULSE_STRUCTURED_OUTPUT_ERROR

        # Valley owns this Pulse failure code. The Articles registry is vendored
        # from a different worker and has no entry for it.
        if cause == PULSE_STRUCTURED_OUTPUT_ERROR:
            return
    if registry_policy.is_registered(cause):
        return
    from .website_failure_contract import classify_failure
    result["error_code"] = "TERMINAL_CODE_MISSING"
    result["failure"] = classify_failure("TERMINAL_CODE_MISSING", "failure")
    data["result"] = result
    logger.warning("terminal_code_missing run=%s status=%s", data.get("run_id"), data.get("status"))


class ContentFactoryRunView(APIView):
    """
    GET/PUT durable Content Factory run snapshots.

    GET /api/content-factory/runs/<run_id>
    PUT /api/content-factory/runs/<run_id>
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]
    parser_classes = DELIVERY_PARSERS

    def get(self, request, run_id: str):
        from .run_read_projection import PULSE_WORKER_VIEW, load_pulse_worker_run

        rows = ContentFactoryRun.objects.filter(run_id=run_id)
        compact = request.query_params.get("view") == PULSE_WORKER_VIEW
        run = load_pulse_worker_run(rows) if compact else rows.first()
        if not run:
            return Response({"error": "Run not found"}, status=status.HTTP_404_NOT_FOUND)
        headers = {"Cache-Control": "private, no-store"} if compact else None
        return Response(_serialize_content_factory_run(run, include_admission=True), status=status.HTTP_200_OK, headers=headers)

    def patch(self, request, run_id: str):
        from startup_updates.worker_progress import apply_pulse_progress

        return apply_pulse_progress(request, run_id)

    def put(self, request, run_id: str):
        from .run_owned_observations import maybe_receive_owned_observation
        observation = maybe_receive_owned_observation(request.data, run_id=run_id, expected_kind="run_snapshot")
        if observation is not None:
            return observation
        from .setup_delivery_receiver import is_setup_delivery, receive_setup_delivery
        if not isinstance(request.data, dict) or is_setup_delivery(request.data):
            return receive_setup_delivery(request.data, expected_kind="run_snapshot", path_run_id=run_id)
        from .run_ownership import RunOwnershipConflict, prepare_owned_callback
        try:
            prepare_owned_callback(request.data, run_id)
        except RunOwnershipConflict:
            return Response({"error": "run_admission_mismatch", "retryable": True}, status=409)
        response = self._put_legacy(request, run_id=run_id)
        if (isinstance(request.data, dict) and request.data.get("workflow") == "startup_monthly_update"
                and str(request.data.get("status") or "") in {"completed", "failed", "cancelled", "denied"}):
            # A finished Pulse run releases the next month the founder queued.
            from startup_updates.run_queue import promote_after_run_ended
            promote_after_run_ended(ContentFactoryRun.objects.select_related("organization").filter(run_id=run_id).first())
        return response

    @guarded_service_write("config_write", only_repository=True, portable=True, cancellation_receipts=True, observation_fallback=True)
    def _put_legacy(self, request, run_id: str):
        return _apply_run_snapshot(run_id, {**request.data, "pulse_execution_token": request.headers.get("X-Pulse-Execution-Token")},
            ack=request.headers.get("X-Run-Sync-Response", "").strip().lower() == "ack")


def _apply_cancellation_receipt(run_id, payload):
    """Record a worker cancellation against saved tenant identity, granting no writes.

    Only cancellation metadata is consumed. Incoming repository/configuration,
    tokens, targets, proof and run-request identity remain discarded.
    """
    from .run_observations import _observations
    from .snapshot_meaning import final_refusal
    from .website_operations import observe_workflow_status
    from .run_reconciliation import authoritative_run
    if authoritative_run(ContentFactoryRun.objects.filter(run_id=run_id).first()):
        return Response({"error": "owned_cancellation_requires_typed_events", "retryable": True, "run_id": run_id}, status=409)
    with transaction.atomic():
        run = ContentFactoryRun.objects.select_for_update().filter(run_id=run_id).first()
        if run is None:
            return Response({"error": "Run not found", "run_id": run_id}, status=404)
        request = payload.get("run_request") if isinstance(payload.get("run_request"), dict) else {}
        domain = str(payload.get("domain") or request.get("domain") or "").strip().casefold()
        expected = str(run.domain or "").strip().casefold()
        if (not domain or domain != expected or (request.get("domain") and str(request["domain"]).strip().casefold() != expected)
                or (payload.get("run_id") and payload["run_id"] != run_id)
                or (request.get("run_id") and request["run_id"] != run_id)):
            return Response({"code": "website_scope_mismatch", "detail": "Cancellation receipt does not match the saved run domain.", "run_id": run_id, **final_refusal()}, status=409)
        incoming = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        metadata = _observations({key: incoming[key] for key in (
            "cancelled_at", "cancellation", "cleanup", "cleanup_pending", "remote_cleanup_pending", "mirror_rejection",
        ) if key in incoming})
        from .article_publication_evidence import cancellation_result
        try:
            preserved = cancellation_result(run, incoming)
        except (ValueError, TypeError):
            return Response({"code": "cancellation_scope_mismatch", "run_id": run_id, **final_refusal()}, status=409)
        # Why it stopped and who asked (IF-20): the backend's own saved value wins
        # over the worker's; a receipt carrying neither records unspecified/system.
        from .run_cancellation import receipt_cancellation_fields
        reasons = receipt_cancellation_fields(preserved, incoming)
        run.status, run.current_step, run.resume_available = "cancelled", "cancelled", False
        run.error = str(payload.get("error") or run.error or "Cancelled.")[:2000]
        run.result = {**preserved, **metadata, **reasons, "status": "cancelled", "cancelled": True,
            "cancellation_receipt": {"status": "recorded", "received_at": timezone.now().isoformat(), "repository_authority": False}}
        run.save(update_fields=["status", "current_step", "resume_available", "error", "result", "updated_at"])
        observe_workflow_status(run, {"status": "cancelled"})
        parent_id = (run.run_request or {}).get("first_article_goal_operation_id")
        if parent_id:
            from .website_first_article_refunds import wake_settlement
            transaction.on_commit(lambda: wake_settlement(parent_id=parent_id,
                organization_id=run.organization_id, child_run_id=run.run_id), robust=True)
        response = _serialize_content_factory_run(run)
        response["sync_status"] = "cancellation_recorded"
        return Response(response, status=200)


def _attach_p2_editorial_conflict(run, data, *, ack=False):
    if (not getattr(settings, "ARTICLES_DISPATCH_RELIABILITY_ENABLED", False) or run is None
            or run.status not in DURABLE_ACTIVE_RUN_STATUSES or not run.organization_id
            or _normalize_content_factory_domain(data.get("domain")) != _normalize_content_factory_domain(run.domain)):
        return None
    from core.models import User
    from founder_tools.services import user_may_use_organization
    requester_id = _mapping(run.run_request).get("roo_points_requested_by_user_id")
    user = User.objects.filter(pk=requester_id).first() if requester_id else None
    allowed = user is not None and user_may_use_organization(user, run.organization)
    if not allowed and user is not None:
        try:
            from founder_tools.startup_team import member_may_use_run
        except ImportError:
            member_may_use_run = None
        if member_may_use_run is not None:
            allowed = bool(member_may_use_run(user, run))
    if not allowed:
        return None
    payload = _serialize_content_factory_run_ack(run) if ack else _serialize_content_factory_run(run)
    return Response({**payload, "sync_status": "attached_existing"}, status=status.HTTP_200_OK)


def _record_p2_pull_request(run, previous_url):
    current = _mapping(run.result).get("pr_url")
    if not current or current == previous_url or not run.organization_id:
        return
    try:
        from .failure_policy_engine import record_pull_request
    except ImportError:
        return
    record_pull_request(run.organization, pr_url=current, run=run)


def _apply_run_snapshot(run_id, payload, *, ack=False):
    from .run_owned_observations import maybe_receive_owned_observation
    observation = maybe_receive_owned_observation(payload, run_id=run_id, expected_kind="run_snapshot")
    if observation is not None:
        return observation
    from .snapshot_meaning import final_refusal
    existing_run = ContentFactoryRun.objects.filter(run_id=run_id).first()
    payload = sanitize_json_for_postgres(dict(payload))
    payload["run_id"] = run_id
    serializer = ContentFactoryRunSyncSerializer(data=payload)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    step_states = data.get("step_states", {}) or {}
    incoming_status = str(data.get("status") or "").strip()
    active_retry_snapshot = bool(
        existing_run is not None
        and existing_run.status
        in {
            ContentFactoryRunStatus.BLOCKED,
            ContentFactoryRunStatus.DENIED,
            ContentFactoryRunStatus.FAILED,
        }
        and existing_run.workflow in ARTICLE_WORKFLOWS
        and incoming_status in DURABLE_ACTIVE_RUN_STATUSES
        and (active_retry_signal(payload, data.get("result")) or (
            execution_version(data) is not None
            and data["generation"] > int((existing_run.result or {}).get("generation", -1))
        ))
    )

    if (
        existing_run is not None
        and existing_run.status == ContentFactoryRunStatus.CANCELLED
        and data.get("status") != ContentFactoryRunStatus.CANCELLED
    ):
        return Response(
            {
                "error": "run_cancelled",
                "detail": "This run was cancelled and cannot accept more workflow updates.",
                "run_id": run_id,
                "status": existing_run.status,
                "retryable": False,
            },
            status=status.HTTP_409_CONFLICT,
        )

    if (
        existing_run is not None
        and _is_terminal_run_status(existing_run.status)
        and incoming_status not in {
            ContentFactoryRunStatus.COMPLETED,
            ContentFactoryRunStatus.FAILED,
            ContentFactoryRunStatus.BLOCKED,
            ContentFactoryRunStatus.DENIED,
            ContentFactoryRunStatus.CANCELLED,
        }
        and not _article_system_setup_snapshot_is_current_retry(
            existing_run=existing_run,
            data=data,
            raw_payload=payload if isinstance(payload, dict) else {},
        )
        and not active_retry_snapshot
    ):
        response_payload = (_serialize_content_factory_run_ack(existing_run) if ack
                            else _serialize_content_factory_run(existing_run))
        response_payload["sync_status"] = "ignored_terminal_state"
        return Response(response_payload, status=status.HTTP_200_OK)

    max_attempts = 3 if connection.vendor == "sqlite" else 1
    for attempt_number in range(1, max_attempts + 1):
        try:
            run, created = _sync_content_factory_run_snapshot(
                run_id=run_id,
                data=data,
                step_states=step_states,
            )
            break
        except EditorialRunConflict as exc:
            # Content Factory keeps only the code when it fails the run, so name
            # the guard here (a fixed message, never article or founder text).
            logger.warning("content_factory_editorial_run_conflict run_id=%s workflow=%s guard=%s field=%s",
                run_id, str(data.get("workflow") or "")[:80], str(exc)[:200],
                str(getattr(exc, "guard_field", "") or "-")[:80])
            from django.conf import settings
            if getattr(settings, "ARTICLES_DISPATCH_RELIABILITY_ENABLED", False):
                attached = _attach_p2_editorial_conflict(existing_run, data, ack=ack)
                if attached is not None:
                    return attached
            return Response(
                {"error": "editorial_run_conflict", "code": "editorial_run_conflict", "detail": str(exc), "run_id": run_id,
                 **final_refusal()},
                status=status.HTTP_409_CONFLICT,
            )
        except OperationalError as exc:
            if not _is_retryable_sqlite_lock(exc) or attempt_number == max_attempts:
                raise
            logger.warning(
                "Retrying Content Factory run sync for %s after SQLite lock (%s/%s).",
                run_id,
                attempt_number,
                max_attempts,
            )
            time.sleep(0.25 * attempt_number)

    response_payload = _serialize_content_factory_run_ack(run) if ack else _serialize_content_factory_run(run)
    response_payload["sync_status"] = (
        "unchanged"
        if getattr(run, "_content_factory_sync_unchanged", False)
        else "created"
        if created
        else "updated"
    )
    from .first_article_entitlement import settle_entitlement_for_run
    settle_entitlement_for_run(run)
    if run.status == ContentFactoryRunStatus.COMPLETED:
        from content_factory.vibe_marketing_views import _persist_completed_article_memory_if_possible
        from startup_updates.completion import record_completion

        _persist_completed_article_memory_if_possible(run)
        record_completion(run)
    return Response(
        response_payload,
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )

class ContentFactoryRunValleyJobView(APIView):
    """
    Track active Valley Celery jobs for a durable run.

    POST /api/content-factory/runs/<run_id>/valley-jobs
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    @transaction.atomic
    def post(self, request, run_id: str):
        run = ContentFactoryRun.objects.select_for_update().filter(run_id=run_id).first()
        if not run:
            return Response({"error": "Run not found"}, status=status.HTTP_404_NOT_FOUND)

        from .run_reconciliation import authoritative_run
        if authoritative_run(run):
            return Response({"code": "owned_execution_requires_typed_observation",
                "detail": "Read the current typed execution history for this run."}, status=409)

        serializer = ContentFactoryRunValleyJobSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        job_id = serializer.validated_data["job_id"]
        transition = serializer.validated_data["transition"]
        reason = serializer.validated_data.get("reason") or ""

        meta = _content_factory_run_meta(run)
        tracked_job_ids = [
            str(item).strip()
            for item in list(meta.get("tracked_job_ids") or [])
            if str(item).strip()
        ]
        if transition in {"queued", "started"}:
            if job_id not in tracked_job_ids:
                tracked_job_ids.append(job_id)
        elif transition == "finished":
            tracked_job_ids = [item for item in tracked_job_ids if item != job_id]

        meta["tracked_job_ids"] = tracked_job_ids
        meta["last_tracked_job_transition"] = {
            "job_id": job_id,
            "transition": transition,
            "reason": reason,
            "recorded_at": timezone.now().isoformat(),
        }
        _set_content_factory_run_meta(run, meta)
        run.save(update_fields=["result", "updated_at"])

        return Response(
            {
                "run_id": run_id,
                "job_id": job_id,
                "transition": transition,
                "tracked_job_ids": tracked_job_ids,
            },
            status=status.HTTP_200_OK,
        )


class ContentFactoryRunPreviewView(View):
    """
    Public signed preview for any run with a stored content package.

    GET /api/content-factory/runs/<run_id>/preview?sig=...
    """

    def get(self, request, run_id: str):
        signature = str(request.GET.get("sig") or "").strip()
        if not signature:
            return HttpResponse(
                render_content_preview_error_page(
                    title="Preview unavailable",
                    message="This preview link is missing its signature.",
                ),
                status=403,
                content_type="text/html; charset=utf-8",
            )

        try:
            validate_content_factory_preview_signature(run_id, signature)
        except signing.SignatureExpired:
            return HttpResponse(
                render_content_preview_error_page(
                    title="Preview link expired",
                    message="This content preview link has expired. Ask Roo to generate a fresh one from Slack.",
                ),
                status=410,
                content_type="text/html; charset=utf-8",
            )
        except signing.BadSignature:
            return HttpResponse(
                render_content_preview_error_page(
                    title="Preview unavailable",
                    message="This content preview link is invalid.",
                ),
                status=403,
                content_type="text/html; charset=utf-8",
            )

        run = ContentFactoryRun.objects.filter(run_id=run_id).first()
        if not run:
            return HttpResponse(
                render_content_preview_error_page(
                    title="Preview unavailable",
                    message="The requested content preview could not be found.",
                ),
                status=404,
                content_type="text/html; charset=utf-8",
            )

        content_package = _content_package_from_run(run)
        if not content_package:
            return HttpResponse(
                render_content_preview_error_page(
                    title="Preview unavailable",
                    message="This run does not have a stored content package yet.",
                ),
                status=404,
                content_type="text/html; charset=utf-8",
            )

        return HttpResponse(
            render_content_preview_page(
                domain=run.domain,
                content_package=content_package,
            ),
            content_type="text/html; charset=utf-8",
        )


class ContentFactoryRunArtifactsView(APIView):
    """
    GET artifact manifest for a durable run snapshot.

    GET /api/content-factory/runs/<run_id>/artifacts
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request, run_id: str):
        run = ContentFactoryRun.objects.filter(run_id=run_id).first()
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


class ContentFactoryRunControlView(APIView):
    """
    Control approval and resume metadata for durable runs.

    POST /api/content-factory/runs/<run_id>/approve
    POST /api/content-factory/runs/<run_id>/deny
    POST /api/content-factory/runs/<run_id>/resume
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request, run_id: str, action: str):
        from .run_reconciliation import authoritative_run
        run = ContentFactoryRun.objects.filter(run_id=run_id).first()
        if authoritative_run(run):
            return Response({"code": "owned_run_requires_user_control", "retryable": False,
                "detail": "Use the current account's run controls or the scoped execution-ticket endpoint."}, status=409)
        return self._post_legacy_control(request, run_id=run_id, action=action)

    @guarded_service_write("publish", remote_actions={"promote-bundle", "publish-pr"})
    def _post_legacy_control(self, request, run_id: str, action: str):
        from integrations.services.article_generation import ArticleGenerationError, publish_article_as_pr
        from content_factory.models import ContentFactoryJob

        serializer = ContentFactoryRunControlSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        actor = serializer.validated_data.get("actor") or "content-factory"

        run = ContentFactoryRun.objects.filter(run_id=run_id).first()
        job = ContentFactoryJob.objects.filter(job_id=run_id).first()

        if action in {"promote-bundle", "publish-pr"}:
            if not run and not job:
                return Response({"error": "Run not found"}, status=status.HTTP_404_NOT_FOUND)

            try:
                effective_slack_user_id = str((job.slack_user_id if job else None) or "").strip() or None
                requested_by_slack_user_id = (
                    str(((job.request_meta or {}) if job else {}).get("requested_by_slack_user_id") or "").strip()
                )
                if requested_by_slack_user_id == str(effective_slack_user_id or "").strip():
                    requested_by_slack_user_id = ""

                publish_kwargs = {
                    "slack_user_id": effective_slack_user_id,
                    "domain": ((job.domain if job else None) or (run.domain if run else None)),
                    "slack_channel_id": (job.slack_channel_id if job else ""),
                    "slack_thread_ts": (job.slack_thread_ts if job else ""),
                    "slack_root_message_ts": (job.slack_root_message_ts if job else ""),
                }
                if requested_by_slack_user_id:
                    publish_kwargs["requested_by_slack_user_id"] = requested_by_slack_user_id

                result = publish_article_as_pr(run_id, **publish_kwargs)
                return Response(result, status=status.HTTP_200_OK)
            except ArticleGenerationError as exc:
                return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)

        if not run:
            return Response({"error": "Run not found"}, status=status.HTTP_404_NOT_FOUND)

        if action == "approve":
            run.approval_state = ContentFactoryApprovalState.APPROVED
            run.status = ContentFactoryRunStatus.RUNNING
        elif action == "deny":
            run.approval_state = ContentFactoryApprovalState.DENIED
            run.status = ContentFactoryRunStatus.DENIED
        elif action == "resume":
            run.resume_available = True
            if run.status in {
                ContentFactoryRunStatus.FAILED,
                ContentFactoryRunStatus.BLOCKED,
                ContentFactoryRunStatus.DENIED,
            }:
                run.status = ContentFactoryRunStatus.QUEUED
            if run.workflow == "article_system_setup":
                current_step = str(request.data.get("current_step") or request.data.get("step") or run.current_step or "queued").strip()
                resume_generation = _article_system_setup_resume_generation(run.result or {}) + 1
                run.result = _clear_article_system_setup_retry_state(
                    run.result or {},
                    current_step=current_step,
                    resume_generation=resume_generation,
                )
                run.current_step = current_step
                run.resume_available = False
                run.error = ""
        else:
            return Response({"error": "Unsupported action"}, status=status.HTTP_400_BAD_REQUEST)

        run.save(update_fields=["approval_state", "status", "current_step", "resume_available", "result", "error", "updated_at"])
        return Response(
            {
                "run_id": run_id,
                "action": action,
                "actor": actor,
                "status": run.status,
                "approval_state": run.approval_state,
                "resume_available": run.resume_available,
            },
            status=status.HTTP_200_OK,
        )
