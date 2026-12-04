"""Dispatch owner-signed shared mentions over the private native Dot transport."""

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, TextField, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Replace
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from . import dot_matrix, native_invocations, native_sources, runtime
from .models import AgentAuditEvent, AgentInvocation, AgentInvocationReply
from .policy import AgentPermissionDenied, canonical_hash

QUEUED = "native.matrix.queued"
SENT = "native.matrix.sent"


def dispatch(*, limit=50):
    if not settings.AGENT_RUNTIME_DOT_MATRIX_BINDINGS_FILE:
        return 0
    candidates = pending_candidates()
    processed = 0
    for invocation_id in list(candidates.values_list("pk", flat=True)[:limit]):
        try:
            processed += _dispatch_one(invocation_id)
        except (dot_matrix.BridgeUnavailable, native_sources.SourceUnavailable,
                AgentPermissionDenied, PermissionDenied, ValidationError):
            continue
    return processed


def pending_candidates():
    """Pending invocations with a queued native Matrix request, oldest first.

    Both keys are text with dashes removed, so a UUID compares the same however
    it was written. Each Replace names its output type: Postgres JSON text and
    a Value literal otherwise mix TextField and CharField and Django refuses the
    query.
    """
    queued = AgentAuditEvent.objects.filter(event_type=QUEUED, grant_id=OuterRef("grant_id")).alias(
        invocation_key=Replace(
            KeyTextTransform("invocation_id", "metadata"), Value("-"), output_field=TextField()),
    ).filter(invocation_key=OuterRef("portable_key"))
    return AgentInvocation.objects.filter(status="pending", expires_at__gt=timezone.now(),
        reply__isnull=True).alias(
        portable_key=Replace(Cast("pk", TextField()), Value("-"), output_field=TextField()),
    ).filter(
        Exists(queued),
    ).order_by("created_at", "pk")


@transaction.atomic
def _dispatch_one(invocation_id):
    grant_id = AgentInvocation.objects.values_list("grant_id", flat=True).get(pk=invocation_id)
    grant = runtime._grant(grant_id)
    invocation = runtime.locked(AgentInvocation.objects.all()).get(pk=invocation_id)
    invocation.installation, invocation.grant = grant.installation, grant
    native_invocations.validate_invocation(invocation, grant)
    binding = dot_matrix.configured_binding(grant.installation)
    audit_rows = AgentAuditEvent.objects.filter(grant=grant, metadata__invocation_id=str(invocation_id))
    queued = audit_rows.get(event_type=QUEUED)
    if binding is None or queued.metadata.get("binding") != binding.fingerprint():
        raise AgentPermissionDenied("dot_connection_changed")
    if AgentInvocationReply.objects.filter(invocation=invocation).exists():
        return False
    native_invocations.authorize_source(grant, invocation, "messages:read", expected_generation=invocation.generation)
    binding.verify_room()
    sent = audit_rows.filter(event_type=SENT).first()
    if sent is None:
        source = native_sources.read_invocation(invocation)
        trigger = next((item for item in source["messages"] if item.get("id") == invocation.source_event_id
                        and item.get("author_id") == invocation.owner_public_key
                        and item.get("context_role") == "owner_instruction"), None)
        if trigger is None:
            raise AgentPermissionDenied("dot_request_unavailable")
        text = ("I'm asking from a shared MLAI Chat conversation. Please use a direct reply to this exact "
                "message for your answer so it can go back to that conversation. "
                "Only share data appropriate for the people in that conversation.\n\n" + trigger["text"])
        result = dot_matrix.send_text(binding, text, str(invocation_id))
        runtime.audit(SENT, grant=grant, invocation_id=str(invocation_id), matrix_event_id=result["event_id"])
        return True
    text = dot_matrix.reply_to_shared_request(binding, sent.metadata["matrix_event_id"])
    if text is None:
        return False
    native_invocations.validate_invocation(invocation, grant)
    native_invocations.authorize_source(grant, invocation, "messages:reply", expected_generation=invocation.generation)
    now = timezone.now()
    event = native_invocations.reply_event(invocation, text, created_at=int(now.timestamp()), now=now)
    AgentInvocationReply.objects.create(invocation=invocation, idempotency_key=str(invocation_id),
        payload_hash=canonical_hash({"invocation_id": str(invocation_id), "text": text}),
        event=event, receipt={"matrix_binding": binding.fingerprint()})
    return True
