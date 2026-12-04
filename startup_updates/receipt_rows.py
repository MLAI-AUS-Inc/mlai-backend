"""Run-scoped raw extraction receipts, separate from the reusable output cache."""

from hashlib import sha256

from django.db import connections
from django.db.models import OuterRef
from django.db.models.functions import Collate

from startup_updates.models import SourceExtractionReceipt


STORAGE_VERSION = 2
PENDING = "pending-v2:"
COMPLETE = "complete-v2:"
_PROVIDERS = {name: f"pulse_raw_v2_{name}" for name in ("bank_feed", "gmail", "humanitix", "luma", "notion")}


def enabled(run, provider=None):
    return (run.run_request or {}).get("source_receipt_storage_version") == STORAGE_VERSION and (
        provider is None or provider in _PROVIDERS
    )


def _identity(run, provider):
    # The cache key constraint has no run column. Include the immutable run
    # identity in its fingerprint slot; the source fingerprint is in the receipt.
    run_key = sha256(f"pulse-raw-receipts-v2/{run.pk}".encode()).hexdigest()
    return dict(organization_id=run.organization_id, run_id=run.pk, provider=_PROVIDERS[provider], fingerprint=run_key)


def _rows(run, provider):
    return SourceExtractionReceipt.objects.filter(**_identity(run, provider))


def stage(run, provider, source_id, receipt):
    """Return False when this run already completed the same source version."""
    rows = _rows(run, provider)
    current = rows.filter(source_id=source_id).values("pk", "extraction_version").first()
    pending_version = PENDING + receipt["fingerprint"]
    if current and current["extraction_version"] == COMPLETE + receipt["fingerprint"]:
        return False
    if current and current["extraction_version"] == pending_version:
        return True
    # All stage and completion calls hold the scoped run row lock.
    if current:
        rows.filter(pk=current["pk"]).update(extraction_version=pending_version, output=receipt)
    else:
        SourceExtractionReceipt.objects.create(
            **_identity(run, provider), source_id=source_id, extraction_version=pending_version, output=receipt,
        )
    from startup_updates.snapshot_queue import source_changed
    source_changed(run.pk)
    return True


def staged(run, provider, source_id):
    return _rows(run, provider).filter(source_id=source_id).only("output", "extraction_version").first()


def complete(row, receipt):
    row.output = receipt
    row.extraction_version = COMPLETE + receipt["fingerprint"]
    row.save(update_fields=("output", "extraction_version"))
    from startup_updates.snapshot_queue import source_changed
    source_changed(row.run_id)


def completed_gmail_threads(run):
    """Correlate on the indexed receipt identity without reading message bodies."""
    return _rows(run, "gmail").filter(source_id=OuterRef("gmail_thread_id"), extraction_version__startswith=COMPLETE)


def has_pending_receipts(run):
    from startup_updates import gmail_collection
    if gmail_collection.enabled(run):
        unsettled = SourceExtractionReceipt.objects.filter(run=run, organization_id=run.organization_id)
        if unsettled.filter(provider=gmail_collection.PART).exists() or unsettled.filter(
                provider=gmail_collection.PLAN, extraction_version="collect").exists():
            return True
    return SourceExtractionReceipt.objects.filter(
        organization_id=run.organization_id, run_id=run.pk, provider__in=_PROVIDERS.values(), extraction_version__startswith=PENDING,
    ).exists()


def iter_completed_receipts(run):
    """Yield key/receipt pairs in canonical JSON key order, one source at a time."""
    for provider in sorted(_PROVIDERS):
        rows = _rows(run, provider).filter(extraction_version__startswith=COMPLETE)
        collation = "C" if connections[rows.db].vendor == "postgresql" else "BINARY"
        for source_id, receipt in rows.order_by(Collate("source_id", collation)).values_list(
            "source_id", "output",
        ).iterator(chunk_size=1):
            yield f"{provider}:{source_id}", receipt


def cached_output(run, provider, source_id, fingerprint, *, after_run=None):
    """Read one retained completed extraction by source identity and version."""
    rows = SourceExtractionReceipt.objects.filter(
        organization_id=run.organization_id, provider=_PROVIDERS[provider], source_id=source_id,
        run__organization_id=run.organization_id, run__workflow=run.workflow, extraction_version=COMPLETE + fingerprint,
    ).exclude(run_id=run.pk).exclude(run__status="cancelled")
    if after_run is not None:
        rows = rows.filter(run_id__gt=after_run)
    return rows.order_by("-run_id").values_list("output__output", flat=True).first()
