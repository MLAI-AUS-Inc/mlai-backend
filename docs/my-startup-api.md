# My startup account API

`/api/v1/my-startup/` exposes the reviewed marketing, company, connector, account and points operations to MLAI Chat account sessions. Existing JWT routes and Content Factory worker contracts remain unchanged.

The allowlist is `founder_tools/my_startup/registry.py`; its `urls.py` copies only those registered views. `community_chat/my_startup_urls.py` supplies explicit company-scoped facades before those aliases. The mixin preserves their permission and throttle behavior and adds authenticated Chat account requirements. Foreign explicit Authorization credentials cannot fall back to a Chat cookie. Cookie mutations retain the Chat session's exact-origin checks. Never add administrative or worker/service-key endpoints to the allowlist.

Company identity is explicit in frontend queries. The existing business views still enforce ownership. Private preview resources additionally encode the company in `/api/v1/my-startup/companies/<uuid>/vibe-marketing/runs/<run-id>/live-preview/…`, so iframe subresources keep their company scope without custom headers. Conflicting query scope is rejected. Responses and handoff material use private/no-store and no-referrer policies.

Article review clients can obtain a 15-minute, run- and company-bound read-only
grant at the existing preview-lease endpoint. Its URL stays under the registered
`/api/v1/vibe-marketing/article-preview/` route and includes `cfInspector=1`.
For server-rendered article documents the grant preserves the rendered article,
styles, media, structured data and comment inspector while removing the site's
hydration and analytics scripts. When React streams an article behind a loading
placeholder, the grant places completed HTML fragments into their page slots
before removing those scripts. Reopening the review displays the saved copy.
This prevents client routing at the capability
path and storage errors in the opaque-origin sandbox. The sandbox continues to
allow scripts without granting same-origin access. Text updates and approval
still require the separate authenticated owner operations.

Both that grant and the cookie-authenticated `live-preview/proxy/` route, which
the phone app loads, also show a server-rendered React Router or Remix page as
it arrived, without its scripts, whether or not it is an article. Their client
router reads the browser address, finds the proxy path instead of a route of
the site, and replaces the page with the site's own error screen. Every other
page keeps its scripts on that route.

## Shared startup teams

A shared startup keeps its company UUID and organization. Every active teammate can edit the startup, publish work, approve join requests, manage invites, remove a teammate and leave. The creator receives the first membership. Provider consent, personal purchases and billing opt-in belong to the person who gives consent.

Shared companies and team responses include `accessPolicy: "shared"`. Team responses include each active teammate and an `isYou` marker. Invite redemption returns `companyId`. Obsolete per-member rights updates return HTTP 409. Deleting a shared company requires `confirmCloseForEveryone: true` and closes access for everyone while retaining the tenant and its history.

Apply the reviewed migration before deploying the new code. Enable `MY_STARTUP_SHARED_ACCESS_ENABLED` to enroll new saved startups. Inspect an existing startup with `manage.py migrate_startup_membership --company <uuid>`. An authorized `--apply` cutover admits confirmed teammates, preserves company and member UUIDs, and revokes outstanding legacy invites. Pending requests still require approval. Frozen or ambiguous cases require review. After adoption, the shared policy and revocations remain effective when new enrollment is paused.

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
| `PUT /vibe-marketing/github/repository/` | Verify GitHub access before taking write locks, then recheck membership and the saved selection before committing. If the selection changes during verification, return `website_connection_changed` and let the caller reload. Re-saving the current repository preserves its setup. |
| `GET/POST /vibe-marketing/website-connection`, `POST /vibe-marketing/website-connection/{pause\|disconnect\|reconnect\|reset\|cleanup}` | Require the owned selected company. Lifecycle mutations require the reviewed website connection tuple and delegate to the canonical handler, including generation changes, durable cancellation, repository projection invalidation and separately approved cleanup. Reset retains company/editorial data and history; cleanup never receives approval from reset. Both trailing-slash forms are accepted. |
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

Run `python scripts/test_my_startup.py` with Python 3.11 and the backend dependencies. It suppresses dotenv loading, uses controlled test settings and fails any attempted database connection. This contract suite checks credential isolation, origins, path allowlisting, preview scoping, link rewriting, handoff identity, ownership calls and purchase/connector adapters.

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

## Website cleanup status

The current website operation includes a disconnect only while the website is
disconnected. If a connected website has outstanding cleanup from an older
disconnect, its current preparation can present its own next action.

When an unapproved staff-recovered preview has a verified older source, the
connecting founder can refresh it on the latest observed source. The
`websiteJourney.operation.receipt.refresh_setup` object binds the parent
operation and attempt, saved run, preview revision and latest source. Echo it
with the ordinary company and connection scope in a `POST` to
`website-connection/prepare`. The backend rechecks ownership and the exact
current GitHub source, retires the old execution through cancellation, and
queues a fresh scan. One replacement is allowed for the accepted attempt and
source while all previous setup dispatches remain counted.

The company-scoped `websiteJourney` response includes optional `historicalCleanup`
entries alongside the current operation. Each bounded entry contains `id`,
`action`, `state`, `generation`, and `needsAttention`. It exposes no provider
responses or retry/publication authority. The current operation is excluded;
an older cleanup never replaces current preparation progress.

Cleanup receipts retain closed per-step failures in `cleanup_step_failures`,
including a canonical code, safe HTTP status when available, and retryability.
Permanent repository-access failures wait for prerequisite repair while original
refunds and service preview cleanup can continue. A newer connection supersedes
old repository-removal work with an explicit retained outcome; it does not lend
new consent to that old work. Original cleanup deadlines remain in force.

When setup approval's response is lost, preparation can reconcile the same
approved setup run's existing pull request. Its saved company, connection,
generation, immutable repository, branch and root must still match. The parent
clears the resolved active error and records a bounded `resolved_setup_approval`
reference, retaining failure counters and the original retry window. Existing
review, check and merge policy still decides the next action; reconciliation
does not send another approval or create another setup run.

An active current preparation may also include `receipt.preview_build` with
`runId`, `phase`, a safe build-check URL and the last confirmed progress time.
Phases distinguish a runner wait, building, a pending callback and a terminal
build failure. This optional projection reads only the original child's
observation endpoint; it cannot start or recover a preview. Reads are cached
and bounded, and an older worker's 404 leaves the ordinary preparation status
intact. The frontend links to the owned setup run and keeps provider links in
staff details. A successful build observation never establishes readiness.

### Email invitations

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
