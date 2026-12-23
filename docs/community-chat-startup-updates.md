# Startup updates in MLAI Chat

Implemented locally on 20 September 2026. This is a gated integration, not evidence of deployment. It reuses the existing Founder Tools companies, reporting configuration, evidence snapshots, revisions and approvals. Valley remains an internal generation worker; Chat never receives service or provider credentials.

See [Monthly updates and additional copies](startup-monthly-groups.md) for the current
monthly identity, archive pagination, preserved versions and connector boundaries.

## Pulse recovery and drafting agents

Release the backend before Chat. These changes reuse existing run, installation and
connector fields. No schema change or regeneration of past updates is required.

- On Start, an explicit month wins. Otherwise Pulse prefers unfinished private work.
  A publication stays readable while a replacement is in progress. The runs list
  checks the saved revision, membership, connector pins and retry budget. A failed
  attempt marked `superseded` has no scheduled retry and cannot cancel a newer edit.
  Acknowledge dismisses an ended attempt. Cancel stops the selected execution.
- Linear reports connection health separately from `importState`. The latter can be
  `importing`, `rate_limited`, `interrupted` or `unknown`. Respect `importRetryAt`
  and `importPollSeconds`. Only show Retry import for `canRetryImport`. Send
  `POST sources/linear/retry/` with the startup and selected `connectionId`, then
  return the latest opaque `continuation` while `more` is true. Each page rechecks
  account, project selection and worker ownership. An interrupted collection keeps
  the last complete sync and project receipts. Skipping a tool affects this working
  copy only. Retrying an import never creates or publishes an update.
- Roo reads the selected sources. The personal-agent menu identifies installations
  by ID, including distinct bots with the same name. ChatGPT Dot, Grok, Muse and
  Claude Duet use the connected identity and private profile. Review binds the
  recipient, channel, `native_pulse_binding_revision`, startup, month, draft revision,
  notes, selected files and source choices. A changed pairing or draft requires a
  fresh request. Selection alone sends nothing. If the endpoint is unavailable, stop
  without sending a DM.
- `toolScope` on `agent-draft-reply/` says what the agent may use. `own_apps` ("Draft
  with <agent>") asks it to search the apps connected to it, read only, and to list
  every app it tried in `coverageNotes`. `brief_only` keeps it to the startup context,
  reviewed notes and file text; clients that send no `toolScope` showed the founder
  that narrower promise, so they keep it. In both, MLAI's own connector credentials
  and records stay out of the handoff.
- Each request is one `PulseAgentRequest` row (ids and state only, never message
  text). The scheduler (`run_agent_scheduler --native`, stage `pulse_agent_requests`)
  reads the answer when no page is open: 6 hours for ChatGPT and Grok, 24 for Muse
  and Claude Duet, whose inbox is only read when the founder opens them. Ownership,
  the startup, the private room and the exact pairing are rechecked every time. A
  new request for the month replaces the open one. `GET agent-draft-reply/?month=`
  returns the latest request, so a reloaded page shows its progress.
- An `own_apps` answer replaces every section (earlier text stays in the revision
  history). An answer with no highlights and no app sources is not saved. If the
  founder edited meanwhile, theirs stays and the agent's becomes a separate private
  draft. Xero and Stripe figures connected to MLAI refresh while the agent writes and
  join the same revision when ready. `agentProvenance.mentions_amounts` marks text
  that contains money amounts. With `PULSE_RUN_NOTIFICATIONS_ENABLED`, a finished or
  stopped request sends the founder one MLAI message and email.
- The global `PULSE_AGENT_CHAT_REPLY_SAVE_ENABLED` flag controls private drafting.
  With it enabled, `PULSE_AGENT_APPS_DISABLED` can hold back individual routes
  (comma-separated `openai-dot`, `grok-bot`, `meta-muse`, `claude-duet`). Keep
  unverified routes on hold during rollout. This does not affect picture access.
  Installations report `native_pulse_available`, `native_pulse_delivery` and
  `native_pulse_unavailable_reason` so the menu can explain the current state.
- Dot can supply its private connected profile picture. A linked Grok routine or
  paired Muse or Claude Duet may return `_meta["mlai/agentPicture"]` on an
  authenticated reply for a matching pending request. Use raw base64, at most
  32,768 characters (24 KiB decoded), for a single-frame JPEG, PNG, WebP or GIF
  up to 1024 pixels per side. Null clears the cached picture. The private picture
  cache expires in 24 hours and is scoped to owner, installation and pairing.
  A custom signed picture takes precedence. Absent or invalid photos fall back to
  the agent identity. The app never fetches arbitrary image URLs from a reply.

## Experience and scope

The React desktop/browser Pulse screen now opens **Startups**. `/pulse` remains the route so existing profile-panel links continue to work. Flutter is unchanged. The default journey is My startup → Add/select startup → Write or generate → Save and review → Approve privately or publish to Community updates. Monthly periods default to the current month in the startup's timezone. The setup form includes timezone and currency; website is optional. Separate staff review, weekly scheduling, notification delivery, and a mobile port are outside this increment.

Every request for startup-specific data must carry an explicit owned `company_id` (query) or `companyId` (JSON). Requests cannot fall back to the account's active startup. Account/community changes discard late client responses, and the backend independently checks ownership. The shared feed requires an authenticated MLAI Chat account and checks the audience of each approved revision.

## API

All paths are under `/api/v1/community-chat/startups/`. Except the signed browser handoff and read-only public update page, they accept only `CommunityChatAccountAuthentication` and use the existing account-cookie origin enforcement or native opaque bearer session. Responses use `Cache-Control: private, no-store`.

| Path | Method | Contract |
| --- | --- | --- |
| `bootstrap/` | GET | Account public ID, relay URL, founder profile/companies and capabilities |
| `companies/` | GET/POST | Reuse company creation/upsert and organisation mapping |
| `active-company/` | POST | Select an explicitly owned company |
| `settings/` | GET/POST | Reporting timezone, currency and existing health configuration |
| `sources/` | GET | Scoped connector availability, status, account and warnings |
| `documents/` | GET | Company-owned documents and extraction status |
| `documents/session/`, `documents/complete/` | POST | Existing scoped signed-upload protocol |
| `connect/<provider>/` | POST | Five-minute signed, single-use Chat-session/company/provider ticket |
| `connect/browser/` | GET | Redeem ticket after checking session revocation/auth version; enter existing OAuth |
| `updates/` | GET/POST | Owner archive (50 per page, `offset`); save requires `saveMode: draft` |
| `updates/<id>/` | GET | Current owner revision and community preview; `version=published` reads approved revision |
| `updates/<id>/publish/` | POST | Requires `reviewed: true`, exact revision ID/hash and saved audience |
| `community/` | GET | Approved updates this viewer may read, with matching hash and audience receipt, 50 per page |
| `community/<id>/` | GET | Single readable publication, otherwise 404 |
| `community/startups/<org id>/` | GET | Visible history and count, or 404 when empty |
| `community/featured/` | GET | Ranked readable Community and Public updates, excluding Private |
| `public/<id>/` | GET/HEAD | Anonymous read-only HTML for the exact approved public revision; private/community/draft updates return 404 |
| `generate/` | POST | Explicit company, targetMonth, selected inputSources, optional notes/document IDs |
| `runs/active/`, `runs/<id>/`, `runs/<id>/results/` | GET | Existing persisted run contract, restricted to this company's domain |
| `runs/<id>/cancel/` | POST | Existing scoped cancellation and cleanup |
| `runs/<id>/retry/` | POST | Resume a stopped run from its checkpoint (the founder who started it), or resend a queued/running run nobody is working on (any founder of the startup) |
| `runs/` | GET | Recent runs (30 days, newest 20) with `phase`, liveness and retry fields, for the month list and run card |
| `runs/<id>/acknowledge/` | POST | Dismiss an ended run's card on every device |

The facade delegates domain behavior to the existing services rather than duplicating startup state. Generation uses the existing active-run deduplication; clients disable duplicate submission. It does not introduce a new durable idempotency-key protocol. Polling backs off from 2.5 to 15 seconds, stops on terminal status, and pauses in background. Completed drafts refresh the archive. Failed status reads offer retry.

GET requests to `runs/active/` and `runs/<id>/` accept `view=progress`.
This form returns stage states, warnings, the update ID and the terminal state.
It skips step artifacts and draft contents, including private evidence snapshots.
Clients fetch the saved update separately when the founder opens it. Requests
without the option retain the full response.

Owner archive/detail responses include the selected revision's private
`evidenceSnapshot`, including when `version=published` selects an older approved
revision. Dashboard financial reporting uses that frozen snapshot independently
of the metrics selected for sharing. Community and public projections never
include the snapshot. Refreshing historical reporting evidence creates a separate
private approved update, preserving shared revisions and approval receipts.

## Written by and the team — 10 December 2026

Signed-in MLAI Chat reads of shared updates (`community/`, `community/<id>/`,
`community/startups/<org id>/`, `community/featured/`) and the founder's
`communityPreview` carry two more fields, added by
`community_chat/startups/people.py`:

- `writtenBy`: `{name, avatarUrl, profileId, pubkey, founder}` or `null`. The person
  who approved the revision being shown (`MonthlyUpdateApproval.actor`);
  publications without an approval row, or whose approver is no longer active,
  fall back to the startup's founder (its first active member, or the legacy
  owner).
- `team`: the startup's other active members in join order, same shape, at most
  12. `founder` is true for the founding member.

`avatarUrl` is kept only when it is `https`; `profileId` is the member's
`community_chat_profile_id`; `pubkey` is the person's most recently used
verified chat key (or `null`), which the apps use to open their profile. No email,
role or membership date is sent. The public link page and emailed guest pages
do not get these fields. No migration.

## Past months: queueing, liveness and honest retry — 4 December 2026

From the Pulse past-month audit. No migration.

- **Liveness.** Every run payload (`runs/active/`, `runs/<id>/`, `runs/`) adds
  `lastActivityAt` (newest of Valley's heartbeat and the run's last write),
  `stalled` (queued or running, quiet for three minutes), `waitingToStart`,
  `held`, `queuePosition`, `nextRetryAt` and `automaticRetriesLeft` (Valley's
  next automatic retry of a stopped run), `canRestart`, `canStartAgain` and
  `acknowledged`. Valley sends `{"transition": "heartbeat"}` on the run PATCH
  every 30 seconds while it holds a run (`heartbeat_protocol: 1` in the
  execution claim); the backend stamps `_valley_meta.last_heartbeat_at` with a
  single `jsonb_set` and leaves `updated_at` alone.
- **Self-heal.** A founder status read of a stalled run, or of a waiting run
  whose dispatch failed or was not picked up within a minute, resends it to
  Valley (at most once a minute per process). Valley's per-run lease stops a
  double run.
- **Honest retry.** `canRetry` is true only when `runs/<id>/retry/` will accept
  it (`startup_updates.execution.resume_refusal`, shared with
  `claim_execution`, plus the founder who started it). Otherwise the app offers
  `canStartAgain`, which drafts the same month from a fresh run. A refused
  retry returns 409 `pulse_resume_unavailable`.
- **Start never half-succeeds.** When Valley cannot be reached after the run
  is saved, `generate/` and `retry/` return **202** with
  `code: "pulse_start_delayed"` and the normal run payload instead of 503. The
  run self-heals on the next poll.
- **Error codes.** Start conflicts are 409 with `{"detail", "code"}`:
  `pulse_run_in_progress`, `pulse_inputs_changed`, `pulse_draft_changed`,
  `pulse_queue_full`. A queued month's retry is `pulse_queued`.
- **Queue several months.** `generate/` with `"queue": true` while another
  month is drafting creates that month's run held behind it
  (`run_request.pulse_queue.held`), and returns `queued: true`. Up to 12 held
  runs per startup. Held runs are never "the" open run, are hidden from
  Valley's recovery and refuse a worker claim. When a run ends (worker sync,
  cancel, a founder poll, or the minute `pulse_sweeps` scheduler entry) the
  oldest held run is released and dispatched. A stopped run Valley will retry
  by itself still holds the slot.
- **Empty updates.** An update with no saved or published revision (left by a
  waiting, failed or cancelled first draft) is hidden from `updates/` and
  `previousUpdates`, and `resolve_update` drafts into it instead of creating
  "#2", unless a run is drafting into it.
- **Active run.** `runs/active/` uses the same open-run rule as the start check
  (any open run for the startup, whichever Gmail connection started it).
- **Notices.** With `PULSE_RUN_NOTIFICATIONS_ENABLED`, the `pulse_sweeps`
  scheduler entry sends a Chat DM from MLAI (which raises a phone push) and an
  email when a run is ready, or needs attention after Valley stops retrying.
  One row per run, outcome and channel (`ContentFactoryCallbackEvent`, the
  article draft-ready outbox pattern). Bootstrap's `draftReadyPush` follows the
  flag; `queueMonths` and `runsList` advertise the new contract.

## Founder titles, kept introductions and feed order — 19 November 2026

Founder saves accept optional `updateTitle` (at most 120 characters). It is stored
on the revision as `custom_title`, so a published revision keeps its approved
title while an edit awaits approval. Reads return it as `updateTitle` (and
`customTitle` for the editor); blank restores the numbered "<Month> update" title.
Generation and saves that omit it keep the previous title.

Generation no longer rewrites `startupOverview`. A generated draft keeps, in order:
the overview frozen on the run (a deliberate blank stays blank), the update's saved
overview, or the startup's `short_description` from when it was added. Generated
text is used only when none exists. Own-AI saves follow the same rule.

The community feed orders by reporting month, then `update_date`, then first
publication, never by the last re-publish. Community payloads include
`updateDate`, `datePrecision` and `firstPublishedAt`.

## Plain-language context and own-AI drafts — 25 October 2026

`startupOverview` is optional text of at most 2,000 characters in founder saves,
generated results, and the MCP `save_narrative_draft.narrative` object. It describes
what the startup does, who it helps, and the problem it solves in one or two short
sentences. An omitted field retains a saved overview; an explicit empty string
clears it. An overview alone does not qualify an empty monthly update for approval.
Read responses omit this field when a historical revision never had it, while
preserving a saved empty string. Reopening an old draft therefore does not turn
missing context into a founder's instruction to suppress the generated overview.
Historical publications remain unchanged and never acquire live profile text.
The overview uses the existing financial redaction rules in shared views and
financial-history exports; opting into chart amounts does not disclose amounts
embedded in the introduction.

Generation accepts the same optional field separately from monthly notes. The
run freezes it as `startup_overview`, including deliberate blank text. The compact
snapshot `startup` includes the frozen profile's `short_description`,
`problem_solved`, and `target_audience`, plus an explicit override when supplied.
Full source context still uses the existing deduplicated `startup_context` field.
A repeated request for the same active run and overview reuses that run; changed
background conflicts until the founder finishes or cancels it. This does not
change the monthly activity window or create a monthly event from company context.

The own-AI brief supplies these safe profile fields and asks for conversational,
self-contained bullets: one or two summary bullets and up to four in other
sections. Each bullet states what happened and why it matters, preserves material
limitations, and explains necessary terminology. Source-retrieval and coverage
notes remain in the private `coverageNotes` field. Asks identify a supported action
without inventing deadlines, contacts or needs.

The overview belongs to the saved revision and approval hash. Owner preview,
community/public projections, public HTML, email draft results and Markdown export
all use the selected revision. Reads never fill historical omissions from a live
company profile. Shared projections apply the same monetary redaction as all other
narrative sections. Own-AI writes remain private and require explicit founder
review; overview edits cannot bypass stale-revision or failed-evidence checks.

The real HTTP/ORM regression is
`community_chat.tests.test_startup_readability_database`. For an isolated local
run, use `scripts/test_pulse_readability_database.py` only after explicit approval
of the exact 373-file inventory in
`pulse-readability-test-migrations-2026-10-25.json` (SHA-256
`8495cdb1a849bbca019ea54ac59fcd2b14d6e2de3b3b98555fcfad70555f1810`).
The user approved this exact inventory for disposable local and CI test databases
on 25 October 2026. That approval does not authorise production migrations.
The runner disables dotenv, external credentials and network access, verifies all
migration hashes, and creates and deletes a fresh disposable SQLite database.
`--include-regressions` also runs the existing startup identity, review, financial
and progress tests within the same verified migration scope.
`--sample-output /absolute/path.json` exports only the fictional RouteNest test
trace after all tests pass. The deterministic API fixture is identified as such;
`--generated-sample /absolute/model-sample.json` instead replays the narrative
from an approved synthetic Valley preflight and records its file hash and model
names. It makes no model call or backend request outside the local test client. This feature
adds no model changes or migrations.

## Connection tiles and lifecycle additions — 26 September 2026

The source catalog contains `gmail`, `stripe`, `humanitix`, `xero`, `bank_feed`, `notion`, `google_drive`, `slack`, `linear`, `google_analytics`, and `luma`. Existing fields are preserved; each source adds `connectMode` (`oauth` or `api_key`), `canConnect`, `canDisconnect`, and `usableForUpdates`. Chat discovers accessible Analytics properties automatically when a draft starts. The separate `connect/google/` handoff requests website/Search Console consent; it is not a Valley input. GitHub remains a separate publishing connection.

- `POST connect/<provider>/` returns `authorizationUrl` for OAuth. The browser redeems the one-use ticket and creates its own OAuth session, avoiding native API-cookie/browser-cookie mismatches. Luma/Humanitix instead accept `apiKey` through their existing scoped validators. The server chooses the return URL: `/my-startup/connections?company_id=<owned-id>&connected=<provider>` on the configured Chat origin (since November 2026 also `from`, `update_id` and `error`; see "Connecting tools for Pulse" below). Native clients refresh when the founder returns to the app.
- `DELETE sources/<provider>/` requires the explicit company and disconnects only the owned `connectionId`. Omitting the ID is supported only when exactly one account is connected.
- `DELETE updates/<id>/` takes `companyId`, `revisionId`, and `revisionHash`. A changed revision or active generation returns 409. Deletion removes its community publication, revisions, approval receipts, and unreferenced snapshots. Shared evidence and connected accounts remain.
- `generate/` requires explicit `inputSources`. An empty selection with notes/documents becomes manual-only; an empty selection without evidence returns 400 instead of silently enabling Gmail. Existing independent-update identity and persisted step-progress contracts are unchanged.
- Draft saves accept `inputSources`, including an explicit empty list. Private memo selection metadata is separate from frozen evidence; changing toggles does not claim new data was fetched or rewrite past provenance.

Bootstrap advertises `capabilities.draftReadyPush: false`. Completed runs record one durable `startup_update_completion` receipt with identifiers, a timestamp, and `deliveryState: unavailable`. Repeated worker callbacks preserve it. This is an integration point for the existing attested push gateway, **not an enabled delivery queue**. No raw APNs tokens or alternative transport bypass the Chat privacy gate. Clients must not promise a push notification while this capability is false.

These additions create no schema changes. The local checks cover every signed OAuth provider, API-key delegation, cross-company disconnect isolation, exact-revision deletion, source selection and completion deduplication. They do not prove live provider consent, successful real-device OAuth, or push delivery. Live acceptance requires the founder's provider accounts and an approved environment.

## Connection preflight and Linear authentication failures

Pulse now saves the generation request and checks every selected source before
collection or model work. See [Pulse generation reliability](pulse-generation-reliability.md)
for the durable barrier, recovery and worker receipt contract.
An expired Linear access token is refreshed during source preparation.
A rejected or missing refresh credential marks that exact connection
version as `error`, with a safe reconnect warning; `sources/` exposes it as
`needs_reauth`. The warning is recorded again after a failed draft transaction
rolls back, without overwriting a newer OAuth reconnection. Saved credentials
and imported evidence are retained. Successful refresh or reconnection clears
the warning.

Run status exposes `sourceChecks` for every selection, including a safe reconnect
message for Linear rather than a Chat-session authentication error. Failed checks
remain visible after reopening Pulse. A changed source selection starts a new
request; retrying the saved run retains its original sources. The backend never
silently removes a selected source or substitutes another account's evidence.
Transient checks wait and retry without treating credentials as revoked.
These changes require no schema migration.

## Valley queue availability

Valley validates that a worker consumes its run queue before accepting new jobs
or retries. A worker outage returns HTTP 503 with the existing saved run ID,
`retryable: true`, and `valleyDispatch.failureKind: worker_unavailable`.
The member-facing message explains that no worker is ready and the update is
saved; it does not incorrectly describe this as a sign-in or source failure.
Queue admission failures retain the existing run and its source selection.

Status reads show a warning for a failed dispatch or an acknowledged run that
has remained queued beyond the redispatch threshold. They retain `state: queued`
and do not imply that source collection has started, fail the run, or publish
another job as a side effect of polling. Running and completed runs do not
inherit this queue warning. The Linear authentication fix is independent: it
cannot restore a worker whose queue subscription was cancelled.

## Evidence, editing and disclosure

- Generated content is private. Curation may include sensitive supported facts for founder assessment. Automated candidate selection is not human approval.
- Notes and extracted document excerpts are included in the versioned snapshot with content hashes; writer and verifier both receive that snapshot. Missing metrics remain unknown. Numeric zero is retained. Explicitly clearing an editable operating metric removes its frozen value. Imported financial, Analytics and Luma figures remain read-only under the existing founder-edit policy; their connectors own changes.
- A manual write or substantive human correction creates `validation.groundedness_status = founder_asserted`. It requires explicit human review. An audience-only or unchanged save preserves prior validation; it cannot erase failed/pending checks. Missing validation cannot publish.
- Approval verifies the exact current revision ID, content hash and audience. Later edits leave the prior approved version available until another revision is approved. Conflicts return 409. Draft saves through Chat do not award completion rewards.
- Community responses strip exact financial metrics and amount-bearing prose, retaining the existing relative single-period comparison. They exclude raw evidence, attachment metadata, storage paths, provider identifiers and private analysis. New revisions can explicitly include the [six-month financial history](startup-progress.md#pulse-financial-history--25-october-2026); sharing dollar amounts requires the founder's separate opt-in, saved and approved with that revision. Existing posts receive no new chart automatically.
- Uploaded source documents remain private inputs. Their selection is editable. Full startup offboarding removes snapshots through the existing deletion service. Deleting an individual source attachment does not rewrite historical snapshots; frozen evidence is retained with the saved update.

## Rollout

`COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED` defaults to **false**. Disabled endpoints return 404 with an explanatory message. Keep it false until backend/database integration and configured-provider acceptance checks pass.

This increment adds no model changes or migration files. It depends on the already-present reporting schema, including `startup_updates.0022_reporting_evidence_revisions`, and the existing account-session schema. Confirm the deployed migration state before enabling. Never infer deployed state from local source or a historical plan.

Deploy compatible Django/Valley versions, update Chat's browser CSP to permit signed uploads to `https://storage.googleapis.com`, verify `COMMUNITY_CHAT_FRONTEND_URL` and allowed origins, and then enable the flag. Native source connection opens the browser and returns to the web Connections page; native users return to the app and source status refreshes. There is no new native deep-link callback. Chat automatically discovers provider resources when a draft starts; native and browser clients no longer require per-resource pickers.

The deployment's storage-CORS setup includes `https://chat.mlai.au`, `tauri://localhost` and `http://tauri.localhost` alongside the existing website origins. Keep these origins in the default policy because `deploy_postmigrate` reapplies it on every release. Signed uploads still require their scoped, expiring URLs; this does not make the bucket public.

Rollback by disabling the flag. Saved startups, drafts and approvals remain in Django. Switching off the flag disables access; it does not undo publications or delete source data.

## Validation and rollout acceptance

Checks on the isolated PR branches based on current main:

- 85 database-free backend tests covering the facade, review policy, evidence, source extraction, covers and progress contracts; system and model-drift checks pass.
- 61 database integration tests pass against the approved current-main inventory, including Chat journeys, exact revision approval, company isolation, independent update identity and reporting evidence.
- Valley full suite: 140 passed.
- Chat typecheck and 12 focused model/session tests pass. Five mocked browser journeys and five desktop journeys pass, including stale approval and resumed/cancelled/completed generation.
- The full Chat `just ci` run passed. Companion PRs: [Chat #188](https://github.com/MLAI-AUS-Inc/mlai-chat/pull/188) and [Valley #55](https://github.com/MLAI-AUS-Inc/valley-backend/pull/55).

The user-approved original 339-migration inventory was applied only to a fresh disposable SQLite test database: all 18 integration/revision tests passed. Current main subsequently added reporting identity/progress and other existing migrations. With user approval, the final 347-migration inventory was applied to another fresh disposable SQLite database: all 61 integration tests passed. Both databases were removed afterward. No migration file is created or modified by this feature.

The [current inventory](startup-update-pr-test-migrations-2026-09-20.json) SHA-256 is `171b4df656f530095e9222a352b946577be14657dbacf4b7aa79b48cada069f8`. The [original approved inventory](startup-update-test-migrations-2026-09-20.json) is retained as historical test evidence. The approved test command was:

```sh
.venv/bin/python scripts/test_startup_updates_database.py \
  --approved-inventory-sha256 171b4df656f530095e9222a352b946577be14657dbacf4b7aa79b48cada069f8
```

The runner validates migration file hashes, clears credentials and dotenv loading, blocks network access, and refuses any database outside its new temporary SQLite directory. Its suites cover Chat journeys, canonical revisions, independent update identity, reporting canaries, company scoping and progress-chart evidence.

These mocks and synthetic databases do not prove a live Django/Valley/provider round trip. Live OAuth, signed-storage CORS, production generation timing and runtime configuration require environment acceptance before enabling the flag. Xero's existing pre-generation sync can hold the HTTP request while refreshing stale data; check latency with the intended source before rollout. Merging follows the repositories' normal CI/deployment workflows; enabling the feature remains a separate runtime configuration action.


## Recent activity and persistent source defaults — 26 September 2026

`GET sources/` now adds `enabled`, `selectionMode: recent_activity`, and
`activityWindowDays: null`, and `activityPeriod: reporting_month`. `enabled` represents inclusion in new drafts, separate
from account connection. `POST sources/<provider>/` with `enabled: true|false`
and an explicit owned company stores that company's default. It does not revoke
credentials, disconnect the account, delete data, or rewrite an existing draft.
Defaults live under the existing StartupProfile `progress_configuration` JSON,
keyed by company ID; no schema migration is needed. Clients use saved defaults
only when opening a new draft and continue sending the explicit draft allowlist.

Chat generation uses the selected calendar month in the reporting timezone,
ending at the next month's boundary and capped at now for the current month.
Editing an older month does not import later activity. Financial reports and
stored metric observations retain that same reporting-month identity.

- Slack, Analytics, and Linear catalogs are discovered automatically and pinned
  on the run. This does not overwrite legacy manual resource selections. Slack
  backfill receives the actual run bounds, and cached thread membership is based
  on in-window messages rather than a thread's latest reply. Extraction strips
  cached messages outside the range.
- Linear discovery includes the accessible catalog so historical projects are
  not lost to a current-day selection list. Worker bundles include only project,
  issue, or update activity in the chosen window and omit inactive projects.
- Notion pages must have a last-edited timestamp inside the activity window
  before their contents are hydrated. Gmail uses its existing period-bounded
  message and attachment evidence path.
- Luma event context uses the selected month without adjacent-month events. It continues to read cached connector data; this change
  does not introduce a fresh attendance sync during generation.
- Analytics uses the selected reporting month (its reports are day-granular),
  with separately labeled prior-month comparison data.
- Google Drive remains connectable but is explicitly unavailable as an update
  input because this workflow has no Drive importer. The catalog says so instead
  of claiming its data will be included.

Catalog discovery is bounded to 20 pages and fails explicitly on a repeated or
unfinished cursor. Configuration failures return a useful 400 source error.
This keeps discovery scoped and avoids silently truncating a startup's resources.

Validation: 83 database-free tests cover facade/lifecycle contracts, persistent
company inclusion, recent date boundaries, resource paging, historical Slack
membership, cached-message exclusion, Luma and Analytics ranges, and the existing
date identity and source-evidence contracts. Cached Slack/Linear classification is reset once per run, only for captured resources with in-window activity, so a new monthly revision can reuse in-month inputs without deleting prior evidence or content. No migrations or database-backed suites were run for this
change. Real provider consent, fresh-data latency, and Django/Valley round trips
remain release acceptance checks; these edits are not evidence of deployment.

## Native connection completion — 27 September 2026

The Chat sources catalog now includes `google_search_console` and `github` as
website authorizations. Both explicitly set `usableForUpdates: false` and
`enabled: false`; they are not accepted as update-generation input sources.
They reuse the existing organization-scoped Google and GitHub credential stores.
Google Search Console requests the website baseline scope, separately from Gmail.
Disconnect is not advertised for these cards because Google shares its credential
row with Gmail and GitHub website setup owns repository binding.

`POST /api/v1/community-chat/startups/connect/<provider>/` accepts the selected
owned `companyId` and returns `authorizationUrl`. The canonical providers are
Gmail, Stripe, Xero, Bank Feed, Notion, Google Drive, Slack, Linear, Google
Analytics, Google Search Console and GitHub, using their snake-case keys. The
legacy `google` key and hyphenated Drive/Analytics/Bank Feed/Search Console keys
remain accepted. Humanitix and Luma use `apiKey` instead; a successful Chat
response includes `connected`, derived from their provider's persisted catalog
status rather than merely returning HTTP 200.

Browser callers omit `returnTo`. Completion goes to the trusted Chat frontend's
`/my-startup/connections?company_id=<id>&connected=<provider>`. Native production
clients send `returnTo: "mobile"` (desktop uses the same value) to receive
`mlaichat://connections?company_id=<id>&provider=<provider>`. The desktop
development application sends `returnTo: "desktop-dev"` for the identical
callback on `mlaichat-dev`. These are fixed allowlisted destinations; arbitrary
caller-supplied return URLs are not accepted. No tokens, email addresses,
repository names or authorization codes are sent back through the native URI.
Clients refresh the company-scoped catalog to determine actual success.

OAuth states are signed, short-lived and consumed once through the shared
cache. Gmail and the external connector callbacks recover the initiating
account from state without requiring a browser login cookie, including when
the browser happens to be logged into a different MLAI account. Chat sessions
and company ownership are checked again before the token exchange. GitHub
also checks that the selected company's website has not changed. Native
redirects use a dedicated response class after complete URI validation, since
Django's ordinary redirect rejects custom schemes. Provider errors do not
manufacture a successful source state; users can return to Chat and retry.

The GitHub installation flow still requires repository access selection and,
when multiple repositories are granted, website setup must choose the publishing
repository. A website domain is required. New Chat connections do not send
legacy Slack notifications or start website scans as a side effect.

Humanitix and Luma require a key from the user's provider dashboard; this code
does not offer OAuth for them. Bank Feed requires configured Basiq credentials
and the provider's bank consent journey; Notion requires configured OAuth plus
page access approval. Stripe honors the existing registered OAuth scope: its
default is read-only, but a Platform registration may require read/write and
cannot safely be changed to an Extension by altering this endpoint alone.
Google Drive authorization remains separate from the unimplemented update
importer.

Database-free regression validation uses synthetic OAuth responses and blocks
database and network access, with no migrations:

```sh
python scripts/test_without_database.py \
  community_chat.tests.test_connection_oauth_handoffs \
  community_chat.tests.test_startup_lifecycle \
  community_chat.tests.test_startup_activity_defaults
```

The tests exercise provider authorization URLs, account/organization-bound token
storage adapters, Google and GitHub native HTTP redirects, missing cookies,
unrelated browser accounts, state expiry/replay, revoked sessions, return-URI
allowlisting and API-key confirmation. This is not evidence of deployed
provider approval, live credential persistence or native OS callback delivery.


## Three sharing audiences

The draft and exact-revision approval APIs accept `audienceVisibility` as
`public`, `community`, or `just_me` (also their single-item array form). Public
cannot be combined with another audience. All saves and generation remain
unpublished working revisions until the founder explicitly reviews and approves
their revision ID, hash, and audience. Generation pins the selected audience in
the run request so a completed draft preserves it after navigation or reload.

`public` includes a read-only anonymous HTML page at `public/<id>/` and includes
the update in the signed-in MLAI community feed. Owner reads with
`version=published` include `update.publicUrl` only while the published revision
has a public approval receipt with the same content hash. The page uses the same
allowlisted narrative and selected-metric projection as the community preview;
source documents, raw evidence, provider identifiers, and private analysis are
excluded. Narrative is rendered as escaped text dot points, including multiline
points; arbitrary HTML is never rendered. Anonymous users cannot comment or
edit. Signed-in members can discuss Public posts in the open relay.

`community` means **MLAI Committee & Mentors**. The startup team can read its
own posts. Other readers need an active committee assignment linked to their
account (`PointsAdmin.role=committee`) or an active approved `MentorProfile`.
A volunteer level, staff flag, admin assignment, invitation to Private updates
or pending application does not grant this access. The API checks membership
on each request before pagination, ranking, counting or attaching people.
This applies to existing and new posts without rewriting approvals or rewards.

`just_me` remains the default. Private updates are available in the team's
workspace and through existing explicit viewer and group grants. Only invited
readers receive `sharedWith: "you"` in their feed. Both restricted audiences
return `commentsEnabled: false`. Open relay rooms cannot enforce these audiences.

Approving a restricted version or deleting a post revokes its anonymous link.
A saved draft leaves the last approved version in place. Responses use
`no-store`. Existing read throttles apply. A best-effort cache counter warns
with `pulse_bulk_read` when one account receives 150 restricted rows in five
minutes, including repeat reads. Logs contain the account ID, count and window,
without update identifiers or content. The counter makes no access decisions.

### Closing legacy Pulse discussions

The API change takes effect on rollout. Older comments live separately in open
relay rooms. Closing them requires an authorised maintenance window. No schema
migration or new founder approval is needed.

1. Back up the relay. Pause publication and disable the startup surface via
   `COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED`. Drain all relay instances and
   subscriptions for the cutover. Deploy the restricted reader before clients.
2. Supply `PULSE_CUTOVER_RELAY_DSN` only to the operator process. Run
   `python manage.py secure_pulse_discussions --community-id <uuid>`. This
   read-only inventory checks the configured relay host, tenant, canonical room
   IDs and names. It selects previously Community-approved updates except those
   currently approved for Public. Review the IDs and digest for that tenant.
3. With explicit approval, repeat the same command with
   `--apply-digest <reviewed-digest>`. A changed room list aborts the transaction.
   It archives the selected rooms as private and ends their memberships while
   retaining messages. A later Public approval does not reopen an archived room.
   Repeat the inventory and confirm it is empty. Remove the operator credential.
4. Restart the relay, enable the updated clients and restore the startup surface.
   Check an ordinary account, a committee member, a mentor, the startup team and
   a Private invitee. Verify old rooms are inaccessible and Public discussions
   still work. If validation fails, keep the affected surface disabled. Copies
   people previously downloaded cannot be recalled.

Database-free verification covers the three audience values, exact public
approval, selective metric disclosure, generation audience persistence, anonymous
HTML content negotiation, safe narrative escaping, multiline bullet identity,
read-only methods, and hidden/unavailable public links. Existing facade, review,
lifecycle, and activity tests are included. Database-backed integration tests
were not run because this checkout requires explicit approval for their test
database migrations.

## External agent MCP draft handoff — 3 October 2026

The separately gated Valley remote MCP offers a client picker, existing-account
OAuth resume, one-startup consent, private narrative imports and revocation. It
keeps Xero/Stripe financial evidence server-owned and requires founder review.
See [the MCP contract and rollout guide](valley-mcp.md). Local implementation is
not evidence of deployment or a ChatGPT directory approval.

An untouched AI-supplied draft is approved with the ordinary publish call:
`reviewed: true` with the exact `revisionId`, `revisionHash` and the saved
`audienceVisibility`. The consent, connection and own-AI request endpoints added
on 16 November 2026 are described in
[Own-AI connections that last](valley-mcp.md#own-ai-connections-that-last--16-november-2026).

## Financial disclosure policy

- Community responses disclose financial information only as `financialChart: {revenue, costs}`: two relative values between 0 and 1, normalized to the larger aggregate total (both are 0 when both totals are 0). The chart requires selected canonical `revenue` and `monthlyCosts`/`monthly_costs` values with compatible currency, provenance and accepted quality. Missing, conflicting, partial or unverified totals produce no chart. Amounts, currency strings, custom metrics and financial line items are never returned: `metrics` and `metricEvidence` are empty and both `displayConfig` lists are empty. Raw evidence, attachment metadata, storage paths, provider identifiers, exact financial charts and private analysis stay private.
- The same projection applies to community previews and existing approved publications without changing their immutable revisions. Monetary sentences/bullets are removed from the shared narrative while the rest of the story remains. Owner responses retain original metrics and evidence for saving and private business health. Community views of the founder update API also omit exact metric history.
- Generated narratives cannot contain monetary amounts or financial metric placeholders, including revenue/cost placeholders that would resolve to exact amounts. Nonfinancial metric placeholders remain supported. The generation-result boundary rejects such output before a revision is saved; private frozen evidence remains complete.


## Update cover selection

The editor sends `displayConfig.coverImage`: watercolor artwork IDs, minimal month numbers (1–12), or a cropped HTTP(S) upload URL. Twelve watercolor designs are the default collection. Selections are validated, frozen with the reviewed revision, retained by older clients and regeneration, and included in owner and shared projections. No schema migration is required. Existing server-receipted `coverImage` assets continue to be supported.

## Monthly update checks (Chat Admin)

Verified, active MLAI admins and superusers receive the `monthly_update_checks`
section in `admin/access/`. Committee-only accounts cannot access the report.
`GET /api/v1/community-chat/admin/monthly-update-checks/` is read-only and
not cacheable. `checked_at`, `month`, `month_end` and `timezone`
(Australia/Melbourne) anchor both views. Refresh on expiry and month rollover.

### Discounts today

`discounts` lists active approved community members, verified Chat accounts
without an application, Slack members, startup owners, bound accounts and this
month’s submitters, excluding pending account deletion. Verified Slack-to-founder
links select one Founder Tools identity. No previous publication, points or badge
is required. Each row has a display `name`, `startups`, `status` (active,
inactive or unknown), nullable `expires_at` and `reasons` (code/message pairs).

This is the [shared discount](shared-update-benefits.md) for coworking today,
article generation and boosts. It is not a quote for a future booking. An
eligible binding, role or business-profile ownership and ABR verification are
checked using pricing rules. Any qualifying startup suffices. The latest
qualifying expiry wins. The 30 elapsed days can span Melbourne months and DST.
Reapproving or editing does not restart the window. Inconsistent dates and
unverifiable disclosure receipts are flagged for review. Only a qualifying
publication counts. An unpublished draft can explain what remains to do,
but there is no rejected-approval state. Website matching is an award rule.

### Awards this month

`full_points`, `standard_points`, `submitter_count` and `results` describe
approved revisions this Melbourne calendar month, newest first, including
private approvals and other reporting months. Rows contain `approval_id`,
`submitter_name`, `startup_name`, `approved_at`, `reporting_month`,
`recipient_name` (nullable), `points`, `status` (full, shortfall or unknown)
and `reasons`. The credit belongs to the original publication. Edits
(`previously_approved`) do not pay again. Full reversals count as zero.
The receipt may identify a different recipient.

No historical per-check decision log exists. Missing decisions are labelled
as such. Current registration and website hints cannot prove a past failure.
Reads neither contact external registries nor disclose raw ABNs, account
IDs, emails, ledger keys, update text or evidence.

## Startup Pulse rewards

Any startup may publish. One substantive current-month approval can earn points
per verified ABN and organisation per Melbourne month, across profiles and
accounts. A shared approval meeting the business identity and website checks
earns 20. Other qualifying approvals, including private ones, earn 5. Only a
paid update grants a Pulse Arcade round. Saving, editing and approving again
earn no new reward. Approval and the wallet credit share one transaction. A
wallet failure returns 503 and leaves approval unsaved so retry is safe.

A successful publication without a reward returns zero points with status
`unavailable` and a reason of `registration_required`, `reporting_month`,
`update_content`, `monthly_limit` or `previously_approved`. A fully reversed
credit reads as zero with reason `reversed`. The original ledger remains
authoritative for replay prevention. Owner reads without a ledger return null.
See [Shared update benefits](shared-update-benefits.md) for eligibility and discounts.

Approval responses contain `reward` both at the top level and within `update`:
`{points, awarded, status, month, tier, creditedToCurrentUser}`. `awarded` is true
only for a new credit; a replay and later owner reads return `already_awarded`
and the actual ledger amount. Historical approvals without a credit return
`unavailable` with zero points on reapproval; editing does not backfill rewards.
`month` is YYYY-MM in Melbourne, frozen at first approval and retained in the
ledger key even when eligibility checks or the wallet credit cross midnight. `tier` is
`verified_monthly` or `standard`. `creditedToCurrentUser` avoids claiming that a
previous approval credited a different founder's current wallet. Owner archive
and detail reads include `update.reward`; community/public reads omit it. Reads
never create awards or contact ABR. The sharing-policy change requires the migration described in
[Shared update benefits](shared-update-benefits.md).


The bonus checker performs an authoritative active ABR lookup using ABN or ACN,
including legal and current trading names. Matching tolerates case, legal suffixes,
spacing and small spelling differences. The branded website must match the
registry identity or link the brand to the legal name/ABN. When a saved business
description exists, the website must share at least one activity term after brand
terms are removed; a missing optional description does not fail the check. This
is a lightweight consistency check, not comprehensive semantic or fraud verification.
Website retrieval has bounded DNS and read deadlines and rejects non-public
addresses. Positive results are cached for six hours, inconclusive results for
60 seconds, with every checked profile input included in the cache key.
If these additional live checks are inconclusive, a business with a verified
ABN on file can still earn the five-point tier. A missing or invalid stored
verification earns zero. The monthly limit follows both the organisation and
the verified ABN across all registrations.

## Multiple accounts (November 2026)

`GET sources/` retains its selected-account summary and adds `accounts[]`
(`connectionId`, `accountLabel`, `status`, `lastSyncedAt`,
`selectedForReports`, `crmEnabled`), `reportAccountId` and
`reportAccountMissing`. Tokens and provider metadata are never returned.

- `POST sources/<provider>/` with `{reportAccountId: <integer>}` chooses an
  account owned by the caller in this company for future reports. Adding an
  account pins the previous default first. Refresh/sync timestamps cannot change
  the choice. A disconnected explicit choice is unavailable, never silently
  replaced by another account. Existing run pins are retained.
- `DELETE sources/<provider>/` accepts `connectionId`. Omitting it is allowed
  only when exactly one account exists; multi-account requests must name one.
  The company/user/provider boundaries are checked before disconnecting.
- For MLAI admins on verified installations, Luma sources additionally expose
  `canSelectCrmAccounts`. `POST` with `{connectionId, crmEnabled: true|false}`
  selects an owned calendar for the community CRM independently of reports.
  Connecting any founder account by itself never adds it to the CRM.

Luma identities come from its authenticated calendar endpoint. Calendar keys
are not complete personal host-account feeds. Humanitix has no account identity
endpoint; separate validated keys are separate connections and reconnecting the
identical key retains its row. A rotated Humanitix key creates a new connection;
choose it for reports and disconnect the old one explicitly. GitHub retains its
existing installation/repository selector; Search Console retains website
selection. Google Drive remains unavailable as a Pulse input.

The exact approved schema change is `integrations.0051_google_connection_accounts`.
It adds a nullable verified Google subject and replaces the one-mailbox constraint
with per-account uniqueness. Existing IDs/tokens remain intact; no data backfill
or external calls occur in the migration. The local approval and exact test
inventory are in `plans/multiple-source-accounts/`.

## Connecting tools for Pulse — November 2026

Additive changes only; no schema migration.

### Pulse source status vocabulary

`sources/` (and the MCP account) send each Pulse source with one of these
`status` values. Chat renders them as shown; anything else reads as not
connected.

| `status` | Meaning | Chat shows | Included by default |
|---|---|---|---|
| `connected` | Working connection | Connected | Yes |
| `syncing` | Connected, first import still running | Connected · importing | Yes |
| `needs_reauth` | The provider refused the stored sign-in (expired or revoked), or the connection broke (`connectionStatus: "error"` keeps the stored value) | Reconnect | No |
| `not_connected` | Nothing connected | Connect | No |
| `unavailable` | MLAI cannot offer this tool here (configuration, including a localhost redirect URI outside DEBUG) | Not available yet | No |

Chat no longer receives `error`: it becomes `needs_reauth`. New fields:
`needsReconnect` (true for `needs_reauth`, `needs_action`, `expired`,
`auth_required`), `connectionStatus` (only when the stored status was
`error`), and for Xero `accountChoiceRequired` (several organisations from one
sign-in and no choice yet; the source is not usable until the founder picks one
with the existing `reportAccountId` choice). An explicit Included/Not included
choice is still respected, but a source that is not `connected`/`ready` is
never `usableForUpdates`.

Expired or revoked grants: Xero and Google Analytics refresh replies of HTTP
400/401/403 (other than `invalid_client`) or `invalid_grant` mark the exact
connection with the shared reconnect message (`ConnectorReconnectRequired`),
and preflight reports `needs_reconnect`. Xero also marks sibling tenants that
share the refused grant. Gmail has no status column: a refused refresh sets a
cache marker keyed by the stored refresh token (cleared by reconnecting, which
stores a new token) and raises `GmailReconnectRequired`.

Google Drive is not offered in Pulse until MLAI reads it: it is left out of
`sources/` unless a Drive connection already exists (shown so it can be
disconnected), and `connect/google_drive/` is refused.

The bank feed is saved as a disconnected row marked `consent_pending` when the
founder is sent to Basiq, so it never shows as connected before consent. The
consent callback sets `syncing` or `connected`.

Connect resolves the startup's organisation with
`ensure_company_organization` for the selected company (the organisation
`sources/` reads), and refuses with a plain message if the website belongs to
another MLAI account.

### Return URL

`POST connect/<provider>/` accepts `from: "updates"` and `updateId` (positive
integer) and signs them into the ticket. On the web the provider returns to:

```
/my-startup/connections?company_id=<id>&connected=<provider>[&from=updates&update_id=<id>][&error=<reason>]
```

`error` is present only when the connection did not finish. `connected`
always names the provider the return is about; with `error` it is not
connected. Reasons:

| `error` | When |
|---|---|
| `cancelled` | The founder pressed Cancel or refused at the provider (`access_denied` and similar) |
| `expired` | The connection link expired or was already used, or the Chat session ended |
| `unavailable` | MLAI cannot offer this connection right now (not configured, feature off) |
| `domain_claimed` | The startup's website is linked to another MLAI account |
| `failed` | Anything else |

Every Chat-started failure redirects there (no plain-text page on the API
host), including Gmail, whose `?error` is read before its one-time state is
used. The native return stays exactly
`mlaichat://connections?company_id=<id>&provider=<provider>` because the
installed desktop and mobile apps reject other parameters; the app refreshes
and finds the source not connected. Adding `error` there needs those parsers
to accept it first.


## Optional OpenAI grading of a saved Pulse update

GET on updates/<id>/grade/ returns the local rubric or already-stored feedback.
An empty POST from an older client also avoids network calls. The response
includes revisionId, revisionHash and aiConsentVersion. Offer a separate
choice only when the version equals pulse-openai-grade-v1 and both revision
fields match the draft on screen. Send one POST containing aiConsent set to
that version plus the exact revisionId and revisionHash after confirmation.
Cancel, refresh, timeout and scheduled sweeps never start a new model review.
Model failure leaves the rule-based score available. Publication is independent
of the choice. Deploy server behaviour first. An older server without GET
will leave the card hidden in the new client.
