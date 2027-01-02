# Vibe Security phased purchases (disabled until coordinated release)

`CYBERTEST_PHASED_SCANS_ENABLED=false` is the default. Enabling it alone does not
enable billing: existing billing, live-billing and staging restrictions still
apply. Deploy the reviewed scan service, checkout UI and approved Roo migration
0047 together before enabling. Do not enable against an older scan service.

The staging Compose service explicitly forwards `CYBERTEST_PHASED_SCANS_ENABLED`
with a `false` default. Keep it false while releasing compatible services; merely
adding the variable to the host env file does not affect an existing container.
Before activation, run `python scripts/check_cybertest_staging_profile.py
--enabled --same-origin --phased` against the candidate. This checks Compose
forwarding and the actual Django profile without a database connection or model call.

## Purchase contract

The authenticated Cybertest service supplies `binding.purchase`, version 1,
containing `phase`, `tier`, `parentCheckoutId`, `planId`, immutable `commitSha`,
`sourceManifestSha256`, and bounded check IDs/kinds/required flags. The backend
normalizes this into the consent digest. The backend calculates and saves the
payable price separately from the versioned purchase contract. Browser amounts
cannot override it. The legacy checkout without a phase still uses its configured
flat price.

| Purchase | Standard charge | With an active monthly-update benefit |
| --- | ---: | ---: |
| Basic | 20 per block | 10 per block |
| Standard upgrade | 48 | 24 |
| Large upgrade | 200 | 100 |

An upgrade requires a delivered, settled basic purchase by the same payer for
the same company, workspace, repository, selected scope and immutable source.
A Basic block is 64 source batches, with a charge for each started block. The
backend checks the requesting payer's [monthly-update benefit](monthly-startup-benefits.md)
when creating a quote. It saves `standard_points` and
`monthly_update_discount_applied` in `pricing_snapshot` for new paid phased
quotes. Checkout and settlement use the receipt's saved `points`. The receipt's
`total_points` for an upgrade includes the Basic receipt's saved price plus the
upgrade charge. The receipt's top-level `due_points` is the amount due for that
checkout. The purchase contract's version 1 price fields remain part of the
canonical binding and cannot be used to display the payable price. Basic
execution plans may be up to 1.5 MB.

With `CYBERTEST_MEMBER_READ_ENABLED=true`, a new company quote is refused with
403 `OWNER_REQUIRED` when its payer does not own the startup. A teammate only
reads; see [who may open a startup's checks](cybertest-production.md#who-may-open-a-startups-checks).

Checks of a repository in `CYBERTEST_FREE_REPOSITORY_IDS` (GitHub repository
IDs; by default MLAI's mlai-au, mlai-backend, mlai-chat, content-factory and
valley-backend) are free for company workspaces. The sponsored quote records
the standard price and sets `pricing_snapshot.sponsored`,
the receipt reports `sponsored: true` and `due_points: 0`, no balance is
required, and charge, refund and settlement write no ledger rows. The scan
service has already checked the payer's GitHub access to the repository.

An [MLAI Arcade](mlai-arcade.md) free security scan covers one live Basic
quote of up to 200 Roo points after any monthly-update discount. Personal and
company workspaces qualify. Existing repository sponsorship takes priority.
Upgrades, test checkouts, legacy flat fees and quotes above 200 leave the
prize available.

The quote sets `pricing_snapshot.arcade_prize` to `security_scan`, reports
`sponsored: true` and shows zero `due_points`. The payer still confirms the
original `points` and scope. Only charging an authorized checkout uses a
prize. If another checkout uses it first, confirmation or charge returns
409 `ARCADE_PRIZE_UNAVAILABLE`. Recovery retires the stale offer so the payer
can review a new quote. As with other sponsored purchases, the settlement
retains the delivered value for upgrade eligibility and the wallet stays
unchanged.

Pre-dispatch refunds and failed delivery without a saved report return the
prize once. A saved partial report keeps its original purchase for continuation.

There can be one active or delivered upgrade per basic purchase. A fully
refunded failed upgrade may be explicitly purchased again. There is no second
48-to-124 upgrade step. Expired unpaid offers can be replaced.

## Settlement API

`POST /api/v1/points/cybertest/quotes/{checkout_id}/settle-delivery/`
requires the existing server-only `X-Cybertest-Key`. Browser authentication is
insufficient. Body: `{audit_id, evidence, costs}`. Evidence contains the audit
and plan IDs, check observations, and a durably saved report SHA256. Only the
scan service may assert persistence, after history has acknowledged the save.
The backend validates membership, uniqueness, execution states and identity.
It cannot independently inspect the history service; this is a trusted service
boundary, not a browser-provided completion checkbox.

All required substantive checks plus a saved report meet minimum delivery.
Finding count is irrelevant. Optional omissions produce partial coverage and
do not force refunds, except for a missing double-check (below). Below-minimum
basic delivery retains only verified model usage using the receipt's conversion
snapshot, capped at the basic price paid.

Usage is verified in two cases. With `status: "complete"`, every call has a
price and `modelCostUsd` is retained. With `status: "incomplete"`,
`pendingCalls: 0` and a positive `unpricedCalls`, some calls were cut off and
will never get a price. `knownModelCostUsd` is retained, MLAI carries the other
calls, and the settlement records `unpriced_calls`. A call that is still
running, or `storageFailed`, leaves paid basic settlement pending.

With `CYBERTEST_CHARGE_NEEDS_DOUBLE_CHECK_ENABLED=true`, a paid basic check
whose plan has an `evidence_review` that did not finish retains its model usage
only, even though the minimum is met. Its settlement has the basis
`double_check_not_delivered`, the receipt's `failure_code` is
`DOUBLE_CHECK_NOT_DELIVERED`, and it can't be upgraded. Sponsored checks and
upgrades keep the minimum-delivery rule. The default is off. Turn it on after
the scan service that retries the double-check is live. A settled receipt is
always replayed under the rule it was settled with, so the switch can go either
way at any time.

With sponsored basic delivery below the minimum, the receipt settles with zero
points charged or refunded even if provider usage is unavailable. Below-minimum
upgrades refund the full saved upgrade charge even if usage is unknown; the
parent receipt is untouched. Replaying identical settlement is safe;
contradictory evidence is rejected. Disabling new billing does not disable
compensation.

## A payment that stays open

A paused basic check keeps its payment open for up to seven days, so that the
founder can carry on without paying twice. The scan service settles it when the
check finishes, when the founder stops it, or after those seven days. While a
payment is open, `BASIC_PURCHASE_PENDING` blocks another check of that project.

The discovery scheduler looks for live phased payments that are still open
after eight days (`security_open_payments`). It logs
`cybertest_payment_open` and posts the receipt ID and its points to
`CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID`, once a week for each payment until it
closes. The scan service's log has the reason it could not settle. The alert
changes no receipt and no points.

## A check that carries on after its founder has left

A check of a big project takes hours, because the AI has a daily limit. The scan
service reads the project with the founder's own sign-in, and that lasts one
hour. Without more, a big check waits until they come back.

With `CYBERTEST_CARRY_ON_ALONE_ENABLED=true`, a founder can let their check
finish without them. Three things have to agree:

1. The scan service asks for it: the quote's `basic-source-v3` plan has
   `continuesAlone: true`.
2. The offer says it: the quote saves `continues_alone: true` in
   `pricing_snapshot`, and Chat shows the founder what it means before they pay.
3. The founder confirms it: Chat sends `continues_alone: true` with the
   confirmation. A page that does not know the term leaves it out. The receipt
   then says `false`, and the check waits for its founder.

Only then can the scan service post `{"audit_id": ...}` to
`/api/v1/points/cybertest/quotes/{checkout_id}/carry-on/` with
`X-Cybertest-Key`. It names no person and no project. Both come from the
receipt. The answer has:

- `identity`: the payer, startup and workspace, as at sign-in.
- `github`: the payer's GitHub account and this one project, in the shape of
  `connection` at sign-in. The project has the name it has on GitHub today.
- `token` and `expires_at`: a read-only GitHub token for this one project. It
  ends within an hour. A longer check asks again.

Every request checks again that the receipt is open, that the payer still has
Chat access and still owns the startup and its workspace, that MLAI's GitHub app
still reaches the project, and that the payer's GitHub account may still read it.
The receipt and the payer are checked a second time after GitHub has answered.

| Status | Code | What the scan service does |
| --- | --- | --- |
| 503 | `CARRY_ON_UNAVAILABLE` | Wait for the founder. The switch is off. |
| 409 | `CHECK_CLOSED` | Wait for the founder. They did not confirm it, the receipt is settled, or the seven days are over. |
| 403 | any | Wait for the founder. They, MLAI's app or the startup lost a right. |
| 503 | `GITHUB_UNAVAILABLE` | Try again later. |
| 429 | none | Try again later. One receipt gets 20 requests an hour. |

Access ends when the receipt is settled, and at the latest seven days after the
quote's `expires_at`. A free check settles when it pauses, so its receipt cannot
show when the report is ready or the founder stopped it. The scan service
therefore always posts `{"audit_id": ...}` to `.../carry-on/end/` when a check
ends or is stopped. That turns the term on the receipt to `false`, works with the
switch off as well, and can be sent again. A founder can also end the access by
removing MLAI's app from the project on GitHub. Each loan logs
`cybertest_project_lent` with the receipt ID.

When the answer above is "wait for the founder", the scan service posts
`{"audit_id": ..., "needs_founder": true}` to the same address. Chat told the
founder that they can leave, so they then get one private message that the check
needs them. It uses the outbox and the switch of the "report is ready" message
(`CYBERTEST_COMPLETION_NOTICES_ENABLED`), and is dropped if the check has ended
by the time it is sent. Like that message, it does not reach personal reviews.

A check can also end before it is finished, for example after the seven days or
when its AI budget is used up. The scan service then posts
`{"audit_id": ..., "ended_early": true}`, and the founder gets one message that
says so, unless the receipt shows a full report. So a founder who was told that
they can leave hears exactly once how it went, unless they stop the check.

The default is off. Turn it on when both Chat and the scan service know the term.
Turning it off stops every further loan at once.

## Recovering a purchase

The service-only quote request can include `execution_plan`, bounded metadata
containing the exact commit, source digest, check manifest, source ranges and
resource limits. It must match `binding.purchase` and the selected scope. It is
stored inside the phase snapshot; source text, credentials and arbitrary extra
fields are rejected. The public checkout response does not expose this plan.

`POST /api/v1/points/cybertest/quotes/recover/` takes `{binding, token}` under
the existing server-only `X-Cybertest-Key`. Here `binding` is the current MLAI
payer/company/GitHub/workspace/repository/scope selection without a purchase.
It returns `{receipt: null}` or the matching pending basic receipt plus its
stored execution plan. Recovery never grants consent, debits points or starts
work. Unconfirmed links rotate to the supplied token; authorized receipts keep
their original consent and expiration. Charged/started receipts remain
recoverable after the quote's original expiration until settlement.

Creating a new planned basic quote locks its payer before checking the same
pending selection, so different web instances cannot each create an active
purchase. A losing request receives `BASIC_PURCHASE_PENDING` and performs the
recovery operation instead of retrying quote creation. Expired, uncharged
quotes and settled receipts do not block a new explicit purchase. This locking
path has passed disposable-local PostgreSQL concurrency acceptance. Hosted
staging acceptance remains required before feature activation.

The scan service must recheck current company and GitHub access, use the
recovered plan rather than a new preflight, and fetch its immutable commit
before execution. A completed purchase remains in history; this endpoint does
not restart it. Startup must leave the feature disabled when durable recovery
is not available.

For an upgrade, pass `{binding, token, parent_checkout_id}` to the same service
endpoint. It recovers only the matching payer/selection and parent receipt.
Charged, running and successfully delivered upgrades remain recoverable; this
does not dispatch them again. Fully refunded attempts and expired unpaid offers
are not recovered, permitting a new explicit purchase. `UPGRADE_EXISTS` during
quote creation is handled by recovery, not another quote-creation attempt.

Upgrade `execution_plan.algorithm` is `incremental-upgrade-v1`. It contains a
bounded list of additional runtime targets, local dependency pairs and the
available schema-policy set, plus explicit resource/price snapshots. It stores
paths and metadata, not source text. Its parent audit ID, base evidence digest
and base report digest must match the delivered parent receipt. The worker
independently rebuilds the plan from the pinned source before paid execution.
The model allowance is an admission estimate, not a promise of actual usage.

Ledger changes and receipt settlement are atomic. When a basic charge must be
partially retained, the shared ledger reverses the original whole charge and
retains verified usage in the same transaction. Failure rolls back both.

## Local evidence and remaining release checks

The authorized 387-migration inventory is pinned in
`cybertest-two-phase-test-migrations.json`. `scripts/test_cybertest_phases.py`
clears inherited settings, blocks dotenv and external network, verifies the
inventory hash and uses a new in-memory SQLite database. `--service-only` runs
the HTTP authentication tests without constructing a database.

Latest completed basic/recovery/upgrade/settlement database suite: 82 tests passed.
Upgrade plan/contract pure checks: 17 tests passed; service endpoint checks:
5 tests passed. The separate PostgreSQL concurrency suite passed 4 tests:
competing basic and upgrade quotes, duplicate charge/dispatch, and concurrent
full upgrade refunds. This used the exact approved 387 migrations in a fresh
local disposable database; its container/network were removed afterward.
SQLite alone is not proof of row-lock behavior. Hosted staging acceptance is
still outstanding.
After separate explicit approval on2026-11-12, only Roo0047 was applied to the
existing `staging_account_api` database on DO mlai-chat-staging. The exact pending
plan and file hash were verified; three columns and both constraints passed
database introspection afterward. Backend health remained ok. The migration file
was added to the running container for this operation; the next candidate image
must contain it. This is schema preparation, not two-phase application acceptance.
No production migration, real customer points or paid-model call was involved.

The staging private configuration reader also validates and preserves the optional
`CYBERTEST_PHASED_SCANS_ENABLED` flag across deployment and restart. Only literal
`true`/`false` values are accepted; enabling requires the complete enabled
test-billing service configuration. Omission preserves legacy behavior. The
installed `config.py` and its pinned helper hash must be updated together with
the reviewed Compose mapping before enabling phases. Do not bypass the existing
startup/network policy checks. Deployment/restart/isolation regressions:39 passed
locally, with no database or live Docker operations.

The public checkout response now includes `purchase_scope`: phase, total/due
points, pinned commit, grouped required/optional checks, declared runtime target
names and additional source-check file paths. It excludes private execution
limits, model settings, pricing rates and repository source. The full execution
plan remains on the authenticated service-only interface.

`scripts/test_cybertest_phase_postgres.py` verifies the same authorized inventory
before creating its test database. It requires a fresh local PostgreSQL instance
at loopback port55473 with the exact synthetic seed/user names, no public tables
and no previous test database. It blocks dotenv and inherited credentials and
external Python networking. The concurrency tests cover competing basic/upgrade
quotes, duplicated charge/dispatch and simultaneous upgrade refunds using local
synthetic shared-ledger rows. A successful SQLite run must not be reported as
evidence for these PostgreSQL locks. The disposable container/network must be
removed after the run; do not point this runner at an existing shared service.

## Native Security history

`GET /api/v1/my-startup/cybertest/results/?company_id=<uuid>` returns the
50 latest check receipts for the signed-in payer and active company workspace.
`GET /api/v1/my-startup/cybertest/results/<audit_uuid>/?company_id=<uuid>`
returns the exact receipt in the same scope, or 404. These private account
reads verify approved community membership and company ownership and never
create workspace bindings. The response includes repository, phase, receipt
status, charge/refund amounts in micro-Roo, and verified delivery counts when
available. The full report remains in the signed-in browser workspace.
Receipts without a matching MLAI payer, company and workspace do not appear
in native history.

## Founder report delivery

New Basic plans use `basic-source-v2` and store one `backendAnswer` of
`yes`, `no` or `unsure`. Version 1 plans retain their original schema.
`basic-source-v3` is accepted too. It stands for newer rules on which files are
read and how they are split, and it adds `continuesAlone`, `true` or `false`
([a check that carries on after its founder has left](#a-check-that-carries-on-after-its-founder-has-left)).
A plan name that the backend does not know is refused, so accept a new name here
before the scan service sends it.
Basic recovery accepts an optional `backend_answer`. A changed answer cancels
only an unaccepted quote. An approved check that has not started returns 409
`BACKEND_ANSWER_LOCKED` and keeps its original scope. A started check is
returned with its original answer and scope, so its founder can reach it, also
while it is paused.

A full, persisted report queues one private MLAI Chat message for the original
payer when `CYBERTEST_COMPLETION_NOTICES_ENABLED=true` on the web service and
discovery scheduler. Use the existing verified Chat notifier configuration.
The default is off. Test receipts can send only through the separate staging notifier in
`chat-staging`. This path requires test billing, an allowlisted company,
`CYBERTEST_STAGING_COMPLETION_NOTICES_ENABLED` and a separately configured
staging sender.

After a free continuation, the authenticated scanner can post cumulative
evidence to `/api/v1/points/cybertest/quotes/{checkout_id}/notify-complete/`
with `X-Cybertest-Key`. The body contains `audit_id` (the original audit) and
`evidence` (as for settlement with that root audit's ID). History must have
acknowledged the saved report. Every planned check, including evidence review
when present, must be completed. The callback returns `queued` or `disabled`
in its `status` field. Retrying it is safe. Charges and refunds continue to
use only their existing settlement endpoint.

The minute scheduler retries private messages for up to two days. The report
link checks company, workspace and account access when opened. The sender
rechecks recipient membership and verified devices immediately before delivery.
A direct message holds eight devices, so a member with more receives it on the
eight used most recently. The message contains only a fixed completion sentence
and the report link.

## Personal Basic reviews

Members enter from the Chat Security app at `/security`. The authenticated
`personal/authorize/` endpoint under `/api/v1/my-startup/cybertest/` derives a
private workspace from the member's permanent community profile ID. Exchange
and inspection use the service-authenticated `entry/personal/` routes. Each
inspection checks the member's session, device and community access.

The points service binds a personal quote to that member and their workspace.
A Basic execution plan is required. The member previews and authorizes the
price in Chat before starting. Personal reviews use the member's points unless
an Arcade prize covers the quote. Roll out the matching scan service and Chat
entry together.

## Native app access to Basic reviews

An authenticated desktop, iOS or Android installation can request a credential for the embedded Security workspace. POST `/api/v1/my-startup/cybertest/native-session/` with the native Chat account bearer and JSON `{"company_id": "<startup UUID>"}`, or `{"company_id": null}` for personal Security. The response contains an opaque `token` and integer `expires_in` in seconds. It carries the current account, native device, and workspace. Its lifetime is at most 15 minutes and is bounded by the original access credential.

Keep the token out of URLs, page storage, logs, and JavaScript. Install it as an HttpOnly, Secure cookie named `mlai_security_access` scoped to the account API host and path `/api/v1/my-startup/cybertest/`. Include the device's `X-MLAI-Public-Key` on requests from the hosted `https://chat.mlai.au` workspace. The general Chat bearer and refresh credential stay in native storage.

Only company entry, the matching personal or company authorization, and Basic checkout preview/confirmation accept this cookie. Checkout capture still requires its original handoff. The stored receipt must match the delegated user, company or personal workspace, workspace ID, Basic phase, and Basic tier. Reopening or refreshing delegated access can only succeed with an active native account session. Sign-out, account switches and app disposal should clear the delegated cookie and embedded review data.

For a delegated company session, `POST /api/v1/my-startup/cybertest/authorize/`
can also return `roo_portrait_url` alongside `callback_url`. This signed animated
WebP shows the signed-in member's saved Roo outfit, including a saved return to
the default outfit. Use the usual Roo artwork when the member has never saved
an outfit or the portrait is unavailable. Personal sessions and regular
browser authorization omit this field. The portrait stays out of the scanner
callback and grant. The delegated session cannot access the wardrobe API.

Run the database-free auth and consent regression suite with `python scripts/test_without_database.py roo.test_cybertest_native_session roo.tests_cybertest_entry_views`.
