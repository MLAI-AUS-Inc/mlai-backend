# My startup account API

`/api/v1/my-startup/` exposes the reviewed marketing, company, connector, account and points operations to MLAI Chat account sessions. Existing JWT routes and Content Factory worker contracts remain unchanged.

The allowlist is `founder_tools/my_startup/registry.py`; its `urls.py` copies only those registered views. `community_chat/my_startup_urls.py` supplies explicit company-scoped facades before those aliases. The mixin preserves their permission and throttle behavior and adds authenticated Chat account requirements. Foreign explicit Authorization credentials cannot fall back to a Chat cookie. Cookie mutations retain the Chat session's exact-origin checks. Never add administrative or worker/service-key endpoints to the allowlist.

Company identity is explicit in frontend queries. The existing business views still enforce ownership. Conflicting query scope is rejected. Responses and handoff material use private/no-store and no-referrer policies.

## Shared startup teams

A shared startup keeps its company UUID and organization. Every active teammate can edit the startup, publish work, approve join requests, manage invites, remove a teammate and leave. The creator receives the first membership. Provider consent, personal purchases and billing opt-in belong to the person who gives consent.

Shared companies and team responses include `accessPolicy: "shared"`. Team responses include each active teammate and an `isYou` marker. Invite redemption returns `companyId`. Obsolete per-member rights updates return HTTP 409. Deleting a shared company requires `confirmCloseForEveryone: true` and closes access for everyone while retaining the tenant and its history.

New saved startups are always enrolled in shared access. Inspect an existing startup with `manage.py migrate_startup_membership --company <uuid>`. An authorized `--apply` cutover admits confirmed teammates, preserves company and member UUIDs, and revokes outstanding legacy invites. Pending requests still require approval. Frozen or ambiguous cases require review.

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

No database migration or historical backfill. The startup's configuration keeps
one bounded review under `founder_first_profile.websiteResearch`. Existing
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
