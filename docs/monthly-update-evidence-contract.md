# Monthly update evidence and revision contract

Implementation began 9 September 2026. The evidence API, matching worker and frontend were deployed on 11 September in the reporting timezone, after approved database verification and passing release checks. Later contract changes still require their own deployment verification.

Monthly updates now have one versioned evidence snapshot, immutable content revisions, and an approval receipt for the exact revision and audience. The active product supports private business health and founder-approved community updates. Investor discovery, fabricated activity, and investor-specific publication choices have been removed. Historical enum values remain readable for compatibility.

## Evidence and revenue

`startup_updates/evidence_contract.py` defines hashes, reporting periods, metric substitution, and deterministic financial guards. `startup_updates/revisions.py` captures startup ID/name, reporting configuration version, period boundaries, metric values/provenance, chart data, and approved narrative evidence. Captured artifacts are copied into the snapshot; they are not rehydrated on a read.

Revenue uses Xero Profit and Loss revenue when available. In the separate financial sync path, an active Xero connection requests accounting reports instead of adding Stripe receipts. The fallback is paid Stripe **invoice sales excluding tax**, with explicit partial-coverage metadata. It does not claim whole-business accounting revenue. Unpaid invoices are excluded; supplier payments never qualify as customer receipts. Ambiguous credit notes, partial payments and missing tax totals remain unknown. Refunds made outside invoice credit notes and non-invoice Stripe payments are not yet reconciled; the UI states this limitation.

Only observations with the accepted calculation basis enter Revenue snapshots. Missing currency-matched observations stay unknown. Last-good Xero observations are retained on failed refreshes. Current-month report requests stop at the reporting cutoff. Stripe paid timestamps are bucketed in the configured timezone. Currency exponent conversion supports zero-, two-, and three-decimal currencies. Stripe pagination continues to completion and rejects a non-advancing cursor.

The former invoice/bill fallback charts and proportional category allocations have been removed. Historical chart gaps are null. Accounting chart points must match the corrected parser against a hashed report with matching dates and accrual basis; unverified legacy observations cannot populate chart history. The snapshot retains each accepted report once and links chart points to its hash. Historical partial reports retain their partial-period flag. New memo KPIs carry numeric values and units from the snapshot; the history serializer does not regex-parse unquantified founder assertions or join different currencies into one series.

Opt-in six-month history retains its original evidence even when a later narrative revision captures newer accounting data. At chart creation or an explicit chart refresh, the server freezes `financial_history._source` with the immutable evidence snapshot ID and hash; this private receipt is included in the revision hash. The private review receipt resolves it only within the same startup and reporting month, verifies the original payload hash, and supplies `evidenceSnapshot.financial_history_evidence` (source ID/hash, period, metrics and charts). Historical chart review uses that proof; current-month prose still uses the revision's current evidence. Missing, malformed or cross-startup references yield `null`, never newer values or the chart output as proof. Existing publications are not rewritten. An explicit chart refresh creates a new source receipt and requires approval of the new revision. Reader projections omit the private receipt and proof, and no client or MCP write accepts them.

Generated financial claims must use `{{metric:revenue}}` style references. The server substitutes the snapshot display value, and replaces generated KPI displays with snapshot values. Free-form financial claims still require evidence review. This is a deterministic guard, not a proof that every narrative claim is true. Groundedness review and founder review remain necessary.

## Worker protocol

1. `POST /api/v1/integrations/startup-updates/runs/{run_id}/evidence-snapshot` captures each requested month's evidence once. The run pins `snapshot_id` and the base `expected_revision`.
2. Valley generates a private draft from that frozen payload. Live context and newly fetched memory are not merged back into generation or review.
3. Each draft-result write includes `snapshot_id` and `expected_revision`. Django locks the run and draft, checks startup/month ownership, and creates a numbered revision.
4. The backend saves the founder-selected Private, Community, or Public disclosure on an unpublished revision. The response includes `revisionId`, `revisionHash`, `snapshotId`, `audience`, and the frozen evidence payload for internal verification. Valley stores these exact returned references and checks disclosure against the run's requested audience.
5. Groundedness review submits `revision_id`, `revision_hash`, and the saved `audience` for those revisions. Stale writes or an audience mismatch return HTTP 409. Review attaches validation metadata without rewriting content or publishing the update. Public review receipts are accepted alongside Private and Community receipts.
6. A retry after a retryable save failure resubmits the stored generated payload. The backend only acknowledges duplicate generation when its input hash and current revision agree.

Candidate auto-selection is not publication approval. Generated revisions start with pending validation. Pending, failed, and needs-review validation block publication.

## Founder API

`GET /api/v1/vibe-raising/business-health/?company_id=...` reads the evidence snapshot of the latest working revision. It reports observed values, missing evidence, source limitations, and a costs-above-revenue flag only for comparable Xero values. No dashboard score or investor activity is inferred.

`POST /api/v1/vibe-raising/business-health/` accepts `companyId`, `timezone`, `currency`, and optional metric definitions (`key`, `label`, `definition`). The UI can add a definition with `metricLabel` and `metricDefinition`. Changes increment the configuration version; prior snapshots do not change.

`POST /api/v1/vibe-raising/updates/` requires the form's `companyId` and `expectedRevision` for edits. It returns a saved revision receipt. Financial values are read-only: the server rejects attempts to replace or clear the frozen value, including attempts to supply unavailable financial data manually. Equivalent formatted values and omitted keys retain the existing evidence. Other changed metrics become clearly labelled founder assertions in a new snapshot. Text and cover edits retain the existing cutoff and snapshot. Refresh financial evidence through the existing source-assisted draft workflow, then review its new revision. The browser cannot supply its own financial provenance or charts. Existing founder-asserted historical values retain their label.

`POST /api/v1/vibe-raising/updates/{id}/publish/` requires `companyId`, `revisionId`, `revisionHash`, and `audienceVisibility`. Approval and publication occur in one transaction. Audience must match the saved disclosure choice. A changed revision or disclosure returns 409. Duplicate approval is idempotent.

Published reads use `published_revision`; editing updates `current_revision`. A cancelled worker cannot remove an approved publication or a later founder edit. Source erasure examines historical evidence revisions too; copied Slack evidence is removed even when the current memo no longer cites it. Community output includes selected metric values and safe quality annotations; it omits private evidence and private financial charts. It is the founder-selected disclosure of the same evidence base, not a separate unconstrained LLM draft.

MLAI Chat's saved-update review applies an explicit `displayConfig.fullMetricKeys` selection to KPI cards, metric evidence and history, including existing revisions. An empty list displays no figures in those fields; aggregate financial, analysis and chart fields are omitted from Chat review when a selection exists because they cannot be filtered by KPI key. A revision with no selection keeps its historical display. The frozen evidence snapshot remains intact for the owner's editor and audit; community previews never include it.

Existing updates without revisions remain labelled `legacy_unverified`; reading does not recalculate their historical values or pretend they were newly approved. They must be saved and reviewed under the new contract before republishing.

## Startup identity and browser behavior

Company ownership and stable organization IDs are authoritative. Domainless companies receive a reserved internal `startup-{company.pk}.invalid` routing alias while their visible website field remains empty. This bridges older domain-keyed integrations without requiring a public website. Existing organization mappings survive company website changes.

Reporting timezone and metric definitions belong to the startup. The monthly-update UI no longer requires Australian business registration. Save and publication forms carry the displayed company ID. Manual source selections are stored per user/company in session storage. Debug logs/caches containing publish form content and local-success publication fallbacks have been removed.

## Approved migration and rollout

Created migration: `startup_updates.0022_reporting_evidence_revisions`, depending on `0021_linear_project_member_artifact` and the user-model dependency.

- Create `MonthlyEvidenceSnapshot`: organization, month, SHA-256 hash, JSON payload, capture timestamp; unique organization/hash.
- Create `MonthlyUpdateRevision`: draft, protected snapshot FK, revision number, audience, SHA-256 hash, structured/rendered content, validation metadata, creation timestamp; unique draft/revision number.
- Create `MonthlyUpdateApproval`: one-to-one revision, nullable approving user, revision hash, audience visibility, approval timestamp.
- Add nullable current/published revision pointers to `MonthlyUpdateDraft`.
- Add `reporting_timezone` (UTC default) and `reporting_config_version` (1 default) to `StartupProfile`. Currency and KPI definitions already exist.

This is an additive schema migration. It does not rewrite existing updates, approve old content, contact providers, or publish anything. Django created and applied these operations successfully in a disposable SQLite test database. Migration consistency checks report no remaining model changes.

Deployment requires explicit authorization. For subsequent contract changes, use this sequence (the initial schema is already deployed):

1. Pause monthly-update worker dispatch while the incompatible API contract changes.
2. Apply `startup_updates.0022_reporting_evidence_revisions` in the separately authorized deployment environment, then release Django's API.
3. Release the matching Valley worker and frontend together. Older workers cannot submit the required snapshot contract, and old editor clients cannot approve revisions.
4. Resume dispatch and smoke-test a startup's snapshot capture, generation/review, private health, founder edit and community publication using the same receipt.
5. Keep historical updates marked legacy/unverified. Saving an old published update archives its existing public content verbatim, creates a new working revision, and requires approval before replacement.

## Verification

- Django system checks and migration consistency checks pass with environment-file loading disabled. Database integration runs use disposable local SQLite only.
- Pure reporting contract: 14 tests pass (supplier receipts, payment/tax evidence, unknown values, DST, hashes, metric tokens).
- Fourteen new revision/API integration tests cover snapshot pinning, duplicate generation, mutable source observations, wrong currency/tenant, stale approval, disclosure, published-copy preservation, configuration validation and domainless founders. The existing regression suites have been updated for the new contract.
- Backend regression run: **320 tests completed, 317 passed and 3 PostgreSQL-only tests skipped** under SQLite. This includes historical Slack evidence erasure. PostgreSQL concurrency tests remain a deployment-environment check.
- Cross-repository test results are recorded in Valley's dated implementation report.

Stripe field semantics: [Invoice object](https://docs.stripe.com/api/invoices/object).

## Calendar-month source boundaries (27 September 2026)

Each generation run now pins a `calendar_month_v1` source period for the monthly
update. Its start is midnight on the first day in the startup's reporting
timezone; its exclusive end is the next month's midnight, capped at the current
instant for the current month. Repeating generation includes earlier activity in
that month. Editing September in a later month still reads September sources.
An old per-publication date or rolling-30-day preference cannot widen this range.
Existing runs captured under the previous contract must be cancelled and started
again rather than silently reusing immutable evidence from a different range.
The worker snapshot/read/result boundaries also enforce this contract, so a worker
already running during rollout cannot finish by submitting an older pinned
snapshot. Those pins remain unchanged; the response explains how to restart.

Slack messages, Notion page versions, Linear issues/project updates, event
curation, and frozen event snapshots all use that range. Gmail already filters
individual messages and attachments within the run window. Luma's surrounding
month context buffer is removed. Analytics current values cover the selected
calendar month (or month to date); the separately labelled comparison covers the
preceding calendar month. Financial source fetching starts in the represented
month. Previously recorded chart history remains separately dated historical
context.

Provider edits after the reporting month are not historical evidence. A retained
in-month Notion page version can be reused after a later edit; without one, that
page is omitted. Later Linear project status/description is omitted while any
available in-month issue or project-update evidence remains usable. This does
not reconstruct provider history that was never retained. No new database
schema or migration is needed for these boundaries.

## Curation continuity context (9 October 2026)

The internal curation-context endpoint projects each prior update to `id`,
`month`, `title`, `updateDate`, `narrativePeriod`, `published_at`, `revisionId`,
`revisionHash`, and `rendered_markdown`. The date-based path uses the published
revision, preserving the existing six-publication selection and chronology.
The legacy monthly-slot path retains its existing selection and current revision.
No archived `evidenceSnapshot`, raw source text, charts, or arbitrary nested memo
fields enter this continuity projection. Full evidence stays in the revision,
owner/editor, and exact-revision verification contracts.

Valley also applies this allowlist when talking to an older backend. It pins
the projected history in the run checkpoint, budgets the complete request, and
does not automatically replay a context-limit failure. This change requires no
database schema migration. The new serializer and endpoint-composition tests
run through `scripts/test_without_database.py` and are assigned to CI.


## Frozen startup context storage

New source receipts retain `startup_context_hash` and the unchanged extraction
fingerprint instead of repeating the full founder profile. Snapshot capture stores
the run's context once at top level. Identical legacy receipt copies are normalized;
distinct legacy values stay in their receipts so no evidence is dropped. Amendments
retain the base snapshot's context. Classification/extraction still use the original
`run_request.startup_context` and their cache identities are unchanged.

Deploy Valley V1 before this backend change: synthesis must remove top-level
`startup_context` before prompting. The snapshot content hash changes with its
storage shape; the owner approved this hash-only writer-input difference. All other
writer input must remain identical. Groundedness review still visits every frozen
value, and founder approval remains tied to the exact saved revision.

Before merging B1, the owner must run Appendix B of the 18 October Pulse speed-up
plan against the latest completed sharded runs and confirm
`only_in_startup_context = 0`. A nonzero result stops rollout for owner review.


## Pulse synchronization and metadata page bounds

Run PUTs with `X-Run-Sync-Response: ack` return control fields and `sync_status`
without the result, step states or attempts. Requests without the header retain
the full response; cancellation and conflict bodies retain their existing shape.
Stored Pulse source_evidence, update_candidates and _cancel_backups survive worker
snapshots that omit them. Sync persistence updates only changed step/attempt fields;
attempt history remains append-only and stale steps are still removed.

Gmail backfill pages now default to 25 metadata IDs and a 40-second work deadline
(`GMAIL_METADATA_PAGE_MAX_RESULTS`, `GMAIL_METADATA_PAGE_DEADLINE_SECONDS`). After
at least one new message, a page may stop fetching metadata at the deadline while
including all reusable artifacts. An incomplete page returns `page_complete: false`
and the same input token, including null for the first page. Re-listing uses the
same run-pinned query; persisted messages are reused until every ID is consumed.
Only a complete final page sets backfill_completed_at. Deploy Valley V2 first so
incomplete first pages are requeued rather than mistaken for completion.

Incremental history pages retain the previous five-result cap because they do not
yet implement the resumable deadline protocol. The larger cap applies to timed
backfill pages.


## B3 source throughput and extraction index

The Linear backfill endpoint processes at most ten project-detail pages or twenty
seconds of work per request, stopping sooner when complete. Counts and project
receipts are aggregated in the response. A rate limit after progress returns that
progress with has_more and the existing retry hint. Each project's saved cursor
retains its original meaning. The run's external_context.linear.last_sync remains
the final individual project response, preserving the curation prompt input.

SourceExtractionReceipt indexes exact extraction fingerprints within an organization
and provider/source identity, with origin run provenance. complete_source writes the
same output alongside the existing run receipt. Lookup excludes cancelled/current/
wrong-workflow origins and verifies that the origin still retains that exact receipt
and output. Missing/stale entries use the original JSON scan; indexed hits bound
that scan to newer runs so an older resumed run cannot displace a newer legacy
receipt. Out-of-order completions retain the newest origin run ID. Fingerprints,
classification versions and extraction contracts are unchanged. No historical data
migration is included. Startup/Gmail source deletion scrubs indexed copies after
locking/scrubbing their origin run, including already completed runs.

The owner initially approved creation of startup_updates.0025_sourceextractionreceipt
for B3 review and execution in disposable CI tests. Production application requires
specific approval for the exact pending migration plan and its matching deployment
SHA256 gate. The migration creates only the receipt table, fingerprint index,
foreign keys and unique organization/provider/source/fingerprint constraint.

An authenticated monthly-update cancellation retains its actor and time in the run audit and records the shared owner-cancellation reason. Founder and staff alerts recognise earlier monthly-update cancellation records with that audit. An interrupted worker or disconnected source remains eligible for operational review.
