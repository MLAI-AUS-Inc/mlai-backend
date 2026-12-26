# Founder recovery policy

What the server does by itself when a founder's article or topic research stopped (`content_factory/failure_policy_engine.py`), and what staff can press. The scheduled self-heal sweep (`self_heal_sweeps`, `failure_policy`) decides from the shared failure registry (`contracts/failure-codes.json`); there is no other supervisor and no table of its own. A founder never continues a stopped run: they start a new one.

Two switches turn it on, `ARTICLES_FAILURE_POLICY_V2_ENABLED` and `ARTICLES_SELF_HEAL_POLICY_ENABLED`. With either off it only logs what it would do (`self_heal_observed`). It applies to every startup, and only to a run stamped with it when it was dispatched (`run_request.self_heal_policy_v1.cohort == "p2"`): a run that stopped before that is history, so nothing repairs it, gives points back for it or writes to anybody about it. An article must also be kept in MLAI Chat (`run_request.saved_article`). Websites are not its work: their jobs wait, try again and ask for help in `website_adapter`.

## What it decides

`decide(run)` reads and changes nothing. The class of the run's code decides, in this order:

- A run that brought something useful, was cancelled, or was closed with its points given back: nothing more.
- `needs_user`: it waits for the founder, without a time limit, and is looked at once a day.
- `unsupported`, or a code that the registry doesn't know: it stops at once.
- Everything else stops 48 hours after its own failure (its latest failed step's end, else its last update), not after the first sweep that saw it.
- `transient`: tried again after 1, 2, 5, 10, 20, 40 and 60 minutes, then every 60, for 24 hours at most.
- `repairable`: Content Factory goes on with a repair, six times at most.
- `waiting`: looked at again after an hour.
- A research that failed has no step to go on with, so it always stops. Its points go back at once.

`ARTICLES_SELF_HEAL_CLASS_BEFORE_WALL_ENABLED` (default on) is the kill switch for reading the class first.

## What it does

An attempt is reserved under the run's row lock before the request goes out, in `result.self_heal_v1.pending_action`: action, attempt, state and a two-minute lease. A lost answer or a worker that died sends the same attempt again instead of using up another one. The request is `resume` with `self_heal_key` = `<run>:<attempt>`, and only the exact acknowledgement `self_heal_resume` counts. An answer that says for good that the run can't go on (`FINAL_REFUSALS`) stops it with the next sweep. An answer whose effect nobody knows goes to staff (`resume_reconciliation_required`). These notes are written with queryset updates, so `updated_at` never moves.

A stop at a limit is written beside the run's own code, never over it: `self_heal_v1.stop = {code, cap, at}`, and the alert `self_heal_capped` carries `original_code`, `failure_class`, `cap` and `stop_code` (`ARTICLES_SELF_HEAL_PRESERVE_CODE_ENABLED`, default on). The stuck-founder sweep skips such a run, because staff have heard of it.

What the founder reads when a run is given up, and what becomes of the points, is `founder_articles.unwritten` for an article ([founder-articles.md](founder-articles.md)) and `island_research.refund_empty_or_failed_research` for a research.

## Background work

Background work is decided by who asked for it, not by workflow name. `founder_journey_alerts.is_scheduler_run` is true for a run whose saved `run_request.request_source` is `mlai_backend_scheduler`, and for an old `island_refresh` row saved before the scheduler stamped `request_source` (unless its client request id starts with `island-research:`). `founder_run_q()` is the SQL form. Every alert path and this sweep use it, so a nightly run is never repaired here and never alerts by itself. Founder-paid island research (workflow `island_refresh`, a founder request source) alerts like any other founder run. Failures before the alerts' horizon (`ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE`) are history; an invalid horizon selects no runs.

Nightly runs alert only through `background_job_digest` (on with `ARTICLES_STAFF_ALERT_RULES_ENABLED`): `background_job_failing` when one startup's nightly job of a workflow failed three Melbourne nights running (one alert per streak), and the global `background_job_failure_spike` when at least 5% of the startups that ran a nightly job, and at least three, failed on one night. A night counts as failed for a startup only when none of its nightly runs completed that night.

## One alert per cause

A run alert leads with the code that blocks the run (`run_blocking_code`) when the run is blocked, failed or denied, or when its failure asks the founder to act. `run_terminal` and `self_heal_capped` use one alert slot per organisation, workflow and original code (`run_incident_slot`), so repeated failures with one cause raise one alert; a run without a code keeps its own alert.

## Staff

The staff console (`MY_STARTUP_STAFF_CONSOLE_ENABLED`) has two buttons for a stopped run (`content_factory/staff_console.py`): **Retry now** (`retry_now`) and **Resolve and tell the team** (`resolve_and_notify`). Every press needs an `idempotencyKey`; a repeat with the same key gives the first answer. Each one is written into the run's `staff_actions_v1`.

Retry now runs the decision above at once. Its answer adds `retryOutcome`: only `accepted` returns `status=done`, and confirms a matching attempt, not that the work will finish. `not_started` is an action that the policy doesn't allow. `unconfirmed` is a missing, stale or uncertain acknowledgement: check the run before pressing again. A website's work has its own button in the Django admin ([website-adapter.md](website-adapter.md)).

Each console row carries `escalation`, the ladder as data (`content_factory/staff_escalation.py`): a generic or internal stop reaches staff at once, a failed run at 2 hours, an unanswered ask follows the founder's reminders and the staff threshold, and anything that still waits for us after 48 hours sends one owner escalation through the stuck-alert sweep (same channel and `ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED` kill switch; only for stops that crossed 48 hours within the last 7 days). With `ARTICLES_STAFF_ESCALATION_LADDER_ENABLED` off, the sweep keeps the six-hour wait for a failed run and only counts the escalations it would send.
