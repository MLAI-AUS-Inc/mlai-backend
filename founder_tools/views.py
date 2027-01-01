from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from integrations.models import ExternalServiceConnection

from . import membership, startup_intake, website_address
from .models import VibeRaisingCompany, VibeRaisingProfile
from .serializers import (
    FounderActiveCompanySerializer,
    FounderCompanySerializer,
    FounderCompanyUpsertSerializer,
    FounderProfileSerializer,
    FounderProfileUpsertSerializer,
    serialize_founder_bootstrap,
)
from .services import (
    CompanyDomainChangeBlocked,
    CompanyDomainClaimedError,
    DuplicateCompanyDomainError,
    apply_company_domain_change,
    apply_shared_startup_details,
    assert_company_domain_available,
    claimed_organization,
    domain_is_available_to,
    ensure_company_organization,
    get_or_create_founder_profile,
    offboard_company,
    queue_domain_claim_alert,
    seed_new_company_founder_and_author,
    set_active_company,
    user_may_use_organization,
)
from vibe_raising.registration import (
    attempt_company_verification,
    set_unverified_company_abn,
)


def _connector_summaries(user):
    try:
        from integrations.services.external_connectors import active_organization_for_user

        connections = ExternalServiceConnection.objects.filter(user=user).order_by("provider", "-updated_at")
        organization = active_organization_for_user(user)
        if organization is not None:
            # Scope the connector summary to the active startup so two startups
            # under one login don't see each other's connections.
            connections = connections.filter(organization=organization)
    except Exception:
        return []

    summaries = []
    seen = set()
    for connection in connections:
        if connection.provider in seen:
            continue
        seen.add(connection.provider)
        summaries.append(
            {
                "provider": connection.provider,
                "status": connection.status,
                "accountLabel": connection.account_label,
                "updatedAt": connection.updated_at.isoformat() if connection.updated_at else None,
            }
        )
    return summaries


class FounderToolsBootstrapView(APIView):
    def get(self, request):
        profile = get_or_create_founder_profile(request.user)
        payload = serialize_founder_bootstrap(request.user, profile)
        payload["connectors"] = _connector_summaries(request.user)
        return Response(payload, status=status.HTTP_200_OK)


class FounderToolsProfileView(APIView):
    def get(self, request):
        from content_factory.founder_journey_cohort import account_payload

        profile = get_or_create_founder_profile(request.user)
        payload = {**FounderProfileSerializer(profile).data, "founderJourney": account_payload(request.user)}
        return Response(payload, status=status.HTTP_200_OK)

    def put(self, request):
        return self._upsert(request)

    def post(self, request):
        return self._upsert(request)

    def _upsert(self, request):
        from django.conf import settings
        from . import idempotency
        key = request.headers.get("Idempotency-Key")
        if not getattr(settings, "MY_STARTUP_IDEMPOTENT_PROFILE_SAVE_ENABLED", False) or not key:
            return self._save_profile(request)
        if not idempotency.valid_key(key):
            return Response({"detail": "Couldn't save just now. Try again.", "reason": "invalid_idempotency_key"}, status=400)
        scope, digest = ("profile_save", request.user.pk), idempotency.request_sha256(request.data)
        decision, replay = idempotency.begin(scope, key, digest)
        if decision == idempotency.REPLAY:
            response = Response(replay["body"], status=replay["status"])
            response[idempotency.REPLAY_HEADER] = "true"
            return response
        if decision != idempotency.NEW:
            return Response({"detail": "Couldn't save just now. Trying again.",
                             "reason": idempotency.CONFLICT_REASON}, status=409)
        try:
            response = self._save_profile(request)
            idempotency.finish(scope, key, digest, status=response.status_code, body=dict(response.data))
            return response
        except Exception:
            idempotency.abandon(scope, key, digest)
            raise

    def _save_profile(self, request):
        serializer = FounderProfileUpsertSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile = get_or_create_founder_profile(request.user)
        profile.role = VibeRaisingProfile.ROLE_FOUNDER
        profile.organization_name = None
        profile.save(update_fields=["role", "organization_name", "updated_at"])
        return Response(FounderProfileSerializer(profile).data, status=status.HTTP_200_OK)


CONFIRM_OWNER_ONLY = {"detail": "Only the startup owner can confirm these details.", "reason": "owner_only"}
CONFIRM_DESCRIPTION_REQUIRED = {"detail": "Add a sentence about what you do.", "reason": "description_required",
                                "field": "shortDescription"}


class FounderToolsCompanyView(APIView):
    def get(self, request):
        from .profile_fields import visible_companies

        companies = visible_companies(membership.companies_for_user(request.user))
        return Response(FounderCompanySerializer(companies, many=True).data, status=status.HTTP_200_OK)

    def post(self, request):
        from .one_field_start import one_field_create_requested
        if self._uses_intake(request):
            if not getattr(self, "supports_intake", False):
                return Response(startup_intake.UNAVAILABLE, status=409)
            startup_intake.validate_request(request)
            if request.data.get("createNew"):
                return self._one_field_create(request, intake=True)
        if one_field_create_requested(request.data):
            return self._one_field_create(request)
        # The claim check can fail after company rows were written (binding to
        # an existing organisation), so the save runs in its own transaction and
        # the ops alert is queued only once that transaction has rolled back.
        try:
            with transaction.atomic():
                return self._save_company(request)
        except CompanyDomainClaimedError as exc:
            queue_domain_claim_alert(organization=exc.organization, claimant_user_id=request.user.id)
            return exc.response()

    def _uses_intake(self, request):
        """Only the original founder endpoint understands unversioned research saves."""
        data = request.data
        if getattr(self, "supports_intake", False) and startup_intake.plain_edit(data):
            return False
        if getattr(self, "supports_intake", False) or "intakeVersion" in data or "expectedWebsiteRevision" in data:
            return startup_intake.requested(data)
        from content_factory.website_research import enabled
        return startup_intake.requested(data) and not enabled()

    def _one_field_create(self, request, *, intake=False):
        """Serialize per profile even without a working cache or after lock expiry."""
        from content_factory import startup_intake as intake_flow, startup_onboarding, website_research as research
        from content_factory.founder_journey_cohort import mark_created, read_marker
        from content_factory.startup_first_profile import record_create, seed_no_website_keywords
        from . import one_field_start, website_preflight

        from content_factory.website_review import fingerprint
        managed = research.enabled() and not intake
        address = None
        if managed and (request.data.get("publicUrl") or request.data.get("domain")):
            domain = one_field_start.normalize_website(request.data.get("domain"))
            address = research.site_address(request.data.get("publicUrl") or domain, domain)
        submission = fingerprint({**dict(request.data), "publicUrl": address}) if managed else None
        key_sha = one_field_start.create_key_sha256(request)
        user = request.user

        def replay(profile):
            if not key_sha:
                return None
            if intake:
                return startup_intake.replay(request, profile, key_sha, self._one_field_response)
            existing = one_field_start.find_created_company(profile, user.pk, key_sha)
            if existing is not None:
                if (not membership.companies_for_user(user).filter(pk=existing.pk).exists()
                        or not user_may_use_organization(user, existing.organization)):
                    return Response({"detail": "Startup unavailable."}, status=403)
                if submission:
                    saved = research.current(existing.organization).get("submission")
                    if saved and saved != submission:
                        raise research.Conflict("submission_changed")
                return self._one_field_response(existing, status_code=200)
            return None

        locked = False
        if key_sha:
            profile = VibeRaisingProfile.objects.filter(user=user).first()
            if profile:
                response = replay(profile)
                if response is not None:
                    return response
            locked = one_field_start.acquire_create_lock(user.pk, key_sha)
            if not locked:
                outcome, _ = one_field_start.wait_for_replay(
                    get_or_create_founder_profile(user), user.pk, key_sha)
                locked = outcome == "acquired"
                if not locked:
                    response = replay(VibeRaisingProfile.objects.get(user=user))
                    if response is not None:
                        return response
                    return Response(one_field_start.CREATE_IN_PROGRESS, status=409, headers={"Retry-After": "2"})
        try:
            submitted = request.data
            if intake:
                if not intake_flow.capabilities():
                    return Response(startup_intake.UNAVAILABLE, status=409)
                submitted, address = startup_intake.prepare(request.data, creating=True)
            error, preflight = one_field_start.check_website(submitted)
            if error is not None:
                return Response(error, status=400)
            if intake and address and preflight:
                preflight = website_preflight.for_address(preflight, address)
            body, error, derived_name = one_field_start.prepare_body(submitted, preflight=preflight)
            if error is not None:
                return Response(error, status=400)
            with transaction.atomic():
                profile = get_or_create_founder_profile(user)
                profile = VibeRaisingProfile.objects.select_for_update().get(pk=profile.pk)
                response = replay(profile)
                if response is not None:
                    return response
                duplicate = website_preflight.duplicate_body(
                    user, name=body.get("name"), domain=body.get("domain"), intake=intake)
                # A matching name must not offer an override for an address
                # that is already claimed by another startup.
                if (intake and duplicate and duplicate["match"] == "name" and address
                        and not domain_is_available_to(user, address.host)):
                    raise CompanyDomainClaimedError(claimed_organization(address.host))
                if duplicate and not (duplicate["canAddAnyway"] and one_field_start.add_anyway(request.data)):
                    return Response(duplicate, status=409)
                response = self._save_company(request, data=body)
                if response.status_code != 200:
                    return response
                company = VibeRaisingCompany.objects.select_related("organization").get(pk=response.data["id"])
                mark_created(company.organization, company_id=company.pk, create_key_sha256=key_sha)
                record_create(company.organization, derived_name=derived_name)
                if managed:
                    research.record_site(company, user, address, creating=True, supplied=request.data.keys(),
                                         submission=submission, chat_access=request.path.startswith("/api/v1/my-startup/"))
                else:
                    seed_no_website_keywords(company.organization, name=company.name,
                                             description=body.get("shortDescription"))
                if startup_onboarding.enabled() and not body.get("domain") and body.get("shortDescription"):
                    startup_onboarding.confirm(company.organization, user=user)
                if intake:
                    website_address.save_address(company.organization, address,
                                                 receipt=startup_intake.receipt(request, company))
                    intake_flow.begin(company, user=user, created=True)
                elif key_sha and (read_marker(company.organization) or {}).get("createKeySha256") != key_sha:
                    one_field_start.remember_create(user.pk, key_sha, company.pk)
                return self._one_field_response(company, status_code=201)
        except CompanyDomainClaimedError as exc:
            queue_domain_claim_alert(organization=exc.organization, claimant_user_id=user.id)
            return exc.response()
        finally:
            if locked:
                one_field_start.release_create_lock(user.pk, key_sha)

    @staticmethod
    def _one_field_response(company, *, status_code):
        from content_factory.founder_journey_cohort import NEW_JOURNEY

        company.refresh_from_db()
        payload = dict(FounderCompanySerializer(company).data)
        # The released apps read which My startup to open from here.
        payload["founderJourney"] = {"version": 1, "cohort": NEW_JOURNEY}
        return Response(payload, status=status_code)

    def _save_company(self, request, data=None):
        profile = get_or_create_founder_profile(request.user)
        from content_factory import startup_intake as intake_flow
        intake_edit = data is None and self._uses_intake(request)
        address, changed = None, False
        if intake_edit:
            data, address = startup_intake.prepare(request.data, creating=False)
        serializer = FounderCompanyUpsertSerializer(data=request.data if data is None else data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        company_id = data.pop("companyId", None)
        create_new = bool(data.pop("createNew", False))
        confirm_domain_change = bool(data.pop("confirmDomainChange", False))
        from content_factory import startup_onboarding
        confirm_profile = bool(data.pop("confirmProfile", False)) and startup_onboarding.enabled()
        plain_fields = {
            key: data[key]
            for key in ("name", "domain", "location")
            if key in data
        }

        if not company_id:
            profile = VibeRaisingProfile.objects.select_for_update().get(pk=profile.pk)
            if profile.role != VibeRaisingProfile.ROLE_FOUNDER:
                profile.role = VibeRaisingProfile.ROLE_FOUNDER
                profile.organization_name = None
                profile.save(update_fields=["role", "organization_name", "updated_at"])

        # A new company, or the first save of an unsaved research workspace.
        first_save = False
        try:
            if company_id:
                from .profile_fields import is_research_workspace

                company = get_object_or_404(membership.companies_for_user(request.user), pk=company_id)
                company = membership.lock_company_edit(request.user, company)
                from content_factory import website_research as research
                if not intake_edit and "researchReview" in request.data:
                    research.save_review(company, request.user, request.data["researchReview"])
                    company.refresh_from_db()
                    return Response(FounderCompanySerializer(company).data, status=status.HTTP_200_OK)
                if not intake_edit:
                    from content_factory import intake_review
                    # Chat shows every startup's number through the shared review.
                    (intake_review if getattr(self, "supports_intake", False) else research).check_edit(
                        company, request.data)
                previous_domain = company.domain
                first_save = is_research_workspace(company)
            elif create_new:
                from .profile_fields import is_research_workspace
                from .services import find_company_with_domain
                provisional = find_company_with_domain(profile, plain_fields.get("domain"))
                reuse = bool(provisional and is_research_workspace(provisional))
                company = provisional if reuse else VibeRaisingCompany(profile=profile)
                first_save = True
            else:
                company = membership.companies_for_user(request.user).filter(profile=profile, name__iexact=data["name"]).first()
                first_save = company is None
                company = company or VibeRaisingCompany(profile=profile)

            # Name-based legacy saves must not mutate a historical duplicate
            # whose organisation belongs to another founder.
            if company.organization_id and not user_may_use_organization(request.user, company.organization):
                raise CompanyDomainClaimedError(company.organization)
            if intake_edit:
                if first_save or not company.organization_id:
                    return Response(startup_intake.UNAVAILABLE, status=409)
                refused = intake_flow.check_save(request, company)
                if refused is not None:
                    return refused
                # An unclaimed public address must not fall through to the
                # legacy domain setter, even when the client sent both fields.
                plain_fields.pop("domain", None)
                if address:
                    changed = website_address.correct(company, address, user=request.user)
            if confirm_profile and company.organization_id and not first_save:
                from .services import organization_owner_user_id
                if organization_owner_user_id(company.organization) != request.user.pk:
                    transaction.set_rollback(True)
                    return Response(CONFIRM_OWNER_ONLY, status=status.HTTP_403_FORBIDDEN)

            if "domain" in plain_fields:
                assert_company_domain_available(
                    profile, plain_fields["domain"], exclude_company_id=company.id
                )
                # First-claim-wins tenancy: a founder may only take a domain that
                # is unclaimed or already theirs (parity with the vibe-raising
                # company endpoint).
                if (
                    plain_fields["domain"]
                    and plain_fields["domain"] != company.domain
                    and not domain_is_available_to(request.user, plain_fields["domain"])
                ):
                    raise CompanyDomainClaimedError(claimed_organization(plain_fields["domain"]))
                if plain_fields["domain"]:
                    # Rename the org in place when safe; otherwise a re-point
                    # strands the old org's data and needs confirmation.
                    apply_company_domain_change(
                        company, plain_fields["domain"], user=request.user, confirmed=confirm_domain_change
                    )

            for field, value in plain_fields.items():
                setattr(company, field, value)
            if "abn" in data:
                set_unverified_company_abn(company, data["abn"])
            if "registered" in data:
                company.registered = bool(data.get("registered"))
            if "default_audience_visibility" in data:
                company.default_audience_visibility = data["default_audience_visibility"]
            company.save()
            if company_id and not intake_edit and research.enabled() and ("publicUrl" in request.data or company.domain != previous_domain):
                ensure_company_organization(company)
                research.record_site(company, request.user, request.data.get("publicUrl"),
                                     chat_access=request.path.startswith("/api/v1/my-startup/"))

            # Verify explicitly edited identifiers only. An unrelated profile edit
            # must not invalidate saved registration when ABR is unavailable.
            if "abn" in data or "acn" in data:
                attempt_company_verification(company, abn=company.abn, acn=data.get("acn"))
        except DuplicateCompanyDomainError as exc:
            if (not membership.companies_for_user(request.user).filter(pk=exc.existing_company.pk).exists()
                    or exc.existing_company.organization_id and not user_may_use_organization(
                        request.user, exc.existing_company.organization)):
                raise CompanyDomainClaimedError(exc.existing_company.organization) from None
            transaction.set_rollback(True)
            return Response(
                {
                    "detail": str(exc),
                    "code": "duplicate_company_domain",
                    "field": "domain",
                    "companyId": str(exc.existing_company.id),
                },
                status=status.HTTP_409_CONFLICT,
            )
        except CompanyDomainChangeBlocked as exc:
            transaction.set_rollback(True)
            if intake_edit or exc.company.membership_policy == VibeRaisingCompany.SHARED_ACCESS:
                return Response({"code": "company_domain_change_moves_data", "reason": "assisted_change",
                                 "detail": "Ask MLAI support to change this website without moving your startup’s data.",
                                 "field": "domain", "canConfirm": False}, status=409)
            return Response(
                {
                    "detail": str(exc),
                    "code": "company_domain_change_moves_data",
                    "field": "domain",
                    "companyId": str(exc.company.id),
                    "currentDomain": exc.current_domain,
                    "newDomain": exc.new_domain,
                    "data": exc.data_summary,
                },
                status=status.HTTP_409_CONFLICT,
            )

        ensure_company_organization(company)
        apply_shared_startup_details(user=request.user, company=company, data=data, bind=not intake_edit,
                                     confirmed=confirm_profile)
        if "domain" in plain_fields and not self._uses_intake(request):
            from .profile_fields import remember_public_address
            remember_public_address(company.organization, request.data.get("publicUrl") or request.data.get("domain"))
        if first_save:
            seed_new_company_founder_and_author(user=request.user, company=company)
            membership.activate_new_company(company, request.user)
        if first_save and profile.active_company_id is None:
            set_active_company(profile, company)
        if confirm_profile:
            from content_factory.founder_journey import _one_liner
            if len(_one_liner(company.organization)) < 3:
                transaction.set_rollback(True)
                return Response(CONFIRM_DESCRIPTION_REQUIRED, status=status.HTTP_400_BAD_REQUEST)
            startup_onboarding.confirm(company.organization, user=request.user)
        if intake_edit:
            if changed:
                intake_flow.begin(company, user=request.user)
            intake_flow.saved(request, company)
        company.refresh_from_db()

        return Response(FounderCompanySerializer(company).data, status=status.HTTP_200_OK)


def _company_ids(request):
    return {str(source.get(key)) for source in (request.query_params, request.data)
            for key in ("companyId", "company_id") if source.get(key)}


class FounderToolsCompanyDetailView(APIView):
    @transaction.atomic
    def delete(self, request, company_id):
        """Offboard a legacy company or explicitly close a shared startup."""
        profile = get_or_create_founder_profile(request.user)
        company = get_object_or_404(membership.companies_for_user(request.user), pk=company_id)
        company = membership.lock_company_edit(request.user, company)
        if company.membership_policy == VibeRaisingCompany.SHARED_ACCESS:
            from .startup_team import TeamError

            identifiers = _company_ids(request)
            if identifiers and identifiers != {str(company.pk)}:
                return Response({"detail": "Startup selections do not match."}, status=400)

            if request.data.get("confirmCloseForEveryone") is not True:
                return Response({
                    "detail": "Confirm that you want to close this startup for everyone.",
                    "reason": "confirm_close_for_everyone",
                }, status=409)
            try:
                membership.close(company, request.user)
            except TeamError as exc:
                return Response({"detail": exc.detail, "reason": exc.reason}, status=exc.status)
            summary = {"companyId": str(company.pk), "closed": True}
        else:
            summary = offboard_company(company)
        profile.refresh_from_db()
        return Response(
            {"offboarding": summary, "profile": FounderProfileSerializer(profile).data},
            status=status.HTTP_200_OK,
        )


class FounderToolsActiveCompanyView(APIView):
    @transaction.atomic
    def post(self, request):
        profile = get_or_create_founder_profile(request.user)
        serializer = FounderActiveCompanySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        company = get_object_or_404(
            membership.companies_for_user(request.user),
            pk=serializer.validated_data["companyId"],
        )
        set_active_company(profile, company)
        return Response(FounderProfileSerializer(profile).data, status=status.HTTP_200_OK)


class FounderToolsCompanyMonthlyUpdatesView(APIView):
    """Toggle automated monthly investor updates for a company (self-serve).

    Sets ``monthly_updates_enabled`` on the founder's (user, organization)
    binding, which is what the valley scheduler reads from
    monthly-dispatch-targets — so enabling it here schedules this company for
    monthly updates without any server-config edit. Ownership is enforced via
    ``profile.companies``.
    """

    @transaction.atomic
    def post(self, request, company_id):
        profile = get_or_create_founder_profile(request.user)
        company = get_object_or_404(
            membership.companies_for_user(request.user),
            pk=company_id,
        )
        if not company.organization_id:
            return Response(
                {"detail": "Add a company domain before enabling monthly updates."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw = request.data.get("enabled", True)
        enabled = raw if isinstance(raw, bool) else str(raw).strip().lower() in {"1", "true", "yes", "on"}

        from startup_updates.models import UserStartupBinding

        if company.membership_policy == VibeRaisingCompany.SHARED_ACCESS:
            company = membership.lock_company_edit(request.user, company)
            UserStartupBinding.objects.filter(
                organization=company.organization, monthly_updates_enabled=True,
            ).exclude(user=request.user).update(monthly_updates_enabled=False)
        binding, _created = UserStartupBinding.objects.get_or_create(
            user=request.user,
            organization=company.organization,
        )
        if binding.monthly_updates_enabled != enabled:
            binding.monthly_updates_enabled = enabled
            binding.save(update_fields=["monthly_updates_enabled", "updated_at"])

        return Response(
            {"companyId": str(company.id), "monthlyUpdatesEnabled": enabled},
            status=status.HTTP_200_OK,
        )
