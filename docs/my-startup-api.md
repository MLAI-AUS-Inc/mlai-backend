# My startup account API

`/api/v1/my-startup/` exposes the reviewed marketing, company, connector, account and points operations to MLAI Chat account sessions. Existing JWT routes and Content Factory worker contracts remain unchanged.

The allowlist is `founder_tools/my_startup/registry.py`; its `urls.py` copies only those registered views. `community_chat/my_startup_urls.py` supplies explicit company-scoped facades before those aliases. The mixin preserves their permission and throttle behavior and adds authenticated Chat account requirements. Foreign explicit Authorization credentials cannot fall back to a Chat cookie. Cookie mutations retain the Chat session's exact-origin checks. Never add administrative or worker/service-key endpoints to the allowlist.

Company identity is explicit in frontend queries. The existing business views still enforce ownership. Conflicting query scope is rejected. Responses and handoff material use private/no-store and no-referrer policies.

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
