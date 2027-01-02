import json
import logging
import os
import time
from datetime import date as calendar_date, datetime, timedelta, timezone as datetime_timezone
from typing import Optional

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import OperationalError, connection, transaction
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from founder_tools.my_startup.links import marketing_delivery_url

from content_factory import article_pictures
from content_factory.article_system import resolve_article_system
from content_factory.authors import org_config_author_payload
from content_factory.article_voice import article_voice_for_dispatch
from content_factory.editorial_catalog import catalog_payload, public_strategy
from content_factory.editorial_run_state import EditorialRunConflict, merge_editorial_run_snapshot
from content_factory.dispatch_binding import bind_dispatch_token_run, bind_portable_dispatch_snapshot, require_our_article
from content_factory.github_webhook import process_github_event, verify_github_signature
from content_factory.models import (
    ArticlePublishStatus,
    ContentFactoryHealingRecord,
    GeneratedComponent,
    OrganizationContentConfig,
    WebsiteBaselineSnapshot,
    WebsiteDesignSnapshot,
)
from content_factory.run_state import (
    execution_version, stale_execution_event, merge_reliability_fields, RELIABILITY_FIELDS,
    ACTIVE_RUN_STATUSES as DURABLE_ACTIVE_RUN_STATUSES,
    ARTICLE_WORKFLOWS,
    active_retry_signal,
    clear_obsolete_active_run_blockers,
)
from content_factory.serializers import ContentFactoryHealingRecordSerializer
from content_factory.topic_metrics import keyword_measurement_defaults, velocity_snapshot_defaults
from content_factory.website_contract import WebsiteAuthorityError
from core.permissions import HasRooApiKey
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


def _worker_article_admission_response(request):
    """Whether an article may be written right now, for the writer: asked again before every paid step."""
    from core.actor_ids import actor_ids_for_user
    from integrations.services.github_installations import resolve_user_for_actor_id
    from content_factory.activation import article_capabilities, writer_context
    from content_factory.portable_drafts import explicit_portable_request

    data = dict(request.query_params.items())
    domain = _normalize_content_factory_domain(data.get('domain') or '')
    actor = str(data.get('requested_by_slack_user_id') or data.get('slack_user_id') or '').strip()
    if not domain or not actor:
        return Response({'code': 'article_admission_scope_required', 'detail': 'Domain and founder actor are required.'}, status=400)
    user = resolve_user_for_actor_id(actor)
    if user is None or actor not in actor_ids_for_user(user):
        return Response({'code': 'article_admission_actor_invalid', 'detail': 'A valid founder actor is required.'}, status=403)
    try:
        context = writer_context(user, domain)
    except PermissionError as exc:
        return Response({'code': 'article_admission_owner_invalid', 'detail': str(exc)}, status=403)
    capabilities = article_capabilities(domain=domain)
    # Every article is written for MLAI Chat. What asks for anything else is from before.
    allowed = explicit_portable_request(data) and capabilities.get('canGeneratePortableDraft')
    if data.get('article_only_reader') == '1':
        # Only the scoped worker admission can opt in. Never change an older
        # client's strict capabilities object or implicitly approve a customer.
        from .reviewed_article import can_use_article_only_reader
        if not allowed or not can_use_article_only_reader(context, user):
            return Response({'code': 'article_only_reader_unavailable'}, status=403,
                            headers={'Cache-Control': 'private, no-store'})
        capabilities = {**capabilities, 'canUseArticleOnlyReader': True}
    body = {'domain': context.organization.domain, 'github_repo': '', 'articleCapabilities': capabilities,
            'delivery_mode': 'content_only',
            'expected_source_sha': str(data.get('expected_source_sha') or data.get('source_sha') or data.get('repo_head_sha') or '').lower()}
    if not allowed:
        body.update({'code': 'article_system_setup_blocked', 'reasonCode': capabilities.get('reasonCode'),
                     'detail': capabilities.get('reason')})
    return Response(body, status=200 if allowed else 409, headers={'Cache-Control': 'private, no-store'})


class ContentFactoryOrgConfigView(APIView):
    """What the writer reads about a startup before it researches or writes."""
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
        Lookup org config by domain or github_repo query param.
        Returns 404 if organization not found.
        """
        if request.query_params.get('article_admission') == '1':
            return _worker_article_admission_response(request)
        domain = request.query_params.get('domain')
        github_repo = request.query_params.get('github_repo')
        org = None

        # 1. Resolve by domain FIRST — it is the authoritative tenant key.
        #    (github_repo used to be tried first, so a stale scan hint or a repo
        #    shared across two of a founder's companies could silently bind a run
        #    to a DIFFERENT company's org, including its GitHub token + publish
        #    target.)
        domain_org = None
        if domain:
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
        from .website_contract import safe_template_seed
        from .website_research import dispatch_snapshot
        reviewed = dispatch_snapshot(org, config)
        approved = reviewed.get("accepted_profile", {})
        response_data = {
            **reviewed,
            'org_id': org.id,
            'org_name': org.name,
            'domain': org.domain,
            'competitors': approved.get("competitors", org.competitors),
            'seed_keywords': approved.get("seed_keywords", org.seed_keywords),
            'connected_slack_user_id': config.connected_slack_user_id if config else None,
            'default_timezone': config.default_timezone if config else "",
            'daily_discovery_enabled': config.daily_discovery_enabled if config else False,
            'daily_discovery_priority': config.daily_discovery_priority if config else 0,
            'article_template': safe_template_seed(config.article_template)[0] if config else None,
            'design_guide': safe_template_seed(config.design_guide)[0] if config else None,
            'resource_prompt': safe_template_seed(config.resource_prompt)[0] if config else None,
            'template_status': {field: safe_template_seed(getattr(config, field))[1]
                for field in ('article_template', 'design_guide', 'resource_prompt')} if config else {},
            'company_context': approved.get("company_context", config.company_context if config else None),
            # The founder's own description, apart from the overview above that we make
            # ourselves: content-factory lets an article name what the startup offers with it.
            'startup': own_words(org, config),
            # What the founder wants in every article. They read these rules in the app and can take each one back.
            'editorial_feedback_hints': learned.rules(org),
            # A research of topics asks what people search for there.
            'country': market(org.founder_companies.exclude(location='').values_list('location', flat=True).first(), org.domain),
            'github_repo': config.github_repo if config else None,
            'article_delivery_mode': config.article_delivery_mode if config else None,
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
            # From here to the design snapshot: what the older website setup saved. The writer
            # stops asking for it with its own next release, and it goes then.
            'repo_head_sha': (config.last_scanned_sha if config else None),
            'commit_sha': (config.last_scanned_sha if config else None),
            'scan_completed_at': (
                config.last_scanned_at.isoformat() if config and config.last_scanned_at else None
            ),
            'scan_request_fingerprint': (config.scan_request_fingerprint if config else ''),
            'article_system_setup_cache': (config.article_system_setup_cache if config else {}),
            'scan_artifact_cache': (config.scan_artifact_cache if config else {}),
            'framework_component_specs': (config.framework_component_specs if config else {}),
            'use_component_library': (config.use_component_library if config else False),
            'article_component_library': article_component_library,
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
        # How the pictures of this startup look (docs/website-adapter.md). None for one whose pictures are ordered the older way.
        response_data["article_pictures"] = article_pictures.for_writer(org)
        response_data.update(catalog_payload(config.pillar_strategy if config else {}))
        return Response(response_data, status=status.HTTP_200_OK)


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
    """The page behind a button of a daily research letter. Its signed address names what the founder wants."""

    authentication_classes = []
    permission_classes = []

    def get(self, request):
        return self._answer(request, may_ask=True)

    def post(self, request):
        return self._answer(request, may_ask=False)

    def _answer(self, request, *, may_ask: bool):
        from integrations.services.notification_adapters import (
            TopicNotStarted,
            _founder_tools_run_url,
            handle_automation_action_token,
            preview_automation_action_token,
        )

        token = str(request.query_params.get("token") or request.data.get("token") or "").strip()
        if not token:
            return Response({"error": "token is required"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            preview = preview_automation_action_token(token) if may_ask else {}
            if preview.get("confirmation_required"):
                return render(request, "content_factory/automation_action_confirm.html", {"token": token, **preview})
            result = handle_automation_action_token(token)
        except signing.BadSignature:
            return Response({"error": "Invalid or expired action token"}, status=status.HTTP_400_BAD_REQUEST)
        except TopicNotStarted as exc:
            return HttpResponseRedirect(exc.url)
        except Exception as exc:
            logger.warning("Research automation action failed: %s", exc)
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        run_url = _founder_tools_run_url(result.get("job_id"))
        if run_url:
            return HttpResponseRedirect(run_url)
        return render(request, "content_factory/automation_action_complete.html", {"result": result})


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


TERMINAL_RUN_STATUSES = {
    ContentFactoryRunStatus.FAILED,
    ContentFactoryRunStatus.BLOCKED,
    ContentFactoryRunStatus.DENIED,
    ContentFactoryRunStatus.CANCELLED,
}


def _is_terminal_run_status(value: str) -> bool:
    return str(value or "").strip() in TERMINAL_RUN_STATUSES


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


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
    bind_dispatch_token_run(client_request_id=data.get("client_request_id"), remote_run_id=run_id, authenticated_payload=data)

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
    if error_code.upper() == "RUN_BUDGET_EXHAUSTED":
        resume_available = False
        failure = {**failure, "code": error_code, "retryable": False, "next_action": "inspect_usage_and_explicitly_raise_limit"}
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
    - topic_selection: Research complete, its topics can be chosen in MLAI Chat
    - research_empty: A scheduled research that found nothing new
    - content_ready: An article is written
    - website_baseline_complete: The numbers about a startup's website
    - generation_failed: A run stopped
    - article_admission_attention: Non-terminal article-start observation, no refund/retry decision
    - discovery_progress, article_progress: How far a run is, which its own snapshot tells too
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def post(self, request):
        from .run_events import is_run_events, receive_run_events
        if is_run_events(request.data):
            # Observation only: events append to the run's own log and never
            # change its status, billing or approval.
            return receive_run_events(request.data)
        data = request.data.copy() if isinstance(request.data, dict) else {}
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
        bind_dispatch_token_run(client_request_id=data.get("client_request_id"), remote_run_id=run_id, authenticated_payload=data)
        try:
            version = execution_version(data)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=400)
        with transaction.atomic():
            try:
                require_our_article(ContentFactoryRun.objects.select_for_update().filter(run_id=run_id).first(), data)
            except WebsiteAuthorityError as exc:
                return Response({**exc.as_dict(), "run_id": run_id}, status=exc.status)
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
        elif event_type == 'research_empty':
            return self._handle_research_empty(data)
        elif event_type == 'content_ready':
            return self._handle_content_ready(data)
        elif event_type == 'website_baseline_complete':
            return self._handle_website_baseline_complete(data)
        elif event_type in {'generation_failed', 'error'}:
            return self._handle_generation_failed(data)
        elif event_type == 'article_admission_attention':
            return _record_article_admission_attention(data)
        elif event_type in {'discovery_progress', 'article_progress'}:
            # The run's own snapshot tells how far it is.
            return Response({'status': 'received', 'message': f'{event_type} callback processed', 'job_id': job_id},
                            status=status.HTTP_200_OK)
        logger.warning(f"Unknown event_type: {event_type}")
        return Response({'status': 'ignored', 'message': f'Unknown event_type: {event_type}'}, status=status.HTTP_200_OK)

    def _job(self, data, **fields):
        """The job of a message, with who asked for it and the daily research it belongs to.

        Returns ``(job, notification_context)``.
        """
        from content_factory.models import ContentFactoryJob
        from integrations.services.notification_adapters import normalize_notification_context, resolve_automation_run

        job, _created = ContentFactoryJob.objects.update_or_create(job_id=data.get('job_id'), defaults={
            'domain': data.get('domain') or '', 'slack_user_id': data.get('slack_user_id') or '', **fields})
        meta = dict(job.request_meta or {})
        asked_by = str(data.get('requested_by_slack_user_id') or '').strip()
        if asked_by:
            meta['requested_by_slack_user_id'] = asked_by
        notification_context = normalize_notification_context(data.get('notification_context'))
        if notification_context:
            meta['notification_context'] = notification_context
            automation_run = resolve_automation_run(notification_context)
            if automation_run:
                meta.setdefault('trigger_source', 'research_automation')
                meta['automation_id'] = str(automation_run.automation_id)
                meta['automation_run_id'] = str(automation_run.id)
                meta.update({key: value for key, value in (automation_run.request_payload or {}).items()
                             if key in {'user_email', 'recipient_user_id'}})
        if meta != (job.request_meta or {}):
            job.request_meta = meta
            job.save(update_fields=['request_meta', 'updated_at'])
        return job, notification_context

    def _tell_in_slack(self, job, data, message):
        """One plain message to whoever asked, when they use Slack. MLAI Chat shows everybody the same."""
        from core.actor_ids import is_internal_actor_id
        from integrations.services.slack import SlackService

        recipient = str(data.get('requested_by_slack_user_id') or (job.request_meta or {}).get('requested_by_slack_user_id')
                        or data.get('slack_user_id') or '').strip()
        if not recipient or is_internal_actor_id(recipient):
            return
        try:
            SlackService.send_dm(recipient, message)
        except Exception as exc:
            logger.warning("Failed to tell %s about job %s: %s", recipient, job.job_id, exc)

    def _handle_topic_selection(self, data):
        """Research is done: its topics are kept, and whoever waits for them hears about it."""
        from founder_tools.my_startup.links import frontend_origin
        from integrations.services.article_generation import maybe_auto_refund_terminal_failure
        from integrations.services.notification_adapters import resolve_automation_run, send_topic_selection
        from integrations.utils import normalize_domain

        domain = data.get('domain') or ''
        selection = _mapping(data.get('selection'))
        if not selection.get('options') and selection.get('selected_keyword'):
            selection = {**selection, 'options': [dict(selection)]}
        options = selection.get('options') or []
        job, notification_context = self._job(
            data, status='awaiting_confirmation', selected_keyword=selection.get('selected_keyword', ''),
            selection_reason=selection.get('selection_reason', ''), selection_data=selection)
        logger.info("Topic selection recorded for job %s: %s options found", job.job_id, len(options))

        if not options and (job.request_meta or {}).get('roo_points_action') == 'content_island_topic_generation':
            reason = 'Research completed without usable topic options.'
            maybe_auto_refund_terminal_failure(job, error_code='EMPTY_RESEARCH_RESULT', error_message=reason)
            job.status = 'error'
            job.error_message = reason
            job.save(update_fields=['status', 'error_message', 'updated_at'])
            automation_run = resolve_automation_run(notification_context)
            if automation_run and normalize_domain(automation_run.automation.organization.domain) == normalize_domain(domain):
                automation_run.status = 'failed'
                automation_run.last_error = reason
                automation_run.save(update_fields=['status', 'last_error', 'updated_at'])
            return Response({'status': 'received', 'job_id': job.job_id, 'awaiting_confirmation': False,
                             'error_code': 'EMPTY_RESEARCH_RESULT'}, status=status.HTTP_200_OK)

        if options and notification_context:
            send_topic_selection(data)
        elif options:
            self._tell_in_slack(job, data, f"Your article topics for *{domain}* are ready. "
                                f"<{frontend_origin()}/my-startup/articles|Choose one in MLAI Chat> and we'll write it.")
        return Response({
            'status': 'received',
            'message': 'Topic selection callback processed',
            'job_id': job.job_id,
            'awaiting_confirmation': True,
        }, status=status.HTTP_200_OK)

    def _handle_research_empty(self, data):
        """A scheduled research night that found nothing new (B23).

        Content Factory completed the run empty. The paid slot gets its points
        back, the automation run completes, and no failure or alert is raised.
        Only a run the backend scheduled can arrive here; a founder-started run
        still fails as their ask.
        """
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
                job, error_code='NO_OPPORTUNITIES', error_message='Research found nothing new.')
            job.status = 'completed'
            job.error_message = ''
            job.save(update_fields=['status', 'error_message', 'updated_at'])
        deliveries = send_research_empty(data)
        logger.info('research_empty job=%s automation_run=%s reason=%s refunded=%s',
                    job_id, run.id, data.get('empty_reason'), refunded)
        return Response({'status': 'received', 'job_id': job_id, 'outcome': 'empty',
                         'refunded_points': refund_points if refunded else 0,
                         'notified': bool(deliveries)}, status=status.HTTP_200_OK)

    def _handle_content_ready(self, data):
        """An article is written. It is read, changed and published in MLAI Chat."""
        from html import escape
        from founder_tools.my_startup.links import frontend_origin
        from integrations.services.notification_adapters import _founder_tools_run_url, send_content_ready

        job, notification_context = self._job(data, status='completed', error_message='')
        logger.info("Article content is ready for job %s (%s)", job.job_id, job.domain)
        if notification_context:
            send_content_ready(data)
        else:
            title = escape(str(data.get('title') or data.get('topic') or 'Your article'), quote=False)
            link = _founder_tools_run_url(job.job_id) or f"{frontend_origin()}/my-startup/articles"
            self._tell_in_slack(job, data, f"*{title}* is ready for {job.domain}. <{link}|"
                                "Read it in MLAI Chat>, change anything you like and publish it when you want.")
        return Response({'status': 'received', 'message': 'Content ready callback processed', 'job_id': job.job_id},
                        status=status.HTTP_200_OK)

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

    def _handle_generation_failed(self, data):
        """A run stopped: how it ended, its points, and a word to whoever asked for it."""
        from content_factory.no_generic_stop import uncoded_failure_code
        from content_factory.startup_first_profile import is_first_topics
        from founder_articles.runs import marked
        from integrations.services.article_generation import maybe_auto_refund_terminal_failure
        from integrations.services.notification_adapters import send_error

        domain = data.get('domain') or ''
        error_message = data.get('error', data.get('error_message', 'Unknown error'))
        error_code = data.get('error_code') or _mapping(data.get('failure')).get('code') or uncoded_failure_code()
        try:
            refund_points = int(data.get('refund_points') or 0)
        except (TypeError, ValueError):
            refund_points = 0
        auto_refunded = bool(data.get('auto_refunded'))

        job, notification_context = self._job(data, status='error', error_message=f"[{error_code}] {error_message}")
        run = _sync_generation_callback_to_run(
            data=data,
            run_status=ContentFactoryRunStatus.FAILED,
            step_status=ContentFactoryStepStatus.FAILED,
        )
        workflow = data.get('workflow') or 'unknown'
        if workflow == 'unknown' and getattr(run, 'workflow', '') == 'auto_discovery':
            workflow = 'auto_discovery'
        logger.error("Generation failed for job %s run %s workflow=%s (%s): [%s] %s",
                     job.job_id, data.get('run_id') or job.job_id, workflow, domain, error_code, error_message)

        if workflow in {'auto_discovery', 'direct_generate', 'confirmed_topic'} and not auto_refunded:
            auto_refunded, refund_points = maybe_auto_refund_terminal_failure(
                job,
                error_code=error_code,
                error_message=error_message,
            )

        if notification_context:
            send_error(data)
        elif not marked(run) and not is_first_topics(run):
            # An article may still come of a run that stopped. Its founder hears it once that is ruled out (unwritten).
            # Nobody waits for a startup's first topics, and we ask for them again.
            if workflow == 'auto_discovery' and error_code == 'NO_OPPORTUNITIES':
                message = f"⚠️ *Research for {domain} didn't find viable topics yet*\n\n{error_message}"
                diagnostics = _format_discovery_diagnostics(_normalize_discovery_diagnostics(data.get('diagnostics')))
                if diagnostics:
                    message += f"\n\n{diagnostics}"
            elif workflow == 'auto_discovery':
                # The worker's own words only where they say what to add (plan F7).
                reason = error_message if error_code == 'VALIDATION_ERROR' else (
                    "Something went wrong on our side. You can start the research again.")
                message = f"❌ *Research failed for {domain}*\n\n{reason}"
            else:
                # Plan F7: never forward raw worker text (budget or usage
                # instructions meant for us). Staff get the run's own alert.
                message = (f"⚠️ *Roo couldn't finish this for {domain}.*\n\n"
                           "Our team has been told and will look at it. You don't need to do anything.")
            if auto_refunded and refund_points > 0:
                message += f"\n\nYour {refund_points} Roo points were refunded automatically."
            self._tell_in_slack(job, data, message)

        return Response({'status': 'received', 'message': 'Generation failed callback processed', 'job_id': job.job_id},
                        status=status.HTTP_200_OK)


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
            record_engagement(org, resume=False)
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
    """
    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request):
        from django.core.cache import cache
        from integrations.utils import normalize_domain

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


def _serialize_content_factory_run(run: ContentFactoryRun) -> dict:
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
        "result": run.result or {},
        "run_request": run.run_request or {},
        "step_states": steps,
        **{key: run.result[key] for key in RELIABILITY_FIELDS if key in (run.result or {})},
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
    }


def _serialize_content_factory_run_ack(run):
    """Serialize sync control fields without result or step/attempt traversal."""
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
        "island_research_refunded",
        "island_research_selection",
        "refunded_points",
        "article_admission_notice",
        "ops_alerts",
        "cancellation_reason",
        "cancelled_by",
        "draft_deleted_at",
    }
)


def _merge_django_owned_run_result(existing_result, incoming_result):
    """Keep local orchestration state that Content Factory cannot reproduce.

    Content Factory sends authoritative snapshots for its own result fields. What
    Django adds to them stays when an incoming snapshot leaves it out, and its
    billing and repair receipts stay authoritative even when reflected back.
    """

    from content_factory.article_publication_evidence import SETTLEMENT_RESULT_KEYS
    from .p2_foundation import P2_BACKEND_RESULT_KEYS
    existing = existing_result if isinstance(existing_result, dict) else {}
    incoming = incoming_result if isinstance(incoming_result, dict) else {}
    backend_merge_keys = {"article_cancellation_v1", "research_delivery_v1", "reviewed_settlement_v1", *SETTLEMENT_RESULT_KEYS, *P2_BACKEND_RESULT_KEYS,
        # R7 backend records (snapshot drift counter, run event log).
        "snapshot_drift_v1", "run_events_v1"}
    # Backend-authored receipts a worker snapshot never replaces: a non-empty local
    # value always wins (founder-journey alert receipts, cancellation reason/actor).
    local_wins_keys = {"ops_alerts", "cancellation_reason", "cancelled_by"}
    merged = {key: value for key, value in incoming.items() if key not in backend_merge_keys or key in existing}
    for key, value in existing.items():
        if key not in backend_merge_keys and key not in _DJANGO_OWNED_RUN_RESULT_KEYS:
            continue
        authoritative = key in local_wins_keys and value not in (None, "", {}, [])
        if authoritative or key in backend_merge_keys or (merged.get(key) in (None, "", {}, []) and value not in (None, "", {}, [])):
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
    return merged


def _merge_django_owned_run_request(existing_request, incoming_request, *, drift=None):
    """Retain backend billing history across worker snapshots.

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
    immutable = set(SCOPE_FIELDS) | {"delivery_mode", "requested_delivery_mode", "delivery_mode_confirmed"}
    existing = deepcopy(existing_request) if isinstance(existing_request, dict) else {}
    incoming = incoming_request if isinstance(incoming_request, dict) else {}
    # The founder's instructions originate only in the accepted request. Worker
    # snapshots cannot invent or replace them, including during reconciliation.
    backend_request_keys = P2_BACKEND_REQUEST_KEYS | {"reviewed_instructions", "reviewed_research", "settlement_policy"}
    if existing.get("reviewed_research"):
        backend_request_keys |= {
            "requested_topic_count", "preferred_audience_id", "expected_editorial_catalog_version",
            "custom_topic_seed", "custom_topic_title", "custom_topic_keyword", "custom_topic_context",
            "content_island", "content_island_slug", "content_island_name", "content_island_keyword",
            "content_island_context", "research_audience", "request_source", "daily_topic_policy",
            "notification_context", "requested_by_slack_user_id", "slack_user_id",
        }
    if existing.get("reviewed_instructions"):
        backend_request_keys |= {
            "topic", "target_keyword", "source_run_id", "topic_candidate_id", "custom_title",
            "author_id", "default_author_name", "default_author_profile", "context", "article_voice", "saved_article",
            "requested_by_slack_user_id", "slack_user_id",
        }
    incoming = {key: value for key, value in incoming.items() if key not in backend_request_keys}
    merged = {key: deepcopy(value) for key, value in incoming.items()
              if (not existing or key not in immutable or key in existing)
              and (not key.startswith("roo_points_") or key in existing)}

    def unset_as_none(value):
        # A content-only draft is saved with github_repo "" and the worker
        # reports the same absent repository as null.
        return None if value == "" else value

    for key, value in existing.items():
        if key in {"accepted_profile", "accepted_profile_revision"} or (
                existing.get("research_version") == 1 and key in {"company_id", "organization_id", "client_request_id",
                    "public_url", "site_revision", "research_version", "research_depth", "draft_only", "draft_mode", "persist"}):
            merged[key] = deepcopy(value)
            continue
        if key in immutable:
            if key in incoming and (refuses(key, value, incoming[key], drift, path="run_request.") if drift is not None
                                    else canonical_bytes(unset_as_none(incoming[key])) != canonical_bytes(unset_as_none(value))):
                conflict = EditorialRunConflict("Worker snapshots cannot change original article identity or delivery consent")
                # The field's name (never its value) for the refused-snapshot log.
                conflict.guard_field = key
                raise conflict
        elif key.startswith("roo_points_"):
            if key in incoming and (refuses(key, value, incoming[key], drift, path="run_request.") if drift is not None
                                    else incoming[key] != value):
                raise EditorialRunConflict("Worker snapshots cannot change backend billing history")
        elif key not in backend_request_keys:
            continue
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


def _apply_intake_after_commit(run):
    """Expose terminal review data without waiting for the next recovery sweep."""
    from . import startup_first_profile

    if run.status in startup_first_profile._TERMINAL:
        transaction.on_commit(lambda: startup_first_profile.apply_on_poll(run), robust=True)


def _sync_content_factory_run_snapshot(*, run_id: str, data: dict, step_states: dict):
    data = sanitize_json_for_postgres(data if isinstance(data, dict) else {})
    data["run_id"] = run_id
    step_states = sanitize_json_for_postgres(step_states if isinstance(step_states, dict) else {})
    with transaction.atomic():
        locked_runs = (
            ContentFactoryRun.objects.select_for_update()
            .prefetch_related("steps", "steps__attempt_history")
        )
        existing_run = locked_runs.filter(run_id=run_id).first()
        from .startup_intake_callbacks import pin_snapshot, IntakeSnapshotConflict
        intake_org = pin_snapshot(data, existing_run)
        created = False
        if existing_run is None:
            # A missing-row lock does not reserve a run id. Validate before
            # insertion, then merge again with the row returned by get_or_create
            # in case another callback created it first. The locking queryset
            # also locks that existing/race-winning row before reconciliation.
            data = merge_editorial_run_snapshot(None, data)
            data["run_request"] = _merge_django_owned_run_request({}, data.get("run_request"))
            from .website_research import run_owner
            existing_run, created = locked_runs.get_or_create(
                run_id=run_id,
                defaults={
                    **run_owner(data["run_request"], data["workflow"]),
                    "workflow": data["workflow"], "domain": data.get("domain") or "",
                    "status": data["status"], "run_request": data["run_request"],
                    **({"organization": intake_org} if intake_org is not None else {}),
                },
            )
            if not created and intake_org is not None and (
                    existing_run.organization_id != intake_org.pk or existing_run.workflow != data["workflow"]
                    or existing_run.run_request.get("client_request_id") != data["run_request"]["client_request_id"]):
                raise IntakeSnapshotConflict()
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
        if original_request.get("research_version") == 1:
            if (data["workflow"] != existing_run.workflow or data.get("domain") != existing_run.domain
                    or str(existing_run.organization_id) != str(original_request.get("organization_id"))):
                raise EditorialRunConflict("Website research identity changed.")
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
        data["run_request"] = _merge_django_owned_run_request(original_request, data.get("run_request"), drift=drift)
        if existing_run and stale_execution_event(existing_run.result, data, saved_status=existing_run.status):
            existing_run._content_factory_sync_unchanged = True
            return existing_run, False
        active_snapshot = str(data.get("status") or "").strip().lower() in DURABLE_ACTIVE_RUN_STATUSES
        if active_snapshot:
            data["error"] = ""
        data["result"] = _merge_django_owned_run_result(
            existing_run.result if existing_run is not None else {},
            data.get("result"),
        )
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
        if not created and _content_factory_run_snapshot_unchanged(existing_run, data=data, step_states=step_states):
            existing_run._content_factory_sync_unchanged = True
            from .island_research import refund_empty_or_failed_research
            if (existing_run.run_request or {}).get("settlement_policy") == "manual_topic_v1":
                # The delivery classifier takes the startup lock before the run lock.
                transaction.on_commit(lambda: refund_empty_or_failed_research(existing_run))
            else:
                refund_empty_or_failed_research(existing_run)
            if intake_org is not None:
                _apply_intake_after_commit(existing_run)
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
        if intake_org is not None:
            _apply_intake_after_commit(run)

    from .island_research import refund_empty_or_failed_research
    refund_empty_or_failed_research(run)
    from .no_generic_stop import alert_generic_stop
    alert_generic_stop(run)  # B10: staff hear about a generic stop at once.
    return run, created


def _settle_p2_run(run):
    if _mapping(run.result).get("error_code") == "TERMINAL_CODE_MISSING" and run.organization_id:
        from .founder_journey_alerts import queue_founder_journey_alert
        queue_founder_journey_alert(organization=run.organization, alert_reason="codeless_terminal", run=run)


class ContentFactoryRunView(APIView):
    """
    GET/PUT durable Content Factory run snapshots.

    GET /api/content-factory/runs/<run_id>
    PUT /api/content-factory/runs/<run_id>
    """

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request, run_id: str):
        from .run_read_projection import PULSE_WORKER_VIEW, load_pulse_worker_run

        rows = ContentFactoryRun.objects.filter(run_id=run_id)
        compact = request.query_params.get("view") == PULSE_WORKER_VIEW
        run = load_pulse_worker_run(rows) if compact else rows.first()
        if not run:
            return Response({"error": "Run not found"}, status=status.HTTP_404_NOT_FOUND)
        headers = {"Cache-Control": "private, no-store"} if compact else None
        return Response(_serialize_content_factory_run(run), status=status.HTTP_200_OK, headers=headers)

    def patch(self, request, run_id: str):
        from startup_updates.worker_progress import apply_pulse_progress

        return apply_pulse_progress(request, run_id)

    def put(self, request, run_id: str):
        if not isinstance(request.data, dict):
            return Response({"error": "A run snapshot must be an object."}, status=status.HTTP_400_BAD_REQUEST)
        payload = {**request.data, "run_id": run_id}
        if payload.get("status") == "cancelled" and not payload.get("event_type") and not payload.get("event"):
            # A stop is only recorded: nothing else that the message says is taken over.
            response = _apply_cancellation_receipt(run_id, payload)
        else:
            response = self._apply(request, run_id, payload)
        if (payload.get("workflow") == "startup_monthly_update"
                and str(payload.get("status") or "") in {"completed", "failed", "cancelled", "denied"}):
            # A finished Pulse run releases the next month the founder queued.
            from startup_updates.run_queue import promote_after_run_ended
            promote_after_run_ended(ContentFactoryRun.objects.select_related("organization").filter(run_id=run_id).first())
        return response

    def _apply(self, request, run_id: str, payload):
        from .portable_drafts import portable_run_update_allowed
        snapshot = {**request.data, "pulse_execution_token": request.headers.get("X-Pulse-Execution-Token")}
        ack = request.headers.get("X-Run-Sync-Response", "").strip().lower() == "ack"
        with transaction.atomic():
            saved = ContentFactoryRun.objects.select_for_update().filter(run_id=run_id)
            run = saved.first()
            if run is None:
                # The writer's first report can come before our own row knows the run's id, or just while it learns it.
                run = bind_portable_dispatch_snapshot(remote_run_id=run_id, payload=payload) or saved.first()
            if run is None:
                try:
                    require_our_article(run, payload)
                except WebsiteAuthorityError as exc:
                    return Response({**exc.as_dict(), "run_id": run_id}, status=exc.status)
            if portable_run_update_allowed(run, payload):
                # Nobody stops an article while its report is saved.
                return _apply_run_snapshot(run_id, snapshot, ack=ack)
        return _apply_run_snapshot(run_id, snapshot, ack=ack)


def _apply_cancellation_receipt(run_id, payload):
    """Record a worker cancellation against saved tenant identity, granting no writes.

    Only its proof and its time are consumed. Everything else that comes with it is discarded.
    """
    from .snapshot_meaning import final_refusal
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
        run.result = {**preserved, **reasons, "status": "cancelled", "cancelled": True,
            **({"cancelled_at": incoming["cancelled_at"]} if incoming.get("cancelled_at") else {}),
            "cancellation_receipt": {"status": "recorded", "received_at": timezone.now().isoformat()}}
        run.save(update_fields=["status", "current_step", "resume_available", "error", "result", "updated_at"])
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


def _apply_run_snapshot(run_id, payload, *, ack=False):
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
            attached = (_attach_p2_editorial_conflict(existing_run, data, ack=ack)
                        if getattr(exc, "allow_attachment", True) else None)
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
    if (run.workflow == "startup_autofill" and (run.run_request or {}).get("research_version") == 1
            and run.organization_id and _is_terminal_run_status(run.status)):
        from .website_research_jobs import wake_after_commit
        wake_after_commit(run.organization_id)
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
