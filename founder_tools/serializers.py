from rest_framework import serializers

from . import membership
from .models import VibeRaisingCompany, VibeRaisingProfile
from .profile_fields import company_avatar_url, profile_details, validate_profile_fields, visible_companies
from .read_together import ReadTogether, with_no_other_claim
from .services import ensure_company_organization, normalize_company_domain, normalize_company_linkedin_url
from content_factory.startup_words import people
from vibe_raising.serializer_fields import AudienceVisibilityField


def _blank_to_none(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


class AliasInputSerializer(serializers.Serializer):
    input_aliases = {}

    def to_internal_value(self, data):
        normalized = data.copy() if hasattr(data, "copy") else dict(data)
        for canonical_key, aliases in self.input_aliases.items():
            if canonical_key in normalized:
                continue
            for alias in aliases:
                if alias in normalized:
                    normalized[canonical_key] = normalized.get(alias)
                    break
        return super().to_internal_value(normalized)


class FounderCompanyListSerializer(serializers.ListSerializer):
    """A list of startups, with what each of them needs read for all of them together."""

    def to_representation(self, data):
        companies = list(data.all() if hasattr(data, "all") else data)
        self.child.together = ReadTogether(companies)
        return super().to_representation(companies)


class FounderCompanySerializer(serializers.ModelSerializer):
    together = None  # what was read for a whole list; a startup by itself is read by itself

    organizationId = serializers.SerializerMethodField()
    organizationDomain = serializers.SerializerMethodField()
    companyLinkedInUrl = serializers.SerializerMethodField()
    avatarUrl = serializers.SerializerMethodField()
    entityTypeName = serializers.SerializerMethodField()
    abrVerifiedAt = serializers.DateTimeField(source="abr_verified_at", read_only=True)
    registrationVerification = serializers.SerializerMethodField()
    monthlyUpdatesEnabled = serializers.SerializerMethodField()
    audienceVisibility = AudienceVisibilityField(source="default_audience_visibility", read_only=True)

    class Meta:
        model = VibeRaisingCompany
        list_serializer_class = FounderCompanyListSerializer
        fields = [
            "id",
            "name",
            "domain",
            "abn",
            "acn",
            "location",
            "avatar_url",
            "avatarUrl",
            "registered",
            "audienceVisibility",
            "entityTypeName",
            "abrVerifiedAt",
            "registrationVerification",
            "organizationId",
            "organizationDomain",
            "companyLinkedInUrl",
            "monthlyUpdatesEnabled",
        ]

    def to_representation(self, instance):
        value = super().to_representation(instance)
        organization = instance.organization if instance.organization_id else None
        value.update(_serialize_startup_profile(organization, self._settings_of(instance)) or {})
        value["avatar_url"] = value["avatarUrl"]
        if instance.membership_policy == VibeRaisingCompany.SHARED_ACCESS:
            value["accessPolicy"] = "shared"
        return value

    def _settings_of(self, obj):
        return self.together.settings_of(obj) if self.together else None

    def get_entityTypeName(self, obj):
        from vibe_raising.validators import entity_type_display

        return entity_type_display(obj.entity_type_code)

    def get_registrationVerification(self, obj):
        from vibe_raising.registration import company_registration_status

        return company_registration_status(obj)

    def get_organizationId(self, obj):
        return obj.organization_id

    def get_organizationDomain(self, obj):
        return obj.organization.domain if obj.organization_id else None

    def get_companyLinkedInUrl(self, obj):
        return obj.organization.company_linkedin_url if obj.organization_id else ""

    def get_avatarUrl(self, obj):
        return company_avatar_url(obj, self._settings_of(obj))

    def get_monthlyUpdatesEnabled(self, obj):
        # Opt-in lives on the founder's (user, organization) binding. Absent a
        # binding (domainless draft, or setup not completed), monthly updates
        # are simply off.
        if not obj.organization_id:
            return False
        if self.together:
            return obj.pk in self.together.monthly
        from startup_updates.models import UserStartupBinding

        bindings = UserStartupBinding.objects.filter(
            organization_id=obj.organization_id, monthly_updates_enabled=True,
        )
        if obj.membership_policy == VibeRaisingCompany.SHARED_ACCESS:
            return bindings.filter(user_id__in=membership.active_memberships(obj).values("user_id")).exists()
        return bindings.filter(user_id=obj.profile.user_id).exists() if obj.profile_id else False


class FounderProfileSerializer(serializers.ModelSerializer):
    organizationName = serializers.CharField(
        source="organization_name",
        allow_null=True,
        required=False,
    )
    activeCompanyId = serializers.SerializerMethodField()
    companies = serializers.SerializerMethodField()

    class Meta:
        model = VibeRaisingProfile
        fields = ["role", "organizationName", "activeCompanyId", "companies"]

    def get_activeCompanyId(self, obj):
        allowed = self._startup_companies(obj)
        return str(obj.active_company_id) if any(company.pk == obj.active_company_id for company in allowed) else None

    def _startup_companies(self, obj):
        if not hasattr(self, "_startup_company_rows"):
            from .services import user_may_use_organization

            rows = visible_companies(membership.companies_for_user(obj.user))
            if self.context.get("startup_owner_only"):
                rows = [company for company in with_no_other_claim(rows) if not company.organization_id or
                        company.no_other_claim or user_may_use_organization(obj.user, company.organization)]
            self._startup_company_rows = list(rows)
        return self._startup_company_rows

    def get_companies(self, obj):
        return FounderCompanySerializer(self._startup_companies(obj), many=True).data


class FounderProfileUpsertSerializer(AliasInputSerializer):
    input_aliases = {
        "organizationName": ("organization_name",),
    }

    role = serializers.ChoiceField(
        choices=((VibeRaisingProfile.ROLE_FOUNDER, "Founder"),),
        required=False,
        default=VibeRaisingProfile.ROLE_FOUNDER,
    )
    organizationName = serializers.CharField(
        allow_blank=True,
        allow_null=True,
        required=False,
    )

    def validate(self, attrs):
        attrs["role"] = VibeRaisingProfile.ROLE_FOUNDER
        attrs["organization_name"] = None
        attrs.pop("organizationName", None)
        return attrs


class FounderCompanyUpsertSerializer(AliasInputSerializer):
    input_aliases = {
        "companyId": ("company_id",),
        "createNew": ("create_new",),
        "confirmDomainChange": ("confirm_domain_change",),
        "companyLinkedInUrl": ("company_linkedin_url",),
        "organizationKind": ("organization_kind",),
        "hasRevenue": ("has_revenue",),
        "founderProfiles": ("founder_profiles",),
        "defaultTimezone": ("default_timezone",),
        "shortDescription": ("short_description",),
        "problemSolved": ("problem_solved",),
        "targetAudience": ("target_audience",),
        "audienceVisibility": (
            "audience_visibility",
            "defaultAudienceVisibility",
            "default_audience_visibility",
            "visibilityPreference",
            "visibility_preference",
        ),
    }

    companyId = serializers.UUIDField(required=False, allow_null=True)
    # Without companyId, a bare create matches an existing company by name
    # (legacy upsert). createNew opts out of that match so registering a second
    # company can never silently rewrite a same-named sibling.
    createNew = serializers.BooleanField(required=False, default=False)
    # Acknowledges a domain change that re-points the company to a different
    # Organization, stranding the old org's data (structured 409 otherwise).
    confirmDomainChange = serializers.BooleanField(required=False, default=False)
    # Onboarding v3 "Looks right": the owner confirms the name and one-liner, so
    # a late website read can no longer change them. Ignored while the setting is off.
    confirmProfile = serializers.BooleanField(required=False, default=False)
    name = serializers.CharField()
    domain = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    abn = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    acn = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    location = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    registered = serializers.BooleanField(required=False)
    brandName = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    companyLinkedInUrl = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    companyContext = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    competitors = serializers.JSONField(required=False)
    seedKeywords = serializers.JSONField(required=False)
    founderNames = serializers.JSONField(required=False)
    founderProfiles = serializers.JSONField(required=False)
    hasRevenue = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    stage = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    organizationKind = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    shortDescription = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    problemSolved = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    targetAudience = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    notes = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    githubRepo = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    articleDeliveryMode = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    dailyDiscoveryEnabled = serializers.BooleanField(required=False)
    defaultTimezone = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    audienceVisibility = AudienceVisibilityField(required=False)

    def validate(self, attrs):
        attrs = validate_profile_fields(attrs)
        attrs["name"] = attrs["name"].strip()
        if not attrs["name"]:
            raise serializers.ValidationError({"name": "This field may not be blank."})

        if "domain" in attrs:
            domain = _blank_to_none(attrs.get("domain"))
            attrs["domain"] = normalize_company_domain(domain) if domain else None
        if "abn" in attrs:
            attrs["abn"] = _blank_to_none(attrs.get("abn"))
        if "acn" in attrs:
            attrs["acn"] = _blank_to_none(attrs.get("acn"))
        if "location" in attrs:
            attrs["location"] = attrs.get("location") or ""
        if "companyLinkedInUrl" in attrs:
            try:
                attrs["companyLinkedInUrl"] = normalize_company_linkedin_url(attrs.get("companyLinkedInUrl"))
            except ValueError as exc:
                raise serializers.ValidationError({"companyLinkedInUrl": str(exc)}) from exc
        if "audienceVisibility" in attrs:
            attrs["default_audience_visibility"] = attrs.pop("audienceVisibility")
        return attrs


class FounderActiveCompanySerializer(AliasInputSerializer):
    input_aliases = {
        "companyId": ("company_id",),
    }

    companyId = serializers.UUIDField()


def serialize_founder_bootstrap(user, profile):
    companies = visible_companies(membership.companies_for_user(user))
    active_company = companies.filter(pk=profile.active_company_id).first() or companies.order_by("created_at", "name").first()
    if active_company and not active_company.organization_id:
        ensure_company_organization(active_company)

    supported = profile.role == VibeRaisingProfile.ROLE_FOUNDER or bool(
        active_company and active_company.membership_policy == VibeRaisingCompany.SHARED_ACCESS
    )
    redirect_hint = None
    if not supported:
        redirect_hint = {"to": "/founder-tools", "reason": "unsupported_profile"}
    elif not companies.exists():
        redirect_hint = {"to": "/founder-tools/company-setup", "reason": "company_required"}

    linked_startup_profile = None
    linked_marketing_settings = None
    if active_company and active_company.organization_id:
        linked_startup_profile = _serialize_startup_profile(active_company.organization)
        linked_marketing_settings = _serialize_marketing_settings(active_company.organization)

    return {
        "user": {
            "id": user.id,
            "email": user.email,
            "firstName": user.first_name,
            "lastName": user.last_name,
            "fullName": user.full_name,
            "avatarUrl": user.avatar_url,
            "isSuperuser": user.is_superuser,
        },
        "profile": FounderProfileSerializer(profile).data,
        "activeCompany": FounderCompanySerializer(active_company).data if active_company else None,
        "companies": FounderCompanySerializer(companies, many=True).data,
        "linkedOrganization": (
            {
                "id": active_company.organization_id,
                "domain": active_company.organization.domain,
                "name": active_company.organization.name,
                "companyLinkedInUrl": active_company.organization.company_linkedin_url,
                "competitors": active_company.organization.competitors,
                "seedKeywords": active_company.organization.seed_keywords,
                "startupProfile": linked_startup_profile,
                "marketingSettings": linked_marketing_settings,
            }
            if active_company and active_company.organization_id
            else None
        ),
        "availableTabs": [
            {"id": "updates", "label": "Vibe Raising", "path": "/founder-tools/updates"},
            {"id": "marketing", "label": "Vibe Marketing", "path": "/founder-tools/marketing"},
            {"id": "data_sources", "label": "Data Sources", "path": "/founder-tools/data-sources"},
            {"id": "companies", "label": "Companies", "path": "/founder-tools/companies"},
        ],
        "connectors": [],
        "redirectHint": redirect_hint,
        "unsupported": not supported,
    }


def _serialize_startup_profile(organization, strategy=None):
    extra = profile_details(organization, strategy)
    try:
        profile = organization.startup_profile
    except Exception:
        return extra
    return {
        **extra,
        "founderNames": list(profile.founder_names or []),
        "stage": profile.stage,
        "organizationKind": getattr(profile, "organization_kind", ""),
        "shortDescription": getattr(profile, "short_description", ""),
        "problemSolved": getattr(profile, "problem_solved", ""),
        "targetAudience": people(getattr(profile, "target_audience", "")),
        "notes": profile.notes,
        "companyAliases": list(profile.company_aliases or []),
        "domainAliases": list(profile.domain_aliases or []),
        "competitorDomains": list(profile.competitor_domains or []),
        "positiveKeywords": list(profile.positive_keywords or []),
    }


def _serialize_marketing_settings(organization):
    try:
        config = organization.content_config
    except Exception:
        return None
    from content_factory.portable_drafts import website_preview_delivery_mode
    return {
        "brandName": config.brand_name,
        "companyContext": config.company_context,
        "githubRepo": config.github_repo,
        "articleDeliveryMode": website_preview_delivery_mode(config, config.article_delivery_mode),
        "dailyDiscoveryEnabled": config.daily_discovery_enabled,
        "defaultTimezone": config.default_timezone,
        "githubConnectionState": config.github_connection_state,
    }
