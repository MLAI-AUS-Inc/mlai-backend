"""Narrow Chat-session facade; shared founder views own domain mutations."""
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from community_chat.authentication import CommunityChatAccountAuthentication
from community_chat.throttles import StartupThrottleMixin
from founder_tools.membership import companies_for_user
from founder_tools.models import VibeRaisingCompany
from founder_tools.serializers import FounderProfileSerializer
from founder_tools.services import get_or_create_founder_profile, user_may_use_organization
from founder_tools.views import FounderToolsCompanyView, FounderToolsActiveCompanyView
from integrations.api_views_connectors import ConnectorSourcesStatusView
from integrations.services.external_connectors import ConnectorConfigurationError
from startup_updates.evidence_outline import attach_evidence_outlines
from startup_updates.models import MonthlyUpdateDraft
from startup_updates.monthly_groups import requested_month
from vibe_raising import views as founder
from workflow_runs.models import ContentFactoryRun
from .people import attach_people
from .readers import private_organizations, record_restricted_reads, restrict_shared_updates
from .presentation import update_payload
from .publication import approved_updates, community_feed_order
from .lifecycle import delete_update, pulse_source_visible, source_capabilities, validate_generation_sources
from .source_preferences import source_preferences
from vibe_raising.financial_refresh_views import FinancialRefreshView, FinancialRefreshStatusView


# Featured picks read at most this many recent shared updates per request.
FEATURED_CANDIDATES = 120
# A startup's page shows at most this many updates (five years of monthly updates).
STARTUP_PAGE_UPDATES = 60


def enabled():
    return bool(getattr(settings, "COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED", False))


class ChatStartupAccess(StartupThrottleMixin):
    """Accept only revocable Chat sessions and require explicit company ownership."""
    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)
    requires_company = True

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not enabled():
            raise NotFound("Startup updates are not enabled yet.")
        self.company = None
        if self.requires_company:
            raw = founder._company_id_from_request(request)
            if not raw:
                raise ValidationError({"companyId": "Choose a startup."})
            try:
                self.company = get_object_or_404(
                    companies_for_user(request.user), pk=raw,
                )
            except (ValueError, TypeError, DjangoValidationError):
                raise NotFound("Startup not found.")
            supplied = [value for source in (request.query_params, request.data)
                        for key in ("companyId", "company_id")
                        for value in (source.getlist(key) if hasattr(source, "getlist") else [source.get(key)])
                        if value]
            try:
                if any(UUID(str(value)) != self.company.pk for value in supplied):
                    raise ValidationError({"companyId": "Request startup selections do not match."})
            except ValueError:
                raise ValidationError({"companyId": "Choose a valid startup."}) from None
            if self.company.organization_id and not user_may_use_organization(request.user, self.company.organization):
                raise NotFound("Startup not found.")
            run_id = kwargs.get("run_id")
            if run_id:
                runs = ContentFactoryRun.objects.filter(workflow=founder.STARTUP_UPDATE_WORKFLOW)
                if self.company.organization_id:
                    runs = runs.filter(
                        Q(organization_id=self.company.organization_id)
                        | Q(organization_id__isnull=True, domain=self.company.organization.domain)
                    )
                else:
                    runs = runs.none()
                get_object_or_404(runs, run_id=run_id)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class BootstrapView(ChatStartupAccess, APIView):
    passive_session_read = True
    startup_read_bucket = "bootstrap"
    requires_company = False

    def get(self, request):
        from community_chat.startup_dashboard import read_profile

        profile = (read_profile(request.user) if request.query_params.get("dashboard") == "1"
                   else get_or_create_founder_profile(request.user))
        from startup_updates.pulse_notifications import enabled as pulse_notices_enabled
        from founder_tools import update_viewers
        capabilities = {"manual": True, "generation": True, "community": True, "public": True,
                        "delete": True, "draftReadyPush": pulse_notices_enabled(),
                        # Apps may send "queue": true and read GET runs/.
                        "queueMonths": True, "runsList": True,
                        # Always on since 6 Dec 2026; kept for app builds that still check it.
                        "privateSharing": True, "inviteMinLevel": update_viewers.min_level(),
                        # Reading the founder journey creates nothing here, so Home may say what waits.
                        "passiveJourney": True}
        if getattr(settings, 'MY_STARTUP_TEAM_ENABLED', False):
            from founder_tools.startup_team import member_companies
            capabilities['hasStartupWorkspace'] = bool(companies_for_user(request.user).exists() or member_companies(request.user))
        return Response({
            "enabled": True, "accountId": str(request.user.community_chat_profile_id),
            "relayUrl": settings.COMMUNITY_CHAT_RELAY_URL,
            "profile": FounderProfileSerializer(profile, context={"startup_owner_only": True}).data,
            "capabilities": capabilities,
        })


class CompaniesView(ChatStartupAccess, FounderToolsCompanyView):
    requires_company = False


class RefreshFinancialsView(ChatStartupAccess, FinancialRefreshView):
    """Use the same owner-scoped refresh through revocable Chat authentication."""


class RefreshFinancialsStatusView(ChatStartupAccess, FinancialRefreshStatusView):
    """Keep financial polling in Chat's dedicated poll throttle bucket."""
    startup_read_bucket = "poll"


class ActiveCompanyView(ChatStartupAccess, FounderToolsActiveCompanyView):
    pass


class UpdatesView(ChatStartupAccess, founder.VibeRaisingMonthlyUpdateView):
    passive_session_read = True

    def get(self, request):
        # An update with nothing ever saved is a placeholder from a draft
        # that is waiting, running, failed or was cancelled. The runs list
        # reports that state; listing it here would make the month look done.
        if not self.company.organization_id:
            return Response({"updates": [], "nextOffset": None})
        drafts = MonthlyUpdateDraft.objects.filter(organization=self.company.organization).exclude(
            current_revision__isnull=True, published_revision__isnull=True,
        ).select_related("organization", "current_revision", "published_revision")
        month = requested_month(request.query_params.get("month"))
        if month:
            drafts = drafts.filter(month=month)
        drafts = drafts.order_by("-month", "-id")
        try:
            offset = max(0, int(request.query_params.get("offset", 0)))
        except (ValueError, TypeError, DjangoValidationError):
            raise ValidationError({"offset": "Use a nonnegative integer."})
        rows = list(drafts[offset:offset + 51])
        attach_evidence_outlines(rows[:50])
        payload = {"updates": [update_payload(row, user=request.user) for row in rows[:50]],
                   "nextOffset": offset + 50 if len(rows) > 50 else None}
        if request.query_params.get("dashboard") == "1" and offset == 0:
            from community_chat.startup_dashboard import reporting_timezone
            if zone := reporting_timezone(self.company.organization):
                payload["reportingTimezone"] = zone
        return Response(payload)

    def post(self, request):
        # Every save is a draft. Completion/rewards occur on exact-version approval.
        if request.data.get("saveMode") != "draft":
            raise ValidationError({"saveMode": "Save a draft before reviewing it."})
        return super().post(request)


class UpdateView(ChatStartupAccess, APIView):
    passive_session_read = True

    def delete(self, request, update_id):
        delete_update(organization=self.company.organization, update_id=update_id,
            revision_id=request.data.get("revisionId"), revision_hash=request.data.get("revisionHash"))
        return Response({"deleted": True, "updateId": update_id})

    def get(self, request, update_id):
        draft = get_object_or_404(MonthlyUpdateDraft.objects.select_related(
            "organization", "current_revision__snapshot", "published_revision__snapshot"
        ), pk=update_id, organization=self.company.organization)
        published = request.query_params.get("version") == "published"
        siblings = MonthlyUpdateDraft.objects.filter(
            organization=self.company.organization, month=draft.month,
        ).select_related("organization", "current_revision__snapshot", "published_revision__snapshot")
        if published and not draft.published_revision_id:
            raise NotFound("No approved version exists yet.")
        value = update_payload(draft, published=published, user=request.user)
        # Use the approved receipt, never the working draft's selected audience.
        if published and approved_updates("public").filter(pk=draft.pk).exists():
            value["publicUrl"] = request.build_absolute_uri(reverse("chat_startups_public_update", kwargs={"update_id": draft.pk}))
        preview = update_payload(draft, published=published, community=True)
        # The founder's preview shows the same "Written by" and team readers will see.
        attach_people([draft], [preview], published=published)
        from startup_updates import update_quality
        # How this update would rank for Featured startups, shown only to its founders.
        value["quality"] = update_quality.score_draft(draft, preview, published=published)
        return Response({"update": value,
            "communityPreview": preview,
            "previousUpdates": [] if published else [
                update_payload(row, user=request.user) for row in siblings.exclude(pk=draft.pk).exclude(
                    current_revision__isnull=True, published_revision__isnull=True,
                ).order_by("-updated_at", "-pk")
            ]})


# A draft's marks are kept this long, keyed by its exact content, so reopening
# Review or pressing refresh never pays for the same judgement twice.
GRADE_MODEL_TIMEOUT = 8
GRADE_CONSENT = "pulse-openai-grade-v1"


class GradeView(ChatStartupAccess, APIView):
    """Mark the founder's working draft: S, A, B or C, with what would lift it.

    Only the startup's own team can ask, and only for their own update. The
    grade is advice: it is never required to publish and readers never see it.
    GET and legacy empty POSTs never send content outside MLAI.
    """

    def get(self, request, update_id):
        return self._grade(update_id, {})

    def post(self, request, update_id):
        return self._grade(update_id, request.data)

    def _grade(self, update_id, consent):
        from startup_updates import update_quality, update_quality_model
        from . import quality as stored
        draft = get_object_or_404(MonthlyUpdateDraft.objects.select_related(
            "organization", "current_revision__snapshot", "published_revision__snapshot"
        ), pk=update_id, organization=self.company.organization)
        preview = update_payload(draft, community=True)
        revision = draft.current_revision
        eligible = bool(revision and revision.content_hash and update_quality_model.enabled())
        judgement, failed = None, False
        if consent != {}:
            if not isinstance(consent, dict) or consent.get("aiConsent") != GRADE_CONSENT:
                raise ValidationError({"aiConsent": "Confirm the OpenAI review for this saved update."})
            if (not eligible or type(consent.get("revisionId")) is not int
                    or consent["revisionId"] != revision.pk or consent.get("revisionHash") != revision.content_hash):
                raise ValidationError({"revisionId": "Review the latest saved update before asking OpenAI."})
            judgement, failed = stored.judgement_for(revision, preview, timeout=GRADE_MODEL_TIMEOUT)
        elif eligible:
            judgement = stored.stored_judgement(revision)
        report = update_quality.score_draft(draft, preview, published=False, marks=(judgement or {}).get("marks"))
        if consent:
            stored.save(revision, report, judgement, failed=failed)
        return Response({"updateId": draft.pk, "revisionId": getattr(revision, "pk", None),
            "revisionHash": getattr(revision, "content_hash", None),
            "aiConsentVersion": GRADE_CONSENT if eligible and not judgement else None,
            **update_quality.founder_feedback(report, tip=(judgement or {}).get("tip", ""),
                standing=stored.community_standing(report["score"]))})


class PublishView(ChatStartupAccess, founder.VibeRaisingMonthlyUpdatePublishView):
    def post(self, request, update_id):
        if request.data.get("reviewed") is not True:
            raise ValidationError({"reviewed": "Confirm you reviewed the saved update and audience."})
        draft = get_object_or_404(MonthlyUpdateDraft, pk=update_id, organization=self.company.organization)
        if not draft.current_revision or draft.current_revision.validation.get("legacy_unverified"):
            raise ValidationError("Save and review a new revision before approving this update.")
        response = super().post(request, update_id)
        if response.status_code == 200:
            queue_private_share_emails(update_id)
        return response


def queue_private_share_emails(update_id):
    """One email per invited person per Private update; groups are never emailed."""
    from founder_tools import update_viewers
    from .publication import approved_private

    draft = MonthlyUpdateDraft.objects.select_related("organization").filter(pk=update_id).first()
    if draft is None:
        return 0
    if not approved_private(organization_ids=[draft.organization_id]).filter(pk=draft.pk).exists():
        return 0
    return update_viewers.queue_update_emails(draft)


class CommunityView(ChatStartupAccess, APIView):
    requires_company = False

    def get(self, request):
        try:
            offset = max(0, int(request.query_params.get("offset", 0)))
        except (TypeError, ValueError):
            raise ValidationError({"offset": "Use a nonnegative integer."})
        # Approval must still refer to the same hash and audience as the publication.
        rows, shared_with_you = readable_updates(request.user)
        page = list(community_feed_order(rows)[offset:offset + 51])
        return Response({"updates": shared_rows(request.user, page[:50], shared_with_you),
            "nextOffset": offset + 50 if len(page) > 50 else None})


class FeaturedView(ChatStartupAccess, APIView):
    """Featured startups: the strongest recent updates, one card per startup.

    Rank only the Public and committee posts available to this account.
    Private updates are excluded even for people invited to them.
    Scores are not returned: readers see the order, founders see their own
    grade on their update.
    """
    requires_company = False

    def get(self, request):
        from django.db.models import Count
        from startup_updates import update_quality
        from . import quality as stored_quality
        shared = shared_publications(request.user)
        rows = community_feed_order(shared.filter(
            month__gte=update_quality.featured_since(timezone.localdate())))[:FEATURED_CANDIDATES]
        rows = list(rows)
        marks = stored_quality.stored_marks([row.published_revision_id for row in rows])
        scored, sources = [], {}
        for row in rows:
            value = shared_row(row)
            report = update_quality.score_draft(row, value, marks=marks.get(row.published_revision_id))
            scored.append((row.organization_id, row.month, report, value))
            sources[id(value)] = row
        picked = update_quality.pick_featured(scored)
        selected = [sources[id(value)] for _organization_id, value in picked]
        record_restricted_reads(request.user, selected)
        attach_people(selected, [value for _organization_id, value in picked])
        counts = dict(shared.filter(organization_id__in=[organization_id for organization_id, _value in picked])
            .values_list("organization_id").annotate(total=Count("pk"))) if picked else {}
        return Response({"startups": [startup_card(organization_id, value, counts.get(organization_id, 1))
            for organization_id, value in picked]})


def startup_card(organization_id, latest, update_count):
    """A startup as the feed presents it: who they are and their newest update."""
    return {**(latest.get("startup") or {}), "id": organization_id,
        "overview": latest.get("startupOverview") or "", "updateCount": update_count, "latest": latest}


class StartupUpdatesView(ChatStartupAccess, APIView):
    """One startup's page: its updates this reader may see, newest first.

    Uses the feed's own access rule, so the page can never show more than the
    feed would. A startup with nothing readable is simply not found.
    """
    requires_company = False

    def get(self, request, organization_id):
        rows, shared_with_you = readable_updates(request.user)
        page = list(community_feed_order(rows.filter(organization_id=organization_id))[:STARTUP_PAGE_UPDATES])
        if not page:
            raise NotFound("Startup not found.")
        updates = shared_rows(request.user, page, shared_with_you)
        return Response({"startup": startup_card(organization_id, updates[0], len(updates)), "updates": updates})


class CommunityUpdateView(ChatStartupAccess, APIView):
    """One readable update by id, for links and notifications. Re-checks access."""
    requires_company = False

    def get(self, request, update_id):
        rows, shared_with_you = readable_updates(request.user)
        row = rows.filter(pk=update_id).first()
        if row is None:
            raise NotFound("Update not found.")
        return Response({"update": shared_rows(request.user, [row], shared_with_you)[0]})


def shared_publications(user):
    """Only the Public and committee publications this account can discover."""
    return restrict_shared_updates(approved_updates("community", "public"), user)


def readable_updates(user):
    """Include explicit Private grants in the feed, never in Featured."""
    from .publication import approved_private
    shared = shared_publications(user)
    organizations = private_organizations(user)
    if not organizations:
        return shared, set()
    return shared | approved_private(organization_ids=organizations), organizations


def shared_rows(user, rows, shared_with_you):
    """Community payloads for signed-in readers, with who wrote each and the team."""
    rows = list(rows)
    record_restricted_reads(user, rows)
    return attach_people(rows, [shared_row(row, shared_with_you) for row in rows])


def shared_row(row, shared_with_you=()):
    """The community payload; Private rows say they were shared with this reader."""
    value = update_payload(row, published=True, community=True)
    # Relay discussions are open to the entire community. Never direct a
    # restricted reader there, even from Featured or an older publication.
    audience = row.published_revision.audience
    value["commentsEnabled"] = audience == "public"
    if audience == "private" and row.organization_id in shared_with_you:
        value["sharedWith"] = "you"
    return value


class SettingsView(ChatStartupAccess, founder.VibeRaisingBusinessHealthView):
    pass


class SourcesView(ChatStartupAccess, ConnectorSourcesStatusView):
    def get(self, request):
        response = super().get(request)
        if response.status_code == 200:
            preferences = source_preferences(self.company)
            sources = [source_capabilities(source, preferences=preferences)
                for source in response.data.get("sources", []) if pulse_source_visible(source)]
            from .website_connections import website_connection_sources
            sources.extend(website_connection_sources(request.user, self.company))
            from crm.access import crm_access
            can_select_crm = crm_access(request)["can_view"]
            for source in sources:
                source["canSelectCrmAccounts"] = can_select_crm and source.get("provider") == "luma"

            response.data = {**response.data, "sources": sources, "connections": sources}
        return response


class RetryLinearImportView(ChatStartupAccess, APIView):
    """Advance a user-requested source import, independently of drafting."""

    def post(self, request):
        from startup_updates.linear_import import retry_page
        return Response(retry_page(user=request.user, organization=self.company.organization,
                                   connection_id=request.data.get("connectionId"),
                                   continuation=request.data.get("continuation")))


class GenerateView(ChatStartupAccess, founder.VibeRaisingEmailDraftStartView):
    automatic_source_scope = True

    def post(self, request):
        validate_generation_sources(request.data)
        try:
            return super().post(request)
        except ConnectorConfigurationError as exc:
            raise ValidationError({"sources": str(exc)}) from exc


class ActiveRunView(ChatStartupAccess, founder.VibeRaisingEmailDraftActiveRunView):
    startup_read_bucket = "poll"

    def get(self, request):
        response = super().get(request)
        # DRF renders Response(None) as an empty body. Chat's query client
        # requires a defined JSON value, including when no run is active.
        if response.status_code == 200 and response.data is None:
            response.data = {"run": None}
        return response


class RunView(ChatStartupAccess, founder.VibeRaisingEmailDraftStatusView):
    startup_read_bucket = "poll"


class ResultsView(ChatStartupAccess, founder.VibeRaisingEmailDraftResultsView):
    pass


class CancelView(ChatStartupAccess, founder.VibeRaisingEmailDraftCancelView):
    pass


class DocumentsView(ChatStartupAccess, founder.VibeRaisingManualDocumentListView):
    pass


class UploadSessionView(ChatStartupAccess, founder.VibeRaisingManualDocumentUploadSessionView):
    pass


class UploadCompleteView(ChatStartupAccess, founder.VibeRaisingManualDocumentUploadCompleteView):
    pass


class ResumeView(ChatStartupAccess, APIView):
    """Resume the exact saved generation, or restart one nobody is working on.

    A stopped run resumes from its saved checkpoint when the founder who
    started it asks. A queued or running run that has gone quiet is simply
    sent to Valley again ("Restart now"); any founder of the startup may do
    that, and Valley's per-run lease stops a double run.
    """
    def post(self, request, run_id):
        from django.db import transaction
        from startup_updates.execution import claim_execution, resume_refusal
        from startup_updates.revisions import PulseConflict
        from startup_updates.run_queue import is_held, needs_redispatch
        restarted = False
        with transaction.atomic():
            run = get_object_or_404(ContentFactoryRun.objects.select_for_update(), run_id=run_id,
                workflow=founder.STARTUP_UPDATE_WORKFLOW, domain=self.company.organization.domain)
            if is_held(run):
                raise PulseConflict("This month is waiting for the one before it to finish.", "pulse_queued")
            if run.status in {"queued", "running"}:
                if not needs_redispatch(run):
                    return Response({"runId": run.run_id, "status": run.status, "restarted": False})
                restarted = True
            else:
                binding = self.company.organization.user_startup_bindings.filter(pk=(run.run_request or {}).get("binding_id"), user=request.user).first()
                refusal = resume_refusal(run, resume=True)
                if binding is None or refusal:
                    # The app offers "Start again" instead, which drafts the
                    # same update from a fresh run.
                    raise PulseConflict("MLAI can't pick this draft up where it stopped. Start it again instead.",
                        "pulse_resume_unavailable")
                claim_execution(run, owner=f"founder-resume:{request.user.pk}", resume=True)
        dispatched = founder._dispatch_run_to_valley(run)
        if not dispatched:
            payload = founder._valley_dispatch_failure_payload(run, dispatched)
            payload.update(code="pulse_start_delayed", startDelayed=True, status=run.status)
            return Response(payload, status=202)
        return Response({"runId": run.run_id, "status": run.status, "restarted": restarted})
