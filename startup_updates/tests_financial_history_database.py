"""Immutable publication integration; run only with exact migration approval."""
import copy
import json
from datetime import date
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import TestCase

from community_chat.startups.presentation import update_payload
from organizations.models import Organization
from startup_updates.evidence_contract import content_hash
from startup_updates.models import MonthlyEvidenceSnapshot, MonthlyUpdateDraft
from startup_updates.revisions import approve_and_publish, RevisionConflict, revision_payload, save_revision
from startup_updates.tests_financial_history_unit import evidence_payload, replace_totals


class FinancialHistoryPublicationTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Synthetic financial history", domain="history.example.invalid")
        self.actor = get_user_model().objects.create_user(email="history@example.invalid", password="synthetic-test-password")
        self.month = date(2026, 8, 1)
        self.draft = MonthlyUpdateDraft.objects.create(organization=self.organization, month=self.month)
        self.snapshot = self.make_snapshot(evidence_payload())

    def make_snapshot(self, payload):
        return MonthlyEvidenceSnapshot.objects.create(organization=self.organization, month=self.month,
            payload=payload, content_hash=content_hash(payload))

    def save(self, *, selection=None, snapshot=None, text="We shipped the release."):
        self.draft.refresh_from_db()
        memo = {"summary": text}
        if selection is not None:
            memo["_financial_history_selection"] = selection
        return save_revision(self.draft, memo, snapshot=snapshot or self.snapshot, audience="community",
            expected_revision=self.draft.current_revision_id,
            validation={"groundedness_status": "founder_asserted"})

    def publish(self, revision):
        return approve_and_publish(self.draft, actor=self.actor, revision_id=revision.pk,
            revision_hash=revision.content_hash, audience_visibility=["community"])

    def published(self):
        self.draft.refresh_from_db()
        return update_payload(self.draft, published=True, community=True)

    def test_published_history_and_approval_stay_frozen_across_new_source_evidence_and_text_edits(self):
        first = self.save(selection={"enabled": True, "shareAmounts": False})
        self.publish(first)
        before = copy.deepcopy(self.published())
        payload = evidence_payload()
        replace_totals(payload, -1, 9000, 300)
        new_snapshot = self.make_snapshot(payload)
        edited = self.save(snapshot=new_snapshot, text="We shipped another release.")
        self.assertEqual(edited.structured_memo["financial_history"], first.structured_memo["financial_history"])
        self.assertEqual(self.published(), before)
        self.assertEqual(first.approval.content_hash, first.content_hash)
        first.refresh_from_db()
        self.assertEqual(first.structured_memo["financial_history"]["snapshot"]["points"][-1]["revenue"], 600)
        self.assertEqual(first.structured_memo["financial_history"]["_source"], {
            "snapshotId": self.snapshot.pk, "snapshotHash": self.snapshot.content_hash})
        receipt = revision_payload(edited)
        self.assertEqual(receipt["snapshotId"], new_snapshot.pk)
        self.assertEqual(receipt["evidenceSnapshot"]["charts"]["performance"][-1]["income"], 9000)
        proof = receipt["evidenceSnapshot"]["financial_history_evidence"]
        self.assertEqual(proof["snapshotId"], self.snapshot.pk)
        self.assertEqual(proof["snapshotHash"], self.snapshot.content_hash)
        self.assertEqual(proof["charts"]["performance"][-1]["income"], 600)
        self.assertNotIn("financial_history_evidence", new_snapshot.payload)
        self.assertIsNone(revision_payload(edited, include_evidence=False)["evidenceSnapshot"])
        self.assertNotIn("_source", str(self.published()))
        self.assertNotIn("snapshotHash", str(self.published()["financialHistory"]))

    def test_opt_in_and_refresh_each_need_a_new_exact_revision_approval(self):
        first = self.save(selection={"enabled": True, "shareAmounts": False})
        self.publish(first)
        amounts = self.save(selection={"enabled": True, "shareAmounts": True})
        self.assertNotEqual(first.content_hash, amounts.content_hash)
        self.assertFalse(self.published()["financialHistory"]["shareAmounts"])
        with self.assertRaises(RevisionConflict):
            self.publish(first)
        self.publish(amounts)
        self.assertEqual(self.published()["financialHistory"]["points"][-1]["revenue"], 600)
        payload = evidence_payload()
        replace_totals(payload, -1, 9000, 300)
        refreshed = self.save(snapshot=self.make_snapshot(payload),
            selection={"enabled": True, "shareAmounts": True, "refresh": True})
        self.assertEqual(self.published()["financialHistory"]["points"][-1]["revenue"], 600)
        self.publish(refreshed)
        self.assertEqual(self.published()["financialHistory"]["points"][-1]["revenue"], 9000)
        proof = revision_payload(refreshed)["evidenceSnapshot"]["financial_history_evidence"]
        self.assertEqual(proof["snapshotId"], refreshed.snapshot_id)
        self.assertEqual(proof["charts"]["performance"][-1]["income"], 9000)
        self.assertNotEqual(first.structured_memo["financial_history"]["_source"],
            refreshed.structured_memo["financial_history"]["_source"])

    def test_history_proof_rejects_missing_tampered_or_cross_scope_sources(self):
        revision = self.save(selection={"enabled": True, "shareAmounts": False})
        other = Organization.objects.create(name="Other synthetic startup", domain="other.example.invalid")
        other_company = MonthlyEvidenceSnapshot.objects.create(organization=other, month=self.month,
            payload=self.snapshot.payload, content_hash=self.snapshot.content_hash)
        other_month_payload = evidence_payload()
        other_month_payload["period"]["month"] = "2026-07-01"
        other_month = MonthlyEvidenceSnapshot.objects.create(organization=self.organization, month=date(2026, 7, 1),
            payload=other_month_payload, content_hash=content_hash(other_month_payload))
        tampered_payload = evidence_payload()
        replace_totals(tampered_payload, -1, 999999, 300)
        tampered = MonthlyEvidenceSnapshot.objects.create(organization=self.organization, month=self.month,
            payload=tampered_payload, content_hash="0" * 64)
        bad_sources = [None, {}, {"snapshotId": self.snapshot.pk, "snapshotHash": "wrong"}]
        bad_sources += [{"snapshotId": source.pk, "snapshotHash": source.content_hash}
            for source in (other_company, other_month, tampered)]
        for source in bad_sources:
            with self.subTest(source=source):
                memo = copy.deepcopy(revision.structured_memo)
                if source is None:
                    memo["financial_history"].pop("_source")
                else:
                    memo["financial_history"]["_source"] = source
                candidate = SimpleNamespace(pk=revision.pk, number=revision.number,
                    content_hash=revision.content_hash, snapshot_id=revision.snapshot_id,
                    snapshot=revision.snapshot, audience=revision.audience, structured_memo=memo)
                self.assertIsNone(revision_payload(candidate)["evidenceSnapshot"]["financial_history_evidence"])

    def test_separate_chart_evidence_preserves_writing_narrative_evidence_and_publication(self):
        first = self.save(selection={"enabled": True, "shareAmounts": True})
        self.publish(first)
        published_before = copy.deepcopy(self.published())
        payload = evidence_payload()
        replace_totals(payload, -1, 9000, 300)
        chart_snapshot = self.make_snapshot(payload)
        self.draft.refresh_from_db()
        writing = {
            "startupOverview": "We help builders learn together.",
            "summary": "Writing typed before the refresh.",
            "highlights": ["A new workshop shipped."],
            "lowlights": ["A supplier was late."],
            "learnings": ["Shorter sessions work well."],
            "next_30_days": ["Run another workshop."],
            "asks": ["Introduce us to a venue."],
        }
        edited = save_revision(self.draft, {
            **writing,
            "_financial_history_selection": {"enabled": True, "shareAmounts": True},
        }, snapshot=self.snapshot, financial_history_snapshot=chart_snapshot,
            audience="community", expected_revision=first.pk,
            validation={"groundedness_status": "founder_asserted"})
        for key, value in writing.items():
            self.assertEqual(edited.structured_memo[key], value)
        self.assertEqual(edited.snapshot_id, self.snapshot.pk)
        self.assertEqual(edited.structured_memo["financial_history"]["snapshot"]["points"][-1]["revenue"], 9000)
        receipt = revision_payload(edited)
        self.assertEqual(receipt["evidenceSnapshot"]["charts"]["performance"][-1]["income"], 600)
        self.assertEqual(receipt["evidenceSnapshot"]["financial_history_evidence"]["snapshotId"], chart_snapshot.pk)
        self.assertEqual(self.published(), published_before)
        self.publish(edited)
        self.assertEqual(self.published()["financialHistory"]["points"][-1]["revenue"], 9000)

    def test_separate_chart_candidate_cannot_cross_company_or_month(self):
        from rest_framework.exceptions import ValidationError
        first = self.save(selection={"enabled": True, "shareAmounts": True})
        other = Organization.objects.create(name="Other chart owner", domain="other-chart.example.invalid")
        for organization, month in ((other, self.month), (self.organization, date(2026, 7, 1))):
            candidate = MonthlyEvidenceSnapshot.objects.create(organization=organization, month=month,
                payload=evidence_payload(), content_hash=content_hash({"organization": organization.pk, "month": month.isoformat()}))
            with self.subTest(organization=organization.pk, month=month), self.assertRaises(ValidationError):
                save_revision(self.draft, {"summary": "Retained writing.",
                    "_financial_history_selection": {"enabled": True, "shareAmounts": True}},
                    snapshot=self.snapshot, financial_history_snapshot=candidate,
                    expected_revision=first.pk)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.current_revision_id, first.pk)

    def test_stale_revision_does_not_apply_a_separate_chart_candidate(self):
        first = self.save(selection={"enabled": True, "shareAmounts": True})
        self.publish(first)
        published_before = copy.deepcopy(self.published())
        newer = self.save(text="Writing saved in another tab.")
        payload = evidence_payload()
        replace_totals(payload, -1, 9000, 300)
        with self.assertRaises(RevisionConflict):
            save_revision(self.draft, {"summary": "Unsaved writing.",
                "_financial_history_selection": {"enabled": True, "shareAmounts": True}},
                snapshot=self.snapshot, financial_history_snapshot=self.make_snapshot(payload),
                expected_revision=first.pk)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.current_revision_id, newer.pk)
        self.assertEqual(self.published(), published_before)

    def test_captured_snapshot_hash_encoding_resolves_original_history_proof(self):
        payload = evidence_payload()
        payload["hash"] = content_hash(payload)
        MonthlyEvidenceSnapshot.objects.filter(pk=self.snapshot.pk).delete()
        snapshot = MonthlyEvidenceSnapshot.objects.create(organization=self.organization, month=self.month,
            payload=payload, content_hash=payload["hash"])
        revision = self.save(snapshot=snapshot, selection={"enabled": True, "shareAmounts": True})
        proof = revision_payload(revision)["evidenceSnapshot"]["financial_history_evidence"]
        self.assertEqual(proof["snapshotHash"], payload["hash"])
        self.assertEqual(proof["charts"], payload["charts"])

    def test_archived_evidence_remains_exact_for_legacy_clients_and_scoped_erasure(self):
        from startup_updates.data_deletion import _delete_gmail_derived_outputs
        from startup_updates.models import MonthlyEvidenceFragment
        from startup_updates.monthly_snapshot_archive import MARKER, freeze
        from startup_updates.revisions import worker_revision_payload

        header = evidence_payload()
        header["source_providers"] = ["gmail", "xero"]
        sources = {"gmail:1": {"text": "Synthetic dated source. " * 8000}}
        header["manual_sources"] = {"summary": "Founder notes", "documents": [{"id": 22, "text": "Private upload"}]}
        expected = {**header, "source_evidence": sources}
        expected["hash"] = content_hash(expected)
        snapshot = freeze(self.organization, self.month, header, receipts=iter(sources.items()),
            documents=iter(header["manual_sources"]["documents"]))
        self.assertIn(MARKER, snapshot.payload)
        self.assertGreater(MonthlyEvidenceFragment.objects.filter(snapshot=snapshot).count(), 1)
        revision = self.save(snapshot=snapshot, selection={"enabled": True, "shareAmounts": False})
        v1 = worker_revision_payload(revision)
        full = worker_revision_payload(revision, version=2)
        self.assertEqual(full["evidenceSnapshot"], expected)
        self.assertEqual(v1["evidenceSnapshot"]["source_evidence"], sources)
        proof = full["reviewContext"]["financialHistoryEvidence"]
        self.assertEqual(proof["snapshotHash"], expected["hash"])
        self.assertEqual(proof["charts"], expected["charts"])
        self.draft.refresh_from_db()
        owner = update_payload(self.draft)
        self.assertEqual(owner["evidenceSnapshot"], expected)
        self.assertEqual(owner["manualDocumentIds"], ["22"])
        self.assertNotIn("evidenceSnapshot", update_payload(self.draft, community=True))

        # Same-length corruption of one fragment must invalidate the retained chart proof.
        fragment = MonthlyEvidenceFragment.objects.filter(snapshot=snapshot).order_by("ordinal", "offset").first()
        data = bytes(fragment.data).replace(b"Synthetic", b"Different", 1)
        self.assertNotEqual(data, bytes(fragment.data))
        MonthlyEvidenceFragment.objects.filter(pk=fragment.pk).update(data=data)
        from startup_updates.financial_history import history_review_evidence
        self.assertIsNone(history_review_evidence(revision))

        counts = _delete_gmail_derived_outputs(organization_ids=[self.organization.pk], gmail_runs=[], gmail_only=True)
        self.assertEqual(counts["evidenceSnapshots"], 1)
        self.assertFalse(MonthlyEvidenceFragment.objects.filter(snapshot_id=snapshot.pk).exists())
        self.assertTrue(MonthlyEvidenceSnapshot.objects.filter(pk=self.snapshot.pk).exists())

    def test_the_list_shows_the_same_update_without_its_raw_sources(self):
        from startup_updates.evidence_outline import attach_evidence_outlines
        from startup_updates.monthly_snapshot_archive import freeze

        documents = [{"id": 22, "text": "Private upload " * 4000}]
        header = evidence_payload()
        header.update(source_providers=["gmail", "xero"], metric_history={"revenue": [1, 2]},
            events=[{"id": 4, "summary": "A dated fact"}],
            manual_sources={"summary": "Founder notes", "warnings": ["Check the date"], "documents": documents},
            metrics=[{"key": "revenue", "label": "Revenue", "display_value": "AUD 600", "quality": "reported",
                      "metadata": {"report_hash": "a" * 64, "report_payload": {"rows": list(range(4000))}}}])
        sources = {"gmail:1": {"text": "Synthetic dated source. " * 8000}}
        inline = self.make_snapshot({**header, "source_evidence": sources})
        archived = freeze(self.organization, self.month, {**header, "amended_at": "later"},
            receipts=iter(sources.items()), documents=iter(documents), events=iter(header["events"]))
        for snapshot in (inline, archived):
            with self.subTest(archived=snapshot is archived):
                self.save(snapshot=snapshot, selection={"enabled": True, "shareAmounts": False})
                self.draft.refresh_from_db()
                full = update_payload(self.draft)
                self.assertEqual(full["evidenceSnapshot"]["source_evidence"], sources)
                row = MonthlyUpdateDraft.objects.select_related("current_revision").get(pk=self.draft.pk)
                # Archived uploads are read in pages; the last page is empty.
                with self.assertNumQueries(3 if snapshot is archived else 1):
                    attach_evidence_outlines([row])
                listed = update_payload(row)
                evidence = listed.pop("evidenceSnapshot")
                full.pop("evidenceSnapshot")
                self.assertEqual(listed, full)
                self.assertEqual(listed["manualDocumentIds"], ["22"])
                self.assertLess(len(json.dumps(evidence)), 1500)
                self.assertEqual(evidence["period"], header["period"])
                self.assertEqual(evidence["source_providers"], ["gmail", "xero"])
                self.assertEqual(evidence["metrics"], [{**header["metrics"][0], "metadata": {"report_hash": "a" * 64}}])
                self.assertEqual(evidence["manual_sources"],
                    {"summary": "Founder notes", "warnings": ["Check the date"], "documents": [{"id": 22}]})
        snapshot.refresh_from_db()
        self.assertIn("charts", snapshot.payload)

    def test_legacy_posts_remain_without_history_until_reviewed_opt_in(self):
        first = self.save()
        self.publish(first)
        before = copy.deepcopy(self.published())
        self.assertIsNone(before["financialHistory"])
        self.assertNotIn("financial_history", first.structured_memo)
        self.save(text="An ordinary writing edit.")
        self.assertEqual(self.published(), before)
        opted_in = self.save(selection={"enabled": True, "shareAmounts": False})
        self.assertEqual(self.published(), before)
        self.publish(opted_in)
        self.assertIsNotNone(self.published()["financialHistory"])

    def test_disabled_history_stays_disabled_through_redrafting(self):
        first = self.save(selection={"enabled": True, "shareAmounts": True})
        self.publish(first)
        off = self.save(selection={"enabled": False, "shareAmounts": False})
        self.publish(off)
        redrafted = self.save(text="A new founder-reviewed story.")
        self.assertFalse(redrafted.structured_memo["financial_history"]["enabled"])
        self.publish(redrafted)
        self.assertIsNone(self.published()["financialHistory"])
