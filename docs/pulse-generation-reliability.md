# Pulse generation reliability

Implemented locally on 31 October 2026 across `mlai-backend`, `valley-backend`
and `mlai-chat`, on `codex/pulse-generation-reliability` in each repository.
This document describes source behavior and synthetic validation, not a deployment.
No model or migration files were added or changed.

## Failure and receipt contract

The reported failure happened after saving a draft: an owner-facing serializer
added `financial_history_evidence: null` to the worker's evidence snapshot.
Valley correctly required equality with the captured snapshot, so that derived
field caused a receipt mismatch even though the saved evidence was intact.

Workers negotiate `X-Pulse-Receipt-Version: 2` on draft results. Version 2 returns
the exact persisted `evidenceSnapshot`, `snapshotHash`, `organizationId`,
`updateId` and reporting month. Derived financial history proof lives in sibling
`reviewContext.financialHistoryEvidence`; it never changes the snapshot hash.
Owner/editor responses retain their existing shape. The new Valley validator also
accepts the known version 1 enrichment from an older backend. Unexpected changed
evidence, conflicting proof, wrong identities, periods or audiences still fail.
Review receives the derived proof separately from receipt comparison.

## Admission and source barrier

Generation persists its request before external collection. It pins the requesting
user, startup, selected sources, provider connection IDs, reporting configuration,
timezone, dates, document IDs, notes and intended audience. Reusing a creation key
with different inputs conflicts rather than changing an existing run.

New runs have `source_preflight_version: 1`. Valley checks every selected provider
before source collection or model work. Checks run with at most four concurrent
probes, bounded timeouts and a relevant read permission check. The response lists
all selected sources in order, including all failures. Document checks require
owned, processed text. Notes/documents can generate without Gmail. An explicit
empty selection never silently selects Gmail; unsupported inputs are reported.

Successful probes are reusable for 120 seconds while paginated resource discovery
continues. Discovery persists cursors, visited pages and exact resource IDs.
Changed connection IDs stop preparation; cached data from another user's account
cannot fill gaps. Failed probes, discovery and preparation warnings remain in
`result.source_preflight`, with `source_preflight_complete: false`.
Downstream endpoints enforce this barrier independently of the worker.

Transient-only preflight failures without a provider retry deadline wait 15, 30
and 60 seconds before requiring user action. HTTP 429 and connector quota errors
instead retain `retry_after_seconds`, `retry_at` and `reason: rate_limited` in
each affected source check. Valley checkpoints the longest provider wait and
resumes preflight after it without consuming the short transient retry budget.
Provider probes, resource discovery and Linear preparation share this failure
classification. Temporary connector failures do not request a reconnect; only
revoked credentials or missing permissions do.
No collection/model work starts during the wait. Revoked permissions and
unsupported sources stop immediately, including when another source is limited. Clients
show each failed source, keep saved progress visible after reload, and offer
`POST /api/v1/community-chat/startups/runs/<id>/retry/` for safe recovery.
The company must be explicitly owned. No selected source is silently omitted.

Xero preflight uses the same bounded HTTP client and shared Redis app/tenant
cooldown as accounting reads and writes. Reconnecting or changing users does not
reset the same Xero tenant's quota; other tenants remain independent. Checks show
the UTC retry time and explain that reconnecting cannot reset the limit. A quota
hit during financial preparation or report refresh keeps the preflight barrier
closed and preserves other source results. A sync quota does not invalidate a
connected credential or advance its successful-sync cursor. Only quota metadata
is shared, never tokens or financial evidence. See Xero's
[rate-limit contract](https://developer.xero.com/documentation/best-practices/api-call-efficiencies/rate-limits/).

The chart-only financial refresh retries a short wait (up to 5 minutes) at most
twice per read and shows the retry time in the founder's reporting timezone. A
longer wait, such as Xero's daily limit, fails the refresh at once and names the
local time to try again, so the panel never sits on "Refreshing" for an hour. A
recovered read clears its retry deadline and attempt count. Every Xero 429, every
response with fewer than 1,000 daily calls left, and every 250th call otherwise
logs `Xero API usage` with the endpoint, remaining minute/day budget, problem and
caller. The daily budget is shared by every environment using the same Xero app
and tenant, so a drop between logged counts that these lines do not explain
points at another caller.

## Collection, execution and review

- Slack, Linear and Analytics discovery is checkpointed rather than silently
  stopping at a fixed catalog-page cap. Repeated cursors are rejected.
- Bank feeds read one transaction page per continuation from the pinned Basiq
  user. Pagination cannot change origin or account. Only dated posted cash facts
  are frozen; bank credits are not treated as revenue, MRR, burn or runway.
- Humanitix and Luma import bounded event catalog pages from the selected account.
  Dated catalog facts get distinct canonical keys and completed deterministic
  evidence receipts. They do not imply attendance or sales.
- Stripe refresh failures remain retryable rather than marking cached figures
  fresh. Financial observations and context reads match selected connection IDs.
- Execution claims increment a durable token under the run-row lock. Collection
  GETs, writes and worker syncs carry that token. Superseded workers cannot commit
  downstream results. Backend-owned request, fence and preflight state cannot be
  replaced by stale worker state. Existing Slack authority lock order is retained.
- Recovery scans the entire paginated backlog, includes queued runs with missing
  heartbeats, and performs a durable transition before enqueueing a failed run.
  Automatic dead-letter recovery is capped at five attempts. Cancellation and
  changed draft revisions cannot be overwritten by recovery.
- A fresh claim of a stopped run gives the failed source step a new bounded
  retry allowance while retaining completed evidence and the recovery history.
  A structured model output failure is reported as `LLM_INVALID_STRUCTURED_OUTPUT`.
  The founder journey alert reports the failed step and its attempt count.
- Generation checkpoints paid synthesis units and adaptively splits oversized
  context without dropping evidence. Shared production Redis leases bound
  concurrent calls per model (`SHARED_LLM_CONCURRENCY`, default 8). Capacity waits
  release the run to the queue; quota failures stop repeated identical attempts.
- Saved revision review is independent. Failed factual review can create at most
  two immutable repairs against the original snapshot. Lost acknowledgements
  replay the saved revision. Remaining review problems produce a saved draft
  requiring founder review, not a false ready result. Publication still requires
  the founder's explicit exact-revision approval.

## Recover a saved draft with a compact receipt

The worker execution claim advertises `draft_receipt_version: 3`,
`progress_protocol: 1` and the configured `max_checkpoint_bytes`. For workers
that negotiate v3, a draft-results POST with `X-Pulse-Receipt-Version: 3`
returns only revision and snapshot references. After a lost save response or a
worker restart, a fenced GET on that same resource with `receipt_version=3`
resolves the references from the original save transaction. A dated founder
edit, a cancelled run or stale execution token prevents recovery against
the newer draft.

The worker sends `{"transition":"draft_saved","revision_ids":[...]}` to
`PATCH /api/content-factory/runs/<run_id>/`. The 64 KiB route checks the
current worker token and exact committed revision IDs under lock. It marks
generation complete and sets factual review as the next durable step. The
stale-run sweeper can pick up that step if the worker loses the transition
acknowledgment or its queue delivery.

Factual review fetches one exact saved revision by adding `revision_id` to
the draft-results GET. The response uses the v2 review shape with the original
evidence and proof. Legacy progress and collection retain their current
transport. If a legacy checkpoint exceeds the limit, the worker can send
`{"transition":"checkpoint_rejected"}` to the small route, which records
`PULSE_CHECKPOINT_TOO_LARGE` without sending the rejected snapshot.

Workers with the negotiated `stage_progress_protocol: 1` can send numeric
progress observations on the same route. The observation contains the current
step, a sequence within the execution, completed and total counts, and a unit.
It updates one step row, leaving the run snapshot and execution lease alone.
Stale sequences cannot rewind the counter. Older snapshot clients still use the
full run protocol. The Pulse run-status response exposes the current observation
when one has been recorded for this execution.

### Model changes and cached evidence

The internal Gmail classification batch query and each submitted classification
row accept the same optional `classifier_policy` digest. It participates in the
classifier version alongside the startup context and reporting period. A retry
posts the policy that produced the saved row. Older workers retain their previous
cache identity when the field is absent.

Gmail and Notion extraction results accept an optional `extraction_policy`
digest. The existing source receipt stores it with the output. Valley reuses an
output only when the digest matches the configured model and reasoning effort.
Both digests are 64 lowercase hexadecimal characters. Source fingerprints,
organisation scoping and execution fences still apply. Deploy backend support
before changing the worker configuration so new results can be reused.

### Monthly source capture and document generation

New monthly runs use run-scoped extraction receipts for Gmail, Notion, bank feed,
Humanitix and Luma. Capture merges completed receipts with older inline evidence in
canonical key order. The Django capture worker writes the original receipts, events and
selected manual documents to 24 KiB fragments in the same transaction as the snapshot.
A saved revision keeps its evidence after deleting its generating run. Erasing the
snapshot deletes the linked fragments. Older snapshots remain readable inline.
The checksum covers the original logical JSON, including the full document text.

For new Gmail runs, hydration reads a thread's message IDs and timestamps, then
fetches one message body per worker turn. Small conversations retain their shared
context. Larger conversations use overlapping text pieces and separate attachment
receipts, all tied to the original thread and message IDs. When a classifier
excerpt ends before the message does, an apparent discard still goes through
full extraction. A missing provider message records partial coverage. The
existing 10 MiB per-attachment parser limit is reported on the attachment.

A worker negotiating `generation_documents_protocol` uses the `generation-v2`
snapshot projection. It reads original documents in pages, verifies each document's
content hash, and sends overlapping text slices for quote extraction. Events and
verified quotes feed draft synthesis in batches. Material developments from each
batch are combined into the monthly memo before independent factual review. The legacy
generation projection reconstructs its original document list. Client progress
reads use a separate projection that excludes source bodies.

When both sides negotiate `snapshot_queue_protocol`, capture returns HTTP 202
while `run_pulse_snapshot_worker` prepares the snapshot. Valley waits between
polls and starts model work after the frozen snapshot is available. PostgreSQL
serializes duplicate capture workers. Cancellation, erasure and changes to
the selected inputs or draft revision are checked before the snapshot is pinned.

Optional Stripe and Xero reconciliation suggestions use the complete frozen
timeline and accounting catalog when they fit in a single bounded request.
If they exceed that budget, the run records the deferral and continues to
drafting. The standalone reconciliation workflow remains available. This
budget applies only to the accounting suggestions.

### Compact worker run reads

Valley workers use the existing service key to request
`GET /api/content-factory/runs/<run_id>/?view=pulse-worker-v1`.
For Pulse runs, PostgreSQL omits the four top-level result keys
`source_evidence`, `update_candidates`, `_cancel_backups`, and legacy result
`startup_memory` before transferring the row to Django. The response preserves
the full run request, including legacy `run_request.startup_memory`, and the
control, attempt, step and recovery fields. The server still stores the full
result. Other workflows and callers using the default view receive the full
representation.

### Paged factual review

Workers negotiating `review_evidence_pages_protocol: 1` request
`evidence_transport=pages_v1` alongside the existing committed-revision
receipt. For monthly snapshots with the standard sections the response
contains the saved memo, rendered markdown, original chart proof, revision
and snapshot hashes, and `evidencePagesVersion: 1`. Read the frozen snapshot
from `/api/v1/integrations/startup-updates/runs/{run_id}/evidence-pages`.
Each page carries at most 24 KiB of UTF-8 bytes before base64 encoding.
Requests carry the execution token, revision ID and revision hash. A cursor
also binds the section and pinned snapshot identity.

Choose one section per stream: `events`, `metrics`, `source_evidence`,
`manual_documents`, or `metadata`. Carry the returned `nextCursor` unchanged
until it is null. Each page carries up to 16 entries. Decode each base64
fragment, join the bytes for its ordinal at the supplied offsets, then decode
UTF-8 and parse the JSON pair `[key, value]`. Arrays use their original
zero-based indices. Object keys follow deterministic order. Manual documents
come from `manual_sources.documents`, with remaining manual-source fields in
`metadata`.

The worker verifies the canonical hash from temporary files before evaluating
claims. It replays all record paths for each claim group and stores validated
shard findings under exact content keys. A later contradiction overrides
earlier support. After a restart, the worker can rebuild a lost spool and
reuse completed checks. A lost verdict acknowledgement can be replayed using
the current saved revision and original chart proof. Legacy snapshots with
a different JSON layout retain their existing receipt format.

Review disk space grows with frozen evidence. Peak worker memory also depends
on the largest decoded individual entry, the saved memo and historical chart
proof. A paged correction uses contradictions traced to original source passages.
Legacy workers continue to read a complete revision when required.
The legacy inline JSONB reader projects pages in PostgreSQL. For archived
sources the reader accesses only rows that overlap the requested byte range.

### Durable work units

An execution claim advertising `work_units_protocol: 1` supports GET and PUT
at `/api/v1/integrations/startup-updates/runs/{run_id}/work-units/{key}`.
Use the worker API key, the current `X-Pulse-Execution-Token`, and a 64-character
lowercase hexadecimal key identifying the inputs and algorithm version.
A GET returns `{"value": ...}` or HTTP 404. PUT accepts the same envelope
up to the advertised `max_work_unit_bytes` (131,072 bytes including JSON
encoding). The first successful value wins. Reclaimed workers can retrieve
the same value with their new execution token. A change to source authority,
run cancellation or data erasure prevents further access. Erasure deletes
these receipts with the rest of the run's source data.

## Validation and reproduction

The source-selection test visits all 2,047 nonempty subsets of eleven supported
inputs. The real preflight endpoint is exercised for every singleton, all 55
pairs and all inputs together. External provider boundaries are mocked: these
tests establish selection, isolation and failure handling, not live credentials.

The database suite uses PostgreSQL 17, including eight competing execution
claims, real HTTP/ORM capture and save, immutable repair/replay, tenant boundaries,
local month boundaries, and the actual Valley receipt validator. The notes-only
flow uses a claimed execution through capture, save, lost-ack replay and review.
No test publishes a synthetic update to a live service.

The user approved only the exact 374-file migration inventory in
[`pulse-reliability-runtime-migrations.json`](pulse-reliability-runtime-migrations.json)
for fresh disposable **local** databases; SHA-256
`6571effcd2fba39449b5984517314d0774d15f17e450fe1a8259d518832e1530`.
The inventory digest alone does not authorize a migration or another environment.
The runner disables dotenv and external networking, verifies every migration
hash, and permits only its disposable database on a dedicated local PostgreSQL
port. Production data and credentials are excluded.

```sh
python scripts/test_without_database.py \
  startup_updates.tests_generation_reliability.SelectionMatrixTests \
  startup_updates.tests_generation_reliability.CachedAccountScopeTests \
  startup_updates.tests_month_scope
python scripts/test_without_database.py --check-models
python scripts/check_test_assignment.py

# Use the explicitly approved isolated environment and its dedicated test port.
python scripts/test_pulse_reliability_database.py \
  --approved-inventory-sha256 6571effcd2fba39449b5984517314d0774d15f17e450fe1a8259d518832e1530 \
  --postgres-port 55479 --worker-source /path/to/compatible/valley-backend \
  --include-regressions
```

Valley: `pytest -o addopts='' -q`. Chat: activate Hermit, then run
`pnpm test:ci` in `desktop`; build with `pnpm build:web:e2e` and run Playwright's
`playwright.web.config.ts` against `pulse-composer.spec.ts`,
`pulse-preflight.spec.ts` and `startup-updates.spec.ts`. Mobile validation is
`flutter test test/features/startup_pulse --no-pub` plus scoped `flutter analyze`.

Backend CI selects the database-free matrix and the independent database boundary
tests. The two tests importing the real private Valley implementation run through
the explicit local `--worker-source` gate. A mandatory cross-repository CI job
still needs a separately configured read credential and pinned Valley checkout;
the existing Content Factory credential must not be repurposed.

Local acceptance results on 31 October 2026:

| Check | Result |
| --- | --- |
| PostgreSQL backend and real Valley contract suite | 119 passed; disposable database teardown completed |
| Backend database-free selection/account/month checks | 21 passed, including 2,047 source subsets |
| Complete Valley suite | 454 passed, including real Redis concurrency |
| Desktop JavaScript suite | 5,975 passed |
| Canonical browser Pulse journeys | 33 passed |
| Native desktop mock-bridge Pulse journeys | 31 passed plus the new source-check/reload/resume test passed |
| Flutter Pulse suite | 92 passed |
| Model drift, new Python module lint, changed-file Biome checks, TypeScript builds and scoped Flutter analysis | Passed; no model changes |

Provider responses and model outputs were synthetic. A broader browser run was
stopped after a missing WebKit executable and a personal-agent composer assertion;
it is not a passing whole-repository browser gate. The native desktop's default
Python asset server also caused JavaScript chunk fetch resets. The failed Pulse
cases passed against a Vite preview of the same E2E build. Use an isolated Vite
preview and an explicit verified port when reproducing native desktop journeys.

## Rollout requirements

1. Release Valley workers that understand both receipt shapes. Each new stage
   uses the protocol advertised by the backend execution claim.
2. Once the production migration has approval, apply
   `startup_updates.0027_monthlyevidencefragment` and deploy the backend with
   `pulse-snapshot-worker`. Confirm that the worker consumes a queued capture
   before rolling out the Chat clients. Run the following checks in the
   approved environment.
3. In an approved environment, test real provider permissions, refresh-token
   expiry, rate limits, revoked connections, empty periods, large catalogs,
   worker restart, queue failure and two simultaneous users/startups.
4. Inspect persisted source checks, cursor progress, execution epochs,
   `next_retry_at`, heartbeat, repair counts and dead letters. Confirm the
   existing reconciliation worker is scheduled and consumes its queue.
5. Verify the original saved draft can resume without creating another update
   or touching its published revision. Operational repair/deployment requires
   separate authorization under `AGENTS.md`.

Live provider acceptance, a production canary and production latency/error-rate
measurement remain release gates. Authentication revocation, provider downtime
and an empty reporting period cannot be guaranteed away; the contract is an
actionable source result and durable progress, with no fabricated or silently
incomplete update.

## Release validation against current main

On 2 November 2026, the user approved the exact 377-file set in
`pulse-reliability-release-test-migrations.json` for fresh disposable local and
GitHub CI test databases. Its SHA-256 is
`2a5810e4f9574febe4bc0c6fdf3666ee50fc1d78afe999b462e187672306e22f`.
The prior 374-file inventory remains unchanged. Three existing migrations from
main were added; this change creates no migrations and grants no production
migration permission. The rebased PostgreSQL Pulse/member-perk suite passed
199 tests, with database teardown completed. Another 57 provider, worker and
ticket-policy checks passed without database access.

For the rebased disposable runner, add
`--migration-inventory docs/pulse-reliability-release-test-migrations.json`
and pass the new approved digest. Deployment retains the production migration
plan gate and must stop if a new, unapproved pending plan is found.

The final PostgreSQL Pulse, source-cache, existing collection, member-perk and
Home regression selection passed 366 tests. The legacy service admission
selection passed six tests, and the complete founder API suite passed 99 tests.
Founder status responses now use the saved preflight run even without Gmail
authorization, so one missing connector cannot hide other failed source checks.
Active runs retain their pinned source selection; changing it requires a new run.

### After Job identity adoption

The current main graph adds the separately approved
`workflow_runs/0008_contentfactoryrun_job_identity.py` to those unchanged 377
files. Use the [378-file inventory](pulse-reliability-job-identity-test-migrations.json)
with SHA-256 `6a24940b944af3e7b56ea2715661495672432238a9cd694cf4cb6eeaca0072f0`
for fresh disposable tests. The [approval record](pulse-reliability-job-identity-test-approval.md)
links the owner's existing approval of the four nullable identity/timestamp
columns; this Pulse correction creates no migration.

The combined local PostgreSQL selection passed 263 tests covering Pulse source
barriers, receipts, connector scoping, CRM protections and Job identity races.
Another 52 database-free regressions passed, including all 2,047 selected-source
subsets. All 11,612 current canonical CI selectors collect; model checks find no
drift. Hosted validation and production acceptance remain required before
declaring the release complete. Preserve the CRM release's adoption/deployment
order and require a fresh production migration plan before promotion.

## Scheduled maintenance

Valley reads heartbeat metadata and pages the service-key authenticated
`open-runs?view=dead_letters` by stable ID. Each recovery page returns at most
50 run IDs. For each candidate, `POST runs/{run_id}/dead-letter-recovery`
takes a positive `max_replays` and returns `enqueue` and `step_key`. Active retries
include a `delivery_token` which Valley posts to the same endpoint after
the broker accepts the job. Only that acknowledgement spends a replay. A lost
delivery becomes eligible again after its 30-minute reservation. The backend
checks the current deadline under a row lock. Stopped runs pass through the
existing membership, revision and execution guards. A retry of a decision
cannot replay the same letter until its next deadline. Stale queued runs
remain visible to heartbeat recovery if delivery to the broker fails.

Monthly dispatch checks `drafts?domain=...&dispatch_month=YYYY-MM-01`. The
response contains the domain and two existence flags, `has_draft` and
`has_open_run`. Existing clients can still request full draft and run lists.
Deploy the backend projections before switching Valley's scheduled job.
