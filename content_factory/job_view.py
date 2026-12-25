"""A run's backend columns, read like the Content Factory Job they are copied from.

``job_mirror`` and ``backfill_run_job_fields`` keep the copy; ``compare_run_job_fields``
counts where the two differ. The Job is what everything reads. ``status`` is the run's
``delivery_phase``, never the writer's own run status.
"""

# Job attributes a view carries, including its dedicated identity/timestamps.
JOB_VIEW_FIELDS = (
    "job_id", "slack_user_id", "domain", "status", "request_meta", "client_request_id",
    "billing_source_job_id", "billing_amount", "billing_status", "billing_ledger_id",
    "selected_keyword", "selection_reason", "selection_data", "slack_channel_id",
    "slack_root_message_ts", "slack_thread_ts", "progress_message_ts", "posted_progress_ids",
    "last_progress_milestone_index", "last_progress_milestone_key", "last_progress_updated_at",
    "still_working_pinged_at", "article_url", "pr_url", "error_message", "created_at", "updated_at",
)
COMPARED_FIELDS = JOB_VIEW_FIELDS


class IncompleteRunJobIdentity(ValueError):
    """A mirrored Run cannot yet reproduce the Job's identity and ordering."""


class RunJobView:
    """A read-only, Job-shaped view of one run's backend columns."""

    __slots__ = ("run", *JOB_VIEW_FIELDS)

    def __init__(self, run):
        from .job_mirror import JOB_TO_RUN_FIELDS, missing_job_identity_fields
        if missing_job_identity_fields(run):
            raise IncompleteRunJobIdentity("Job identity has not been completely copied to the Run")
        values = {"run": run, "job_id": run.legacy_job_id or run.run_id}
        for job_field, column in JOB_TO_RUN_FIELDS.items():
            values[job_field] = getattr(run, column)
        for name, value in values.items():
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        raise AttributeError("RunJobView is read-only; write the ContentFactoryJob")

    @property
    def run_id(self):
        return self.run.run_id

    def save(self, *args, **kwargs):
        raise TypeError("RunJobView is read-only; write the ContentFactoryJob")

    def __repr__(self):
        return f"<RunJobView {self.job_id} ({self.status})>"


def _job_value(job, field):
    if field == "billing_ledger_id" and getattr(job, "billing_ledger_id", None) is None:
        # The run also carries a research Job's ledger stamp (job_mirror.run_billing_ledger_id).
        from .job_mirror import saved_research_ledger_id
        return saved_research_ledger_id(job)
    return getattr(job, field, None)


def job_field_mismatches(job, view):
    """Names of the compared fields where a Job and its run view differ."""
    if job is None or view is None:
        return [] if job is None and view is None else ["missing_run" if view is None else "missing_job"]
    return [field for field in COMPARED_FIELDS if _job_value(job, field) != getattr(view, field, None)]
