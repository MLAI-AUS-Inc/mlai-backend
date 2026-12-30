# Content Factory Job to Run cutover

Each execution should have one row. Today it has two: `ContentFactoryJob` keeps who asked, what was paid and the Slack thread, and `ContentFactoryRun` keeps what the writer reports. Everything reads the Job for its own facts. This is about the copy of them on the run (`content_factory/job_mirror.py`), which is the first half of merging the two.

## The copy

With `ARTICLES_RUN_JOB_DUAL_WRITE_ENABLED` on, every write to a Job is copied onto the columns of its run: `delivery_phase`, `job_meta`, billing, thread, progress and topic choice. A `post_save` receiver does it for saves. A queryset `.update()` sends no signal, so each such place calls `mirror_jobs_to_runs` itself, and `tests/test_run_job_fold.py` fails for a new one that doesn't. The copy never writes the run's `status` or anything the writer reports, never moves `updated_at`, and a failure of the copy never fails the write that caused it.

Nothing reads these columns yet. `RunJobView` (`content_factory/job_view.py`) shows a run in the shape of a Job for the comparison below, read-only.

## Before anything reads the run instead

1. Verify the deployed revision and the effective switch in web and workers. GitHub variables alone are not runtime proof.
2. Run `python manage.py backfill_run_job_fields --dry-run`. Review conflicts, missing and ambiguous records and proposed article links.
3. Apply the reviewed scope for existing runs with `python manage.py backfill_run_job_fields --apply --batch-size 500`. Do not add `--create` routinely. Repeat the dry run: it must find nothing more to do.
4. Run `python manage.py compare_run_job_fields --check`. It passes only for a population that isn't empty and matches completely. Missing, unfilled, ambiguous, orphan, incomplete-identity and mismatched records block it. A comparison with `--updated-since YYYY-MM-DD` covers only that part, from midnight in the backend's time zone.

Reading from the run, and removing the Job table after that, are separate changes. The second one needs its own approval for its specific migration.

## Identity and timestamps

The Run's domain and slack_user_id can differ from the old Job's. `job_domain` and `job_slack_user_id` keep the Job's; never rewrite the Run's identity to force parity. `job_created_at` and `job_updated_at` keep the order that Jobs had. Null means not copied yet; an empty string is a valid copied value.

## Missing historical records

Do not create live or awaiting Runs from old Jobs. A newly runnable record can be picked up by reconciliation or shown to a founder. For finished Jobs, establish canonical execution identity, current ownership, purge history, billing settlement and article references before allowing creation. A current organisation alone does not prove that its old marketing data was not purged.

Historical `--create` accepts only the explicit phases `pr_opened`, `needs_review`, `confirmed`, `cancelled`, `completed`, `error`, `failed` and `denied`. It excludes `blocked`, `auth_required`, all awaiting phases and unreviewed wire aliases. `create_skipped_live` includes all phases outside this history allowlist. Filling facts on an existing blocked Run remains supported and does not change its lifecycle.

Preserve ledger and article references. Never delete a charged Job or recreate purged content just to make the parity check pass. The creation command lacks an organisation allowlist/purge exclusion, so it is not suitable for blanket repair of a mixed historical population.

## Going back

Turning the switch off stops the copy; the Jobs stay as they are and everything goes on reading them. Do not use `backfill_run_job_fields --undo --apply` for that: it blanks the copied columns and unlinks articles broadly, and the copy can fill them again during the operation. Any undo needs its own reviewed scope. Preserve the columns when rolling application code back; dropping them is a separate destructive migration.
