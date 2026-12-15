"""Admin-only MLAI Wrapped stat-sheet export, gated like Member progress."""

import logging

from django.utils import timezone
from rest_framework import serializers
from rest_framework.response import Response

from . import media_intel
from .admin_access import AdminError, member_progress_capabilities
from .admin_member_progress_data import local_day
from .admin_views import MlaiAdminView
from .wrapped_stats import sheet
from .wrapped_stats_data import SCOPES, wrapped_people, year_bounds

logger = logging.getLogger(__name__)
MAX_MEMBERS = 100


class WrappedStatsParameters(serializers.Serializer):
    """Validate the year and selection before reading any member records."""

    year = serializers.IntegerField(min_value=2025)
    scope = serializers.ChoiceField(choices=SCOPES, default="committee")
    member = serializers.ListField(
        child=serializers.UUIDField(), max_length=MAX_MEMBERS, required=False, default=list,
    )

    def validate(self, attrs):
        if attrs["year"] > local_day(timezone.now()).year:
            raise serializers.ValidationError({"year": "That year hasn't started."})
        attrs["member"] = [str(value) for value in attrs["member"]]
        if attrs["member"]:
            attrs["scope"] = "members"
        elif attrs["scope"] == "members":
            raise serializers.ValidationError({"member": "Choose at least one member."})
        return attrs


SCOPE_TITLES = {"committee": "Committee", "members": "Selected members", "all": "All members"}


def parameters(request, data):
    """Apply Member progress's gate, then validate the selection before reading any member records."""
    if "member_progress" not in member_progress_capabilities(request.user):
        raise AdminError()
    query = WrappedStatsParameters(data=data)
    query.is_valid(raise_exception=True)
    return query.validated_data


def build_sheet(params):
    """The year's sheet for the selection: the CSV, its review and notes, and who was selected."""
    now = timezone.now()
    people, selection = wrapped_people(
        params["year"], now, scope=params["scope"], member_ids=params["member"],
    )
    try:
        result = sheet(people)
    except ValueError as error:
        raise serializers.ValidationError({"scope": str(error)}) from None
    return dict(
        year=params["year"], scope=params["scope"], as_of=year_bounds(params["year"], now)[1],
        selection=selection, **result,
    )


class AdminWrappedStatsView(MlaiAdminView):
    """Return the media-intel CSV plus the name review an admin confirms before upload."""

    def get(self, request):
        params = parameters(request, {
            "year": request.query_params.get("year"),
            "scope": request.query_params.get("scope", "committee"),
            "member": request.query_params.getlist("member"),
        })
        result = build_sheet(params)
        logger.info(
            "Wrapped stats exported by account %s: year %s, scope %s, %s rows",
            request.user.pk, params["year"], params["scope"], result["rows"],
        )
        return Response(result)


class AdminWrappedStatsSendView(MlaiAdminView):
    """Build the same sheet and upload it to media-intel as a stat sheet in one step."""

    def post(self, request):
        data = request.data
        member = data.getlist("member") if hasattr(data, "getlist") else data.get("member", [])
        params = parameters(request, {
            "year": data.get("year"),
            "scope": data.get("scope", "committee"),
            "member": member if isinstance(member, list) else [member],
        })
        if not media_intel.configured():
            return self.media_intel_error(media_intel.not_connected())
        result = build_sheet(params)
        name = f"MLAI Wrapped {params['year']} - {SCOPE_TITLES[params['scope']]}"
        try:
            uploaded = media_intel.upload_stat_sheet(result["csv"], name)
        except media_intel.MediaIntelError as error:
            logger.warning(
                "Wrapped stats send by account %s failed: year %s, scope %s, %s",
                request.user.pk, params["year"], params["scope"], error.code,
            )
            return self.media_intel_error(error)
        logger.info(
            "Wrapped stats sent to media-intel by account %s: year %s, scope %s, %s rows, sheet %s, "
            "%s matched, %s unmatched, %s ambiguous",
            request.user.pk, params["year"], params["scope"], result["rows"], uploaded["id"],
            len(uploaded["matched"]), len(uploaded["unmatched"]), len(uploaded["ambiguous"]),
        )
        result.pop("csv")
        return Response(dict(media_intel=uploaded, **result), status=201)

    @staticmethod
    def media_intel_error(error):
        return Response({"error": error.code, "message": error.message}, status=error.status)
