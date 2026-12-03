"""Run-local normalization leaves legacy snapshots and cache provenance intact."""
from unittest.mock import patch

from django.test import TestCase
from rest_framework.exceptions import ValidationError

from organizations.models import Organization
from startup_updates import receipt_rows
from startup_updates.data_deletion import _scrub_runs
from startup_updates.source_evidence import complete_source, stage_source
from workflow_runs.models import ContentFactoryRun


class PulseReceiptRowsTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Archive", domain="archive.invalid")
        self.run = self.make("new")

    def make(self, name, *, legacy=False, org=None):
        org = org or self.org
        request = {"draft_months": ["2026-11-01"], "source_receipt_storage_version": 1 if legacy else 2}
        return ContentFactoryRun.objects.create(
            organization=org, domain=org.domain, run_id=name, workflow="startup_monthly_update", run_request=request,
        )

    def finish(self, run, provider, key, bundle):
        pending = stage_source(run, provider, key, bundle)
        output = {"source_fingerprint": pending["source_fingerprint"], "events": []}
        complete_source(run, provider, key, output)
        run.save(update_fields=["result"])
        return output

    def test_many_sources_leave_constant_checkpoint_and_exact_archive(self):
        text = "all source text " * 2048
        with patch("startup_updates.source_evidence._legacy_cached_receipt", side_effect=AssertionError):
            providers = ["bank_feed", "gmail", "humanitix", "luma", "notion"]
            for i in range(64):
                self.finish(self.run, providers[i % len(providers)], str(i), {"cleaned_text": f"{i} {text}"})
        self.run.refresh_from_db()
        self.assertEqual(self.run.result, {})
        self.assertFalse(receipt_rows.has_pending_receipts(self.run))
        seen = []
        for key, receipt in receipt_rows.iter_completed_receipts(self.run):
            self.assertEqual(receipt["bundle"]["cleaned_text"], f"{receipt['source_id']} {text}")
            self.assertEqual(receipt["output"]["source_fingerprint"], receipt["fingerprint"])
            seen.append(key)
        self.assertEqual(seen, sorted(seen))
        self.assertEqual(len(set(seen)), 64)

    def test_retries_bind_exact_source_version_and_do_not_duplicate_rows(self):
        before = stage_source(self.run, "gmail", "abc", {"cleaned_text": "first"})
        self.assertTrue(receipt_rows.has_pending_receipts(self.run))
        after = stage_source(self.run, "gmail", "abc", {"cleaned_text": "new"})
        with self.assertRaises(ValidationError):
            complete_source(self.run, "gmail", "abc", {"source_fingerprint": before["source_fingerprint"]})
        output = {"source_fingerprint": after["source_fingerprint"], "events": []}
        complete_source(self.run, "gmail", "abc", output)
        complete_source(self.run, "gmail", "abc", output)
        with self.assertRaises(ValidationError):
            complete_source(self.run, "gmail", "abc", {**output, "events": ["different"]})
        self.assertIsNone(stage_source(self.run, "gmail", "abc", {"cleaned_text": "new"}))
        self.assertFalse(receipt_rows.has_pending_receipts(self.run))
        self.assertEqual(self.run.source_extraction_receipts.count(), 1)

    def test_cache_reuses_only_verified_owned_origin_and_scrub_removes_bytes(self):
        bundle = {"cleaned_text": "cached"}
        old = self.make("legacy", legacy=True)
        output = self.finish(old, "gmail", "thread", bundle)
        self.assertEqual(stage_source(self.run, "gmail", "thread", bundle)["cached_extraction"], output)
        complete_source(self.run, "gmail", "thread", output)
        old.status = "cancelled"
        old.save(update_fields=["status"])
        another = self.make("another")
        self.assertEqual(stage_source(another, "gmail", "thread", bundle)["cached_extraction"], output)
        foreign = self.make("foreign", org=Organization.objects.create(domain="other.invalid", name="Other"))
        self.assertIsNone(stage_source(foreign, "gmail", "thread", bundle)["cached_extraction"])
        _scrub_runs([self.run], request_id="test", reason="synthetic")
        self.assertFalse(self.run.source_extraction_receipts.exists())
        self.assertIsNone(stage_source(another, "gmail", "thread", bundle)["cached_extraction"])
