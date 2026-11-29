# Current Volunteer member experience

The earning catalogue includes `newsletter_article`: **Write an article for the
MLAI newsletter**. Members can submit funny or interesting articles and earn
exactly 12 Roo Points per published article. An authorised reviewer confirms
publication before approving the award through the existing recognition flow;
submission alone earns no points. Use the article's canonical source ID to
prevent duplicate awards. Event attendance is not required. `proofread` and
`test_ai_tutorial` are retired from the catalogue; historical recognition records
and their policy snapshots remain intact.

The member app has Explore, event opportunity details and My journey. Member recognition-request forms, My contributions, receipts and review queues are no longer exposed. Existing accounting, audit records and administrator awards remain intact; no schema migration or data deletion accompanies this UI change.

Event opportunity DTOs resolve the canonical `event_id` against the existing public Luma calendar. They return Luma’s name, description, event URL and schedule rather than generic volunteering copy. The calendar is bounded to the next ten public events and cached for sixty seconds. If the event is absent or Luma is unavailable, description is empty and clients show an honest unavailable state. Only plain text/Markdown descriptions cross the API boundary; structured internal fields and attendee data do not.

Set `COMMUNITY_CHAT_VOLUNTEER_CHANNELS["volunteer"]` to the verified volunteer channel ID in the target community. The DTO exposes it as `volunteer_channel_id`. Join opens that channel (no thread/message target), with an editable, unsent `I'd like to volunteer for {event title}` draft. Clients preserve an existing draft. Missing configuration disables the button.

`event_url` and `volunteer_channel_id` are additive optional opportunity fields. Historical request/receipt API contracts below remain available for compatibility and accounting; clients no longer link to their member screens.

# Volunteer account API

Volunteer lives under `/api/v1/community-chat/volunteer/`. It reuses account
sessions and the existing user JWT. Bootstrap and reporter credentials cannot
award or review. Community scope derives from deployment configuration and
cannot be supplied in a request. The member page is enabled by default, matching
its default-visible client tab. Recognition, awards and attendance flags
remain independently disabled by default. An explicit
`COMMUNITY_CHAT_VOLUNTEER_ENABLED=false` still pauses the feature with
`404 volunteer_disabled`; remove that override or set it to true during an
authorized rollout. Existing Volunteer migration `community_chat.0009_volunteer`
and its dependencies must already be applied. This default change introduces no
migration, historical backfill or wallet credits.

The default journey is tested using an authenticated account with an existing
wallet: its balance stays intact and unreconciled contribution history stays
null. Runtime availability still depends on the deployed schema and configuration;
client tab visibility alone does not prove backend readiness.

## Wire types

All Roo amounts are exact decimal **strings**, with up to six fractional digits.
The database and existing PointsService use integer microroo. Do not parse these
amounts into binary floating point to calculate credits.

`Member`: `id`, `display_name`, nullable `avatar_url` and `public_key`. IDs identify
canonical MLAI accounts. The optional key belongs to an active, verified,
unrevoked Chat device and supports existing profile/direct-message navigation;
no key is advertised for an inactive account. No private email, Slack identifier
or wallet data is included in member search.

`Source`: optional/null `channel_id`, `thread_root_id`, `message_id`, `source_id`,
`event_id`, `url`. The configured channel allowlist contains public community
destinations only. Unconfigured/restricted sources fail closed. A source URL
is never fetched by the backend. Existing app thread navigation stays canonical.

`Level` (**deprecated**, kept only so shipped apps keep parsing): `key`
(`ladder_level_N`), integer `level`, `name`, `threshold_roo`, `bonus_roo`
(always `"0"`), `pathway` (the rank's flavour text), `bonus_awarded` and
`bonus_eligible` (always false). The values come from the 200-level (v6)
ladder: `name` is the rank that covers that level and `threshold_roo` is the
total needed to reach it.

`ProfileRank` (the journey's `profile_rank`): `policy` (`mlai-volunteer-v6`),
`level` (0–200), `rank`, `next_level`, `points_to_next_level`, `next_rank`,
`points_to_next_rank`, `progress`, plus two fields private to the member's own
journey: `frame` (`{key, name, first_level}`) and `next_level_threshold_roo`
(null at Level 200). A rank is `{key, number, name, flavour, first_level,
last_level, entry_roo, frame}`. The published profile carries the same
position without `frame` or `next_level_threshold_roo`.

`Action`: `key`, `title`, `description`, `reward_roo`, `reward_max_roo`,
`requires_attendance`, `period`, `cap`, `cap_group`, `verification`, `channel_key`,
`repeat_label`, `completed`, `eligible`, `unavailable_reason`, `completion_id`,
`recognition_status`, `source`, `opportunity_id`. Completion derives from
approved source-backed records. Pending work never appears as a completed tick.

`Opportunity`: `id`, `kind` (`event`/`project`), `action_key`, `title`, `purpose`,
`description` (public Luma event copy for events; curated copy for projects),
`event_url`, `volunteer_channel_id`, `learning`, `guide`, `reviewer`, `source`,
nullable `event_id`, `project_id`, `starts_at`, `ends_at`, `reward_roo`,
`reward_max_roo`, `recommended_level`, `requires_attendance`, `status`, `version`,
`can_request`, `guide_available`, `guide_is_fallback`. Closing an event leaves its
recognition path available. An unavailable guide resolves to a reachable
authorised reviewer or the configured fallback reviewer. If none is reachable,
the original name is preserved with `guide_available: false` and no contact key.

`Project`: `id`, `title`, `purpose`, `description`, `guide`, `source`, `published`,
`version`, `opportunities`, `guide_available`, `guide_is_fallback`. Only curated
public briefs belong here; guide fallback uses the configured reviewer.

`Contribution`: `id`, `action_key`, `title`, `definition_of_done`, `member`, `opportunity_id`, `source`,
`status`, `credit_status` (`credited`/`not_awarded`/`reversed`), `note`, `evidence`,
`reviewer`, `reward_roo`, `reward_min_roo`, `reward_max_roo`, `bonus_roo`,
`occurred_at`, `created_at`, `updated_at`, `version`, `review_history`,
`can_resubmit`, `can_withdraw`, `can_review`. The reward range is the agreed
snapshot, not today's edited opportunity. Review history entries have
`decision`, `note`, nullable `actor`, `automatic`, and `at`. Preserve member
`resubmitted`/`withdrawn` entries as such; they are not reviewer feedback. A
deleted or newly restricted source is returned as `{}` while the private
recognition history remains available.

## Member routes

| Route | Contract |
| --- | --- |
| GET `journey/` | `account_id`, `community_id`, `relay_url`, `policy_version` (`mlai-volunteer-v6`), `contribution_roo`, `wallet_balance`, `profile_rank`, `attendance`, `suggestions`, `actions`, `capabilities`, `feature_flags`, `history_reconciled`, `updated_at`. Deprecated, for shipped apps only: `current_level`, `next_level` (Level shape, v6 values; `next_level` is null at Level 200), `points_to_next`, `progress` (the same values as `profile_rank`) and `levels` (always `[]`). |
| GET `point-history/` | Private, paginated `{total_roo, results, next_offset}` for the signed-in member. `scope=contribution` includes reviewed historical credits and changes that count toward level. `scope=wallet` lists earned wallet credits, including any retired level bonuses already paid. |
| GET `policy/` | `{version, ladder, actions}`, sent with `Cache-Control: private, max-age=3600`. `version` is `mlai-volunteer-v6`; `ladder` is the whole catalogue `{policy, max_level, first_step_roo, ranks, frames}` (50 ranks, 8 frames), so clients fetch it once per policy version instead of reading a level list on every journey. |
| GET `unlocks/` | The signed-in member's own "what's unlocked" card, sent with `Cache-Control: private, no-store`: `{policy, ladder, level, history_reconciled, gates}`. 404 `gates_disabled` unless `COMMUNITY_CHAT_VOLUNTEER_GATES_ENABLED`. See [Level and badge gates](#level-and-badge-gates-november-2026). |
| GET `opportunities/`, `opportunities/:id/` | Public opportunity list/detail; optional kind/project filter |
| GET `projects/`, `projects/:id/` | Public project list/detail |
| GET `contributions/` | Personal list; `filter=conversations\|awaiting_review\|recognised` |
| GET `contributions/:id/` | Own private contribution receipt |
| POST `requests/` | `{action_key, opportunity_id?, source, note, evidence?, idempotency_key}` |
| POST `contributions/:id/resubmit/` | `{version, note, evidence?}` |
| POST `contributions/:id/withdraw/` | `{version}` |

Lists return `{results, next}`. `next` is a same-path query containing
`offset`/`limit`, or null. Default page size 20, maximum 50. Conversation entries
use Contribution shape with `status=conversation`, no earned points or writable
capabilities, and a verified source/opportunity. They link to that thread or
opportunity; their IDs are source-receipt IDs, not recognition receipt IDs.

`profile_rank.progress` has exact `earned_roo`, `required_roo`, and a
presentation `fraction`, measured inside the current level.
Amounts/rank/progress are **null** when historical contribution classification is
unreconciled. Wallet balance remains separately available. Clients must show
pending reconciliation, never silently turn these nulls into Level 0.

Clients compare the trusted `relay_url` with the active community before
showing Volunteer data. Normalize ws/wss host and path while preserving ports;
display a switch-community state on mismatch. Never send a body community
override to make a different relay appear to own the MLAI account's Roo data.

`capabilities`: `can_review`, `can_publish`, `can_correct`, `can_request`.
`feature_flags`: `enabled`, `awards_enabled`, and the deprecated
`bonuses_enabled`, which is always false. Submission
enablement is independent of credit enablement. Pending submissions earn nothing.

## Committee routes

| Route | Input / result |
| --- | --- |
| GET `manage/reviews/` | Default own/fallback queue; `scope=all` is available to authorised reviewers |
| GET `manage/contributions/:id/` | Authorised private receipt detail |
| POST `manage/contributions/:id/decision/` | `{decision, note, version, idempotency_key, reward_roo?}` |
| POST `manage/recognitions/` | Request fields plus `member_id`, `feedback`, optional `reward_roo`; resolves existing outcome |
| POST `manage/events/:event_id/recognitions/` | `{recipients:[{member_id,reward_roo,note}],idempotency_key}`; maximum 50, initially unselected in clients |
| GET `manage/members/` | `q` matches public display names, minimum two characters; or exact verified `public_key`; at most 20 linked active accounts |
| GET/POST `manage/opportunities/`, GET/PATCH `manage/opportunities/:id/` | Opportunity fields, with `guide_id`/`reviewer_id`; PATCH requires current `version` |
| GET/POST `manage/projects/`, GET/PATCH `manage/projects/:id/` | Project fields, with `guide_id`; PATCH requires current `version` |
| POST `manage/attendance/` | `{member_id,event_id,checked_in_at,source_id,reason}`; audited real missed-scan correction |
| POST `manage/reconcile/` | `{member_id,historical_roo,ledger_cutoff,reason}`; authorised reviewed opening |

Decisions are `approve`, `needs_update`, `not_approve`, `reverse`. Approval is
synchronous: canonical recognition, base ledger credit, any ladder arcade
rounds and the stored level commit together. Level-ups never pay Roo. A receipt says credited
only after the ledger is present. First human approval needs personal feedback;
automatic intro does not consume that rule. Reviewers cannot approve themselves.

Mutations return `{outcome, contribution}`. Batch returns per-member
`{results:[{member_id,outcome,contribution?,error?}]}` and retries safely. Duplicate
outcomes resolve to the original result; stale conflicting versions return 409.
Canonical content cannot earn a second category even if channel configuration
aliases map introductions/monthly updates/general posts to the same channel.
Authoritative introduction sources are reserved before human submission, so a
pending generic request cannot capture an automatic introduction award.

The recognised feed also includes standalone paid milestone receipts (history
from the retired seven-level bonuses) when no
contribution already carries that bonus. These use the milestone UUID with
`record_type: "level_bonus"`, `action_key: "level_bonus"`, `reward_roo: "0"`
and the actual ledger amount in `bonus_roo`. They are read-only and have no
request/review/resubmit actions. Personal detail uses the existing
`contributions/:id/` route; authorised reviewers use
`manage/contributions/:id/`. A historical approval's actual reviewer and reason
are projected from its audit receipt when available. Unknown actors stay null.
Linked bonuses remain on their original contribution and never appear twice.
The merged feed reads only a bounded recognition window plus at most six
standalone milestones, with filter-preserving continuation URLs.
Errors have `error` and `outcome` codes; common codes include `cap_reached`,
`attendance_required`, `source_unavailable`, `awards_disabled`, `conflict`,
`not_authorised`, `personal_feedback_required` and `reviewer_unavailable`.

## Source ingestion

POST `internal/receipts/` accepts only the separate
`COMMUNITY_CHAT_VOLUNTEER_RECEIPT_TOKEN` bearer, never an end-user token. Payload:
`{source_key,kind,origin,actor_public_key|actor_id,source,occurred_at,metadata}`.
Relay origin permits `post`, `reply`, `reaction` and requires a verified device
key. Luma permits `attendance`; the existing monthly pipeline permits
`monthly_update`; fulfilment integrations permit `merch`.

Metadata permits bounded `original`, `top_level`, `has_text`, `service_account`,
`invalidated`, `reaction`, `target_public_key`, `question_public_key`, `company_id`, `ledger_id`,
`checked_in_at`, `fulfilled`, `refunded`. Message bodies are not replicated.
For reactions, `source_id` names the canonical target post while `source_key`
names the reaction event; toggling or multiple devices cannot multiply awards.

Relay `invalidation` is a separate immutable receipt keyed by deletion event
plus original target ID. `source.source_id` is the deleted logical message ID;
metadata `deletion_kind` is `5` for an author deletion or `9005` for moderator
deletion. Kind 5 may omit channel when relay deletion removed that context and
can invalidate only the same canonical author's source. Kind 9005 requires an
allowed public channel and current Points Admin authority at ingestion.
`target_public_key` is optional when the deleted source is unavailable.
Wrong-author and unauthorised-moderator receipts are stored terminal ineligible;
they never invalidate work. Valid invalidations block pending recognition and
deferred automatic awards without rewriting original evidence or reversing an
already committed ledger. Reversal remains an accountable review decision.

The relay producer verifies signed, persisted events and canonical origins
before calling this service. Ordinary client events and clicks are not evidence.
Unlinked members receive terminal `202 ignored`; transient processing failures
retain a durable pending receipt. Source replay conflicts fail closed.

`retry_volunteer_receipts --limit 100` processes pending receipt rows. The
startup-update award calls the canonical member/month coordinator only when
awards are enabled. Both flag states credit the same amount per new approved
update: 20 for a verified startup's first completion in a Melbourne calendar
month, otherwise 5. Volunteer recognition keeps its personal monthly cap, but
the cap never suppresses an update's wallet credit. Existing company/month
ledger records are recognized by update reference and never credited twice.

`sync_volunteer_attendance --event-id ...` uses the existing Luma client and
requires attendance enablement. It maps verified account emails and linked
devices, including actual ticket check-in timestamps. It never treats tickets,
registration, approval status or QR images as attendance and does not write Luma.
Run commands only in an explicitly configured, authorised environment.
An authorised missed-scan correction also records durable organiser evidence
and uses the same once-per-member first-attendance recognition. It still obeys
the awards switch; repeated corrections cannot mint another first attendance.

Conversation pagination groups persisted eligible replies by public opportunity
root before applying limits. Continuation URLs preserve the selected filter;
many replies in one conversation cannot hide an older joined opportunity.

### Roo's Slack welcome for Chat intros

Intros typed in Slack are rewarded by Public Roo, which replies in the thread.
Intros written in MLAI Chat reach Slack through the bridge bot, so Roo ignores
them and this pipeline awards them silently. The scheduled
`chat_intro_welcomes` runner (`community_chat/intro_welcome.py`) closes the gap:
for an approved `introduce_yourself` recognition from a processed Chat
start-here post in the last 48 hours, once the bridge has posted that message to
Slack, it replies in the thread with Roo's usual welcome using Public Roo's bot
token. `ChatIntroWelcome` (one row per recognition) records the claim and reply,
so each intro is welcomed at most once; Slack failures retry up to five times.
Linked members are mentioned, others are named. The reward never depends on the
message. Kill switch: `COMMUNITY_CHAT_INTRO_WELCOME_ENABLED` (default true).

## Disposable validation

`scripts/test_volunteer_disposable.py` requires an explicit approved migration
argument and a synthetic loopback connection JSON. It never loads `.env`,
refuses an existing test database, applies only the selected migration targets'
dependency closure, and removes the database it creates. PostgreSQL concurrency
tests use independent connections and barriers to exercise overlapping
recognitions, approvals and shared monthly limits. Additional current-model
test prerequisites are documented in `volunteer-schema-proposal.md`; do not run
their migrations without the approval described there.

## Rollout and historical treatment

All feature/recognition/award flags default false. Configure canonical
public channel IDs, supported like semantics, fallback reviewer, campaign start
and durable source workers first. No seed creates fake events or accounts.

New empty accounts start at zero; unknown legacy earnings remain unreconciled.
State initialization and journey accounting reads hold the same canonical
member row lock as issuance, so the first page load cannot race a first award
into an incomplete historical opening. No data migration resets balances or
replays old introductions. Reversal recovers remaining earned balance only,
preserving purchased credits and avoiding inferred debt; it removes the
invalid qualifying contribution from rank while retaining audit history.

### Seven-level wallet bonuses retired (November 2026)

The seven-level (v5) ladder and its wallet-only level bonuses are retired:
level-ups never pay Roo. `COMMUNITY_CHAT_VOLUNTEER_BONUSES_ENABLED`, the
`backfill_volunteer_bonuses` and `preview_volunteer_ladder` commands and the
historical bonus back-fill are removed. `PointsService.credit_volunteer`
refuses `reference_type="VOLUNTEER_LEVEL_BONUS"` (`level_bonus_retired`).

Existing `VOLUNTEER_LEVEL_BONUS` ledger rows and `VolunteerMilestone` rows
(`level_1` to `level_6`, `LEGACY_LEVEL_BONUS_KEYS`) are read-only financial
history. They still appear as private level-bonus receipts in
`contributions/` and the wallet history, never count toward level, and are
never written again. The `volunteer:bonus:{community}:{user}:{level_key}`
idempotency keys stay reserved; any future level reward needs a new key space.
Recognitions keep the `mlai-volunteer-v5` action-policy label in their
`policy_snapshot` (`ACTIONS_VERSION`); levels use `mlai-volunteer-v6`.

`audit_volunteer_journey` is a read-only report (a rolled-back READ ONLY
transaction on PostgreSQL that creates no member state). It returns
`community_id`, `policy`, `members`, `unreconciled`, `unknown_members`, a
sparse v6 `levels` histogram (`{"level": count}`), `ranks` and `frames`
counts, `legacy_level_bonuses` (`{milestones, ledger_rows, roo}`) and
`ledger_sources`. The old bonus-liability keys are gone.

Rollback disables new issuance and keeps history/ledger entries. Source receipts
stay retryable; a failed client refresh cannot repeat a wallet transaction.

## Level and badge gates (November 2026)

Perks can require a v6 level, a badge, or either. The catalogue is
`community_chat/volunteer/gate_policy.py` (`mlai-gates-v1`), pure data next to
`ladder.py`; `community_chat/volunteer/gates.py` evaluates it. Both use only the
200-level (v6) ladder.

- A gate has one or more options and passes when any option holds; an option
  holds when the member has every badge it names and, if it names a level, has
  reached that level. `kind` is `perk` or `readiness`. A readiness gate (elected
  office) is information only and never refuses.
- Every row ships with `listed=False`. The change that enforces a perk flips its
  row to `listed=True`; until then members never see it.
- Gates are read-only. They load `VolunteerMemberState` without
  `state_for`, so they never lock the member or create a row. No state row,
  unreconciled history, or `COMMUNITY_CHAT_VOLUNTEER_ENABLED=false` gives an
  unknown level (`null`), and unknown is never no: the gate is `unconfirmed`,
  `eligible` is `null`, and callers allow it (`gates.allows`). `gates.require`
  raises `gate_locked` (403) only when a gate is known to be locked.
- A badge counts only as a `VolunteerSourceReceipt` with origin
  `volunteer_badges`, kind `badge_grant`, status `awarded`, source key
  `volunteer-badge:{user}:{badge}` and the same id at `metadata.badge_id`, for
  a badge in `badge_catalogue.json`. Proposed, skipped, revoked or pending
  grants, proposal and tier keys, and other communities never count. A
  published profile and a reconciled total are not required.

Each `unlocks/` gate is `{id, title, unlocks, kind, status, eligible,
missing}`. `status` is `eligible`, `locked` or `unconfirmed`. `missing` is empty
when eligible, and otherwise holds one list per unmet option, to be read as
"or". Each item is `{type: "level", level, current_level, points_needed}`
(`points_needed` is exact Roo, `null` while the level is unknown) or `{type:
"badge", badge_id, name}`. `level` is `null` and `history_reconciled` false
while the history is being checked. The response only ever holds the caller's
own data.

Flags, all off by default:

| Flag | Effect |
| --- | --- |
| `COMMUNITY_CHAT_VOLUNTEER_GATES_ENABLED` | Serves `unlocks/`. |
| `COMMUNITY_CHAT_VOLUNTEER_GATES_PREVIEW_ENABLED` | `unlocks/` also lists `listed=False` rows, for staging QA. |
| `COMMUNITY_CHAT_VOLUNTEER_RELAY_PROGRESS_ENABLED` | `relay-roles/<key>/?include=progress` returns the key's level and badge ids to the trusted relay. Off, it returns `level: null, badges: []` and runs no level queries. |

Set the gates and relay-progress flags as production deployment variables.
Use the preview flag only in staging.

## One record per contribution (build step 2, November 2026)

`COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED` (default false) switches the level
calculation to one record per contribution. Migration
`community_chat 0017_volunteer_one_record` adds the columns and table it uses;
with the flag off nothing reads them and behaviour is unchanged.

- **Credit labels.** `community_chat/volunteer/credits.py` labels every earned
  wallet credit by reference type, then source and description, following the
  back-fill plan's ledger table. Rate-card tasks, manual awards, points
  requests, volunteer recognitions and first posts count toward level.
  Reaction rewards (`link-love`), startup updates, mentor payouts, level
  bonuses, corrections, merges, purchases and committee pay don't. Their Roo
  still pays as before.
- **One record.** Rate-card task approvals, manual awards and points requests
  each write one approved `VolunteerRecognition` linked to their ledger row,
  inside the same transaction. A replay finds the existing record.
- **Level points apart from Roo.** `VolunteerRecognition.level_microroo` holds
  the points toward level when they differ from the Roo paid; empty means the
  same. Reaction and startup-update recognitions count 0 toward level.
- **Opening entries.** `VolunteerOpeningEntry` holds a member's opening
  balance, one row per piece of evidence, with a unique source key per
  community, paid or unpaid, evidence class, who added it, and reversal fields.
  A member with entries opens at their unreversed sum; one without keeps the
  old single opening, and stays "being checked" if that is empty. The level
  sum and the journey read the same opening, and the reconcile endpoint
  answers `use_opening_entries`.
- **Unlabelled credits.** A credit after the member's cut-off that no label
  covers is left out of the level, logged once at error level and kept as a
  `VolunteerSourceReceipt` with kind `unlabelled_credit` and status `alert`.
  The member's level stays visible.
- **Stored level.** `VolunteerMemberState.level`, `highest_level` and
  `level_policy` hold the v6 level (`mlai-volunteer-v6`). They are written when
  the journey loads and after each new contribution. `highest_level` restarts
  from the current level when the stored `level_policy` differs, so a row left
  by the retired seven-level ladder is replaced, never mixed.

`VolunteerOpeningEntry` protects its user (and the users who added or reversed
it), so account deletion must handle it with the other Volunteer records.

## Roo Points member guide refresh (September 2026)

Home includes `boost_startup` (2 points, once for each distinct verified startup
post) and `helpful_answer` (2 points, once per helper per question). The
canonical volunteer policy supplies the amounts. Startup engagement retains
source verification, activation flags and per-member/per-post idempotency;
the former four-post monthly cap is removed prospectively. Existing awards
and balances are unchanged. Channel destinations are `#boost-my-startup` and
`#i-need-advice-or-help`.

Member journey responses and suggestions omit `monthly_learning_update`;
the policy key remains available to interpret historical receipts. Home now
returns up to 100 available rewards so the Roo Points page can display the
full catalogue; the clients select three popular rewards plus the 72-point
newsletter feature, which is requested through Roo.

Clients display whole points and retain exact ledger strings. Reconciliation
checks and audit timestamps are still returned but update timestamps are not
shown on the simplified member pages. This change requires no migration.

## Useful advice answers (September 2026)

The questioner marks a native MLAI answer in the advice thread useful with a check-mark reaction. The trusted collector verifies the signed question, answer and reaction and provides `question_public_key` and `thread_root_id` with the existing reaction receipt. The backend resolves the questioner and helper to active canonical accounts, requires the actor to own the question, rejects self-awards, and credits the helper exactly 2 Roo Points. A helper can earn once per question, including across devices, repeated reactions and multiple answers. Imported Slack questions and answers are excluded from this native-receipt rollout.

`COMMUNITY_CHAT_VOLUNTEER_ADVICE_REWARDS_ENABLED=true` enables this award independently of other Volunteer awards. Configure the verified advice UUID as `COMMUNITY_CHAT_VOLUNTEER_CHANNELS["help"]`, a prospective `COMMUNITY_CHAT_VOLUNTEER_ACTIVE_FROM` UTC boundary, and a separate `COMMUNITY_CHAT_VOLUNTEER_RECEIPT_TOKEN` shared only with the trusted collector. The Chat collector activation timestamp must match that boundary. Keep existing unrelated flags unchanged. There is no backend schema change or historical award backfill.

Question, answer and reaction invalidations block deferred awards. Existing credits preserve their audit trail and use the established correction mechanism. Member locks are acquired in canonical account order, and recognition plus wallet credit remain atomic and idempotent.

## 200-level contribution profiles

The private journey returns `profile_rank` from the same ladder as the
wardrobe and published profile, including when the member has no published
profile. It is null while the contribution total is unknown. The journey's
deprecated `current_level`, `next_level`, `points_to_next`, `progress` and
`levels` carry the same v6 values for apps shipped before this change and will
be removed once the minimum supported mobile build reads `profile_rank` only.

Authenticated MLAI Chat clients can set `include_contributions: true` on
`POST /community-chat/profiles/batch/` for up to ten verified profile keys.
The response includes `contributions` only for published, reconciled profiles.
It contains qualifying Roo, the `mlai-volunteer-v6` ladder position, and reviewed
badges with member-safe descriptions and optional public event links.

Each awarded badge includes `earn_count` (positive integer or null),
`earn_count_status` (`exact`, `at_least` or `unresolved`) and
`earn_count_progress`. The progress object is empty for most badges.
`hello.steady` may include `months` and `accepted_deliverables`.
`event.series` may include `months` and `events_led`. An existing patch with
unverified repeat history has a null count and an empty progress object.

For count publication, provide the reviewed file and its independently approved
SHA-256 digest to `manage.py import_volunteer_badge_counts <manifest> --sha256
<digest> --reviewer-id <account>`. The preview validates the exact existing
grant identities, evidence anchors, publication status and scoped account history.
Add `--apply` to publish the complete batch atomically. Repeating it reports the
existing rows. To withdraw that batch, preview with `--rollback` and add
`--apply` when ready. A withdrawn count stays unresolved if a stale publisher
retries. The original badge grant and its public reason survive withdrawal.

Preview the reviewed batch with
`manage.py import_volunteer_badges <manifest> --reviewer-id <account>`.
The private manifest contains `community`, `evidence_sha256`, an explicit
`members` list of reconciled account IDs, and `grants` with `member_id`,
`badge_id`, `reason`, `evidence_ref` and optional `public_url`. Members can
receive a rank with an empty badge collection. Run the same command with
`--apply` to publish the profiles and badges in one transaction. Identical
retries reuse the existing receipts.

To hide a profile, mark its publication receipt withdrawn. To hide a single
badge, mark its grant revoked. To hide all contribution profiles, set
`COMMUNITY_CHAT_VOLUNTEER_PROFILE_CONTRIBUTIONS_ENABLED=false`. This requires
no database migration.

## Admin Member progress

`GET /api/v1/community-chat/admin/member-progress/` reads the current cohort of
MLAI Slack and Chat members with qualifying earned Roo. It uses the same
verified account and device binding as the Chat admin console. An active
account-linked admin or superuser sees `member_progress` in Admin access.
Locations and all requests with a region filter additionally require
`member_progress_locations`. That section requires an active committee record
or explicit committee-authorised enrolment in
`COMMUNITY_CHAT_MEMBER_PROGRESS_LOCATION_ACCOUNT_IDS`. Report responses are
private and use `Cache-Control: no-store`.

| Query | Values |
| --- | --- |
| `view` | `overview` (default), `leadership`, `locations`, `members`, `member` |
| `days`, `months` | `7`, `30` (default), `90` days, and `3` or `6` (default) calendar months |
| `region` | `VIC`, `NSW`, `QLD`, `WA`, `SA`, `TAS`, `ACT`, `NT`, `OUT`, `UNKNOWN`. Locations starts with Victoria. |
| `level`, `category`, `metric` | Exact level 0–200 or `pending`, a report category ID, and one of `movement`, `points`, `attendance`, `newBadge`, `recent`, `bookings` |
| `sort`, `q`, `page` | Members can sort by `movement`, `points`, `attendance`, `badges`, `recent`, `name` or `bookings`, search by display name and select a one-based page |
| `id`, `month` | Member detail requires a public Chat profile UUID. An optional `YYYY-MM` opens dated monthly detail. Overview also returns member records for the requested month, optionally narrowed to one category. |

Dates use Australia/Melbourne. Calendar months include the current partial
month. Level gain requires comparable evidence at each end of the rolling
window. Numeric totals aggregate exact microroo before converting to Roo for
the response. Approved manual-time actions map to report categories by their
catalogue group. Combined or unclassified wallet entries remain visible
under the appropriate residual.

Current badge holdings read published reviewed grants. Dated reporting uses a
trusted `awarded_on` value only. New reviewed import manifests may supply that
optional `YYYY-MM-DD` achievement date beside the badge's reviewed evidence
reference. The receipt's import time remains the publication timestamp.
Historical grants with no verified date remain visible in holdings, and
unknown badge periods are nullable. Emerging-leader entries require two
different awards in the qualifying order within 90 calendar days.

Co-working figures read `CoworkingBooking` on the booked-for date, using Roo's
active `booked` status and including Office Manager reservations. Each person
can contribute once per day. The overview uses the monthly chart's calendar
range, and Locations uses the selected region and rolling window. A member's
declared base supplies their region. The booking location is irrelevant to
that attribution. Booking counts provide a separate activity measure.
