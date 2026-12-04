from datetime import date
from unittest.mock import patch

from django.test import TestCase

from organizations.models import Organization
from startup_updates import monthly_snapshot_archive as archive
from startup_updates.evidence_contract import content_hash
from startup_updates.models import MonthlyEvidenceFragment, MonthlyEvidenceSnapshot
from startup_updates.revisions import capture_snapshot
from startup_updates.source_evidence import stage_source, complete_source
from workflow_runs.models import ContentFactoryRun


class MonthlySnapshotArchiveTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Fixture", domain="evidence.invalid")
        self.month = date(2026, 1, 1)
        self.header = {"events": [], "metrics": [], "source_evidence": {}, "startup": {"name": "Fixture"}}

    def test_exact_hash_reconstruction_amendment_and_cascade(self):
        values = {"a": {"literal": '🦘"\\\n' * 23000}, "b": [None, True, 1.2, {"min": -0.0}], "é": "last"}
        snapshot = archive.freeze(self.org, self.month, self.header, receipts=values.items())
        expected = {**self.header, "source_evidence": values}
        digest = content_hash(expected)
        self.assertEqual(snapshot.content_hash, digest)
        self.assertEqual(snapshot.payload["source_evidence"], {})
        self.assertEqual(archive.logical_hash(snapshot), digest)
        self.assertEqual(archive.logical_payload(snapshot), {**expected, "hash": digest})
        original_part = snapshot.evidence_fragments.first()
        with self.assertRaises(ValueError):
            original_part.save()
        changed = {**self.header, "amended_at": "later"}
        amended = archive.freeze(self.org, self.month, changed, base_snapshot=snapshot)
        self.assertEqual(archive.logical_hash(amended), content_hash({**expected, "amended_at": "later"}))
        self.assertEqual(archive.freeze(self.org, self.month, self.header, receipts=values.items()).pk, snapshot.pk)
        snapshot.delete()
        self.assertEqual(MonthlyEvidenceFragment.objects.exclude(snapshot=amended).count(), 0)
        self.assertEqual(archive.logical_payload(amended)["source_evidence"], values)
        amended.evidence_fragments.filter(ordinal=0, offset=archive.FRAGMENT_BYTES).delete()
        with self.assertRaises(ValueError):
            archive.logical_hash(amended)

    def test_partial_write_rolls_back_snapshot_and_every_fragment(self):
        original = MonthlyEvidenceFragment.objects.bulk_create
        def fail_after_first(rows):
            if rows[0].ordinal:
                raise RuntimeError("fixture interrupted")
            return original(rows)
        with patch.object(MonthlyEvidenceFragment.objects, "bulk_create", side_effect=fail_after_first):
            with self.assertRaises(RuntimeError):
                archive.freeze(self.org, self.month, self.header, receipts=((f"{i:03}", i) for i in range(35)))
        self.assertFalse(MonthlyEvidenceSnapshot.objects.exists())
        self.assertFalse(MonthlyEvidenceFragment.objects.exists())

    def test_existing_inline_snapshot_is_reused(self):
        value = {"one": {"message": "original"}}
        snapshot = archive.freeze(self.org, self.month, {**self.header, "source_evidence": value})
        again = archive.freeze(self.org, self.month, self.header, receipts=value.items())
        self.assertEqual(snapshot.pk, again.pk)
        self.assertNotIn(archive.MARKER, again.payload)
        self.assertEqual(archive.logical_hash(again), snapshot.content_hash)

    def test_normal_capture_survives_run_deletion_and_merges_receipts(self):
        run = ContentFactoryRun.objects.create(
            organization=self.org, workflow="startup_monthly_update", run_id="archive-capture", domain=self.org.domain,
            run_request={"source_receipt_storage_version": 2, "input_sources": ["gmail"]},
            result={"source_evidence": {"gmail:b": {"bundle": {"cleaned_text": "old copy"}},
                                        "other:c": {"bundle": {"cleaned_text": "legacy evidence"}}}},
        )
        for key in ("b", "a"):
            staged = stage_source(run, "gmail", key, {"cleaned_text": key + " current evidence"})
            complete_source(run, "gmail", key, {"source_fingerprint": staged["source_fingerprint"], "events": []})
        snapshot = capture_snapshot(self.org, self.month, run=run)
        run.delete()
        logical = archive.logical_payload(snapshot)
        values = logical["source_evidence"]
        self.assertEqual(list(values), ["gmail:a", "gmail:b", "other:c"])
        self.assertEqual(values["gmail:b"]["bundle"]["cleaned_text"], "b current evidence")
        self.assertEqual(archive.logical_hash(snapshot), snapshot.content_hash)


    def test_writer_reads_original_documents_only_for_legacy_response(self):
        from startup_updates.generation_inputs import generation_inputs
        docs = [{"id": str(i), "text": str(i) + "🦘" * 65000} for i in range(3)]
        header = {**self.header, "manual_sources": {"summary": "Founder notes", "documents": []}}
        snapshot = archive.freeze(self.org, self.month, header, receipts=iter(()), documents=iter(docs))
        projected = generation_inputs(self.org, snapshot.pk, page_documents=True).payload
        self.assertEqual(projected["manual_sources"], {"documents": [], "summary": "Founder notes", "paged_document_count": 3})
        previous_client = generation_inputs(self.org, snapshot.pk).payload
        self.assertEqual(previous_client["manual_sources"]["documents"], docs)
        self.assertEqual(previous_client["hash"], projected["hash"])
        self.assertEqual(archive.logical_hash(snapshot), content_hash({
            **header, "manual_sources": {"summary": "Founder notes", "documents": docs},
        }))

    def test_events_are_paged_in_order_and_amendments_retain_evidence_ids(self):
        from startup_updates.generation_inputs import generation_inputs
        events = [{"id": index * 31 + 3, "summary": f"Original fact {index}"} for index in range(65)]
        snapshot = archive.freeze(self.org, self.month, self.header, receipts=(), events=iter(events))
        self.assertEqual(snapshot.payload["events"], [])
        self.assertEqual(generation_inputs(self.org, snapshot.pk, page_documents=True).payload["paged_event_count"], 65)
        self.assertEqual(generation_inputs(self.org, snapshot.pk).payload["events"], events)
        self.assertEqual(archive.logical_hash(snapshot), content_hash({**self.header, "events": events}))
        amended = archive.freeze(self.org, self.month, {**self.header, "note": "new"}, base_snapshot=snapshot)
        self.assertEqual(archive.event_ids(amended), [item["id"] for item in events])
        self.assertEqual(archive.logical_payload(amended)["events"], events)
