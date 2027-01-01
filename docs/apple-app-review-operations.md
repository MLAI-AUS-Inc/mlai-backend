# MLAI Chat App Store operating decisions

## Build 166 handoff, 16 December 2026

The owner submitted iOS 1.0.0 (166) and all three consumables together.
App Store Connect showed Waiting for Review and manual release. Distribution
is Australia only. The Paid Apps Agreement, bank and tax entries were active.
Keep the submitted version in place. Recheck the live status before release.

- The reviewer signed in on iPhone, accepted the community rules and reached
  Home and the shop. App Review has the dedicated credentials. Use a different
  test identity for deletion and transaction tests. The reviewer had all 100
  sandbox points available at the last check.
- An initial shop load failed. A later visit displayed all three prices,
  matching the US price schedule. The test storefront was unconfirmed.
  Rehearse an Australian cold launch, interruption, redelivery and refunds
  on a separate sandbox device. The price recovery change requires a newer
  iOS build. On the backend, a catalogue GET alone must leave a new account
  without a points wallet. Preserve the existing financial review of any
  wallet already on file.
- Production accepted deletion requests with the committee contact and
  30-day timeframe. The deletion, inbox and completion notice jobs were off.
  No request was pending at the check. Use the manual handoff below and
  [account privacy runbook](community-chat-account-privacy.md) for each
  case. Confirm external cleanup and delivery before closing the case.
- Check the [personal Dot contract](mlai-mcp-native-dot.md#personal-requests-from-another-conversation)
  on each deployed service. The owner-only filter should be tested with two
  member identities. A personal request must exclude the other signer's text.

The September and October observations below are historical. The owner
authorised Apple IAP, reviewer access and the following contact details on
21 September 2026.

## Contact and deletion commitment

- App Review contact: Sam Donegan, `hi@mlai.au`, `+61401099433`.
- Account deletion owner: MLAI committee, reachable at `hi@mlai.au`.
- Completion commitment: within 30 calendar days of the confirmed request.
- The deadline starts at the original `AccountDeletionRequest.requested_at`.
  Retries, reassignment and partial cleanup must not reset it.
- The committee should acknowledge the receipt within two business days,
  triage outstanding requests daily and escalate anything still incomplete
  after 21 calendar days. These are operating targets, not claims of automated
  notifications already being sent.
- Preserve the request as pending/needs attention while any applicable cleanup
  fails. Never mark a request completed just because authentication was revoked.
- Completion confirmation must accurately describe any legally retained records
  and their limited use. Retention exceptions require a documented basis; they
  must not be invented by the cleanup code.

Original configuration example from September

```dotenv
COMMUNITY_CHAT_DELETION_TIMEFRAME=within 30 days
COMMUNITY_CHAT_DELETION_CONTACT=MLAI committee: hi@mlai.au
```

In September the deletion endpoint was unconfigured. Recording a request
is only the first step of erasure. The additive task-tracking migration
proposal is in [apple-iap-and-deletion-migrations.md](apple-iap-and-deletion-migrations.md).
It does not itself erase anything. Verification must cover credentials, profile
and onboarding answers, messages/media, bridge identity and copies under MLAI's
control, dependent application records, and eventual backup expiry. Do not erase
other members' or organisations' data to work around protected foreign keys.

## Dedicated reviewer account

A production account named App Review MLAI was created on 21 September 2026:

- Login identifier: `app-review@mlai.au`.
- No staff/superuser privileges, Slack connection, or pre-existing private chats.
- Password generated randomly, stored outside the repository in an owner-only
  operator file. Never copy it into this document, PRs, logs or fixtures.
- Normal onboarding remains required; no age, legal, marketing or AI consent
  has been manufactured on the reviewer's behalf.
- Native password sign-in was introduced through the ordinary account endpoint.
  It must produce the same installation-bound account session and onboarding
  contract as email-code sign-in. Do not use a fixed OTP or reviewer bypass.
- A read-only runtime inspection on 3 October 2026 confirmed that production
  password authentication and its repository release variable are enabled.
  The release workflow reads the repository variable
  `COMMUNITY_CHAT_PASSWORD_AUTH_ENABLED` (default `false`) so a deliberate
  activation survives subsequent deployments. This enables the ordinary
  rate-limited password endpoint for all eligible accounts, not reviewer-only
  access. Email-code and device authentication remain available.

A read-only account inspection on 3 October 2026 found incomplete community
onboarding, no recorded adult confirmation, and no owned Valley startup for
this account. Its existence and usable password do not establish reviewer
access; complete normal onboarding and test the actual review flow first.

For every new submission, verify the dedicated credentials on a physical
iPhone and keep Apple's sign-in, purchase and deletion notes current.

## Apple purchases

The app remains free. Proposed consumable packs match the existing price/quantity
schedule: 10 digital points for AUD 19.99, 20 for AUD 36.99, and 50 for AUD 63.99.
Use StoreKit's localized product price in the UI. Purchased points do not
expire. The September review below describes the original digital-only scope.
The [shared wallet](roo-chat-only-points.md#mobile-roo-points-wallet) now
allows every funding source. Check store payment rules for physical goods and
services before release. The previous review did not cover that change.

The September inspection showed the agreement as `New`. See the build 166
handoff above for the later activation and submission.

## Approved implementation and validation (22 September 2026)

Sam approved `apple-iap-and-deletion-migrations.md` on 21 September. The exact
`roo.0041_apple_iap_digital_credits` and `community_chat.0013_account_deletion_tasks`
migrations now exist. Production inspection on 22 September showed no previously
pending migrations; these new migrations have not yet been deployed.

The backend now verifies Apple JWS using Apple's official server library, binds
transactions to the signed-in account, grants digital-only credit idempotently,
and processes ordered refund/reversal notifications. Content Factory and coding
spend digital credits first. Service failures restore the original digital,
purchased and earned allocation. Refunded consumed credit produces nonmonetary
digital debt, never a debit to physical-reward points. Generic identity merges
refuse accounts with Apple purchase lineage until purchase-aware reconciliation.

API contract:

- `GET /api/v1/community-chat/apple-iap/`: account token, catalogue IDs, balance
  and sales availability; normal approved Chat account session required.
- `POST /api/v1/community-chat/apple-iap/transactions/`: only `signed_transaction`
  JWS accepted. Credit/refund commits before ACK; ACK includes the exact product
  and transaction IDs. Session authority is rechecked after signature I/O.
- `POST /api/v1/community-chat/apple-iap/notifications/production/` and
  `/sandbox/`: independently verified Apple server notifications. No bearer
  credential replaces Apple's signature. Configure these URLs in App Store
  Connect before enabling purchases.
- `APPLE_IAP_ENABLED` defaults false and controls new sales. Previously purchased
  transactions continue to reconcile while sales are disabled.
- `APPLE_IAP_SANDBOX_ACCOUNT_TOKENS` is a comma-separated allowlist of synthetic
  account UUIDs. Those accounts accept only Sandbox receipts; ordinary accounts
  accept only Production. Sandbox lifetime grants are capped at 100 digital
  points per account. Refunds do not reset the test grant allowance.

Deletion requests now create one durable task per required storage boundary.
Task leases survive interruption, reject stale completion, preserve partial
failures, and keep the original 30-day deadline. The queue is read-only in admin.
This is tracking infrastructure: relay/media, external copies, shared account
cleanup and backup verification executors still need completion. Do not enable
production deletion or represent this as a complete erasure workflow yet.

Validation so far: 92 SQLite tests (two PostgreSQL-only skips), 64 PostgreSQL
purchase/coding/password tests including simultaneous delivery, 74 PostgreSQL
privacy/deletion-queue/content/refund tests, six signature-verifier unit tests,
and model drift checks passed. Further migration preservation checks and CI are
recorded in the pull request. These are synthetic tests, not Apple Sandbox or
physical-iPhone validation.
