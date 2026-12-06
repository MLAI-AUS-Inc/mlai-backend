"""Collect Gmail conversations incrementally, retaining the provider's message and thread IDs."""

from datetime import datetime, timezone
from hashlib import sha256
import json

from django.db import connection as db_connection
from django.db.models import Exists, F, OuterRef, Q, Window
from django.shortcuts import get_object_or_404
from django.db.models.functions import RowNumber
from rest_framework.exceptions import ValidationError

from integrations.services import gmail
from startup_updates.models import GmailAttachmentArtifact, GmailMessageArtifact, GmailThreadArtifact, SourceExtractionReceipt
from startup_updates.source_evidence import stage_source

PLAN = "pulse_gmail_thread_v2"
MESSAGE = "pulse_gmail_message_v2"
PART = "pulse_gmail_part_v2"
DISPATCH = "pulse_gmail_dispatch_v2"
EVENT = "pulse_gmail_event_seen_v2"
TOGETHER_BYTES = 24000  # Matches Valley's conversational-context threshold.
TEXT_CHARS = 16000
OVERLAP = 400
CLASSIFIER_CHARS = 8000


def enabled(run):
    request = run.run_request or {}
    return request.get("source_receipt_storage_version") == 2 and request.get("gmail_message_storage_version") == 1


def erase_mailbox_staging(organization_ids, connection_id):
    """Discard transport inputs while keeping completed evidence for retained drafts."""
    from startup_updates import receipt_rows, snapshot_queue

    scoped = SourceExtractionReceipt.objects.filter(
        organization_id__in=organization_ids, run__organization_id=F("organization_id"),
        run__workflow="startup_monthly_update",
        run__run_request__google_connection_id__in=[connection_id, str(connection_id)],
    )
    inputs = scoped.filter(
        Q(provider__in=[PLAN, MESSAGE, PART, DISPATCH, EVENT])
        | Q(provider=receipt_rows._PROVIDERS["gmail"], extraction_version__startswith=receipt_rows.PENDING)
    )
    for run_pk in inputs.order_by().values_list("run_id", flat=True).distinct().iterator(chunk_size=100):
        snapshot_queue.source_changed(run_pk)
    inputs.delete()


class GmailCollection:
    def __init__(self, run, connection):
        self.run = run
        # A run row is already locked by every worker entry point. PostgreSQL's
        # shared key lock lets concurrent runs read the mailbox and makes
        # disconnect wait for this worker before erasing its transport receipts.
        if db_connection.vendor == "postgresql":
            table = db_connection.ops.quote_name(connection._meta.db_table)
            with db_connection.cursor() as cursor:
                cursor.execute(f"SELECT id FROM {table} WHERE id = %s FOR KEY SHARE", [connection.pk])
                if cursor.fetchone() is None:
                    raise ValidationError("The selected Gmail account was disconnected.")
        else:
            get_object_or_404(type(connection).objects.only("pk"), pk=connection.pk)
        self.connection = connection
        self.rows = SourceExtractionReceipt.objects.filter(run=run, organization_id=run.organization_id)
        from startup_updates.api_views import _get_run_window_bounds
        self.start, self.end = _get_run_window_bounds(run)
        self.scope = {"organization_id": run.organization_id, "google_connection": connection}
        self.attachments_hydrated = 0

    def key(self, *parts):
        return sha256(json.dumps([self.run.pk, self.connection.pk, *parts], separators=(",", ":")).encode()).hexdigest()

    def rows_for(self, provider, *key):
        return self.rows.filter(provider=provider, fingerprint=self.key(provider, *key))

    def create(self, provider, identifier, output, *key, status=""):
        row, _ = SourceExtractionReceipt.objects.get_or_create(
            run=self.run, organization_id=self.run.organization_id, provider=provider,
            source_id=identifier, fingerprint=self.key(provider, *key),
            defaults={"output": output, "extraction_version": status},
        )
        return row

    def warn(self, text, *, unavailable=False):
        request = self.run.run_request or {}
        context = dict(request.get("external_context") or {})
        coverage = dict(context.get("gmail") or {})
        warnings = list(coverage.get("warnings") or [])
        if text in warnings and (not unavailable or coverage.get("unavailable")):
            return
        if text not in warnings:
            warnings.append(text)
        coverage.update(index_partial=True, needs_review=True, warnings=warnings)
        if unavailable:
            coverage["unavailable"] = True
        self.run.run_request = {**request, "external_context": {**context, "gmail": coverage}}
        self.run.save(update_fields=["run_request", "updated_at"])

    def abandon_unread(self, warning):
        """The worker skips Gmail on lost scope, retaining only completed inputs."""
        from startup_updates import receipt_rows
        self.warn(warning, unavailable=True)
        self.rows.filter(provider=PART).delete()
        self.rows_for(PLAN).filter(extraction_version="collect").delete()
        receipt_rows._rows(self.run, "gmail").filter(extraction_version__startswith=receipt_rows.PENDING).delete()

    def candidates(self, limit):
        from startup_updates.api_views import _eligible_gmail_messages
        if (((self.run.run_request or {}).get("external_context") or {}).get("gmail") or {}).get("unavailable"):
            return GmailMessageArtifact.objects.none()
        finished = self.rows_for(PLAN).filter(source_id=OuterRef("gmail_thread_id"), extraction_version="ready")
        newest = [F("internal_date").desc(), F("pk").desc()]
        return _eligible_gmail_messages(self.run, self.run.organization, self.connection).filter(
            ~Exists(finished)
        ).alias(position=Window(RowNumber(), partition_by=[F("gmail_thread_id")], order_by=newest)).filter(
            position=1
        ).order_by(*newest).values("gmail_thread_id", "gmail_message_id", "internal_date")[:limit]

    def in_window(self, stamp):
        return not ((self.start and stamp < self.start) or (self.end and stamp > self.end))

    def start_plan(self, thread_id):
        roster = gmail.get_thread_message_index(self.connection, thread_id)
        if roster.get("id") != thread_id or not isinstance(roster.get("messages"), list) or not roster["messages"]:
            raise ValidationError("Gmail returned an incomplete conversation. Retry source collection.")
        plan = self.create(PLAN, thread_id, {"buffer": [], "split": False, "cursor": 0, "pending": 0, "excluded": 0}, status="collect")
        # Preserve the whole-thread reducer's chronological message order.
        # Gmail's response here contains only IDs and timestamps.
        roster["messages"].sort(key=lambda item: int(item.get("internalDate") or 0) if isinstance(item, dict) else 0)
        entries = []
        for message in roster["messages"]:
            if not isinstance(message, dict) or not message.get("id"):
                raise ValidationError("Gmail omitted a message ID. Retry source collection.")
            stamp = message.get("internalDate")
            if stamp is not None and not self.in_window(datetime.fromtimestamp(int(stamp) / 1000, timezone.utc)):
                plan.output["excluded"] += 1
                continue
            entries.append(SourceExtractionReceipt(run=self.run, organization_id=self.run.organization_id,
                provider=MESSAGE, fingerprint=self.key(MESSAGE, thread_id), source_id=str(message["id"]), output=None,
                extraction_version="pending"))
            if len(entries) == 100:
                SourceExtractionReceipt.objects.bulk_create(entries, ignore_conflicts=True)
                entries.clear()
        if entries:
            SourceExtractionReceipt.objects.bulk_create(entries, ignore_conflicts=True)
        plan.save(update_fields=["output"])
        return plan

    def add_part(self, plan, source_id, messages, attachments):
        self.create(PART, source_id, {"thread": plan.source_id, "messages": messages, "attachments": attachments}, "ready")
        plan.output["pending"] += 1

    def split_message(self, plan, message):
        text = message["cleaned_text"]
        metadata = {**message, "cleaned_text": "", "attachment_manifest": []}
        message_id = message["message_id"]
        step = TEXT_CHARS - OVERLAP
        count = 1 + max(0, (len(text) - TEXT_CHARS + step - 1) // step)
        # A single provider message can yield many bounded text units. Insert
        # batches under the same locked run/cursor transaction, then advance.
        def pieces():
            for ordinal in range(count):
                start = ordinal * step
                yield f"text/{ordinal}", [{**metadata, "cleaned_text": text[start:start + TEXT_CHARS]}], []
            for ordinal, manifest in enumerate(message["attachment_manifest"]):
                yield f"attachment/{ordinal}", [metadata], [{"message": message_id, "manifest": manifest}]
        entries = []
        for suffix, messages, attachments in pieces():
            entries.append(SourceExtractionReceipt(organization_id=self.run.organization_id, run=self.run, provider=PART,
                source_id=f"{plan.source_id}/{message_id}/{suffix}", fingerprint=self.key(PART, "attachments" if attachments else "ready"),
                output={"thread": plan.source_id, "messages": messages, "attachments": attachments}, extraction_version=""))
            plan.output["pending"] += 1
            if len(entries) == 8:
                SourceExtractionReceipt.objects.bulk_create(entries)
                entries.clear()
        if entries:
            SourceExtractionReceipt.objects.bulk_create(entries)

    def buffer_message(self, plan, message):
        state = plan.output
        if not state["split"]:
            # Measure the duplicated text in the worker wire contract and the
            # attachment base64s; keep conversational context while it fits.
            buffered = state["buffer"] + [message]
            binary = sum(4 * ((int(item.get("size_bytes") or 0) + 2) // 3) for msg in buffered for item in msg["attachment_manifest"])
            if len(message["cleaned_text"]) < TOGETHER_BYTES and binary + sum(
                    len(json.dumps(msg)) + len(json.dumps(msg["cleaned_text"])) for msg in buffered) < TOGETHER_BYTES:
                state["buffer"].append(message)
                return
            state["split"] = True
            for previous in state.pop("buffer"):
                self.split_message(plan, previous)
        self.split_message(plan, message)

    def hydrate(self, thread_id, *, fetch_attachments=False):
        plan = self.rows_for(PLAN).filter(source_id=thread_id).first()
        if plan and plan.extraction_version == "ready":
            return True
        if plan is None:
            try:
                plan = self.start_plan(thread_id)
            except gmail.HttpError as error:
                if getattr(error.resp, "status", None) not in (404, 410):
                    raise
                self.warn("A selected Gmail conversation was removed before it could be collected.")
                self.create(PLAN, thread_id, {"pending": 0}, status="ready")
                return True
        messages = self.rows_for(MESSAGE, thread_id)
        row = messages.filter(pk__gt=plan.output["cursor"]).only("pk", "source_id").order_by("pk").first()
        if row:
            try:
                data = gmail.get_message_full(self.connection, row.source_id)
            except gmail.HttpError as error:
                if getattr(error.resp, "status", None) not in (404, 410):
                    raise
                self.warn("A selected Gmail message was removed before its contents could be collected.")
                data = None
            if data is not None:
                if data.get("id") != row.source_id or data.get("threadId") != thread_id or not data.get("internalDate"):
                    raise ValidationError("Gmail returned a different message revision. Retry source collection.")
                artifact = gmail.upsert_message_artifact_from_message_data(**self.scope_args(), message_data=data, preserve_classifier=True)
                if self.in_window(artifact.internal_date):
                    if fetch_attachments and artifact.attachment_manifest:
                        thread, _ = GmailThreadArtifact.objects.only("pk").get_or_create(**self.scope, gmail_thread_id=thread_id)
                        for manifest in artifact.attachment_manifest:
                            self.attachment({"message": row.source_id, "manifest": manifest}, thread)
                            self.attachments_hydrated += 1
                    self.buffer_message(plan, {
                        "message_id": row.source_id, "internal_date": artifact.internal_date.isoformat(), "subject": artifact.subject,
                        "from_address": artifact.from_address, "snippet": artifact.snippet, "cleaned_text": artifact.cleaned_text,
                        "attachment_manifest": artifact.attachment_manifest or [],
                    })
                else:
                    plan.output["excluded"] += 1
            plan.output["cursor"] = row.pk
        complete = not messages.filter(pk__gt=plan.output["cursor"]).exists()
        if complete:
            thread, _ = GmailThreadArtifact.objects.only("pk").get_or_create(**self.scope, gmail_thread_id=thread_id)
            buffered = plan.output.pop("buffer", [])
            if buffered:
                buffered.sort(key=lambda item: (item["internal_date"], item["message_id"]))
                attachments = [{"message": m["message_id"], "manifest": entry} for m in buffered for entry in m["attachment_manifest"]]
                self.add_part(plan, thread_id, buffered, attachments)
            plan.extraction_version = "ready"
        plan.save(update_fields=["output", "extraction_version"])
        return complete

    def scope_args(self):
        return {"organization": self.run.organization, "connection": self.connection}

    def attachment(self, ref, thread):
        manifest = ref["manifest"]
        message = GmailMessageArtifact.objects.only("pk", "gmail_message_id").get(**self.scope, gmail_message_id=ref["message"])
        attachment = GmailAttachmentArtifact.objects.filter(message_artifact=message,
            part_id=str(manifest.get("part_id") or ""), gmail_attachment_id=str(manifest.get("attachment_id") or "")).first()
        if attachment is None:
            attachment = gmail._hydrate_attachment(**self.scope_args(), thread_artifact=thread, message_artifact=message, manifest_item=manifest)
        from startup_updates.api_views import _serialize_attachment
        return _serialize_attachment(attachment)

    def batch(self):
        # Valley's thread reducer visits message text before attachment text.
        row = self.rows_for(PART, "ready").order_by("pk").first()
        if row is None:
            row = self.rows_for(PART, "attachments").order_by("pk").first()
        if not row:
            if self.candidates(1).exists():
                raise ValidationError("Gmail collection is still in progress. Finish hydration before extraction.")
            return []
        part = row.output
        thread_id = part["thread"]
        plan_row = self.rows_for(PLAN).filter(source_id=thread_id).only("output", "extraction_version").get()
        if plan_row.extraction_version != "ready":
            raise ValidationError("This Gmail conversation is still being collected.")
        plan = plan_row.output
        thread = GmailThreadArtifact.objects.only("pk").get(**self.scope, gmail_thread_id=thread_id)
        messages = part["messages"]
        attachments = [self.attachment(ref, thread) for ref in part["attachments"]]
        notes = [f"Excluded {plan['excluded']} messages outside the reporting window."] if plan["excluded"] else []
        if plan["split"]:
            notes.append("This source is one piece of the complete conversation. Each retained message and attachment is submitted separately.")
        bundle = {"gmail_thread_id": thread_id, "source_message_ids": [m["message_id"] for m in messages],
            "source_message_count": len(messages), "cleaned_text": "\n\n".join(m["cleaned_text"] for m in messages),
            "message_payloads": messages, "attachments": attachments, "omitted_message_count": 0, "compression_notes": notes,
            "participant_summary": {"subjects": list(dict.fromkeys(m["subject"] for m in messages))},
            "reporting_window": {"start": self.start.isoformat() if self.start else None, "end": self.end.isoformat() if self.end else None}}
        result = stage_source(self.run, "gmail", row.source_id, bundle)
        if result is None:
            raise ValidationError("Gmail work and extraction receipts disagree. Retry the current run.")
        self.create(DISPATCH, result["source_fingerprint"], {"thread": thread_id, "source": row.source_id,
            "attachments": [item["id"] for item in attachments]}, result["source_fingerprint"])
        return [result]

    def first_thread_event(self, thread_id, canonical_key):
        # Valley's whole-thread reducer keeps the first event per canonical
        # key. Carry that same rule across independently completed pieces.
        _, first = SourceExtractionReceipt.objects.get_or_create(
            run=self.run, organization_id=self.run.organization_id, provider=EVENT,
            fingerprint=self.key(EVENT, thread_id), source_id=canonical_key,
            defaults={"output": None, "extraction_version": "applied"},
        )
        return first

    def submit(self, item):
        from startup_updates.source_evidence import complete_source
        fp = item.get("source_fingerprint") or ""
        dispatch = self.rows_for(DISPATCH, fp).filter(source_id=fp).first()
        if dispatch is None or dispatch.output["thread"] != item["gmail_thread_id"]:
            raise ValidationError("No matching Gmail extraction was staged for this conversation.")
        if any(update["id"] not in dispatch.output["attachments"] for update in item.get("attachment_updates", [])):
            raise ValidationError("Gmail attachment results must belong to the staged source.")
        source_id = dispatch.output["source"]
        complete_source(self.run, "gmail", source_id, item)
        plan = self.rows_for(PLAN).get(source_id=item["gmail_thread_id"])
        first_submission = bool(self.rows.filter(provider=PART, source_id=source_id).delete()[0])
        if first_submission:
            plan.output["pending"] -= 1
            plan.save(update_fields=["output"])
        return first_submission, plan.output["pending"] == 0
