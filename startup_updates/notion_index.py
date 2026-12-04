"""Per-run Notion work queue and connection-scoped page versions for Pulse."""

from datetime import timezone
from hashlib import sha256

from django.db import connection
from django.db.models.fields.json import KeyTransform
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from integrations.models import ExternalServiceConnection
from startup_updates.activity_scope import activity_window
from startup_updates.models import SourceExtractionReceipt
from startup_updates.receipt_rows import enabled


CHUNK = "pulse_notion_chunk_v2"
SEEN = "pulse_notion_page_seen_v2"
VERSION = "pulse_notion_version_v2"
PARENT = "pulse_notion_children_v2"
CURSOR = "pulse_notion_cursor_v2"
VERSION_CHUNK = "pulse_notion_text_v2"


def forget_connection(external):
    return SourceExtractionReceipt.objects.filter(
        organization_id=external.organization_id, provider__in=[CHUNK, SEEN, VERSION, PARENT, CURSOR, VERSION_CHUNK],
        source_id__startswith=f"{external.pk}:",
    ).delete()


def _iso(stamp):
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


class NotionRunIndex:
    def __init__(self, run, external):
        self.run = run
        self.external = external
        self.run_key = sha256(f"pulse-notion-index-v2/{run.pk}".encode()).hexdigest()
        ctx = ((run.run_request or {}).get("external_context") or {}).get("notion") or {}
        self.phase_indexed = ctx.get("chunk_queue_version") == 1
        self.rows = SourceExtractionReceipt.objects.filter(organization_id=run.organization_id)

    @classmethod
    def for_run(cls, run, external):
        return cls(run, external) if enabled(run, "notion") else None

    def _key(self, identifier):
        return f"{self.external.pk}:{identifier}"

    def _queue(self, provider):
        rows = self.rows.filter(run=self.run, provider=provider)
        return rows if provider == CHUNK else rows.filter(fingerprint=self.run_key)

    def _chunk_key(self, state):
        # The indexed fingerprint also identifies the current ready queue. A
        # worker fetching the next unit never has to scan completed history.
        if not self.phase_indexed:
            return self.run_key
        return sha256(f"{self.run_key}/{state}".encode()).hexdigest()

    def _create(self, provider, identifier, state, value):
        return SourceExtractionReceipt.objects.get_or_create(
            organization_id=self.run.organization_id, run=self.run, provider=provider,
            source_id=self._key(identifier), fingerprint=self.run_key,
            defaults={"extraction_version": state, "output": value},
        )

    def already_indexed(self, page_id):
        return self._queue(SEEN).filter(source_id=self._key(page_id)).exists()

    def finish_page(self, page_id, *, partial):
        self._create(SEEN, page_id, "partial" if partial else "indexed", None)

    def partial_count(self):
        return self._queue(SEEN).filter(extraction_version="partial").count()

    def add_chunk(self, page):
        _, created = self._queue(CHUNK).get_or_create(
            organization_id=self.run.organization_id, run=self.run, provider=CHUNK,
            source_id=self._key(page["notion_chunk_id"]), defaults={
                "fingerprint": self._chunk_key("unclassified"), "extraction_version": "unclassified", "output": page,
            },
        )
        return created

    def count(self):
        return self._queue(CHUNK).count()

    def batch(self, state, limit):
        chunks = list(self._queue(CHUNK).filter(fingerprint=self._chunk_key(state), extraction_version=state).order_by("pk").values_list("output", flat=True)[:limit])
        missing = {self._key(item["notion_page_id"]) for item in chunks if "chunk_count" not in item}
        if missing:
            totals = {key: (value or {}, state) for key, value, state in self._queue(SEEN).filter(
                source_id__in=missing).values_list("source_id", "output", "extraction_version")}
            for item in chunks:
                info, coverage = totals.get(self._key(item["notion_page_id"]), ({}, "collect"))
                if coverage == "partial":
                    item["compression_notes"] = [*(item.get("compression_notes") or []), "Some source blocks could not be read."]
                if "count" in info:
                    item["chunk_count"] = info["count"]
        return chunks

    def classify(self, chunk_id, classification, extractable_labels):
        row = self._queue(CHUNK).only("output", "extraction_version").filter(source_id=self._key(chunk_id)).first()
        if row is None:
            raise ValidationError("This Notion chunk was not indexed for this run.")
        if row.extraction_version != "unclassified":
            return
        label = classification["relevance_label"]
        row.output = {**row.output, "relevance_label": label,
            "relevance_score": classification.get("relevance_score", 0.0),
            "relevance_reason": classification.get("relevance_reason", ""),
            "extraction_hints": classification.get("extraction_hints") or {}}
        row.extraction_version = "extract" if label in extractable_labels and classification.get("needs_extraction", True) else "skip"
        row.fingerprint = self._chunk_key(row.extraction_version)
        row.save(update_fields=["output", "extraction_version", "fingerprint"])

    def finish_chunk(self, chunk_id):
        self._queue(CHUNK).filter(source_id=self._key(chunk_id)).update(extraction_version="complete", fingerprint=self._chunk_key("complete"))

    def _versions(self, page_id):
        return self.rows.filter(provider=VERSION, source_id=self._key(page_id))

    def _legacy_version(self, key):
        version = KeyTransform(key, KeyTransform("reporting_page_versions", "sync_cursor"))
        return ExternalServiceConnection.objects.filter(pk=self.external.pk).values_list(version, flat=True).first()

    def version(self, page_id, key):
        cached = self._versions(page_id).filter(fingerprint=key).values_list("output", flat=True).first()
        return cached or self._legacy_version(key)

    def remember_version(self, page_id, key, bundle):
        edited = parse_datetime(str(bundle.get("last_edited_time") or ""))
        SourceExtractionReceipt.objects.get_or_create(
            organization_id=self.run.organization_id, provider=VERSION, source_id=self._key(page_id),
            fingerprint=key, defaults={"run": self.run, "output": bundle,
                "extraction_version": _iso(edited) if edited and edited.tzinfo else ""},
        )

    def historical_version(self, page, period):
        start, end = activity_window(period)
        edited = parse_datetime(str(page.get("last_edited_time") or ""))
        if edited and edited.tzinfo and edited < start:
            return None
        page_id = str(page.get("id") or "")
        latest = self._versions(page_id).filter(
            extraction_version__gte=_iso(start), extraction_version__lt=_iso(end),
        ).order_by("-extraction_version", "-pk").values("extraction_version", "output").first()
        best_date = parse_datetime(latest["extraction_version"]) if latest else None
        best_key = None
        # Historical cursors predate row storage. Project only IDs and edit
        # dates for THIS page, then fetch the one winning version. Legacy
        # cursors remain readable without transferring their workspace bodies.
        table = connection.ops.quote_name(ExternalServiceConnection._meta.db_table)
        if connection.vendor == "postgresql":
            sql = f"""SELECT v.key, v.value ->> 'last_edited_time' FROM {table},
                LATERAL jsonb_each(COALESCE(sync_cursor -> 'reporting_page_versions', '{{}}'::jsonb)) AS v
                WHERE id = %s AND v.value ->> 'notion_page_id' = %s"""
        else:
            sql = f"""SELECT v.key, json_extract(v.value, '$.last_edited_time') FROM {table} AS c,
                json_each(c.sync_cursor, '$.reporting_page_versions') AS v
                WHERE c.id = %s AND json_extract(v.value, '$.notion_page_id') = %s"""
        with connection.cursor() as cursor:
            cursor.execute(sql, [self.external.pk, page_id])
            for key, stamp in cursor:
                date = parse_datetime(str(stamp or ""))
                if date and date.tzinfo and start <= date < end and (best_date is None or date > best_date):
                    best_key, best_date = key, date
        if best_key:
            return self._legacy_version(best_key)
        return latest["output"] if latest else None
