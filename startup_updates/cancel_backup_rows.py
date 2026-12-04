"""First-write cancellation backups for individual canonical Pulse records."""

from django.db import connection

from startup_updates.models import (
    SourceExtractionReceipt,
    StartupEvent,
    StartupMetricObservation,
)

EVENT = "pulse_cancel_event_v1"
METRIC = "pulse_cancel_metric_v1"
PROVIDERS = (EVENT, METRIC)


def rows(run, provider):
    return SourceExtractionReceipt.objects.filter(
        run_id=run.pk,
        provider=provider,
    )


def lock_writers(organization):
    # Distinct runs can update the same canonical identity, including during
    # the gap before a newly introduced event or metric has a row to lock.
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                [f"pulse-canonical-outputs:{organization.pk}"],
            )


def _fingerprint(run, pk):
    # Two bigint primary keys, injectively encoded in the existing indexed key.
    return f"{run.pk:032x}{pk:032x}"


def _target_pk(key):
    return int(key[32:], 16)


def capture(run, record, provider, already_backed_up, serialize):
    if record.run_id == run.pk or already_backed_up:
        return
    snapshot = serialize(record)
    SourceExtractionReceipt.objects.get_or_create(
        organization_id=record.organization_id,
        run=run,
        provider=provider,
        fingerprint=_fingerprint(run, record.pk),
        defaults={"source_id": snapshot.get("run_id") or "", "output": snapshot,
                  "extraction_version": "cancel_backup_v1"},
    )


def snapshot_for(run, provider, pk):
    return rows(run, provider).filter(fingerprint=_fingerprint(run, pk)).values_list("output", flat=True).first()


def _legacy_predecessor(provider, snapshot, legacy):
    if provider == EVENT:
        return legacy["events"].get(snapshot["canonical_key"])
    key = "|".join([str(snapshot.get("source_thread_id") or ""), snapshot["metric_key"],
                    snapshot["period_month"], snapshot["value_text"]])
    prior = legacy["metrics"].get(key)
    if prior and (prior.get("source_provider") or "gmail") == (snapshot.get("source_provider") or "gmail"):
        return prior
    return None


def restore(run, organization, legacy):
    from startup_updates.services import (
        _restore_cancelled_run_events,
        _restore_cancelled_run_metrics,
    )

    for provider, model, write in (
        (EVENT, StartupEvent, _restore_cancelled_run_events),
        (METRIC, StartupMetricObservation, _restore_cancelled_run_metrics),
    ):
        # When a later run overwrote our output, its future rollback must now
        # restore our predecessor, or discard a record we originally created.
        successors = SourceExtractionReceipt.objects.filter(
            organization=organization, provider=provider, source_id=run.run_id
        )
        for pk, key, output in successors.values_list("pk", "fingerprint", "output").iterator(chunk_size=4):
            prior = snapshot_for(run, provider, _target_pk(key)) or _legacy_predecessor(provider, output, legacy)
            if prior and prior.get("run_id") != run.run_id:
                successors.filter(pk=pk).update(output=prior, source_id=prior.get("run_id") or "")
            else:
                successors.filter(pk=pk).delete()

        owned = model.objects.select_for_update().filter(organization=organization, run=run)
        for key, snapshot in rows(run, provider).values_list("fingerprint", "output").iterator(chunk_size=4):
            target = _target_pk(key)
            if owned.filter(pk=target).exists():
                write(organization=organization, backups={key: snapshot}, target_pk=target)
    SourceExtractionReceipt.objects.filter(run=run, provider__in=PROVIDERS).delete()


def scrub_slack(
    run, *, connection, legacy_thread_ids, source_message_ids, event_ids, metric_ids
):
    """Return newly tainted canonical IDs even when their current text is clean."""
    from startup_updates.services import (
        _event_backup_is_safe_to_restore,
        _metric_backup_is_safe_to_restore,
    )

    for provider, safe, tainted in (
        (EVENT, _event_backup_is_safe_to_restore, event_ids),
        (METRIC, _metric_backup_is_safe_to_restore, metric_ids),
    ):
        stream = rows(run, provider).values_list("pk", "fingerprint", "output")
        for receipt_pk, key, snapshot in stream.iterator(chunk_size=4):
            if not safe(
                snapshot,
                connection=connection,
                legacy_thread_ids=legacy_thread_ids,
                source_message_ids=source_message_ids,
            ):
                tainted.add(_target_pk(key))
                SourceExtractionReceipt.objects.filter(pk=receipt_pk).delete()
