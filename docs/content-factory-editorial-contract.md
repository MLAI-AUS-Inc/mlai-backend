# Content Factory editorial and onboarding contract

Local implementation: 10–11 September 2026. This document describes code, not deployed state.

The founder frontend calls the authenticated `/api/v1/vibe-marketing` views. The backend owns organisation access, billing, approved editorial policy and dispatch. Content Factory owns model selection, research, repository changes, previews and release checks.

Article approval waits up to 45 seconds for the worker's durable publication
acknowledgement. It may acknowledge an initialized child or a sealed displayed
revision queued for background restoration. The exact hosted review is checked again before
saving its approval receipt. Worker rejections and transport failures retain
the review gate; a timeout does not authorize a publishing retry.

A publish child's initial status callback can precede its restored article
metadata. Its saved parent supplies the confirmed slug only when the source
run ID, organisation and original connection, source and operation scope match
exactly. The parent still passes current target verification; conflicting child
or remote slugs and routes are rejected. Independent drafts require their own
saved slug. This observation does not change either run's consent or request.

An initialized publish child can continue or resume its original attempt after
the reviewed source operation completes only when that source has the matching
owner approval receipt, identifies this exact child and retains the same native
delivery intent and connection/source/operation scope. The source operation
stays completed, and resuming this child does not replace its consent or advance
the shared operation attempt. Missing or changed approval, unrelated children,
portable drafts and cancelled or failed source operations retain the terminal
gate.

## Sparse article profile

An owner can request the first-article card with `profile_intake=1`. Its optional
`profileIntake.missingFields` names the missing startup description or target
audience. The reader objective is not asked for: without the owner's own answer
it follows from the audience, as when an article is started in any other way.
The existing card route without the query retains its original response. The
company-scoped `POST /api/v1/my-startup/first-article/profile-intake/` accepts
the answers as `oneLiner`, `targetAudience` and `readerTask`. Each supplied
answer is 3–280 characters after whitespace normalization. The response is the
refreshed card.

Saving records the founder and timestamp for each supplied fact. Once the
facts are complete, an eligible fresh catalog can retain a draft audience
and a no-offer reader objective. Starting the article still requires its
ordinary confirmation. Repeating the same save retains the original facts,
and a conflicting change to an existing value requires refreshing the card.

## Approved article files download

The existing owner-scoped `runs/:runId/article/download` ZIP retains its
root Markdown, HTML and images. With the setup ladder enabled on both services,
the worker can also supply the files for a website under
`mlai-content-files/<slug>/`. The directory contains Markdown with front matter,
Article and applicable FAQ structured data, and the approved image files. Its
parent directory includes the wiring instructions. The backend verifies the
run, revision, body digest and each downloaded image before returning the ZIP.
When an approved image is unavailable or changed, the standard ZIP remains
downloadable. Its image notes explain the omission and how to retry. Older reviews without this
manifest retain their existing ZIP. Downloading writes no website files,
publication receipt or points transaction.

## Component review updates (8 October 2026)

Next.js private previews route `/_next/` stylesheet, script, image-optimizer and
font URLs through the same run-scoped preview proxy and lease as the document.
CSS imports and `url()` references retain that scope. Public article navigation
paths remain unchanged. This preserves the existing lease ownership, expiry and
opaque-origin sandbox; it does not establish a deployed preview result.

The company-scoped `runs/:runId/article-review` route supports both article
drafts and article-system setup previews. The Chat alias requires an explicit
owned startup and a revocable Chat account session. GET returns the worker's
canonical fields and revision; POST accepts `action: "applyUpdate"`, a stable
`operationId`, `expectedRevision`, `textEdits` containing `fieldId`,
`originalValue` and `value`, and `commentIds` identifying persisted comments.
Caller-supplied comment bodies and worker authorization fields are discarded.

Selected comments are frozen under their existing row locks and sent as one
stable feedback batch. Definitive worker rejections restore newly claimed draft
comments; uncertain transport failures retain the batch for an idempotent
retry. Accepted operations are recorded in the run's existing JSON result and
cannot be reused for different changes. Dispatch results merge into a freshly
locked source row so callbacks and concurrent operation history survive; retries
return an accepted child even after it becomes the newest ready review.
The submitted ledger, latest batch and immutable wire comment payload are saved
before worker dispatch. A retry reuses that payload even if an earlier callback
has added outcome context to the saved comment rows.
Worker status synchronization preserves the backend-owned review dispatch ledger,
including unconfirmed submissions and their exact wire payload. Worker snapshots
cannot create, erase or replace that ledger while a request awaits acknowledgement.
Text-only updates do not invoke the AI
points gate. Comment revisions retain the existing editorial and Roo gates.
Completed setup runs can start an update for a separate review branch; this
API does not authorize publication or mutate the customer's production branch.
The worker owns targeted regeneration and replay of manual text intent.

The Chat facade also exposes existing comment create, edit and delete handlers.
Comment creation accepts a stable operation identity and uses a deterministic
UUID primary key to prevent concurrent retries from creating duplicate pins.
Comment PATCH and DELETE lock the selected draft row against batch submission;
partial PATCH retains its target and saved anchor. New setup revision callbacks
carry a review operation marker, source setup ID and canonical comment outcomes.
Only that source batch's comment IDs receive saved outcome context. Source and
child batch metadata records completion while the original setup's approved,
completed and merged state stays intact. The existing explicit acceptance flow
continues to own the APPLIED comment status.

Exact model-led setup previews may carry a `review_manifest` beside each saved
PNG. The same company- and run-scoped asset endpoint serves these bounded JSON
documents, checks their digest and rechecks the current revision before
returning them. An eligible exact preview offers `editor_available`. Sending
`{"editor": true}` to its recovery endpoint requests an editor capture of the
same candidate. Existing PNGs remain available until the new revision is ready.
The setup update pins the current default and candidate commits separately.
After the upgrade, approval carries both `setup_preview_revision` and
`reviewed_revision`. The app-folder pilot publishes a draft PR when approved
and exposes the separate publish action only for a connection enabled for it.

The `article-review/preview-lease` route issues a run/company-bound, 15-minute
GET-only preview grant. Its proxy rejects path traversal, strips response
cookies and redirects, uses `no-referrer`, and sandboxes generated scripts.
The startup response-link adapter preserves the grant's registered
`/api/v1/vibe-marketing/article-preview/` route and its token, asset paths and
resource query exactly. This capability proxy has no startup API alias; rewriting
it under `/api/v1/my-startup/` produces a 404 and prevents the review iframe from
loading. The existing lease issuer still checks startup/run ownership, and the
grant proxy retains expiry, connection and operation checks.

Validation uses `scripts/test_without_database.py` with
`content_factory.tests_article_review_update_unit`,
`content_factory.tests_article_review_compat_unit` and the original review,
Chat-facade and portable-control tests. These tests prohibit database
and network access; they verify controller scoping, update contracts, retry
handling and grants, without establishing real SQL locking or worker execution.
No migration or deployment is included. Release branches already containing
website connection authority, portable draft, image billing or export controls
must merge these changes into those controls. Replacing those modules with the
older main-checkout adapter would discard unrelated production protections.

The verified production-compatible patch is based on
`codex/preserve-merged-bootstrap` at `679db13b37e218c674591a0e07024000a3b45bf2`.
Its bound updates reserve a fresh workflow operation under the source's original
website consent, retain that operation on retries, and bind the returned child.
The child request and callback carry the new connection/operation fence and
`client_request_id`. They do not reuse the completed setup operation. Existing
portable preview validation, image billing, export and unresolved-feedback
approval checks remain in the compatibility implementation.

Only operations that create a revision child reserve a new website fence. Same-run
article text edits retain their original immutable execution identity. A definitive
rejection after an earlier uncertain attempt restores the selected comments from
that same submitted batch, including comments claimed by the first attempt.

A revision-ready callback is durably recorded with its exact event ID and payload
digest. After the child is approved or completed, an identical already processed
event can be acknowledged under its original connection and operation fences,
without invoking state handlers or writing scan/run projections. Changed source,
batch, payload, event or execution identity remains rejected.

## Observing an articles setup merge

First-time articles setup can be published before a website publishing target is
registered. The merge validator accepts the approved setup run's worker receipt
only when the current retry generation, exact preview commit, PR head, pinned
source and every directory quality gate agree. It rechecks the selected repository
head against that pinned source. It retains current connection and operation
checks and does not promote publishing readiness; native integration verification
after the merge still owns that promotion. Changed commits, incomplete checks,
manual quality overrides and stale retry receipts remain blocked.

Refreshing a scoped setup PR records a historical merge receipt only after a
fresh GitHub read confirms the saved PR number, immutable base/head repository,
selected base branch and exact merge/head commits. The original connection,
generation, application root and operation attempt are checked before the read
and again before persistence. Cancellation, disconnection and replacement
consent still deny persistence.

Later worker checkpoints retain Django's confirmed merge observation in the
nested setup view when its setup-run identity matches. A pre-merge PR-created
snapshot cannot make the same setup appear unmerged again. This projection
preserves worker build/quality history and does not promote generation or
publishing readiness; current native integration verification still owns those
decisions.

An owned scaffold merge without a current publishing target still dispatches an
idempotent scan of the exact merged source. The saved scan receipt prevents
duplicate dispatches. After that scan discovers the current default target,
reconciliation authenticates its CI proof and verifies the live deployment;
merge ownership alone does not skip this first integration check. Owned article
merges with an existing target retain their scan-free verification path.
The rescan uses the connection's current owner and points gate, with zero scan
cost. It performs full integration inspection with scaffold and component writes
disabled; a route-only inventory cannot certify a publishing target.

This metadata observation does not require the pre-merge source to remain the
current branch head: merging the setup necessarily changes it. It leaves the
saved run request unchanged and does not promote generation or publication
readiness, select a cached target, or resume blocked articles. The normal scan
and integration verification must validate the current source before those
actions become available. All generation and repository mutation guards retain
their existing exact-source checks. This change introduces no migration.

Background merge observations without an authenticated owner retain the merge
receipt and require owner review before blocked-parent continuation.

## Startup profile drafts (3 October 2026)

Autofill on an existing shared startup accepts the selected company's own website for active, authorised founders. The company ID and normalised domain must match. Selecting another startup, changing the domain or starting a new company retains domain-claim checks.

`POST /api/v1/vibe-marketing/autofill` accepts `draftMode: true` (or
`draft_mode: true`) for the startup-details form. This mode requires company
name, website domain and startup location, then forwards `draft_mode: true` to
Content Factory for its faster profile-drafting workflow. Requests without the
flag retain the existing deep research workflow and optional-location contract.
The worker owns model routing; this endpoint does not accept caller-selected
model or reasoning settings. The 202 start response includes `companyId` and
`researchCompanyId` for the exact company researched, including active-run
reuse, so a new-startup draft stays scoped when the client polls or saves.

Research saves name, website and location under the existing owner/company/domain
guards so a new startup has a stable research and Save identity. In draft mode,
submitted lower profile answers, LinkedIn URL, competitors, seed keywords and
ABN remain local research context; starting research does not write those answers
to the saved startup profile, organisation or content configuration. The endpoint
whitelists top-level and `existingFields` / `existing_fields` context, including
`profileFields` / `profile_fields`, and accepts camel/snake field aliases.
Top-level values take precedence. Explicit empty strings and lists describe the
local draft without clearing saved data; null or malformed values do not replace
saved context. Founder and audience fields retain their saved values and cannot
be overridden by draft context. Requests without draft mode retain the legacy
submitted-field persistence behavior, including explicit clears. The dispatch
retains `persist: false`: generated
`profileFields`, LinkedIn URL, seed keywords and competitors are returned for
editing, with the normal Save action required to persist those answers. This
introduces no schema or migration change.

The focused no-database checks execute the actual view and shared profile-save
function with synthetic ownership/persistence/queue seams. They verify draft
mode forwarding, legacy behavior, required basics, local context forwarding,
draft-only edits and clears, new company identity and saved-field preservation;
they do not establish real authentication, SQL locking or worker/model latency.
Run `.venv/bin/python -m unittest content_factory.tests_startup_profile_draft_unit`.

## Editorial catalog

The service-authenticated `GET /api/content-factory/org/config/?domain=…` response includes:

- `audience_options`: typed audience definitions with status, version and approval provenance;
- `cta_options`: typed offers with audience compatibility, markets, destinations, supported promises and approval provenance;
- `editorial_catalog_version`: the current catalog revision, initially zero.

The matching `PUT` accepts audience/offer lists and **requires** `expected_editorial_catalog_version` as a nonnegative JSON integer (not a boolean, float or string). Missing/invalid versions return 400; stale catalog or entry versions return 409. Omitted lists retain their current values; null/dictionary values are not shorthand for clearing a list. The individual audience/offer schemas are maintained in [editorial_contract.py](../content_factory/editorial_contract.py).

Catalogue mutations must be separate from general organisation settings: only `domain`, the expected version, and audience/offer lists are accepted by this service write path. It requires an existing organisation, locks and rereads its current strategy, validates the entire operation, then writes only the strategy field. A rejected edit cannot first create an organisation or change its name/keywords. General configuration and scan updates preserve the reserved catalogue.

The reserved `editorial_catalog` envelope lives in `OrganizationContentConfig.pillar_strategy`, using its existing JSON column. Generated pillar updates cannot replace it. Policy updates and legacy GitHub scan saves acquire the same organisation row lock and refresh the stored catalog before writing. This change introduces no migration.

Ordinary service and legacy draft writes cannot create approval, including by copying `approved_by`/`approved_at`. Changed entries require a higher version, draft/retired status and cleared approval fields. Unchanged approved entries can remain approved. Retire entries instead of deleting them so old identifiers/versions cannot be recycled. Changing or retiring an audience also requires explicitly drafting/retiring each dependent approved offer at a higher version in the same write. The owner Save operation below can renew receipts for unchanged linked offers in the same transaction.

The worker's catalogue and older CTA-only APIs both require the caller's expected revision and confirm content/revision by read-back. They expose backend 400/404/409 responses without fetching a fresh version and retrying a stale request. Failed or uncertain read-back means reload before retrying; it is not a promise that an already accepted write was rolled back.

## The founder's own words

The same `GET` answers with `startup`: `name`, `description`, `problem_solved` and
`target_audience`, as the founder typed them on their startup's profile. It is `{}`
without a description, and `name` is empty while it is only the website's address.
`company_context` is an overview made later and is empty for a new founder, so a
writer that reads only that one knows nothing of the startup. The worker lets an
article say what the startup offers with these words, and nobody else's. They are
read again for every run and can't be written here. A worker that doesn't know the
key ignores it.

## What a founder wants in every article

The same `GET` answers with `editorial_feedback_hints`: the rules that the founder reads as "Learned editorial rules" in
the app and can take back there, the newest twelve, each with `rule`, `component_type` and `component_label`
(`founder_articles/learned.py`). Rules that were not accepted, were taken back or held for one article only are left out.
The worker gives them to the planning and the writing of each new article. The list is empty for a founder without rules.

## Where a startup's readers are

The same `GET` answers with `country`, and the order for a research of a startup's
profile (`POST /api/runs/autofill`) carries it too: two upper-case letters, one of
`AU`, `CA`, `GB`, `IE`, `IN`, `NZ`, `SG` and `US`. It is where the startup says it is,
else the country in the ending of its website's address, else `AU`
(`content_factory.editorial_first_audience.market`, the rule that an article's brief
starts from). The worker counts the searches there and reads the results that people
get there. A draft of a profile is researched where the draft says the startup is.
A worker that doesn't know the key asks about Australia.

## The name of a customer

Until 25 December 2026 a customer's name was the first six words of what was said
about them, so some saved names break off ("First-time founders in Australia who
are"). The owner's catalogue `GET`, and the answer to each save, carry
`audience_names` beside `audience_options`: a whole name for each customer whose
saved name breaks off like that, by their ID, and `{}` when there is none
(`content_factory.editorial_first_audience.shown_names`). An app shows that name, and
sends the entry back as it is saved, because the owner's receipt covers its content.
Who edits the customer finds the whole name in the form, and saving it replaces the
older one.

## Owner Save API

Local update, 27 September 2026: the editor uses **Add/Edit → Save**. There is no
separate draft, review checkbox or confirmation stage for ICPs and CTAs. The
underlying `approved` status and content receipts remain wire-compatible with
article admission; the UI labels these entries “Saved”.

The owner-authenticated catalogue PUT accepts `activate_entries`, a nonempty
array of `{kind, id, version}` selections matching the submitted entries. Supply
the expected catalogue revision and the usual full audience/offer arrays. The
server validates the edit and selected versions, records any suggestion
provenance, issues receipts from the validated content under the existing owner
locks, then persists once. Both new and edited entries become available to
article selectors immediately. There is no persisted intermediate draft, and
one Save advances the catalogue by one revision (or none for an exact no-op).

Saving an ICP also renews its previously approved, unchanged linked CTAs after
their required version increments. It does not activate unrelated drafts or
separately edited CTAs. Missing countries or inactive dependencies reject the
whole save. Service credentials cannot use `activate_entries`, and caller-supplied
actors, timestamps or copied approval metadata cannot grant eligibility.

Older clients can still omit `activate_entries` for draft-only writes and use
the explicit approval endpoint described below. Legacy entries without receipts
need an owner Save; they are not activated by reading them. Deploy the backend
contract before the new clients. Clients verify the returned entry/version and
receipt provenance and must not claim success if an older backend returns a
draft. No migration or production activation is included.

The focused pure/in-memory API tests cover new ICP/CTA eligibility, linked CTA
renewal, atomic rejection, stale and malformed selections, ownership loss,
service denial, unrelated draft preservation and no-op receipts. They do not
prove real SQL locking or authenticated live persistence.

### Legacy explicit approval API

`GET/PUT /api/v1/vibe-marketing/editorial-catalog/` and `POST /api/v1/vibe-marketing/editorial-catalog/approve/` inherit the product's authenticated JWT and cookie-Origin rules and require an **explicit `company_id`**. The caller must be an active member of a shared startup or the founder-owner of a legacy startup. Both trailing-slash forms are routed. A service API key is not a human approval identity. Domain or actor fields cannot select the approval tenant or approver.

1. GET with `?company_id=…`. Read the full audience/offer entries, their status and `editorial_catalog_version`. `review_entries` supplies each entry's `kind` (`audience` or `offer`), `id`, `version` and `content_sha256`.
2. PUT draft edits using that expected catalogue revision. Lists supplied are full replacements for that kind; omit the other list to preserve it. Existing changed entries need higher versions and cleared approval fields. Include dependent offer invalidation when changing an approved audience.
3. GET/review the saved content. POST only `expected_editorial_catalog_version` and an `entries` array containing the exact selected `review_entries` objects. Do not send an approver or timestamp. Audiences and offers may be approved together, regardless of selection order.
4. After the initial company lookup, the server locks the organisation inside the catalogue transaction. For shared startups it checks the canonical workspace and active membership using the same lock as removal and closure. A removed member, closed workspace or different company returns 404. For legacy startups it also locks the founder profile and company and checks their current role and ownership. A missing or no-longer-founder legacy profile returns 403, and a missing or transferred legacy company returns 404. A changed organisation link or domain requires a reload and returns 409. Locks remain held through the write. The server verifies selected versions/hashes and offer dependencies/markets, then records `user:<authenticated-user-pk>` and an aware UTC timestamp. Each receipt binds exact content/version and offer receipts also bind approved audience content. Approval history preserves snapshots and provenance. A stale selection returns 409 and retired entries need revision before approval.

An exact retry with the **current** catalogue revision is a no-op and does not rewrite the original approver or timestamp. An old revision is rejected even if the caller believes it is retrying the same operation. Existing approval history and receipts survive scans and draft edits.

The same locked access checks apply to draft saves and replays. A keyed receipt can only be replayed by the user who started it. Service catalogue edits remain an independently authenticated draft-only path. Retiring or revising an offer is an explicit policy mutation, and approvals retain the actor and history recorded at the time of the write.

### Legacy entries without receipts

Catalogue envelope schema 2 adds receipts/history inside the existing JSON column; there is **no database migration**. Reading a legacy `status=approved` entry without a matching server receipt returns it as a draft with cleared current approval fields. A read does not rewrite stored history. Changed/mismatched receipts also fail closed, and an unapproved audience invalidates dependent offer eligibility. Legacy records need an owner Save (or the older explicit approval operation); identities and timestamps are never fabricated during reads.

Deploy this behavior only as a coordinated backend/worker/editor release. The website now contains a catalogue-management UI and article-brief selectors across all three start screens, with controlled local action tests. Real authenticated persistence, worker integration and explicit business approval still need verification before activation. No catalogue has been activated, reapproved or changed in production by this implementation.

When a catalog or editorial brief is supplied, the founder article endpoint requires a valid `editorialBrief` (also accepts `editorial_brief`), resolves its approved audience/offer versions and checks compatibility before charging or dispatching. The normalized brief is forwarded to the worker. Catalog-free legacy requests retain their existing contract. The website supplies a fresh company-scoped brief, but checking one earlier snapshot is not an atomic lease through later billing, dispatch or publication. Activating a catalog requires coordinated clients and worker paths that can supply and revalidate its brief.

## Offer page checks (10 October 2026)

Local implementation; this describes code, not deployed state. Content Factory
cannot rewrite approved offer copy, so it reports unsupported offer claims as
advisory `offer_advisories` on articles. The backend now checks earlier, when
an offer is created, edited or newly approved through the catalogue PUT/approve
operations. The check is advisory and never blocks or changes a save.

Inside the existing owner-locked write, each such active offer receives a
`pending` record in `pillar_strategy.offer_page_checks` (at most five per save).
A shared-cache budget allows 30 page checks per organisation per hour; offers
beyond it are recorded as `skipped` with reason `check_limit` and are not fetched.
It is bound to a hash of the offer's `title`, `body`, `button_text` and
`button_href` and to a per-schedule check ID. An offer whose destination is not
the organisation's domain or a subdomain, for example a booking tool, is recorded
as `skipped` with reason `external_destination` and is not fetched. After commit,
a daemon thread fetches the page through the bounded public fetcher in
`startup_updates/reward_website.py`. Every redirect hop must stay on the
organisation's site and resolve to public addresses. The page text, treated as
untrusted, and the offer sentences go to `OFFER_PAGE_CHECK_MODEL` through the
OpenAI Responses API (strict JSON schema, `store=False`). Findings may quote only
sentences from the founder's own copy. The result is saved under the
organisation lock only when the check ID and copy hash are still current. A later
edit supersedes it.

Catalogue GET, PUT and approve responses add `offer_page_checks`, keyed by offer
ID, for records that match each offer's current copy:

```json
{"status": "checked", "reason": null, "page_url": "https://example.com/studio",
 "requested_at": "…", "checked_at": "…",
 "findings": [{"sentence": "Browse testimonials and case studies from MLAI Studio.",
               "message": "Your offer mentions testimonials; the linked page shows none."}]}
```

`status` is `pending`, `checked` (empty findings means the page supports the
copy), `skipped` (`external_destination` or `check_limit`) or `unavailable`. `reason` is `page_unavailable`,
`page_unreadable` (fewer than 200 visible characters, for example script-rendered
pages), `check_failed` or `check_expired` (pending for more than 15 minutes,
for example after a worker restart). The records sit outside `editorial_catalog`,
so they do not affect approval hashes, receipts, admission or the worker's offer
payload. Generated scans preserve them, and `public_strategy` omits them from
worker contracts. No-op saves and profile saves that only re-version unchanged
linked offers do not schedule checks.

`OFFER_PAGE_CHECK_ENABLED` (default `true`) and `OPENAI_API_KEY` must both be set.
Otherwise nothing is scheduled. Offers saved before this change have no check. An
operator may run `python manage.py check_offer_pages --domain <domain>
[--offer <id>]`, which fetches pages and calls the model synchronously. That
command is an explicit operational action. There is no migration.
`content_factory.tests_offer_page_checks_unit` and the catalogue API unit tests
cover scoping, scheduling, supersession, model-output validation and save
isolation without network or database access.

## Article starts, restarts and dispatch retries

The coordinated worker main-start API now accepts the backend's normalised
`editorial_brief` instead of discarding it. It preserves the decision in queued,
awaiting-delivery-choice and setup-blocked requests and repair reconstruction.
Fresh worker admission reads use the existing `pillar_strategy` envelope,
receipt-backed lists and catalogue revision in the org-config response. Empty
configured policy requires a brief; missing response fields or lookup failure
cannot become legacy permission. No backend schema/migration was added for this.

The worker checks before its billing-authorisation verification and again before
durable article creation, rejects changed selected records during admission and
prevents different briefs being deduplicated by topic or substituted behind a
known key. This does not establish a real upstream charge/refund, a persisted
admission lease, every scheduled/resume path or real database/worker behavior.
The [article-start implementation record](../../mlai-au/docs/article-audit-2026-09-10/article-start-editorial-review.md)
documents 351 worker regressions and a controlled JSON interchange from the actual
backend pure catalogue helper, with synthetic approval and no database or HTTP.

`article_brief_for_catalog` in the pure catalogue module resolves both request spellings against current content-bound approval receipts. Conflicting spellings, explicit null/empty/invalid briefs and an empty configured catalogue cannot silently become legacy permission. Only an absent catalogue envelope **and** absent brief retain the catalogue-free legacy path. No-offer decisions stay explicit and require the current audience permission.

The founder article POST uses this resolver for its initial validation. The billing helper then rereads the organisation's current strategy before charging. Missing configuration or a database read failure returns 503 rather than creating/falling back to an empty catalogue; invalid policy returns 400 with `field: editorialBrief`. This is a fresh read, not a transaction held across the subsequent charge.

Restarts now preserve the original `run_request` brief, including reader task, contribution, acceptance criteria, ICP/offer versions, country and no-offer decision. They do not infer a replacement from generated result/package metadata. A missing/stale/invalid stored decision for a configured catalogue returns 409 before analytics provisioning or billing reuse. The current strategy is reread again before reusing payment; a failure there returns the same 400/503 policy response as above. The original request is not overwritten with a new inferred brief.

The shared queue rereads policy before **each** `endpoint=article` POST, including a second attempt after a transport error/5xx. Policy rejection stops new POSTs and creates the existing blocked local result with policy details in diagnostics. Other endpoints, such as discovery, do not acquire an article-brief requirement.

Refund and idempotency rules remain conservative:

- If policy changes after a POST may have reached the worker, stop retries but keep the same key and pending-resolution/refund metadata. Do not mistake a policy error for proof that the earlier POST failed.
- A charged request rejected before its first POST in the current call may still reuse a key from an earlier call. Look up that key. If a worker run already exists, acknowledge that existing run, record `diagnostics.editorial_policy_recheck` and make no new POST or refund. This acknowledgement is not new editorial approval.
- An unknown or immediately absent lookup retains pending resolution. The existing poll-time resolver may bind a late run or, after its 180-second grace and confirmed absence, invoke refund processing. This implementation does not establish that a real refund has occurred, or add a scheduler guaranteeing reconciliation when no client polls.
- Definitive worker rejection and unchanged-policy retries retain the existing queue/refund behavior. No changes were made to the Roo ledger implementation.

These checks do not close the read-to-charge/read-to-POST race or establish all-path enforcement. Verify the immutable brief survives actual worker callbacks and persistence, then cover direct/Roo/scheduled starts, revisions, resume, promotion and CMS paths. A worker acknowledgement does not establish an article's final source, resource, ICP or CTA quality.

## Durable worker snapshots and dispatch binding

An explicitly confirmed content-only article saves its original reviewed dispatch
intent before the queue HTTP request, after the current editorial-policy check.
The short reservation transaction ends before network I/O. The worker's first
mirror can bind that token-keyed row to its remote ID only when the saved intent,
tenant, article workflow, dispatch key and immutable brief agree. Native delivery,
preview, publication and website configuration remain outside this permission.
A lost queue response retains an already accepted callback's identity and progress;
it cannot create a second placeholder, clear failure diagnostics or refund a run
already acknowledged by its first snapshot. Pending placeholders can accept a late
first mirror; failed/cancelled reservations cannot be resurrected. No schema change
is required.

The snapshot writer now preserves a known `run_request` editorial brief and its
`client_request_id` when an incoming worker observation omits them. Omitted or null
`run_request` objects are sparse observations, not instructions to clear the brief.
An explicitly null/changed brief, conflicting alias, changed dispatch key, changed
organisation domain or non-article workflow is rejected before run/step writes.
The embedded request domain must agree with the run. Article workflow aliases remain
compatible. Both brief spellings are accepted when identical and stored canonically
as `editorial_brief`; explicit no-offer decisions retain their reason and versions.

`PUT /api/content-factory/runs/<run_id>/` returns **409** with
`error: editorial_run_conflict`, `detail` and `run_id` for these conflicts. It does
not retry them as SQLite lock errors, and validation details do not expose raw
brief inputs. Existing cancelled and ignored-terminal responses remain unchanged.
Existing active-state blocker cleanup and Django-owned result fields are preserved.
An exact repeated sparse observation remains a no-op after brief reconciliation.

For a new ID, the writer validates before insertion, uses the locking queryset's
`get_or_create`, then reconciles again against the returned row before updating it.
This closes the control-flow gap where an intervening creation could otherwise be
overwritten using defaults validated against no existing brief. Created/updated
response semantics remain distinct. Real database races still require verification.

Dispatch binding locks the provisional and existing remote records. When either
contains an editorial decision, it checks the same identity contract before merging
token-only context with worker fields. A nonempty partial remote request no longer
causes the original brief to be discarded. Conflicts leave both records intact;
the existing best-effort binding wrapper returns None, without deleting the token
or rebinding billing. This is not a new transactional refusal of every caller's
remaining callback work. Rename-only binding retains the original request/history.

These checks preserve observations, not issue approval. Catalogue-free/null legacy
observations remain compatible. A structurally valid first-seen brief is not proof
of the human-selected dispatch or current eligibility. Do not manufacture missing
history, silently repair a malformed known brief or retire an old decision because
its offer was withdrawn. Failure/status history for withdrawn offers remains
recordable; current-policy validation belongs before generation/publication effects.

## Component-feedback revisions

Website-bound revisions reserve an independent backend workflow operation keyed
by the source and feedback batch. They retain the source's exact connection,
repository and source SHA, but never reuse or revive its completed/failed
operation. Retries keep the child operation and its namespaced run ID. Cancelled
sources and revoked consent remain blocked. The worker checks both the readable
source and the child's current operation before billing verification and durable
creation, and writes the child inside its own scope. Deploy this contract with
the matching worker; it adds no migration or new charge.

The revision submission view rechecks the recovered source's organisation and
domain, extracts only its saved original brief and resolves it against current
receipt-backed policy. Missing/cross-organisation failed-source recovery is a 404;
malformed/conflicting known source decisions require repair. A failed child's
explicit known brief must agree with the recovered source. Generated result fields
and client replacement briefs cannot silently supply the decision.

The original decision is reread against policy before billing reuse, after billing
reuse before comment submission, and immediately before the component-revision POST.
The canonical `editorial_brief` and source domain accompany the worker request and
local child record. The worker's typed request must agree with its own saved source
request/context; it freshly checks selected catalogue records before billing
verification and again before child initialization/queueing. Source identity drift
and existing child ID/batch/comment/source conflicts return 409.

A policy block after submission retains the existing batch as `submitted`, records
`policyBlocked` and its error, and does not create a local running child. An explicit
permitted retry keeps that batch/key. Worker `editorial_*` and
`saved_editorial_policy_invalid` conflicts remain actionable 409/503 responses.
Transport uncertainty retains the existing retry path; neither a policy error nor
an absent immediate child proves a previous request failed or authorises a refund.

This requires coordinated backend/worker deployment: a new worker rejects missing
backend briefs for known catalogue-backed sources. Legacy worker sources without
any saved brief/options remain outside coverage, not inferred approval. Current
reads are not an atomic lease, and child lookup/creation/queueing is not a distributed
exactly-once claim. Verify real callback-before-local-creation, billing, persistence,
concurrency and final content separately. No production activation occurred.

## Non-terminal retained-task admission notices

The service-key-authenticated callback route accepts `article_admission_attention`
from retained direct/confirmed article-start tasks. Its `admission_notice` object
contains schema `2026-09-11.1`, an allowlisted `error_code`, `task_id` and
`brief_sha256` (explicit null only for an actually unbriefed original). The outer
run/job ID, domain, known repository and article workflow must match an existing
run; callback timestamps order observations, not run execution.

The handler locks/rereads that row and stores only a sanitized
`result.article_admission_notice`. It does not change the original request, run or
job/step status, event watermark, resume availability, billing or scheduled work.
No automatic retry, dispatch-token binding or refund is performed. Missing runs
return 409 so the worker outbox can retry after local persistence; conflicting
identity also returns 409 and needs explicit reconciliation, not inferred repair.
No new run or job is created from this observation. PUT and dashboard remote-refresh
merges preserve the notice; compact polling exposes it as historical information.

The matching website shows fixed recovery guidance and a read-only status refresh
with company-scoped catalogue settings. The new worker event needs a coordinated
receiver-first release. Local verification totals 136 no-database backend tests,
783 worker tests and 192 website tests; actual SQL/queue/payment/authenticated
delivery and browser behavior remain unproven. No migration or production effect
occurred. See the [callback implementation record](../../mlai-au/docs/article-audit-2026-09-10/article-admission-callback-review.md).

## Connected setup preview recovery

The founder can review a connected setup only from its exact rendered capture.
A drawing stays in the private worker record. Recovery returns HTTP 202 while
the images are pending and includes `setupPreview` only for the exact capture.
The existing approval, source and execution checks still apply.

An already leased preparation can ask once for the same saved model-led
candidate to be captured. This creates no new setup, approval or publication.
An acknowledgement loss or ordinary conflict leaves the worker its full
40-minute queue, execution and callback window. A proof rejection bound to
the same candidate allows five minutes for late evidence. Only a verified
refusal can count as a rejected recovery. Missing evidence goes to staff
for reconciliation. Previously parked operations are not replayed.

## Drafting during setup

Inventory scans send `generate_components=false`. Topic discovery can proceed while website setup is pending. An implicit article request in that state resolves to `content_only`, allowing research and drafting to proceed. An explicitly requested `publish_code` delivery still returns the setup readiness block.

Content-only delivery is a draft review surface. Exact website preview and publication retain the worker's integration/build/review checks. Existing callback deduplication, idempotent dispatch, organisation scoping and charging behavior remain in place.

### Article publish approval and retry

Hosted quality repair is owned by Content Factory. While its bounded repair runs,
`article_preview_quality.status=self_healing` locks publishing, clears an older
approval blocker during status merge, and explains that the preview is being fixed
automatically. A terminal block uses the worker's specific `founder_message`.
The current hosted preview may expose a bounded `safety_check` with checked
sentences and official source passages, or with the sentences that still need
verification. It also exposes `preview_inputs_invalid` when the technical
preview check could not get its inputs. A safety check covers the displayed
sentences. It supplies no approval, and technical and editorial gates still apply.
`safety_review_status` reflects a delivered or acknowledged staff alert for the
current hold. Raw alerts and staff audit fields stay internal.
After a successful current-owner status observation, an after-commit hook reloads
the Run and verifies its hosted review identity, generation and inputs, honoring
any current owner stop intent before queuing `article_safety_review_required` or
`article_quality_review_required`. The existing Founder Journey alert sweep
delivers these idempotent owner-queued receipts under its existing gate and limits;
the broader staff-rule detector does not have to be enabled. An old article can
queue an alert when its current owner observes a newly exhausted check, without
backfilling historical runs or resetting prior receipts. No alert is queued for a
superseded review, an active repair, an owner stop or an unverified owned snapshot.
The separate broader staff sweep can recognize the same reasons using the same IDs.
These states never count as accepted hosted quality for approval or promotion.
Internal worker repairs do not create founder approval receipts or charge a
founder revision. Existing organisation, billing and explicit approval boundaries
remain in force.

For founder Vibe Marketing runs, `POST /api/v1/vibe-marketing/runs/{run_id}/approve` is the initial article approval action. The backend rejects an older source run if a newer review-ready revision exists, including one reached through a failed intermediate revision. New article approvals require an exact hosted render, preview URL and valid commit SHA in `livePreview.proof`; a top-level commit field is insufficient. The passed, passed-without-baseline, or advisory hosted quality result must name the same preview URL and resume generation and include its input SHA-256 hash. After Content Factory accepts the approval, the backend stores a receipt in the source run's `run_request` with that exact review identity, authenticated founder actor, and server approval time. It also binds the top-level Content Factory run generation when provided; this is separate from the hosted preview's resume generation. A failed approval does not create or replace a receipt. Existing publish-child approval remains a separate PR evidence step and does not require article preview proof.

`promote-bundle` and `publish-pr` are retry actions. Before contacting Content Factory, they require the selected newest revision's matching receipt, approved state, exact hosted render, and current hosted quality status of `passed`, `passed_no_baseline`, or `advisory_findings`. Before a new source approval is sent to Content Factory, the backend saves a receipt-required marker. If the reviewed identity changes before the postapproval receipt is saved, the approve action returns a conflict; the marker prevents a recorded child from entering the older receipt-free retry path. An older approved run with an already recorded publish child and no marker may retry without a local receipt for compatibility; that path cannot initiate a fresh child. A changed run, run generation, preview URL, commit SHA, preview resume generation or quality input hash, or a regressed quality status, invalidates receipt-based promotion and requires a fresh review and approval. Content Factory still checks its hosted review evidence and source bundle at its own boundary. The frontend compares the visible review identity before it sends `approve`; the backend receipt records the server's saved review identity and explicit approve action, not a claim that the browser rendered the page.

`POST /api/v1/vibe-marketing/runs/<revisionRunId>/comments/accept-revision`
accepts feedback on a completed `article_revision` run. The request includes
the feedback `batchId`, `sourceRunId`, and the exact revision the founder
reviewed: `reviewedRunId`, `reviewedPreviewUrl`, and
`reviewedPreviewRevision` (the hosted render's commit SHA). The run must have
an exact hosted render and a current quality result of `passed`,
`passed_no_baseline`, or `advisory_findings` for the same preview URL and
preview-attempt generation. The quality input digest must be present. Missing,
pending, blocking, or stale quality and changed review identity return 409
before comments or learned preferences are promoted. Accepting revision
feedback is separate from approving the article for publication.

## Verification and rollout

On 11 September, **68 no-database tests pass**: 17 existing pure catalogue tests, 18 owner/service API tests and 33 policy/dispatch/CI tests. The latter execute the actual article-start body, restart, charge, queue, result mapping and poll-time reconciliation functions with controlled ORM/HTTP/billing seams. They cover all four ICPs plus explicit OUTSIDE, changed or unavailable policy, lost responses, same-key retries, deferred refunds and late existing-run binding. They do not prove JWT authentication, real ownership queries, SQL locking, ledger effects, rollback or persistence. The website's three focused editorial files pass 164 tests/888 assertions; typecheck/internal links and backend syntax/whitespace checks pass. The worker's earlier three-module 163-test result is historical and was not rerun in this dispatch pass. No production credentials, requests, migrations or deployments were used.

Run the backend's bounded no-database checks from the repository root:

```sh
.venv/bin/python -m unittest content_factory.tests_editorial_catalog_unit content_factory.tests_editorial_catalog_api_unit content_factory.tests_editorial_dispatch_unit content_factory.tests_editorial_snapshot_unit content_factory.tests_editorial_revision_unit
```

The backend validation workflow now includes this no-database unittest suite. Existing migration/deployment steps are unchanged; editing the workflow did not trigger it. CI execution remains unverified until an approved release workflow runs.

The subsequent snapshot/binding pass verifies **98 no-database tests**, adding 30
pure/in-memory-seam checks to the earlier 68. The new suite executes the actual PUT,
snapshot and binding function bodies and the real DRF sync serializer, covering
sparse/alias/no-offer/conflicting inputs, new-row creation ordering, a simulated
creation race, no-op callbacks, active cleanup, terminal behavior and SQLite retries.
The initial five persistence-seam tests failed before integration. Website editorial
tests still pass 164 tests/888 assertions, and typecheck/internal links and backend
syntax/whitespace checks pass. These are not real SQL, authentication, rollback,
ledger or distributed callback tests; no migrations or production operations ran.

The subsequent component-revision pass verifies **117 no-database backend tests**,
including 19 revision control-flow tests, and **250 worker API/artifact/catalogue
tests** with synthetic billing, queue and policy seams. Website editorial tests
remain 164 pass/888 assertions, with typecheck/internal links passing. Known source
and child conflicts, policy withdrawal before/after billing, exact retries and
actionable error mapping are covered. This does not prove real database, billing,
distributed queue or final article behavior. The revision module is included in
the same CI step without triggering it. See the [revision implementation and
verification record](../../mlai-au/docs/article-audit-2026-09-10/backend-editorial-revision-review.md).

Next verify actual PostgreSQL create/update/rollback and lock ordering, including
callback-before-binding and conflicting dispatch identities, with specific migration
approval. Complete the remaining direct/Roo/scheduled/revision/resume/promotion/CMS
entry paths and independent article/offer/pilot review. A passed mocked persistence
test does not close these requirements or prove that live articles improved.

Do not substitute `manage.py test`: database-backed integration requires specific migration approval. Use an approved isolated PostgreSQL transaction test to establish real row-lock behavior; SQLite does not implement `select_for_update()` ([Django reference](https://docs.djangoproject.com/en/5.2/ref/models/querysets/#select-for-update)). Remaining verification includes actual authenticated save/read-back, role/company changes while waiting for locks, rollback, cross-path lock ordering with domain/setup/offboarding operations, concurrent policy edit versus scan, exact content-bound approval, legacy review and every article dispatch/promotion/CMS path. Local model-provider credentials were not rechecked in this pass; earlier failed model tests do not establish current provider state.

See the [cross-repository implementation report](../../content-factory/docs/astra-onboarding-2026-09-10/README.md) for model routing, scaffold proof and remaining work.


## Article recovery and publication observations (14 September 2026)

Article serialization reports `liveVerification.state: unverified` with reason
`source_run_unavailable` when its writing run is absent or belongs to another
organisation. Missing historical evidence must not crash the article list or be
treated as verified publication.

The reliability implementation is additive and uses existing run JSON; it adds no migration. Worker snapshots and callbacks carry `generation`, `state_version`, typed `failure`, and `recovery`. State versions order writes within an execution generation. A newer explicit resume generation supersedes earlier events. The backend validates versions before handlers can mutate state, refund or notify, and serializes callbacks/status sync under the run row lock. Failure to store the event-ID claim defers delivery instead of executing without deduplication. Once a run adopts this protocol, unversioned events cannot overwrite it.

The dashboard receives the same recovery decision used by the worker. A pending automatic retry suppresses manual retry controls. Unknown failure codes preserve their message and action.

Sitemap entries are candidate URLs, not live-content proof. Publication refresh observes the current PR merge commit and compares an exact normalized article body/canonical URL with the saved source package. The `release_observations` namespace retains the HTTP evidence, content hashes, target commit, check time and last verified observation; worker polling cannot replace it. Changed input or target invalidates its current applicability. Historical on-main/publish facts remain intact. The dashboard distinguishes Merged from a recent verified Live observation. Browser/CSS visibility and hosting-provider deployment-job success remain separate from this HTTP check; JavaScript-only bodies stay unverified here.

Pure serializer/ordering/content-identity tests run without database access:

```sh
python -m unittest content_factory.test_reliability_contract -v
```

After explicit approval to apply existing migrations to a temporary test database, validate the real handlers, refunds, snapshot reconciliation and publication observations using Python 3.11:

```sh
APP_ENV=test DATABASE_URL=sqlite:////tmp/mlai-article-reliability-tests.sqlite3 \
  python manage.py test tests.test_content_factory_callback_idempotency \
  tests.test_content_factory_run_sync content_factory.tests_article_publish_status \
  integrations.tests_article --noinput
```

Deploy the backend's additive readers before compatible factory API/worker images and then the dashboard. No production article has been resumed or published as part of this implementation. Validate one controlled authoring and revision recovery at the normal approval boundary, then the plan's representative-run sample before broad rollout.

## Customer profiles and historical attribution (16 September 2026)

The enriched catalogue record format uses `catalog_schema_version: 2`. Profiles add a required human-readable `name` and `description`, optional `pain_points`, `desired_outcomes`, and `knowledge_level`. Actions add `action_type` and `action_description`. Legacy records keep their original exact serialization; empty new defaults must not enter historical approval hashes. Admissions with enriched selected records use `schema_version: "2026-09-16.1"`; readers still accept `2026-09-11.1` admissions containing legacy records.

Owner catalogue GET accepts `include_suggestions=1` to retrieve `research_suggestions` from the startup's own saved `startup_autofill` run. Suggestions live outside `editorial_catalog` and never activate approval requirements merely by existing. An owner draft PUT may attach `suggestion_reference` (`research_run_id`, `suggestion_id`, `kind`, `entry_id`, `entry_version`). The locked write verifies the source run, domain and saved draft, then retains the original research evidence in `pillar_strategy.editorial_suggestion_reviews`, outside catalogue record hashes. Re-scans only propose additions/revisions.

Owner endpoints (explicit `company_id`, same founder authorization as catalogue):

- `POST editorial-catalog/suggest-brief/`: `topic`, `country`, optional `audience_id`, and `expected_editorial_catalog_version`. Returns a reviewable brief or a reason there is no fit. The worker rechecks the current catalogue after the model call. No approval or article dispatch occurs. Throttled to 12 requests/hour/user.
- `GET editorial-catalog/articles/`: paginated saved articles (25/page), `offset`, `q` title/keyword search, `audience_id` and `offer_id` filters. `audience_id=__unknown__` finds unrecorded profiles; `offer_id=__none__` finds intentional no-offer articles. Full snapshots remain owner-scoped.
- Discovery can accept optional `preferredAudienceId` and `expectedEditorialCatalogVersion`. The owner API resolves an approved profile; the worker verifies the same definition when research starts. This guides topic research without approving an article brief or altering keyword-level metrics.

WrittenArticle attribution is resolved from the exact tenant-owned saved writing run, never the current catalogue. Direct article sync now supplies `source_run_id`, stable `analytics_id` and `editorial_admission`. The same transactional service handles run materialization and direct sync, preserving the first snapshot, rejecting unrelated identity collisions, retaining writing identity through publishing children, and ignoring stale writing callbacks. Source discovery runs are not mistaken for writing parents. Sparse legacy observers cannot erase known attribution. A new catalogue-backed article with missing saved admission fails with a retryable conflict until the writing run is synchronized.

**Schema and rollout:** [`0041_writtenarticle_editorial_attribution`](../content_factory/migrations/0041_writtenarticle_editorial_attribution.py) follows the committed `0038_delete_seo_topicmap_researchsession` migration. It adds eight article fields and two organisation-scoped indexes; it does not infer or rewrite historical attribution. Apply the compatible schema before serving these model/API changes. Backend merges to main deploy automatically and run migrations, so production application requires explicit approval beyond the earlier disposable-local-only approval.

**Verification (17 September 2026):** PostgreSQL 17.11 replay from 0038 to 0041 passed, as did 88 targeted database tests (including three real row-lock/concurrency cases), 153 no-database unit tests, system checks, and migration drift checks. The disposable cluster has been removed; no persistent, staging or production database was changed during local validation. Reproduce the isolated integration run with `scripts/test_customer_profiles_database.py --engine postgres --replay` and the customer-profile, article-publish, article-discard, and workflow-run test modules.

`backfill_article_editorial --organization-id <id>` is dry-run by default; `--apply` writes only snapshots evidenced by each article's exact source writing run. A brief without admission remains `partial`; absent history remains `unknown`. Never use this command to classify from today's profile definitions. No backfill has been executed as part of this change.

## Article run workflow progress

For a blocked articles setup with `setupStatus=failed`, `blocked`, or
`preview_failed`, the Build step stays blocked. Review and Publish stay locked
until a reviewable setup exists. The Build diagnostics action opens the saved
failure; its text does not promise retry or resume of a terminal attempt.

`workflowProgress.currentStepId` on a specific article run points to that run's current generation, review, revision, or publication action. An incomplete organization baseline remains `ready` in `steps` and in the organization setup wizard; it does not replace the article action in the run-page header. A packaged draft with `article_preview_quality.status=blocking_findings` has a blocked Publish step linked to review. While that quality check is queued, running, or retrying transient findings, Publish is locked. Passed or advisory quality findings retain the normal publishing path. Existing PR or publication evidence remains authoritative for a publish run already in progress or complete.

Once an approved article's publish child is running or publication evidence exists, the Review/Revise stage reports complete and has no old acceptance action, even if the selected revision has no feedback batch of its own. The Publish stage continues to report its actual running, ready, blocked or completed state.

Full and compact article run responses include a bounded `hostedQualityIssues` list for claim-specific hosted quality errors. Each item has a claim ID, a short reason, and an optional component ID. Image findings use the captured image index only when the reviewed image count and signed component inventory agree. Resource and disclosure findings have no attested component location in the current report and remain in the list without a page anchor. The current visible reviewer permits no article repair and records exactly one attempt; multi-attempt reports fail closed until their final claim identity has an explicit contract. The projection requires the exact available render, preview URL, preview attempt generation, and a review time after preview startup. It supplies no section removal authority. The persisted quality report and approval gate remain authoritative.

## Vibe Marketing response size

The bootstrap defaults to `view=summary` and keeps compact recent runs in
`latestRuns`; explicit `view=full` retains the complete legacy projection.
Capability checks read finite existing GitHub observations without probing,
minting credentials or acquiring probe leases. A missing observation remains
unverified; admission and background verification own fresh provider checks.
Current actor ownership and connection state, generation, repository,
installation, branch and configuration revision fence cached observations.
Workflow progress may reuse a presentation cache for at most 20 seconds,
partitioned by current actor, connection, capabilities/checks and run/comment
versions. Website facts, Google connection status, capabilities, journey and
goal status refresh on every request. Disabling bootstrap caching also disables
the progress cache.
The `latestRunsByWorkflow` field is a small index of the newest run per workflow,
carrying identifiers, status, approval and publish control state. Clients that
need the run's result or review artifacts use the individual full run endpoint;
the index does not repeat those large values. Both bootstrap views read stored
status without refreshing GitHub or reconciling publication. Response timing
and byte headers are measured from the first negotiated render.

An individual full article run exposes `reviewDraftHtml`, `componentManifest`,
`contentPackage`, `sectionIssues`, artifacts and diagnostics in their dedicated
fields. Its `result` still carries workflow and publish control values. The
response omits only identical redundant copies; `contentPackage` is metadata,
so a raw delivery package with article content remains available. Distinct
nested review HTML and component manifests also remain available. This
projection does not change the saved run or the article approval checks.
Compact run status responses continue to omit article HTML. Nested worker
artifacts, diagnostics and section issues are projected to the dedicated fields
when they are the only available source; a different nested value stays in
`result`.


## Portable run progress (7 October 2026)

An individually viewed, durably confirmed `content_only` article without any
repository or connection binding retains its own draft/review progress even
when the company has a blocked website setup. This applies after completion
and on failure as well as while running. The company overview continues to
show its actual integration state. Unconfirmed, bound and publishing runs keep
the setup gate. Completed draft packages do not grant publishing authority.
The client may request the exact saved portable preview under current drafting
permission; repository previews and publication still require their normal
website authority. No billing, schema or migration behavior changes.

A reviewed discovery topic resolves against its saved, organization-scoped source run. The latest eligible custom-idea discovery keeps its title and source during dashboard keyword merging, and its available candidates precede historical island ideas before the compact response limit is applied. An older island cannot retag or replace that explicitly requested idea. Current decline, written-coverage and keyword availability checks still apply before generation.

Polling a non-resumable failed article with no delivered copy releases its in-progress keyword for a newly reviewed attempt. This also reconciles older failed runs. The keyword row is locked, and another active, resumable or delivered run with the same keyword retains the reservation. Written articles and other organizations are never changed.

A failed or blocked saved article's owner preview refresh checks the canonical
review first, then reserves a new attempt of its original website operation.
The worker authenticates that attempt against the backend, advances the active
execution generation before registering saved artifacts, and checks the same
review revision again. Ready/no-op refreshes consume no attempt. This rebuilds
saved copy; it does not grant publication approval or change the source binding.


### Original publishing control scope

Approval and publish handoffs send the original run's saved website identity to
its worker control endpoint, including the absence of optional repository or
target identity fields. The current publishing target is still verified before
handoff and retained separately as the publishing target contract. It must not
be added to the parent run's consent tuple: the worker correctly rejects that
as a connection-generation mismatch. Controls preserve explicit original
identity fields and leave the saved request unchanged.
The backend's publishing-child mirror copies the same identity as the worker's
source-derived child request. It retains the verified publishing target as
separate metadata, so the mirrored child can pass the same scope checks during
status reads, callbacks and later controls.

## Resuming a paid review draft after website verification

When a setup scan fails before drafting because the publishing target lacks
verification, the original article can remain blocked even after verification
succeeds. For a legacy paid review draft, show **Resume** on the original run
only when the selected website, target, branch, source commit and operation
still match the saved request. The original spend must remain available and
unrefunded. A pending refund or replacement draft prevents this continuation.

Opening the draft does not dispatch work. Resume rechecks eligibility under the
website and operation locks and calls the worker for the same run with the
saved brief and payment. A repair response or recovery claim leaves the draft
blocked. Only a queued acknowledgement for the original article clears its
old setup notice.

A repair scan sharing its parent’s workflow cannot reserve a retry for itself.
If an older retry already advanced that workflow by one attempt, the owner can
resume the paid draft after verification only when the linked scan is terminal,
read-only and scoped to that single draft. The old attempt stays invalid for
worker updates. The draft reserves a fresh attempt and duplicate requests
reuse that reservation.
