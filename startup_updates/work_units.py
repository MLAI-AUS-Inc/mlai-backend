"""Durable work units for bounded Pulse generation and review."""

from io import BytesIO

from django.db import transaction
from django.db.models import Case, Value, When
from django.db.models.fields.json import KeyTransform
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import UnsupportedMediaType, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from content_factory.run_ownership import OWNER_RESULT_KEY
from core.permissions import HasRooApiKey
from integrations.services.external_connectors import ConnectorOAuthError
from startup_updates.execution import validate_execution
from startup_updates.models import SourceExtractionReceipt
from startup_updates.revisions import RevisionConflict
from startup_updates.slack_lineage import SLACK_RUN_AUTHORITY_KEY
from workflow_runs.models import ContentFactoryRun

WORK_UNITS_PROTOCOL = 1
MAX_WORK_UNIT_BYTES = 128 * 1024
_WORK_UNIT_PROVIDER = "pulse_work_unit_v1"

# The canonical pipeline guard needs the binding, source pins and preflight.
# Source bundles, selections, prior drafts and result history can grow unbounded.
_AUTHORITY_FIELDS = (
    "organization_id", "binding_id", "input_sources", "google_connection_id",
    "source_connection_pins", "source_preflight_version", "source_preflight_complete",
    "data_deleted",
    "pulse_queue",
)
_MONTH_SCOPE_FIELDS = ("target_month", "current_month", "draft_months", "narrative_period",
                       "reporting_timezone", "backfill_window_end", "source_period_contract", "evidence_snapshots", "saved_revisions", "update_id")



def projected_run_authority(model_or_queryset, *, monthly=False, **lookup):
    from startup_updates.run_queue import is_held

    queryset = ContentFactoryRun.objects if model_or_queryset is ContentFactoryRun else model_or_queryset
    selected = _AUTHORITY_FIELDS + (_MONTH_SCOPE_FIELDS if monthly else ())
    fields = {f"authority_{key}": KeyTransform(key, "run_request") for key in selected}
    slack = KeyTransform("slack", KeyTransform("external_context", "run_request"))
    run = get_object_or_404(
        queryset.only("run_id", "domain", "status", "organization_id").annotate(
            **fields,
            slack_pin=KeyTransform(SLACK_RUN_AUTHORITY_KEY, slack),
            has_slack_pin=Case(When(run_request__external_context__slack__has_key=SLACK_RUN_AUTHORITY_KEY,
                                    then=Value(True)), default=Value(False)),
            work_token=KeyTransform("token", KeyTransform("_pulse_execution", "result")),
            backend_owned=Case(When(result__has_key=OWNER_RESULT_KEY, then=Value(True)), default=Value(False)),
        ),
        **lookup,
    )
    run.authority_projection = True
    run.run_request = {key: getattr(run, f"authority_{key}") for key in selected
                       if getattr(run, f"authority_{key}") is not None}
    if run.has_slack_pin:
        run.run_request["external_context"] = {"slack": {SLACK_RUN_AUTHORITY_KEY: run.slack_pin}}
    run.result = {"_pulse_execution": {"token": run.work_token}}
    if run.backend_owned or is_held(run) or run.run_request.get("data_deleted") or run.status not in {"running", "queued"}:
        raise RevisionConflict("This run is no longer accepting worker requests.")
    if run.organization_id is None or str(run.run_request.get("organization_id") or run.organization_id) != str(run.organization_id):
        raise RevisionConflict("The run's startup does not match its source authority.")
    return run


def _work_unit_value(request):
    if (request.content_type or "").partition(";")[0].strip().lower() != "application/json":
        raise UnsupportedMediaType(request.content_type)
    stream = request.stream
    raw = stream.read(MAX_WORK_UNIT_BYTES + 1) if stream else b""
    if len(raw) > MAX_WORK_UNIT_BYTES:
        raise ValidationError("Pulse work-unit requests must fit within 128 KiB.")
    try:
        body = JSONParser().parse(BytesIO(raw), parser_context={"encoding": "utf-8"})
    except (RecursionError, OverflowError):
        raise ValidationError("Pulse work-unit JSON is too deeply nested.")
    if not isinstance(body, dict) or set(body) != {"value"}:
        raise ValidationError("Send a JSON object with a single value field.")
    return body["value"]


class PulseWorkUnitView(APIView):
    """Get one run-scoped receipt or store the first value for a work-unit key."""

    authentication_classes = []
    permission_classes = [HasRooApiKey]

    def get(self, request, run_id, key):
        return self._receipt(request, run_id, key)

    def put(self, request, run_id, key):
        value = _work_unit_value(request)
        return self._receipt(request, run_id, key, value=value)

    @transaction.atomic
    def _receipt(self, request, run_id, key, *, value=None):
        from startup_updates.api_views import _locked_pipeline_run_context, _slack_authority_error_response

        try:
            run, organization, _, _, _ = _locked_pipeline_run_context(
                run_id, request=request, load=projected_run_authority,
            )
        except ConnectorOAuthError as exc:
            return _slack_authority_error_response(exc)
        validate_execution(run, request.headers.get("X-Pulse-Execution-Token"), required=True)
        if organization.pk != run.organization_id:
            raise RevisionConflict("The run's startup does not match its source authority.")
        identity = dict(organization=organization, run=run, provider=_WORK_UNIT_PROVIDER,
                        source_id=run.run_id, fingerprint=key)
        if request.method == "PUT":
            # The run-row lock also serializes execution changes and data erasure.
            # A lost acknowledgement or a new owner therefore sees the first value.
            receipt, _ = SourceExtractionReceipt.objects.get_or_create(
                **identity, defaults={"extraction_version": "1", "output": value},
            )
        else:
            receipt = get_object_or_404(SourceExtractionReceipt.objects.only("output"), **identity)
        return Response({"value": receipt.output})
