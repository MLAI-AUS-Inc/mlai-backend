# My startup account API

`/api/v1/my-startup/` exposes the reviewed marketing, company, connector, account and points operations to MLAI Chat account sessions. Existing JWT routes and Content Factory worker contracts remain unchanged.

The allowlist is `founder_tools/my_startup/registry.py`; its `urls.py` copies only those registered views. `community_chat/my_startup_urls.py` supplies explicit company-scoped facades before those aliases. The mixin preserves their permission and throttle behavior and adds authenticated Chat account requirements. Foreign explicit Authorization credentials cannot fall back to a Chat cookie. Cookie mutations retain the Chat session's exact-origin checks. Never add administrative or worker/service-key endpoints to the allowlist.

Company identity is explicit in frontend queries. The existing business views still enforce ownership. Conflicting query scope is rejected. Responses and handoff material use private/no-store and no-referrer policies.

## Dashboard reads

Use `GET founder-tools/profile/?dashboard=1` to include a private `dashboard` object.
Version 1 returns `termsReviewRequired`, `communityAvailable` and `companies` indexed
by the same authorised company IDs as the profile. Each entry has
`securityAvailable`, `canLeave` (a shared member with a remaining teammate),
the saved `publicUrl` and `websiteRevision`, `canConfirmWebsite` and optional actionable
`pendingRequests` and the saved `reportingTimezone` when available to a
Community member. For a nonempty request set, `pendingRequestsVersion` is
an opaque account-scoped identifier. Replacing an applicant at the same
count creates a new version. Never use raw team identities in task keys. Unavailable facts are omitted. A company
hint cannot enlarge this account-scoped projection. These are navigation hints.
Recheck access at each destination. No scan workspace is created or reactivated.
`canConfirmWebsite` mirrors current website ownership, independently of team
management. Require the relevant intake or research capability too. Shared
non-owners can inspect research but cannot correct the site or save choices.

The profile, Chat Pulse bootstrap and companion `founder-tools/companies/` GETs with `dashboard=1`
avoid first-use profile creation and Slack reconciliation. Member-only descriptors
stay separate. The team GET identifies a legacy caller’s own member row with
`isYou: true` for the existing explicit leave action. No member email is exposed by that marker. A claimed-domain conflict omits the request reference when access is closed or invitation-only.
For the authorised Chat Pulse updates GET, `dashboard=1` on the first page also
includes a saved reporting timezone if available. Neither read opens Settings
or assigns a default connector. Omit the parameter for the old profile and
updates shapes. Old clients keep the same routes and existing mutations.

After receiving the v1 profile, an authorised founder can request
`GET vibe-marketing/bootstrap/?view=dashboard&company_id=<uuid>`.
This projection only returns the scoped company ID, one topic-selection
run and its first candidate ID when available, and the domain, collection
date and freshness of the most recent website baseline. The final two
fields are nullable. It never creates a marketing configuration or opens
a connector. A saved integer `websiteRevision` appears at the top level,
even when both results are empty. Match it to the profile before using either
result. For a versioned website, only results tied to the saved address and
revision by a local dispatch receipt can appear.

Only an explicit `POST founder-tools/active-company/` persists a selection
from the authorised owner and shared rows of `profile.companies`. It never
creates a tenant. A shared row has `accessPolicy: "shared"` and retains
team management even when the legacy team flag is off. A legacy member
descriptor from `founder-tools/companies/?dashboard=1` has `role: "member"`.
Keep that choice local. A member can read the library and names-only team
view, including during an ownership freeze. Their publish and startup
spend grants are independent. Neither grants billing authority over another
person’s account. Chat Pulse requires Community admission and current
owner or shared access.

## Adding a startup, version 1

These additions use the existing Chat session and company access checks. The
examples below are relative to `/api/v1/my-startup/`. They require no new
database tables. Keep the existing paths and journey v3 shape for older clients.

### Availability

`GET founder-tools/profile/` offers `startupIntake` with `version: 1`,
`review: true` and a boolean `lookup` when all three settings are enabled

- `MY_STARTUP_ONE_FIELD_START_ENABLED`
- `MY_STARTUP_ONBOARDING_V3_ENABLED`
- `MY_STARTUP_INTAKE_ENABLED` (default off)

`MY_STARTUP_INTAKE_LOOKUP_ENABLED` defaults off independently. Before enabling
it, install the Content Factory worker that accepts the full public address
and enable `CONTENT_FACTORY_FIRST_PROFILE_RESEARCH_ENABLED` there. Existing
free setup eligibility and caps apply. Website preflight is a separate check.
An unavailable lookup must leave manual confirmation usable.

### Create or recover

Send one account-scoped `Idempotency-Key` header per frozen JSON body to
`POST founder-tools/companies/`. Use 1–128 letters, digits, underscores or
hyphens. Omit existing company selectors, including query parameters.

```json
{"intakeVersion":1,"createNew":true,"firstProfile":true,"name":"Gum Studio","shortDescription":"We design gardens for schools.","timezone":"Australia/Melbourne"}
```

```json
{"intakeVersion":1,"createNew":true,"firstProfile":true,"domain":"banksia.studio","publicUrl":"https://www.banksia.studio/Project"}
```

Manual creation confirms a trimmed name of 1–255 characters and a description
of 3–280 characters after whitespace is collapsed. Website creation commits
the record and any eligible pending lookup together. The server initiates
research after commit. A client must never start another read on success.
Check the returned ID against the refreshed company list before using it.

HTTP 201 means created. HTTP 200 with the same key and body returns the
current accessible company. A changed body with that key gives HTTP 409
`idempotency_conflict`. If the result was lost, send the same header to
`GET founder-tools/companies/?attempt=1`. The response contains `status`
of `created` with `companyId`, `in_progress`, `unknown` or `expired`.
The create window is 24 hours. Recheck the list after expiry. Inaccessible
records yield no identity. Respect retry guidance on busy or throttled calls.

Only an authorised name match may offer `notDuplicate: true` on a new key.
An exact accessible site opens the existing company. An external claim
can supply an opaque `joinReference` only for a verified requester with
teams enabled, one open eligible workspace, an active owner and a roster
that is not frozen. A company's email-only invitation policy still applies
when email delivery is paused. Recheck policy on `POST team/requests/`.
`GET team/requests/` lists only the requester's latest status per team.
Only `joined` with verified access provides a company ID. A missing
reference leads back to invitation instructions.

### Read, edit and recover a review

`GET vibe-marketing/autofill/?review=1&companyId=<id>` is read-only. It
returns persisted `fields`, `publicUrl`, `profileRevision`, `websiteRevision`,
`confirmed`, `canConfirm`, `exempt`, `lookupId` and `researchReview` with
`suggestions`, `origins` and `sources`. `state` is one of `not_applicable`,
`pending`, `running`, `partial`, `complete`, `failed` or `blocked`. Use
`reason`, `pollAfterSeconds` and `retryAfterSeconds` where present. An
unchanged ETag supports HTTP 304. Only the owner can confirm or correct
the website through this surface. Other shared editing rights stay intact.

Use `POST founder-tools/companies/` with a separate key per save. Send
`intakeVersion: 1`, `companyId`, `name`, `expectedProfileRevision` and
`expectedWebsiteRevision`, plus **one** of these changes

- A corrected `publicUrl` and optional matching `domain` with the saved name.
- `confirmProfile: true`, a valid description and any optional changes.
  `researchReview` may include the current `lookupId` and lists of
  `acceptedFields` and `dismissedFields`. Supply values for accepted fields.
  An edited suggestion is founder input. Omitted fields keep their values.
- The founder's own edits from Website details, such as `location`, `stage`,
  `targetAudience` or `founderProfiles`, alone or with a corrected `publicUrl`.
  They confirm nothing. Without an address, anyone with access to a shared
  startup may send them. An approved review stays approved unless one of the
  fields it covers changed.

Keep edits on HTTP 409 `stale_profile` or `stale_website`. Re-read the
record, resolve conflicts and start a new save. An `assisted_change`
requires support. Repeating confirmation cannot override a later edit.
See the [profile contract](startup-settings-profile-contract.md) for storage,
research and correction rules.

For rollback, disable lookup first. Keep the worker reader and sweep running
to reconcile accepted jobs. Disable intake to refuse fresh v1 writes while
preserving attempt recovery, existing review reads and replay receipts.
Do not recreate companies, replay remote work manually or discard grants.

## Dashboard website status and negotiated review

A dashboard profile includes `dashboard.passiveJourney: true` on this server.
Only then poll `GET journey/?company_id=<id>&onboarding=3` automatically.
An older startup without an organisation gets the existing journey shape with
`website.hasWebsite: false`. A specific run can add `dashboard=1` to avoid
refreshing provider status. A missing capability leaves the destination
available for an explicit visit. Read-only dashboard endpoints validate the
session, revocation, device binding and current admission on every request.
They skip session activity updates, account provisioning and Slack reconciliation.

Choose exactly one representation per startup and account. This table shows
abridged, synthetic profile responses. The two capabilities are independent.

| Profile fields present | Website read |
|---|---|
| `{"companies":[]}` | Older server. Skip automatic website review reads. |
| `{"startupIntake":{"version":1,"review":true,"lookup":true}}` | Keep `review=1`. Add `summary=1` for the dashboard when passive reads are advertised. |
| `{"websiteResearchVersion":1}` | Use `review=1&researchVersion=1`. |
| `{"startupIntake":{"version":1,"review":true,"lookup":true},"websiteResearchVersion":1}` | Keep the Add creation and basics receipt. Use the negotiated representation for optional research. |

The research capability requires `MY_STARTUP_ONE_FIELD_START_ENABLED` and
`MY_STARTUP_WEBSITE_RESEARCH_ENABLED`. The latter defaults off. The Add
lookup switch still controls dispatch when intake is enabled. Both screens
observe the same saved address, website revision and lookup. The address can
include a case-sensitive path and can exist alongside a private draft whose
internal tenant domain remains unchanged.

The following responses show the same synthetic startup. Include the authorised
`companyId` on every request. The ordinary Add response keeps a string
`profileRevision`, including when both flags are on. The compact version at
`GET vibe-marketing/autofill/?review=1&summary=1&companyId=<id>` omits fields,
sources and editable suggestions.

```json
{"version":1,"companyId":"b62863ba-2530-4b4e-8199-8c67e5507a01","profileRevision":"example-opaque-tag","websiteRevision":4,"publicUrl":"https://sunroom.example/shop/","confirmed":true,"exempt":false,"canConfirm":true,"lookupId":"read-r4-01","state":"complete","reason":null,"pollAfterSeconds":null,"retryAfterSeconds":null,"hasSuggestions":true}
```

`GET vibe-marketing/autofill/?review=1&researchVersion=1&summary=1&companyId=<id>`
returns the following representation. Its numeric profile revision is a
separate concurrency validator. `siteRevision` references the same address
revision as Add's `websiteRevision`. Compare company, public URL and site
revision before displaying a result or date.

```json
{"schemaVersion":1,"companyId":"b62863ba-2530-4b4e-8199-8c67e5507a01","profileRevision":12,"siteRevision":4,"domain":"sunroom.example","publicUrl":"https://sunroom.example/shop/","confirmed":true,"exempt":false,"canConfirm":true,"lookupId":"read-r4-01","runId":"attempt-01","reviewVersion":2,"acceptedProfileRevision":null,"phase":"ready","review":"pending","hasSuggestions":true,"reason":null,"checkedAt":"2026-12-29T01:23:01Z","pollAfterMs":null,"retryAt":null,"costPoints":0,"allowedActions":["leave","correct_address","save","refresh"]}
```

Remove `summary=1` only on the review screen to read suggestions, sources,
decisions and saved values. The [research fixture](../contracts/website-research-v1.json)
shows the full shape, an explicit refresh and a sparse decision. Legacy worker
suggestions without captured evidence are labelled inferred. A missing search
metric remains unknown. All replies are private. Use an ETag only for its
original account, company and representation. Access is rechecked before 304.

For the negotiated screen pass `researchVersion: 1` in the **body**. A
company save carries `companyId`, `name` and one of these changes.

- `researchReview` contains the current lookup ID, expected numeric profile
  revision, site revision, review version, operation ID and explicit choices.
  Repeat the exact operation to resolve an uncertain response.
- A correction carries `publicUrl`, optional matching `domain`, `siteRevision`
  and `expectedProfileRevision`. Even a path-only correction invalidates
  previous dates, evidence, decisions and callbacks. Keep the company and
  private drafts. An assisted change returns HTTP 409.
- A separate basics check carries `confirmProfile: true`, `shortDescription`
  and `expectedProfileRevision`. An Add client keeps its original basics
  request and string revision, as documented above.

Website details on web and Mac saves the founder's own edits without
`researchVersion` and `intakeVersion`. It names the numeric profile revision
this review showed, for example
`{"companyId":"b62863ba-2530-4b4e-8199-8c67e5507a01","name":"Sunroom","location":"Ballarat","expectedProfileRevision":12}`.
The number works for every startup, also for one that never had a review. An
older number returns HTTP 409 and saves nothing. An address, a confirmation or
a string revision in the same body is refused with HTTP 400.

Only explicit `retry` or `refresh` commands offered in `allowedActions` can
request another lookup via `POST vibe-marketing/autofill/`. Saving suggestions
never requests article ideas, spends points on an article or connects GitHub.
Idea generation remains an explicit action in Articles.

An unavailable company or revoked access returns HTTP 404, for example
`{"detail":"Startup not found."}`. Unsupported or mixed versions return
HTTP 400. A changed address or stale save returns HTTP 409 with a reason
such as `site_changed` or `stale_save`. Keep the typed draft and reload the
selected representation. Never cast revisions or try a rejected mutation
through another contract.

## Shared startup teams

A shared startup keeps its company UUID and organization. Every active teammate can edit the startup, publish work, approve join requests, manage invites, remove a teammate and leave. The creator receives the first membership. Provider consent, personal purchases and billing opt-in belong to the person who gives consent.

Shared companies and team responses include `accessPolicy: "shared"`. Team responses include each active teammate and an `isYou` marker. Invite redemption returns `companyId`. Obsolete per-member rights updates return HTTP 409. Deleting a shared company requires `confirmCloseForEveryone: true` and closes access for everyone while retaining the tenant and its history.

New saved startups are always enrolled in shared access. Inspect an existing startup with `manage.py migrate_startup_membership --company <uuid>`. An authorized `--apply` cutover admits confirmed teammates, preserves company and member UUIDs, and revokes outstanding legacy invites. Pending requests still require approval. Frozen or ambiguous cases require review.

## Company billing privacy

For `GET` and `POST` on `/api/v1/my-startup/vibe-marketing/company-billing/`
and its `/api/v1/vibe-marketing/company-billing/` alias, clients that support
a private balance send `?company_id=<uuid>&billing_privacy=1`. Use the flag
exactly once. It selects a response format and grants no additional access.
The existing `opt_in` write applies only to the caller’s own account.
Responses use `Cache-Control: private, no-store`.

| Who would pay | `companyBilling` response |
| --- | --- |
| Caller | `billingFounderIsYou: true`, integer `balance` and the caller’s masked account in both account fields. This shape works with or without the flag. |
| Another founder, including when the caller owns the startup | With the flag, `billingFounderIsYou: false`, `companyBillingEnabled: true`, `billingAccount: "Company points"`, `balance: null` and `otherFounderHasPoints: false`. Only the caller’s own masked account appears in `signedInAccount`. |
| Another founder, client without the flag | HTTP 409 `company_billing_private` with no summary. Older readers require an integer or interpret null as zero. |

Use `articlePoints` and `canGenerate` for the current price and affordability.
Starting the article checks the current payer and cost again. A selected payer who
loses access returns HTTP 409 `company_billing_founder_unavailable`. A missing or
malformed required balance returns HTTP 503. Discard stale summaries on errors
and account or company changes. Do not infer a price, switch to personal billing
or offer a personal top-up for another payer.

Legacy article and first-article starts return HTTP 409
`company_billing_insufficient_points` when a different payer lacks points.
The first-article card’s `balancePoints` belongs to the caller. Personal
article and discovery shortfalls retain HTTP 402. Reviewed quotes keep their
existing payer labels and optional availability. Shared run, bootstrap and
cancellation responses omit wallet fields from worker diagnostics. Internal
ledger references and stored worker evidence stay private.

## Private working briefs and saved searches

The [research and drafting API](research-and-drafting.md) is a separate,
disabled-by-default Chat surface. A shared startup does not confer access to
another member’s working briefs. The author must still have startup access.
Never include those briefs in a shared startup response or tool result.

## Joining an existing team

The [onboarding projection](community-chat-onboarding.md#my-startup-while-an-application-is-under-review)
indicates whether the current account can enter My Startup. Each operation
below checks admission again. Pending members with permission may use team
actions subject to the same team policy and role checks. They cannot enter
Chat, manage company billing or buy points.

### Checking a domain or returning to a request

Send a JSON POST to `/api/v1/my-startup/team/requests/status/` with exactly
one of `{"domain":"example.com"}` or `{"joinReference":"<opaque reference>"}`.
No selected startup is required. This account-authenticated lookup uses the
existing POST throttle and exact-origin protection for cookies. It never
creates a startup, sends a request or consumes a team invitation. The server
may cache a seven-day reference bound to the requester and organisation.

For a fresh lookup, enter the bare registrable domain of the verified work
email. An address on a subdomain can check the parent domain. Shared hosts,
free mail and blocked domains cannot issue a fresh reference. Someone with
an existing request may check their own result by domain after losing the
reference. The existing `company_domain_claimed` conflict can also provide a
reference to an applicant with a different email domain.

| HTTP 200 result | Client action |
| --- | --- |
| `{"status":"available","joinReference":"<opaque reference>"}` | Offer **Ask to join**. Only submit on explicit confirmation. |
| `{"status":"already_requested"}` | Show the team's pending decision and offer another status check. |
| `{"status":"joined","companyId":"00000000-0000-4000-8000-000000000001"}` | Refresh memberships and select that accessible shared startup. |
| `{"status":"joined"}` | Refresh memberships. Show a chooser if the target cannot be determined. |
| `{"status":"closed"}` | Ask for an email invitation. Missing teams, unavailable policies, expired references and declined requests share this answer. |

An invalid body returns 400. Unverified email returns 403. On 429 wait for
the indicated cooldown. A 404 from an older server should offer help getting
an invitation. Never fall back to a write to check status.

### Explicit team actions

| Operation | Result |
| --- | --- |
| POST `team/requests/` with `{"joinReference":"<opaque reference>"}` | HTTP 202 with `{"status":"requested"}`, `{"status":"already_requested"}` or either joined result above. An invitation-only team can return 409 with `reason: "invite_closed"`. |
| POST `team/join/` with `{"token":"<private fragment>"}` | HTTP 202 with either joined result. Revoked, expired or exhausted links return 409. Never pass a private token in a URL or a status lookup. |
| GET `team/invitations/<public-id>/accept/` | An eligible verified recipient sees `{"status":"pending","startupName":"Example","inviterName":"Alex","accessPolicy":"shared"}` or the corresponding `legacy` policy. Previously accepted invitations can return a joined result. A mismatched or unavailable invitation returns 404. |
| POST `team/invitations/<public-id>/accept/` | Confirmation rechecks the recipient and invitation and returns `joined` with the authorised company ID. |

All paths above are relative to `/api/v1/my-startup/`. A legacy domain
auto-join may grant limited `unconfirmed` access while owner review continues.
Refresh `founder-tools/companies/` to determine the actual role and rights.
Successful membership and opening the destination are independent. Avoid
repeating a confirmation when only navigation failed.

## Additional endpoints

### Request budgets

Authenticated My startup facades, reviewed legacy aliases and Chat startup
updates use separate per-account sliding-window budgets. Chat home, permissions
and Slack inventory requests cannot consume these budgets. Company and device
selection do not change the account key. Existing domain throttles remain
additive, and authentication, origin and company ownership checks still apply.

| Environment setting | Default | Operations |
| --- | --- | --- |
| `MY_STARTUP_BOOTSTRAP_RATE` | `120/minute` | Account (`auth/me`), balance, founder profile/bootstrap and marketing/startup bootstrap reads |
| `MY_STARTUP_READ_RATE` | `120/minute` | Other authenticated startup reads |
| `MY_STARTUP_POLL_RATE` | `120/minute` | Marketing run/research automation status and startup update active-run/status reads |
| `MY_STARTUP_WRITE_RATE` | `30/minute` | All authenticated startup mutations, including profile/bootstrap endpoints when mutated |
| `FOUNDER_WEBSITE_PREFLIGHT_RATE` | `20/minute` | The website preflight (`founder-tools/website-preflight/`, plan E1), on top of the write budget: an uncached check fetches a homepage and may try a few close spellings |

These limits are bounded across an account's companies and devices. A denied
request returns HTTP 429 with DRF's `Retry-After` header and a private/no-store
response. Clients should wait for that delay before retrying an idempotent read;
mutation retries must retain the operation's existing consent/idempotency rules.
The origin-checked, unauthenticated Roo token capture route keeps its existing
contract. Public startup update routes keep their existing public throttle.

The production incident observed on 5 October 2026 at approximately 23:32
Melbourne time was caused by startup loading sharing the `community_chat_home`
budget (`60/minute`) with Chat fan-out and run polling. A read-only inspection
of the current web container from 12:10 to 13:27 UTC (23:10 on 5 October to 00:27
on 6 October in Melbourne) counted 47 completed HTTP 429 responses: 20 My
startup requests, one Chat startup bootstrap request, 16 Slack user inventory
requests, six permission requests and four home requests. The 12:31 UTC burst
included nine My startup `auth/me` denials plus balance, bootstrap, profile and
run-status denials. At 12:30 UTC the log showed 15 successful account reads,
15 profile reads, seven balance reads, seven marketing bootstrap reads and
five run-status reads; these were all charged to the same account scope.
Request logs do not identify the account, so these traffic counts are aggregate,
not a claim that every request belonged to one session. Code and production
settings establish the shared bucket; the frontend's repeated page loads and
run polling explain how ordinary startup navigation could exhaust it. Frontend
inspection found run loaders issuing account, profile and status reads on each
poll. The intended 2.5-second cadence alone could charge 72 requests per minute
to the old shared bucket; a three-second cadence could charge 60 before other
Chat requests. Response-dependent effects could restart sooner still. Clients
must schedule the next poll after the previous request completes and respect
`Retry-After`; the separate backend budgets provide a bounded backstop rather
than replacing that requirement. A later
13:27–13:29 UTC retry returned HTTP 200 for startup reads after the window
expired. No health failure, database repair or migration was required for this
throttle fix. This record intentionally excludes raw logs and private identifiers.

Desktop Chat uses its protected native Chat account bearer session and omits cookies.
The exact Tauri origins `tauri://localhost` and `http://tauri.localhost` are allowed
through `DesktopAuthCorsMiddleware` for this namespace, including PUT catalogue
and settings saves. This does not enable native cookies or access to legacy JWT
routes. Deploy this CORS change before releasing the desktop My startup tab.
Provider OAuth, Roo account linking and embedded previews still use the browser
workspace because those operations depend on its cookies.

| Endpoint | Contract |
| --- | --- |
| `website/`, `publishing/`, `leaving/`, `articles/` | A startup's website and its articles: [website-adapter.md](website-adapter.md) and [founder-articles.md](founder-articles.md). |
| `/vibe-marketing/{website-connection,github,scan,article-system-setup,article-setup,website-metrics,…}` | What the older screens of installed apps still ask for. One answer for all of it until 1 July 2027: `409 {code: "update_app"}` (`content_factory.older_pages`). |
| `POST /connectors/<provider>/connect/` | Initiate Google Search Console, Google Analytics or Slack OAuth as the Chat user; require an owned company and a return URL under the configured Chat `/my-startup` origin. Provider callbacks stay at the existing backend URLs. |
| `DELETE /integrations/sources/connections/<id>?company_id=<uuid>` | Require an owned selected company, its organization and the user's Google Analytics or Slack connection before disconnecting. |
| `POST /points/me/purchases/` | Preserve existing packs/terms/checkout behavior and tag the purchase with the My startup surface. |
| `GET /points/purchases/<uuid>/`, `POST /points/purchases/<uuid>/checkout/` | Require purchase ownership. Checkout returns to Chat's `/my-startup/credits/<uuid>`. |
| `POST /roo-link/capture/` | Origin-checked token capture in a bounded, host-only HttpOnly cookie before sign-in. |
| `POST /roo-link/preview/`, `POST /roo-link/complete/` | Authenticated preview and explicit confirmation using only the captured cookie. Existing account-link rules remain authoritative. |
| `POST /handoff/redeem/` | Authenticated single-use retrieval of an old-origin research draft. Bound to the issuing account, owned company and any referenced research workflow. No dispatch or credit spending. |

The legacy JWT endpoint `POST /api/v1/founder-tools/my-startup-handoff/` creates the draft handoff. It accepts a bounded research bundle and known marketing destination. Cache tokens expire after ten minutes. Use a shared cache with atomic `add` in multi-worker deployments, not per-process local memory.

## Deployment switches

Configure `COMMUNITY_CHAT_FRONTEND_URL`, exact allowed account origins and CORS for the deployed Chat origin. Deploy backend support before exposing the Chat browser feature.

- `MY_STARTUP_DELIVERY_LINKS_ENABLED=false` keeps newly generated review and verification links on the existing site. Enable after the Chat pilot.
- `ROO_FOUNDER_LINK_CHAT_ENABLED=false` keeps new Roo account-link URLs on the existing site. Add Chat to Roo's `FOUNDER_TOOLS_LINK_ORIGINS` before enabling.

Disable those switches to roll back future link generation. Keep both route families available for already-issued links and in-flight jobs. No records are copied and no database rollback is needed.

## Verification

Run `python scripts/test_my_startup.py` with Python 3.11 and the backend dependencies. It suppresses dotenv loading, uses controlled test settings and fails any attempted database connection. This contract suite checks credential isolation, origins, path allowlisting, link rewriting, handoff identity, ownership calls and purchase/connector adapters.

Eight real-record ownership tests in `founder_tools/my_startup/test_database.py` passed on 19 September 2026 after explicit approval of the 346 existing migrations listed in `docs/my-startup-test-migrations.md`. The run checked that the available and applied migration sets exactly matched that inventory, used a fresh temporary SQLite database, disabled dotenv loading and external network access, and removed the database after testing. Django system checks reported no issues. The tests cover company reuse and isolation, explicit domainless startup selection, preview scope, purchases, connector ownership and research handoff.

The disposable SQLite ownership gate is complete. It does not establish deployed PostgreSQL behavior or real provider execution. Future migration execution still requires the approval specified in `AGENTS.md`; the isolated contract suite does not authorize it. The cross-repository staging checklist and frontend verification record live in mlai-chat's `docs/mlai/my-startup.md`.

On 20 September 2026 the user approved all 347 current migrations in disposable
SQLite/PostgreSQL test databases, including the upstream
`startup_updates.0024_startupprofile_progress_configuration`. A repeat local run
passed 69 tests: the complete Slack founder-link API class (including enabled
Chat link issuance) and the eight My startup ownership tests. It verified the
exact applied inventory, recorded zero external network attempts and destroyed
the database. The 20 isolated contracts and seven deployment runtime/configuration
tests also passed. The first full CI run exposed a missing `settings` import in
Roo link issuance; that import is fixed and the new destination regression
exercises the real API. Production already has migration 0024; this feature
still introduces no migration.

## Email invitations

`cutover_startup_email_invites --company <uuid>` inspects a saved startup. An
authorized operator can pass `--apply` after shipping the capable clients.
It durably retires anonymous invite links for that startup and sets
`invitationMode: "email"` on the manager's Team response.
`MY_STARTUP_EMAIL_INVITES_ENABLED` gates new sends and the outbox worker.
A pause leaves the email Team controls, cancellation and existing valid
acceptance available. Newly saved shared startups use email invitations when
the switch is on. Legacy teams retain their existing member permissions
until shared-access adoption.

- `POST /api/v1/my-startup/team/invitations/?company_id=<uuid>` accepts a single
  `email`. The result status is `queued`, `existing` or `already_member`.
- `GET /api/v1/my-startup/team/?company_id=<uuid>` returns `canSendInvitations`
  and up to 50 current invitation summaries to the startup's managers. Resend is
  available after a five-minute cooldown. A rate-limited write includes `retryAt`.
- `POST /api/v1/my-startup/team/invitations/<id>/resend/?company_id=<uuid>`
  takes `actionId`, a client UUID preserved across retries. A new send renews
  the seven-day expiry and replaces the previous accept reference.
- `DELETE /api/v1/my-startup/team/invitations/<id>/?company_id=<uuid>` cancels
  the invitation.
- `GET` and `POST /api/v1/my-startup/team/invitations/<public-id>/accept/`
  preview and accept with the verified primary email or verified alias. The
  acceptance endpoint resolves the startup without a selected company.
  Successful acceptance returns the startup's `companyId`.

Deploy the approved migration before the runtime. The Compose
`startup-invite-worker` drains the committed outbox. It uses the existing
system email sender, suppression checks and Resend feedback. Verify the
transactional sender, approved Chat origin and untracked CTA in staging with
an authorized synthetic recipient. See [system email](system-email.md).
## Website research review, version 1

`MY_STARTUP_WEBSITE_RESEARCH_ENABLED` defaults to false and also requires
`MY_STARTUP_ONE_FIELD_START_ENABLED`. The Chat account profile advertises
`websiteResearchVersion: 1` when both are on. Keep onboarding v3 enabled for
the explicit basic-details confirmation. Its existing response stays closed.
The [shared example](../contracts/website-research-v1.json) shows the review
body, a save command and the resulting profile.

### Requests

The Chat client can request `researchVersion=1` with the selected
`companyId` on the autofill review read. For a summary, include `summary=1`.
Send `researchVersion: 1` with review commands and use the version fields from
that response. Keep `intakeVersion` on separate Add and confirmation commands.
These projections share one website lookup. After an explicit free discovery,
open `article-research/<topicBatchRunId>/?company_id=<uuid>` to resume the
same ideas in the reviewed workspace. A missing batch ID does not authorize
a paid search. A stale site or profile requires another review before checkout.
Saved private briefs remain available.

* Submit a one-field create with `firstProfile`, `createNew`, the ownership
  domain and an optional same-host HTTPS `publicUrl`. The path is case sensitive.
  Query and fragment are removed. Supply an Idempotency-Key per submission.
  Reusing it with a different request produces a conflict. Typing, preflight,
  profile reads and no-site creation never enqueue a read. Attaching a site
  or correcting an eligible exclusive startup advances the site revision.
  Use the existing company save with `companyId`, `name`, `domain`, `publicUrl`,
  `siteRevision` and `expectedProfileRevision`. A company with publishing,
  paid or other material history needs assistance. Never loop on confirmation.
* GET `vibe-marketing/autofill/?review=1&companyId=<uuid>` inside the
  authenticated My startup facade. This requires access to the specific
  startup. A read never starts work. Respect ETag, 304, `pollAfterMs` and
  Retry-After. On an unsupported 404/405 keep the old experience. Permission
  failure invalidates private state. Unknown values and network failures
  require a reload and must not be shown as completion.
  The response has two projections of the same profile fields. `savedValues`
  is the editable record. `approvedValues` contains the inputs available for
  new work. Held text is blank, mixed lists keep manual entries, and excluded
  businesses and their subdomains are filtered out. Dismissing a business
  also keeps it excluded after a website correction.
* Company save with `confirmProfile: true` confirms the basic name and
  sentence. A separate company save with `researchReview` commits selected
  changes under the startup lock. The review endpoint resolves suggestion
  IDs against the current lookup and rejects stale site, profile or review
  revisions with 409. Only that review is saved in this mode. Repeat the same
  operation ID on network retry. Omitted fields are preserved. An empty
  list in additions explicitly clears it. A remove array selects individual
  saved items. Dismiss rejects that suggestion, unsure defers it. Null
  additions are invalid. A previous address and affected fields appear in
  `previousSite` and `requiresConfirmation`. Use `reconfirmPrevious: true`
  only after an express decision to carry those fields to the current site.
  Editing a previously accepted list suggestion replaces its saved value.
  Repeating an unchanged approval preserves the revision and any idea request.
  Check `review === "saved"` and `acceptedProfileRevision === profileRevision`
  after reloading, including when the revision did not increase.
* POST `vibe-marketing/autofill/` with `draftOnly: true`, `draftMode: true`,
  `companyId`, `siteRevision`, `profileRevision`, an `operationId` and
  `researchAction` of refresh, retry or find_ideas. Use only allowed actions.
  On a successful write, reload the review. The web and mobile review share
  one durable intent. Leaving keeps it active. No cancellation command is
  advertised. A cancelled worker result is terminal.
  Both the review GET and successful action POST return `topicBatchRunId`
  as a string or null. `runId` still identifies the website read. Open the
  returned topic batch with the same company to view progress or results.
  Only a matching discovery for this organisation, current public URL and
  profile revision can be returned. Another press returns that same batch
  without starting a new search. A read can recover a saved dispatch by
  its original key and never starts work.
* A zero point website read still checks the balance floor and account waiver.
  A background refusal appears as blocked with balance_required or rate_limited
  and retryAt when available. Existing legacy 402 and 429 paths remain.
  No billing transaction is created by a website read. Only an explicit,
  eligible idea request can use a four-topic grant for an enrolled startup.
  This action requires an accepted revision, respects paused research, and
  cannot convert into paid work or order an article. For general discovery,
  at least one approved search phrase or competitor must be usable. Clearing
  both lists preserves the free offer. A custom topic supplies its own scope.
  Expired dispatch leases
  use the original key on explicit retry. Approved context and exclusions
  accompany discovery and article work. Only affirmed statements are eligible
  for first-party evidence.
  For managed startups, use `website_research.dispatch_snapshot(org, config)`
  before billing or dispatch. A mismatched site or missing current company
  raises `site_changed`. An unmanaged startup retains its existing contract.
  The first-article card and default brief use only matching readers. An
  explicit brief is validated as supplied, without upgrading its audience.

### Operations and rollback

Website review itself requires no migration or historical backfill.
For startups created with Add, the bounded review is stored with
`founder_first_profile.lookup`. Earlier website reviews use
`founder_first_profile.websiteResearch`. The private article brief has its
own schema requirement. Existing
workflow runs remain authoritative for history. The review tracks individual
website suggestions in mixed lists so a website correction can retain manual
entries while holding older suggestions for reconfirmation. A bounded post-commit wake
starts work, and the existing founder first-profile sweep picks up missing IDs
and expired leases. Attempts are keyed by lookup and retry number. Reconcile
ambiguous dispatch before retrying. A provisional blocked row with a pending
dispatch token stays active until a lookup resolves it or the read times out.
Do not replay customer work to test this.

1. Ship compatible Content Factory task consumers first, then its API with
   the authenticated `/api/runs/website-research` route. Verify
   `CONTENT_FACTORY_FIRST_PROFILE_RESEARCH_ENABLED` in the task runtime.
2. Ship the backend web and discovery scheduler with the new switch off.
   Check that the same deployment settings reach both processes. Validate
   the existing onboarding switches, free setup and rate caps independently
   from the free first article entitlement. Update Chat web and the two app
   clients before broad enablement.
3. Exercise the [integration tests](../content_factory/tests_website_research_integration.py)
   in an approved disposable database. Verify migration authorization first.
   In an isolated environment enable the switch, then verify a phone-only
   create, a web reopen, a corrected address, a stale completion, a partial
   result, a second account refusal, a quota denial and one explicit grant.
   Inspect dispatch and grant counts, plus a fresh read of both profile stores.
   Verify old clients and a disabled worker. Signed apps and device checks
   are separate gates.
4. To pause, disable the new switch on both backend processes. A read
   already delivered to a worker may finish. Existing v1 data stays in
   place, and legacy apply and automatic topic creation remain fenced.
   Re-enable with compatible workers to reconcile the same operation.
   Preserve the server fences until all v1 work is resolved.
