# Member platform authority and reconciliation

This is the maintained backend source contract for the public joining flow and
member application. It describes existing permission boundaries and the new
reconciliation entrypoints; it does not assert that a deployment is enabled.
No schema or migration is introduced by these workers.

## Identity and field authority

| Data | Authority and write boundary | Projection rules |
| --- | --- | --- |
| Account ID, canonical email, active state, credential version | `core.User`, verified account/authentication flows | A CRM contact, email match or organisation domain does not create account or company authority. Account bans invalidate credentials independently of CRM. |
| Alternate account emails | Core email-alias verification/repair flows | CRM corrected-address aliases are a different import/delivery mechanism; they cannot transfer an account or company. |
| Membership decision, private submitted name, city, interests | `CommunityMemberProfile`, account-private onboarding and permissioned committee review | Only approved names are copied to the canonical user by onboarding/review. Public metadata must not expose private answers or review reasons. |
| Legal and marketing choices | Append-only `CommunityMemberConsent`, current profile choice and policy version | Joining, terms acceptance and marketing permission are separate. Missing marketing permission never implies yes. |
| CRM contact fields | `crm.Contact`, reviewed contact administration/imports | Community projection fills blank first name, surname and city, and links an unowned matching contact. Existing nonblank fields and a different account link are preserved. |
| CRM marketing permission | Current approved/verified/active community opt-in plus latest affirmative evidence; CRM suppression remains independently authoritative | Projection preserves evidence timestamp/version. CRM withdrawals, unsubscribes, bounces, complaints, bans and mismatched account links are never resurrected. A CRM contact is not a community admission record. |
| Founder profile and startup ownership | `VibeRaisingProfile.user`, `VibeRaisingCompany.profile`, existing owner-scoped Founder Tools services | A community membership or matching company domain is not authority over a startup. Keep existing company selection and ownership checks. |
| Organisation binding and organisation membership | Existing organisation/company lifecycle and organisation membership services | Joining must not claim an organisation by email/domain, reseed an existing company, or infer that every organisation member owns every founder startup. |
| Chat role | Explicit `ChatRole` / active `Moderator`, resolved through the caller's verified device installation | Staff, committee, Points Admin, founder and CRM records do not implicitly grant Chat administration. |
| Volunteer recognition and Roo credits | Volunteer services, recognition evidence and Roo ledger | Volunteer rank does not grant reviewer authority. Points Admin review/publication/correction and separately gated award/bonus operations retain their existing boundaries. |

Source owners: [onboarding](../community_chat/onboarding.py),
[consent/profile models](../community_chat/onboarding_models.py),
[CRM projection](../crm/community_optins.py),
[Chat permissions](../community_chat/permissions.py),
[Founder adapter](../founder_tools/my_startup/api.py),
[Volunteer access](../community_chat/volunteer/access.py).

## Capabilities are specific to a product and credential

Account-private onboarding, privacy and sign-out remain available before
community admission. Standard Chat account/bootstrap authentication requires
community access; `CommunityChatOnboardingAuthentication` explicitly serves
pre-admission account operations. Preserve those distinct authenticators.

My startup uses `MyStartupAuthentication`, plus company ownership checks. With
`MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED`, the existing new-journey cohort
check permits a member awaiting review to use private My startup. Incomplete,
rejected and suspended members remain refused. Billing and purchases still
require approved community access. Do not install a blanket approved-only gate
across all member-app routes or change legacy website JWT eligibility as a
side effect of joining work.

Volunteer retains its feature gates, accepted credential types, community
scoping, account checks and per-operation capabilities. Some existing product
endpoints also accept legacy website JWTs; those contracts must be reviewed
individually, rather than treating every URL under Chat as the same grant.
The browser shell or a visible navigation link grants no backend authority.

Bootstrap still requires the adapter's authenticated `generation_cas_v2`
capability, a captured per-key generation, and a member-only invite/confirmation.
There is no fallback to legacy invite minting or upgrade to owner/admin.
See [membership bootstrap](mlai-chat-membership-bootstrap.md) and
[Chat administration](community-chat-administration.md).

## Purchase credentials and omitted update media

The existing `/api/v1/points/me/purchases/` creation endpoint accepts standard
Chat account authentication and website JWTs. Purchase status and checkout at
`/api/v1/points/purchases/<id>/` and its `checkout/` subresource now explicitly
select the credential contract: an explicit legacy JWT retains its existing
product policy, while an explicit Chat Bearer token or a present Chat access
cookie requires standard community admission. An empty/expired Chat cookie
cannot fall through to anonymous purchase-link access, including when a legacy
cookie is also present. Approved Chat callers are scoped to their own purchase.
The pending-founder exception never grants billing access. Existing anonymous
UUID purchase handoffs without Chat credentials, legacy JWT purchase policy and
Roo service-key creation retain their prior behavior.

A narrower monthly-update editor may omit source/video fields. The owner-scoped
save now preserves only those omitted fields from the same draft's current
revision; it does not merge arbitrary memo fields, fetch or adopt another
draft's documents, change audience visibility or broaden shared DTOs. Explicit
blank/null source/video inputs clear their matching fields; clearing the video
URL removes both its top-level and embedded URL. The website's full video reset
clears the whole video group. Existing chart and cover retention remains in the
revision pipeline. Previous approved revisions remain unchanged.

## Independent opt-in reconciliation

`reconcile_community_optins` runs the existing source reconciler independently
of `CRM_WARMUP_ENABLED`, a pilot roster, campaign creation, delivery workers or
provider availability. It creates or links a contact for an active, verified
account with approved onboarding or a submitted application awaiting review.
Marketing opt-in is optional for contact creation. The existing affirmative
evidence and approval requirements still apply to marketing grants.

```sh
# Preview local contact/evidence changes; the transaction is rolled back.
python manage.py reconcile_community_optins --dry-run
# Apply current projection only; no messages, campaigns or remote API calls.
python manage.py reconcile_community_optins
# Dedicated long-lived worker; supervise/restart it as a separate process.
python manage.py run_periodic_command reconcile_community_optins \
  --poll-seconds 60 --continue-on-error --health-file /tmp/community-optins.health
```

Onboarding saves, committee review transitions and account bans schedule a
single-account reconciliation **after commit**, so rollback never projects an
uncommitted decision. A failed immediate refresh logs only account ID and error
type and cannot undo the accepted source write. The full periodic sweep reads
current source state again, recovering after callback failure, process loss,
missed callbacks and changes through other supported administration paths.
The sweep also checks previously community-sourced contacts for withdrawal.
It is a full reconciliation rather than a cache flag or ephemeral queue; work
is idempotent, but scan cost grows with the onboarded population. Use one supervised
poller per database; existing contact locks protect overlapping request refreshes.
No advancing cursor can silently omit an earlier failed account.

Withdrawals apply existing local CRM suppression/evidence logic. A marketing
review hold is a separate send-time restriction and is not misclassified as a
source withdrawal. Existing provider-sync/send-time checks retain their own
responsibilities; this command does not call Listmonk or Resend, and its success
does not prove that a remote provider has acknowledged a suppression.

For local acceptance keep `CRM_SENDING_ENABLED=false`,
`CRM_WARMUP_ENABLED=false`, external delivery/marketing workers stopped,
provider credentials absent, and the established local email backend. Those are
runtime/operator settings, not a bypass of permission or suppression checks.
The command does not require the CRM UI flag to be enabled.

## Independent account-ban revocation retries

The existing ban service denies local account access before trying the adapter
and keeps `AccountBan.revocation_pending` until all owned device revocations are
acknowledged. Existing bridge maintenance calls this retry service. A local
member platform can run it independently without starting Slack intake/history
or outbound bridge workers:

```sh
# Existing durable pending bans only; no new ban or role grants.
python manage.py reconcile_chat_account_bans --limit 20
python manage.py run_periodic_command reconcile_chat_account_bans \
  --poll-seconds 60 --continue-on-error --health-file /tmp/chat-account-bans.health
```

Batch limits are 1–100. `attempted` counts selected bans, not acknowledged remote
revocations. Adapter outages retain pending work; later ticks retry the same
idempotent generation fences. Historical keys subsequently owned by another
account remain protected by the existing revocation service. Lifting a ban
still requires completed cleanup and fresh sign-in/enrollment; it does not
resurrect old sessions, devices, grants or marketing consent.

The ban command does contact the configured membership adapter. For local work
that URL/token must refer only to the isolated local adapter. Direct device
revocation retains its existing fail/rollback/client-retry contract; this work
does not invent a general revocation outbox or change profile suspension policy.
Changing profile status alone does not revoke an already-issued relay membership.

## Health, checks and operational acceptance

A periodic marker means its last command returned successfully; it is not proof
that pending ban work is empty or that external delivery succeeded. A failed
command removes its marker and is retried on the next poll with
`--continue-on-error`. Health checks should check marker age as well as presence.
A caught adapter outage is an attempted retry, so monitor the existing pending
ban count/oldest update separately. Stop the worker to disable processing; no
schema rollback or consent rewrite is needed.

Run the network/database-blocking test harness, not Django's DB-creating runner:

```sh
python scripts/test_without_database.py \
  crm.tests.test_community_optin_worker_unit \
  crm.tests.test_resend_warmup_unit.ConsentTests \
  community_chat.tests.test_adapter
```

After integrating into an already approved disposable database, exercise a
synthetic approved/verified opt-in, repeat reconciliation for idempotence,
withdraw it and confirm suppression; repeat with a pre-suppressed contact and a
different linked account to confirm neither is changed. Save a pending applicant
with affirmative marketing permission and confirm no contact is imported until
approval. Inject a failed immediate projection and confirm a later command
repairs it. With a local adapter outage, confirm a banned account remains denied
and pending; restore the adapter, run the bounded retry and confirm the pending
flag clears without a role grant. Do not create a new test database or apply
migrations without separate approval of that exact migration set.


## Optional Content Factory saved-content mode

A transport URL/key does not imply generation capability. `CONTENT_FACTORY_READ_ONLY`
defaults false; a reviewed saved-content-only adapter explicitly sets it true.
A missing URL or missing required local key is also unavailable for new worker
mutations. Configured normal production transport preserves its previous behavior.
Saved review/download GETs and ordinary founder/profile/consent writes remain
available independently of whether new Content Factory work can be admitted.

`service_capability_middleware.ContentServiceCapabilityMiddleware` checks resolved
view MROs, generated My startup aliases and lazy target metadata before claims,
billing, free-article entitlements or dispatch. Unsafe Content Factory views and
reviewed alternate callers refuse with503/nonretryable capability copy; preview
proxy reads also refuse. Local billing consent, copy receipts, local component-feedback edits, channel withdrawal
and explicit automation disable remain admitted through their normal permissions.
Company settings remain writable except new paid automation or externally fetched
author media, which must refuse before their command claims in unavailable mode.

Domain claim, billing, entitlement and service-dispatch seams share
`service_capabilities.require_writable` for MCP/Slack/background callers. Existing
owed outbox refunds still settle locally; unavailable transports do not claim or
increment queued generation deliveries. Capability/card projections disable
research/generation/preview/publication and explicitly distinguish saved-content
reads. Neither remote405 nor an eventual refund is a substitute for this admission.

The July local adapter is optional, injected saved-content acceptance only. It
never asserts current producer-lock compatibility or generation/preview/publication.
No model, migration, historical repair or pricing/admission policy is introduced.
