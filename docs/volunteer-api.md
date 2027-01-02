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
| GET `milestones/` | Private, newest ten activities for the signed-in member. The optional `filter` is `all`, `earned`, `spent`, `levels`, `badges`, or `events`. The server applies the filter before taking ten. An unknown filter returns `400 invalid_filter`. |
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

Milestones returns `{items, unavailable_sources}` with `Cache-Control: private, no-store`.
Each item has a stable `id`, `categories`, `title`, `occurred_on` (calendar date),
`occurred_at` (ISO timestamp or null), and `precision` (`instant` or `day`).
Group instants by the device's local day and preserve day-only badge awards as
written. `amount` is an optional signed decimal string with a `roo` or `contribution`
`unit`. Optional `detail` adds context without changing the amount. A
`destination` may be a `contribution` with an owned receipt `id`, or `wallet_spend`
with the original spend's `title`, `amount`, `occurred_at`, and `occurred_on`.
The refund link appears only for a verifiable debit owned by this member.

Every earned Roo Point counts once toward level. Members can spend earned and
purchased Roo Points from the same balance. Purchases, refunds, transfers and
spending leave level progress unchanged. A reversed award removes its original
level credit. Purchases, refunds and adjustments appear under All activity. The timeline uses dated
ceremony records for visible levels and verified check-ins for attendance.
Revealed badge awards use their award dates. Untimed opening balances stay out
of the activity list. A source read failure returns the available items and the
affected source keys (`wallet`, `contribution`, `levels`, `badges`, or `events`)
so clients can offer a retry.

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
awards are enabled. Both flag states use the same
[Pulse reward rules](shared-update-benefits.md). At most one substantive
current-month update per verified ABN and organisation earns a wallet credit
and Arcade round each Melbourne month. Distinct verified businesses may earn
separately. Each award advances the member's level, even when the personal
monthly cap permits only one linked Volunteer recognition.

`sync_volunteer_attendance --event-id ...` uses the existing Luma client and
requires attendance enablement. It maps verified account emails and linked
devices, including actual ticket check-in timestamps. It never treats tickets,
registration, approval status or QR images as attendance and does not write Luma.
Run commands only in an explicitly configured, authorised environment.
An authorised missed-scan correction also records durable organiser evidence
and uses the same once-per-member first-attendance recognition. It still obeys
the awards switch; repeated corrections cannot mint another first attendance.

**Automatic check-ins from the CRM.** The scheduler's last runner,
`volunteer_attendance_from_crm`, bridges the check-ins the Luma guest sync
already stores on `crm.EventRegistration` to attendance receipts. It needs
`COMMUNITY_CHAT_VOLUNTEER_ENABLED`, `..._ATTENDANCE_ENABLED` and
`..._ATTENDANCE_AUTO_SYNC_ENABLED` (off by default), plus
`..._ATTENDANCE_AUTO_SYNC_FROM`, an ISO date (Melbourne midnight). Only
check-ins on or after that date are bridged, at most 500 a tick on an
`(updated_at, pk)` cursor, throttled like the Luma sync. A contact counts only
when its linked account has a verified email, or its email matches a verified
primary email or verified alias, and the account is active with a verified Chat
device. The receipt key is the manual command's, so the two never double count.
Unmatched rows are counted as `no_account`, `unverified_email` or
`no_chat_device`; a row error is counted by class name and gives `partial`.

**First-event reward boundary.** While
`COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_ENABLED` is on, `attend_first_event`
pays for Luma check-ins (the bridge and `sync_volunteer_attendance`) only at
or after `COMMUNITY_CHAT_VOLUNTEER_ATTEND_REWARD_ACTIVE_FROM` (an aware ISO
timestamp). With auto sync off (the default) the manual command pays as it did
before. Turning auto sync on also gates receipts still held as `pending`, so set the
boundary first. Empty, invalid or earlier: the attendance is kept, but the receipt is
`recorded` with `error="reward_inactive"`, so `retry_volunteer_receipts` never
pays it. Event badges read older CRM check-ins read-only through
`badges.checkins.verified_checkins()`, which never pays anything.
An organiser's missed-scan correction (above) is not gated by this boundary.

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

The seven-level (v5) ladder and its automatic level bonuses are retired.
level-ups never pay Roo. `COMMUNITY_CHAT_VOLUNTEER_BONUSES_ENABLED`, the
`backfill_volunteer_bonuses` and `preview_volunteer_ladder` commands and the
historical bonus back-fill are removed. `PointsService.credit_volunteer`
refuses `reference_type="VOLUNTEER_LEVEL_BONUS"` (`level_bonus_retired`).

Existing `VOLUNTEER_LEVEL_BONUS` ledger rows and `VolunteerMilestone` rows
(`level_1` to `level_6`, `LEGACY_LEVEL_BONUS_KEYS`) are read-only financial
history. They still appear as private level-bonus receipts in
`contributions/` and the wallet history. Paid bonuses count once like other
earned Roo. No new level bonuses are issued. The `volunteer:bonus:{community}:{user}:{level_key}`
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

## Earned Roo and level progress

The same earning rule applies with either setting of
`COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED`. The level calculation starts
with the reviewed opening and counts earned credits after its ledger cutoff.
The review still covers all earlier history, so past contributions are never
counted twice. Unreconciled members keep a pending level. A standalone
unclassified manual or legacy credit cannot establish a reviewed opening
for an account without one. Such credits count after a known opening.

This includes reaction rewards, startup updates, mentor payouts, committee
awards, theme rewards, Arcade prizes and badge reveals. An earned ledger entry
and its linked Volunteer recognition represent a single award. Even a top-up
recorded as `EARN` is excluded by purchase source or reference type.

`COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED` (default false) additionally
enables the following features using the existing
`community_chat 0017_volunteer_one_record` columns and table.

- **One record.** Rate-card task approvals, manual awards and points requests
  each write one approved `VolunteerRecognition` linked to their ledger row,
  inside the same transaction. A replay finds the existing record.
- **Rank-only recognition.** Reviewed recognition without a wallet entry can
  still carry level credit in `VolunteerRecognition.level_microroo`. It does
  not add spendable Roo.
- **Opening entries.** `VolunteerOpeningEntry` holds a member's opening
  balance, one row per piece of evidence, with a unique source key per
  community, paid or unpaid, evidence class, who added it, and reversal fields.
  A member with entries opens at their unreversed sum; one without keeps the
  old single opening, and stays "being checked" if that is empty. The level
  sum and the journey read the same opening, and the reconcile endpoint
  answers `use_opening_entries`.
- **Unlabelled credits.** An earned credit with an unfamiliar label still
  counts. The system alerts administrators once and keeps a
  `VolunteerSourceReceipt` with kind `unlabelled_credit` and status `alert`.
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
The response includes `contributions` for published, reconciled profiles and
for anyone who holds a badge the viewer may see. It contains qualifying Roo and
the `mlai-volunteer-v6` ladder position (both null unless the profile is
published and reconciled), and badges with member-safe descriptions, optional
public event links, `awarded_on` (a date or null) and `next_tier` (the next
tier threshold or null). Private badges (catalogue `private`) and badges the
member hid (`member_visibility="hidden"`) show only to the member and to MLAI
admins; a private badge the member chose to show is visible to everyone. When
the member views their own profile, each badge also carries `private` and
`hidden`.

Each awarded badge includes `earn_count` (positive integer or null),
`earn_count_status` (`exact`, `at_least` or `unresolved`) and
`earn_count_progress`. The progress object is empty for most badges.
`hello.steady` may include `months` and `accepted_deliverables`.
`event.series` may include `months` and `events_led`. An existing patch with
unverified repeat history has a null count and an empty progress object.

`public_prevalence`, when present, is the fraction from 0 to 1 of other active
MLAI Chat members who show that badge. It excludes the signed-in viewer and
counts each account with a current, publicly resolvable verified Chat device
once. Only visible grants in the current community count. Repeat earns, tiers,
revoked grants and hidden awards do not affect the fraction. The field is
omitted when there are no eligible other members.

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
badge, revoke it with
`manage.py revoke_volunteer_badge --member-id <account> --badge <id> [--tier <threshold>] --reason-code <code> --actor-id <account>`.
It previews by default and writes only with `--apply`. The actor must be an
active superuser or admin. It prints counts only, and records `manual_revoke`
so the badge engine never brings the badge back. To hide all contribution
profiles, set `COMMUNITY_CHAT_VOLUNTEER_PROFILE_CONTRIBUTIONS_ENABLED=false`.
This requires no database migration.

### Badge engine rows

`community_chat/volunteer/badges/` is the only writer of badge rows apart from
the reviewed import. Every row is a receipt with `origin=volunteer_badges`:
grants (`badge_grant`, key `volunteer-badge:{user}:{badge}`, `awarded` or
`revoked`), tiers (`badge_tier`, key `volunteer-badge-tier:{user}:{badge}:{threshold}`)
and proposals (`badge_proposal`, key `volunteer-badge-proposal:{user}:{badge}:{n}`,
`proposed`, then `awarded` or `skipped`). Engine rows carry `metadata.source`
(`auto`, `approval` or `backfill`); reviewed import rows have none. Readers and
perk gates must keep filtering on `status="awarded"`. A re-run of
`import_volunteer_badges` skips badges the engine already holds
(`skipped_engine`) and revoked rows (`skipped_revoked`), and ignores keys added
after publication, such as `seen_at`. Reviewed counts attach only to reviewed
import grants. The engine's switches (`COMMUNITY_CHAT_BADGES_*_ENABLED`) are
all off by default.

**Approval-linked badges.** Seven badges have `mode="approval"`:
`coworking_induction` gives `hello.induct`, `volunteer_event` `event.crew`,
`report_bug` `build.report`, `test_product` `build.qa`, `event_recap`
`content.recap`, `newsletter_article` `content.article`, and `fix_bug`
`build.bug`, the last only when the reviewer sends `website_fix_merged: true`
with the approval (kept in that approval's review history). While
`COMMUNITY_CHAT_BADGES_APPROVAL_GRANTS_ENABLED` is on (off by default), a human
approval in `decision()` grants the badge (`source="approval"`, linked to the
recognition, dated on the work's Melbourne date), and reversing that approval
revokes only the grant linked to it (`recognition_reversed`). When the member
has other approved work for the same badge, the grant moves to that approval
instead. Automatic approvals never grant these badges. Approvals made before the
switch are caught up later by the reviewed backfill.

Migration `community_chat/0023_badge_engine` adds `BadgeRuleState` (one cursor
row per rule; a rule stays in shadow mode until a reviewed backfill sets its
`live_from`), `BadgeDigestRun` (one built daily report per Melbourne date) and
the `vol_badge_scan_idx` receipt index. Migration `roo/0051_committee_portfolios`
adds the Community, Partnerships, Governance and Finance portfolios,
`CommitteePortfolioMembership` (several portfolios per person; it is backfilled
from each active Points Admin's primary portfolio, which stays one of the active
memberships), `StaffNotificationSubscription` (an opt-in or mute for the daily
badge report) and `StaffDigestDelivery` (the report's send ledger). The primary
portfolio is read-only in Django admin.

**Daily badge job.** The scheduler runner `volunteer_badges_daily`
(`badges/daily.py:run_badge_daily`) does nothing unless
`COMMUNITY_CHAT_BADGES_DAILY_ENABLED` is on. From 07:00 Melbourne it gives each
registered rule one page of at most 500 source rows per tick (one shared
60-second budget for rules and reversals), with "start of today in Melbourne"
as the cut-off, then builds the day's `BadgeDigestRun` once every rule has caught
up, or at the first tick after 10:00 (the report then lists the rules still
catching up). A rule's first run starts at the beginning of the previous
Melbourne day; history is the reviewed backfill's job. In shadow mode (the
default) nothing is written apart from cursors and the report row, and the
report lists "Would have awarded". A rule writes grants (`source="auto"`, with
`rule_id` and `rule_version`) only when `COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED`
is on and its own `live_from` is set. Its first live run rewinds to `live_from`.
Pausing automatic grants preserves the live cursor while the report previews
the next page. A failed write leaves the page at its prior checkpoint.
Already committed rows replay idempotently. A report that closes before a
rule catches up keeps its original contents while unfinished scans continue.
Attendance reconciliation scans changes by write time and retains the
original check-in date.
Live, reversible rules also revoke engine grants whose condition no longer
holds. The job returns `disabled`, `not_yet`, `already_ran`, `busy`, `completed`
or `partial` (rule and row errors are counted by class name) and never raises.
The first rules are `founder.startup_added` (`startup.add`),
`founder.first_live_article` (`articles.page`),
`founder.security_check_delivered` (`security.scan`), `founder.pulse_shared`
(`pulse.first`), `community.intro_approved` (`hello.intro`) and
`events.first_checkin` (`hello.attend`). The four founder badges are private and
use the new Founder journey track (`founders` in the admin report). The report
holds names, badge ids and account tokens only, never emails.

**Second wave of automatic badges.** The catalogue's 44 further automatic
badges, and `hello.deliver`, `hello.steady`, `mentor.session` and
`mentor.repeat` (now automatic), each have a registered rule in
`badges/rules/` (`community.py`, `events.py`, `founder.py`, `mentoring.py`
and `volunteer_work.py`; 47 rules in all, ids as in the catalogue's `rule`
field). They run under the same two flags, in shadow mode until a rule's own
`live_from` is set. Most rules are declared as sources (`rules/base.py`
`Source`): a first qualifying row (`FirstRule`), a count of distinct units with
tiers (`CountRule`), or a member's ordered history (`ProgressRule`, for sums
and capped counts). A rule with several sources stores a `"<tag>:<pk>"`
cursor. Each count reads at most the units it needs per member through a
window-ranked query, so a page costs the same number of queries whatever the
history. "Undone within 7 days" means the undo happened less than 7 days after
the condition became true. Mentor and mentee badges count a session only when
it is completed and the founder's own feedback has a real rating and is not a
suspected scanner. Volunteer work badges count approved, non-automatic
recognitions of the seven approval-linked actions, approved manual time and
approved tasks, and skip any request or task the recipient approved. The
`member.anniversary` rule pages members in id order and uses the qualifying
anniversary as its sourced earned date. Present-day observations with an
unknown historical date are counted as gaps in backfill and dating. The daily
job can award them with the observation date. Roo and
rewards badges use the `rewards` category in the admin report.

**Auto+ badges.** Five more automatic badges need a detail nothing recorded
before, so each comes with a small capture change behind
`COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED` (off by default; capture starts when
it is switched on and is never backfilled):
- `profile.complete` (`community.profile_complete`, a state rule): a bio of 40
  or more characters and a photo the member set themself.
  A `community_chat.MemberPhotoChoice` row (one per member, `chosen_at`) is
  written by `PATCH /community-chat/account/` when the photo changes (deleted
  when it is removed); a photo copied from Slack never writes one. It moves
  with an account merge when the target has none and is deleted with an
  erased account.
- `hack.team` (`events.hackathon_team`): one
  `generic_hackathons.GenericHackathonTeamJoin` or `hospital.TeamJoin` row per
  (team, member), written by the `members` change signal (leaving and
  rejoining keeps the first time), or leading a generic team (from its
  creation).
- `hack.diagnosis` (`events.health_hack_diagnosis`) starts from the fixed,
  timezone-aware `HEALTH_HACK_BADGE_ELIGIBLE_FROM` rollout instant. Set it
  when the game and signed-in Chat confirmation are ready. An empty value
  disables claims. A correct guess made after that instant in an open case
  lets the game Worker exchange its signed browser participant for a
  15-minute ticket at `POST /api/v1/hackathons/hospital/sim-guess/link-ticket/`
  using its existing Health Hack service key. Chat submits `{ticket}` to
  `POST /api/v1/hackathons/hospital/sim-guess/link/` with the member's own
  session. Confirmation binds the stored guess to that member, once per case,
  and records `user_claimed_at`. Only that member can replay the confirmation.
  Prize registration remains anonymous and independent of badge claims.
- `startup.details` (`founder.startup_details_confirmed`, a state rule):
  `startup_onboarding.confirm()` saves `confirmedBy` (the confirming account's
  id) next to `confirmedAt`. Confirmations from before the switch name nobody
  and never count.
- `event.rsvp` (`events.registered`): an approved, not removed CRM
  registration whose contact is linked to an account with a verified email
  (rule code only; a contact matched by email alone never counts).

None of the five is reversible. The new join rows and the guess link are user
relations, so account merge and erasure refuse an account that has them (as
they already do for hackathon team membership) until a reviewed disposition is
added.

**Member badge endpoints.** Under `/api/v1/community-chat/volunteer/badges/`,
for the signed-in member's own rows only (404 `badges_disabled` unless
`COMMUNITY_CHAT_BADGES_MEMBER_API_ENABLED` is on, off by default):
- `GET unseen/`: `{badges: [{key, id, name, track, reason, tier, unit,
  awarded_on}], catch_up: {count} | null}`. At most 10 awarded grant and tier
  rows from the automatic and approval-linked paths without `seen_at`, oldest
  first. Backfilled grants are never listed one by one: `catch_up.count` counts
  them for one "we've caught up your badges" notice. Reviewed-import rows never
  appear.
- `POST acknowledge/` `{keys: [...], catch_up: bool}` (at most 50 keys): sets
  `seen_at` on the caller's own named rows, and on every backfill row when
  `catch_up` is true. Returns `{acknowledged: n}`; other people's keys are
  ignored.
- `PATCH <badge_id>/visibility/` `{visibility: "shown" | "hidden" | "default"}`
  on the caller's own awarded grant (404 `not_found` otherwise). Returns `{id,
  visibility, hidden}`, where `hidden` means other members can't see it now.
  The owner's profile badges carry the same `hidden` (a private badge is hidden
  until shown).
- `GET next/`: Still to earn, up to 6 `{id, name, track, criterion, tier, unit,
  progress: {current, target} | null}`. Automatic badges only: held tiered
  badges with a next tier first, then badges not held, in catalogue order.
  Founder badges only for people with an open startup, mentor badges only for
  mentors, volunteer badges only for members in the volunteer programme. Staff
  and other members who can't earn automatic badges get an empty list.

**Badge reveal.** With `COMMUNITY_CHAT_BADGE_REVEAL_ENABLED` on, a valid
`COMMUNITY_CHAT_BADGE_REVEAL_FROM` (an ISO time with a zone; empty means never)
and the member API on, grants and tiers that the automatic or approval-linked
paths write from that time arrive **face down**. Everything older, backfilled
or imported stays face up and never pays. A face-down badge is left out of the
member's profile badges (their own and everyone else's; MLAI admins looking at
someone else still see it) and out of `unseen.badges`, so nothing names it
before the flip. All off by default.
- `unseen/` adds `face_down` (cards waiting) and `face_down_new` (not
  announced yet). `POST acknowledge/` takes `face_down: true` to mark them
  announced after the apps show their one nudge.
- `GET board/`: `{face_down: [{key, track, tier}], to_earn: [{id, name,
  track, criterion, mode, tier, unit, held, progress}], counts: {face_down,
  to_earn}, points}`. Card keys are opaque row ids. A tiered badge is one card
  per tier; its base grant turns over with the first tier. `to_earn` lists
  every badge for the member's audiences that they don't hold (or the next
  tier of one they do), with progress for the first 12 automatic ones.
- `POST reveal/` `{keys: [...]}` (at most 50 card keys) or `{all: true}`:
  flips the caller's own cards and returns `{revealed: [{key, id, name, track,
  criterion, reason, tier, unit, awarded_on, roo}], roo, wallet_balance}`.
  Other keys are ignored, so a repeat pays nothing. With
  `COMMUNITY_CHAT_BADGE_REVEAL_POINTS_ENABLED` on, each card pays its
  catalogue `reveal_band` once (starter 2, bronze 5, silver 15, gold 40,
  legend 100 Roo; a tiered badge's later tiers step up one band, automatic
  badges no higher than gold) as a `BADGE_REVEAL` wallet credit keyed by the
  receipt. These awards count toward level. A revoked badge keeps its Roo.
- 404 `badge_reveal_disabled` while the switch is off.

**Confirm-badge nominations.** The eight Confirm badges (`event.lead`,
`event.speak`, `community.connect`, `content.teach`, `build.finalist`,
`community.welcome`, `event.suggest`, `studio.apply`; catalogue `mode:
"confirm"`, no rule) are earned only through a nomination and a second
person's approval. Roo's `@Roo badge @person <badge id> for <reason>` calls
`POST /api/v1/community-chat/volunteer/internal/badge-nominations/` with the
strict Roo key (`X-API-Key: ROO_API_KEY`) and `{nominator_slack_user_id,
member_slack_user_id, badge_id, reason, idempotency_key}`. Slack ids resolve to
active accounts through the account's `slack_id`, an active points-admin row,
or a verified identity link (never an email). The nominator needs an MLAI
admin role (superuser, admin or committee). Answers: 201 `{outcome:
"proposed", proposal_id}` (200 for a redelivered `idempotency_key`), 200
`{outcome: "exists"}` when the member holds the badge or has an open proposal,
or `{error}`: `not_permitted`, `nominator_not_found`, `member_not_found`,
`self_nomination_forbidden`, `unknown_badge`, `not_confirm_badge`,
`invalid_reason` (3 to 500 characters), `invalid_idempotency_key`,
`ineligible`, `badges_disabled` (503 unless
`COMMUNITY_CHAT_BADGES_NOMINATIONS_ENABLED` is on, off by default). The reason
is stored only as the proposal's admin-only `nomination_note` (Badge proposals
shows it); the public reason is the catalogue template. The nominator cannot
decide their own nomination.

**Approve and Skip from the daily report.** With
`COMMUNITY_CHAT_BADGES_SLACK_DECISIONS_ENABLED` on (off by default) and
`BADGE_ACTION_SIGNING_SECRET` set (at least 32 characters, shared with Roo),
each "Waiting for approval" card in the report gets Approve and Skip buttons
beside Review. Each button value is a token signed for that one recipient's
Slack id, that proposal and that decision, and lasts 72 hours (format in
`community_chat/volunteer/badges/actions.py`, kept in step with Roo). Roo
checks the button, then calls
`POST /api/v1/community-chat/volunteer/internal/badge-proposals/<proposal id>/decision/`
with the strict Roo key and `{slack_user_id, decision, token}`. The backend
checks the token again (it must name this proposal, this decision and the
person who clicked), resolves the clicker to an active account the same way
as nominations, and then makes the same checks as Badge proposals in the admin
app: an MLAI admin role, and neither the member nor the nominator. Answers:
200 `{outcome: "awarded" | "skipped"}` (repeating the same decision changes
nothing), or `{error}`: `invalid_token`, `expired_token`, `account_not_found`,
`not_permitted`, `self_approval_forbidden`, `nominator_cannot_approve`,
`not_found`, `already_decided` (409), `ineligible`, `held_back` or
`recognition_reversed` (409), `badges_disabled`
(503). Without the switch the report keeps its Review links only.

**Daily badge report delivery.** Once the report is built, the daily job writes
one `roo.StaffDigestDelivery` row per recipient (key
`staff-digest:badges:{user_id}:{local_date}`; `skipped` with
`no_slack_identity` when Roo has no Slack ID for them). Recipients
(`badges/recipients.py`) are the owner accounts in
`BADGE_DIGEST_OWNER_ACCOUNT_IDS`, the Community portfolio and anyone who opted
in, minus anyone who muted it, kept only for active accounts whose MLAI admin
role is superuser, admin or committee (portfolio leads and partners never get
it). The Slack ID is the account's own `slack_id`, else its active points-admin
row's (never the `account:` placeholder, never an email lookup). If nobody, or
no owner, can receive it, the job returns `partial` with `reason`
`no_reachable_recipients` or `no_reachable_owner` and posts one line to
`CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID`. The scheduler runner
`volunteer_badges_digest_delivery` (`badges/delivery.py`) sends at most 20 DMs a
tick within a 20-second budget, as Public Roo only (`auth_test` must match
`public_roo_target()`, and the DM channel must start with `D`). It re-checks
that each person is still a recipient just before posting. Rate limits retry
with backoff (five attempts, then `failed_exhausted`); an ambiguous send is
`unknown` and never repeated. Yesterday's rows still go out until 12:00
Melbourne, then end `failed_exhausted` (`day_expired`). The next report's
"Needs attention" line counts yesterday's outcomes. Off unless
`COMMUNITY_CHAT_BADGES_DAILY_ENABLED`.

The digest shows how many public Slack and native Chat rooms reached the
Melbourne midnight cutoff. Incomplete coverage is reported as provisional.
New grants show the catalogue criterion and, for staff, the stored
member-facing award reason. Follow-up evidence can appear in a later digest.
No new award or digest write is required to replay or inspect source evidence.

Set `BADGE_DIGEST_RECIPIENT_ACCOUNT_IDS` to override the default recipient
set with exact linked MLAI account IDs. A named account still has to be
active, have a linked Slack identity to receive a message, and have no mute.
Only the usual admin roles receive member names, case-specific reasons and
admin controls. Other named accounts receive aggregate results and badge
criteria. Configure at least one eligible owner in that set for preflight.

Before go-live, run `manage.py badge_digest_preflight`. It checks Public Roo's
identity and opens (never posts to) each recipient's DM, then prints counts only:
`recipients`, `reachable`, `no_slack_identity`, `dm_open_failed`,
`owner_reachable` and `ready`. Turn the daily flag on only when `ready` is true.

**Admin badge proposals.** With the daily flag on, MLAI admins (superuser,
admin, committee) get the `badge_proposals` Admin section and these routes under
`/api/v1/community-chat/admin/badges/` (404 `badges_disabled` while it is off):

| Route | Behaviour |
| --- | --- |
| `GET proposals/?status=proposed&focus=<uuid>` | Up to 50 open proposals plus `total`. An optional open target from a Review link is shown first. The remaining rows sort by oldest. Rows include `id`, `member` (`name`, `profile_id`, `avatar_url`), `badge` (`id`, `name`, `track`, `private`), `nominator_role`, `evidence_url`, `reason`, `proposed_at`, `awarded_on`, `version`, `can_decide` and `blocked_reason`. |
| `POST proposals/<uuid>/` | `{"decision": "approve" \| "skip", "version"}` gives `{"outcome": "awarded" \| "skipped"}`. Refusals: 403 `self_approval_forbidden`, `nominator_cannot_approve` or `not_allowed`; 404 `not_found`; 409 `version_conflict`, `already_decided`, `ineligible`, `held_back` (the member's badge was revoked and may not come back) or `recognition_reversed` (the linked approval was reversed). These three leave the proposal open. Deciding the same way twice is harmless. |
| `GET recent/?date=YYYY-MM-DD&badge=<id>` | Grants and tier-ups in that report's window (every source except the backfill, up to 200, plus `total`), and while in shadow that day's "would have awarded" names (`shadow: true`). |

The report's "Review" buttons link to `#/admin/badges/proposals/<id>`, and its
"and N more" links to `#/admin/badges/recent?date=&badge=`.

**Inventory, backfill and dating (run by hand, never by the scheduler).** Each
step needs the owner's OK naming the action and target (02 §5.3).

- `manage.py badge_receipt_inventory` prints JSON counts only (batches by the
  first 12 hex characters of their plan digest with first and last dates and
  the cut-off, grants by source, holders per badge, dated and undated grants,
  proposals and tiers by status, unpublished members with earned Roo,
  unreconciled members, ineligible members by reason, staff badge holders and
  total holdings). It runs `READ ONLY` on PostgreSQL and always rolls back.
- `manage.py backfill_volunteer_badges --rules all|<id,...> --until <ISO ts> [--since <ISO ts>] [--out DIR] [--allow-short-shadow <id,...>]`
  is the dry run (the default). `--until` must be a fixed time in the past with
  a time zone. Each rule needs 14 distinct Melbourne dates with a completed shadow scan at its current version.
  Check the aggregate counts and shortfalls with `manage.py badge_shadow_status --rules all` or a comma-separated set of rule IDs.
  The daily job records a date after the rule drains all pages successfully. A retry later on the same
  day can complete it even after the digest was delivered. Live or paused passes, old versions, and
  historical reports without completion evidence give no credit. Rules awaiting the required dates are refused
  unless named in `--allow-short-shadow`. First apply checks the same rule versions again.
  A named exception must also be explicit on first apply. Replays of already applied rule evidence under the exact
  reviewed SHA remain idempotent after the daily records expire. The backfill-only `approval_history`
  rule (past human approvals of the seven approval-linked actions, `fix_bug`
  without the merged tick as proposals) is exempt. It writes nothing to the
  database and three private files (mode 600) to `--out`
  (default `/tmp/badge-backfill/`): the plan `badges-backfill-<UTC>.json`
  (canonical bytes: the same data gives the same sha256), its evidence CSV and
  `dating-<UTC>.json`. stdout has counts and the sha256s only.
- `--notify-owner --plan <file>` sends each owner in
  `BADGE_DIGEST_OWNER_ACCOUNT_IDS` one Public Roo DM with the counts and the
  full sha256 (a `StaffDigestDelivery` row with
  `notification="badge_backfill_review"`, keyed on the sha, so it is never
  sent twice). No names.
- `--apply --plan <file> --sha256 <hex> --reviewer-id <owner> [--batch-size 200]`
  refuses a different sha, another community, any changed rule version and a
  reviewer without `can_publish`. It writes `source="backfill"` grants, tiers
  and proposals with `evidence_sha256` and `reviewer_id`, one transaction per
  batch. A rerun continues safely. `ineligible_now` counts members who are no
  longer eligible, and `evidence_changed` counts candidates whose reversible
  entitlement disappeared before apply. Use `base_awards` and `tier_awards`
  to reconcile created and reactivated rows independently, including a base
  grant created with its first tier. Apply sets each initial
  `BadgeRuleState.live_from` to the plan's `--until`. It preserves cutovers
  that have already been armed.
- `manage.py date_volunteer_badges --plan dating-<UTC>.json [--apply --sha256 <hex> --reviewer-id <id>]`
  previews by default. It dates only awarded, undated grants whose date is no
  later than the grant's own day, and sets only `awarded_on`,
  `awarded_on_source`, `dated_by` and `dated_with_sha256`.
- `manage.py revoke_volunteer_badge --batch-sha256 <sha> --reason-code <code> --actor-id <account> [--apply]`
  withdraws one backfill batch: only rows with `metadata.source="backfill"` and
  that sha (grants and tiers revoked with `backfill_batch_withdrawn`, the
  batch's open proposals skipped). It does not set `manual_revoke`, so a
  corrected backfill or a live rule can bring them back.

**Account merge and erasure.** `cleanup_users` moves the source's grants, tiers
and proposals to the target. Grants dedupe on badge and tiers on badge and
threshold: the awarded row with the earliest `awarded_on` keeps the target's
key, and the other is kept revoked with `revoked_reason="account_merge"` under a
`volunteer-badge-merged:` key. Proposals are renumbered after the target's, and
an open duplicate is closed as `skipped`. `nominated_by`, `approved_by` and
`revoked_by` in other badge rows point at the target. Portfolio memberships move
with a moved Points Admin row; when the target already has one, the source's
active portfolios are copied to it, ended on the source, and the source row is
kept unlinked and inactive. Report subscriptions move unless the target has its
own, editor references are repointed, and report deliveries are dropped. Account
erasure deletes the account's badge rows (only when they are its only receipts),
report subscriptions and deliveries, and nulls the editor references. Profile
publications, reviewed counts and volunteer state still block both paths until
they get their own reviewed disposition.

## Admin Member progress

`GET /api/v1/community-chat/admin/member-progress/` reads the current cohort of
eligible MLAI Slack and Chat members with qualifying earned Roo or an awarded badge. It uses the same
verified account and device binding as the Chat admin console. An active
account-linked admin or superuser sees `member_progress` in Admin access.
Locations and all requests with a region filter additionally require
`member_progress_locations`. That section requires an active membership of the
Community portfolio (on an active points-admin row) or explicit
committee-authorised enrolment in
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

Current badge holdings read every awarded grant, published or not, and members
who hold a badge join the cohort even without earned Roo. Each badge carries
`private` and `source` (`import` for reviewed import grants). The overview
reports `badge_holders` and `profiles_published` separately. Its summary splits
`members` into `wallet_earners` and `badge_only_members`. Member explorer summary
figures include all matching members before pagination. Location summaries expose
`current_levels_known` and `level_gain_coverage`. The legacy location field
`levels_known` retains its comparison-denominator meaning. `badges_published` is an alias of `profiles_published`. Dated tier rows count as activity. Dated reporting uses a
trusted `awarded_on` value only. New reviewed import manifests may supply that
optional `YYYY-MM-DD` achievement date beside the badge's reviewed evidence
reference. The receipt's import time remains the publication timestamp.
Historical grants with no verified date remain visible in holdings, and
unknown badge periods are nullable. Emerging-leader entries require two
different awards in the qualifying order within 90 calendar days.

Co-working figures read `CoworkingBooking` on the booked-for date, using Roo's
active `booked` status and including historical free-day bookings. Each person
can contribute once per day. The overview uses the monthly chart's calendar
range, and Locations uses the selected region and rolling window. A member's
declared base supplies their region. The booking location is irrelevant to
that attribution. Booking counts provide a separate activity measure.

See [Public Chat badge evidence](volunteer-relay-badges.md) for the eight relay badge rules, collector service contract, privacy epochs and scoped release procedure.


## Native public room badge evidence

Set `COMMUNITY_CHAT_BADGE_RELAY_TENANT` to the approved native relay tenant UUID, `COMMUNITY_CHAT_BADGE_RELAY_PUBKEY` to that relay’s x-only public signing key, and `COMMUNITY_CHAT_BADGE_RELAY_DISCOVERY_FROM` to a fixed, timezone-aware prospective policy start. The backend community, relay community label and tenant must agree. A deployment can still use `COMMUNITY_CHAT_BADGE_RELAY_CHANNELS` for individually proven existing public intervals. Production badge grants and the daily job keep their separate release controls.

The collector uses the internal service bearer on the following paths under `/api/v1/community-chat/volunteer/internal/`.

| Path | Durable effect |
| --- | --- |
| `badge-relay-withdrawals/` | Records the latest end of a room's public interval. A withdrawal can arrive before its first scope and blocks delayed older enrollments. |
| `badge-relay-scopes/` | Verifies the pinned relay's NIP-01 kind 29878 signature, claimed tenant, community, public room type, policy start and source identifiers. Stores the current actorless native room binding. |
| `badge-relay-facts/` | Resolves eligible signed source metadata to canonical human accounts at the event time. Keeps new room creation restricted to its attested original event ID and birth timestamp. |
| `badge-relay-health/` | Acknowledges a complete scan through the reported time against the current public interval and room type. |

The exporter sends withdrawals before scope attestations, then facts and completed scan records. The first trusted observation of a current room establishes its public baseline. A newly admitted native public room can instead establish its signed creation event and server birth time. A reopened room starts a fresh interval after the recorded withdrawal. The Pulse binding requires the matching canonical discussion UUID and root, and its award additionally requires a published, public local startup update. Project binding changes restrict eligible Git evidence to the period covered by that binding. The scheduler checks the applicable public rooms for each Melbourne date. A room added later contributes only when its own public evidence covers the evaluation period.

The Slack collector uses authenticated event callbacks for immediate changes.
Its bounded history sweep starts at the last completed frontier with a 36-hour
overlap and rechecks the room before accepting message data. The first sweep,
or a rebased verified room interval, starts at the verified public opening.
Cleanup only removes evidence from the part of history the sweep can verify.
Directory and room sweeps are due again by the next Melbourne midnight so
the report can verify the preceding day.

### Configure and check public room coverage

1. Migrate the shared `community_chat.0025_badge_public_room_scope` table under the approved release plan. Keep the capture time and confirmed existing public intervals in the release record. Verify the deployed Chat relay, its scoped read-only exporter login, the Django web process and the scheduler revision. The source relay runbook in `deploy/mlai/badge-relay/README.md` describes the tenant discovery policy and filtered reader grants.
2. Configure the public native policy described above and provision the collector bearer in the two service environments. Both sides independently pin the same signer. On a completed scan, the exporter sends the exact scoped inventory proof to `badge-relay-directory/` after scope, fact and health delivery. Kind 29879 covers the tenant, cutoff, room count, room UUIDs, types, exact public epochs and current scope proof IDs. The backend verifies that its own set matches. A signed empty directory is a measured result. A partial census, stale directory, changed scope set or missed eligible room holds the shadow-day observation.
3. For Slack, configure the approved workspace service app with `MESSAGE_SYNC_SLACK_APP_ID`, `MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID`, the linked bot token and, where set, the pinned `SLACK_BRIDGE_BOT_USER_ID`. Enable `COMMUNITY_CHAT_BADGE_SLACK_ENABLED` for the scheduler and verified Slack callback process. Enable `COMMUNITY_CHAT_BADGE_SLACK_AUTO_JOIN` for the approved public-channel join policy. Check the app manifest allows listing and joining public channels and reading the intended public message history. The bot verifies its actual workspace and account before scanning. Capture covers active internal public Slack channels. The importer excludes private, archived, externally shared, DM and multi-party DM sources. Existing rooms start at the first trustworthy observation. Slack timestamps date member joins and messages. At ingestion and replay, the verified workspace identity and any verified Roo-to-Founder association identify the member. A conflicting prior binding at the event time, an unrelated claimant of a stored event or an unresolved identity withholds the fact. Native signing keys are verified against their binding at the event time.
4. Run `python manage.py badge_room_coverage` or select `--provider native` or `--provider slack`. It returns JSON with aggregate counts only. Inspect the last complete directory time, earliest and latest public scope dates, and oldest and newest completed scans. `known_open` counts the most recently established open scopes. Its `readable`, `pending` and `stale` counts partition those scopes at the current Melbourne midnight cutoff. A confirmed current scan counts as readable. An initial scan or missing read access is pending. Expired authority or a lagging completed scan is stale. Withdrawals and unconfirmed explicit native configuration are reported separately. A Slack thread-history gap is an additional claim-specific shortfall. A disabled provider can still retain an earlier measurement.
5. Use `python manage.py badge_shadow_status --rules all` to review actual completed Melbourne dates and coverage at the current rule versions. Verify a quiet-day result and the next real interaction on the relevant public surface. Keep the capture, shadow, reviewed backfill and live award controls separate during rollout.

## Admin MLAI Wrapped stats

`GET /api/v1/community-chat/admin/wrapped-stats/?year=2026` and
`python manage.py export_wrapped_stats --year 2026` build one calendar year
(Australia/Melbourne) of MLAI Wrapped stats as media-intel's stat-sheet CSV:
comma-separated, `Name` first, then stat columns (at most 30). Both are
read-only. The endpoint uses Member progress's gate (`member_progress`), so it
needs an account-linked admin or superuser on a verified installation, and
answers with `Cache-Control: no-store`.

| Query / option | Values |
| --- | --- |
| `year` / `--year` | Required. 2025 up to the current Melbourne year. A running year stops at the request time. |
| `scope` / `--scope` | `committee` (default: active `PointsAdmin` rows with role `committee`), `members`, or `all` (the whole Member progress roster) |
| `member` / `--member` | An MLAI Chat public profile ID, repeatable (the endpoint takes up to 100). Selects `members`. |
| `--name PROFILE_ID=NAME` | Command only. A confirmed name for one member, overriding the lookup below. |

People, ranks, badges, volunteer check-ins and co-working days come from
the Member progress roster and loader, so the two reports agree on who a
member is. Each member's name is, in order: an override, their own MLAI Chat
profile name, then the account's first and last name. media-intel matches `Name` exactly (ignoring case and spacing), so
names are reviewed before upload. Members with the same name stay as separate
rows and are listed under `review.name_collisions` for one-by-one handling;
`review.needs_name` lists members with no usable name, and
`review.pending_ranks` lists members whose rank name is pending a committee
decision. The response's
`review` and `selection` and the command's stderr name profile IDs. The CSV
itself never carries emails, account IDs or profile IDs.

Roo points are split as `community_chat/wrapped_stats.py` defines:

- **Roo points earned**: wallet credits for contributions, rewards and prizes.
  This is the only Roo total on the sheet.
- Paid points (committee weekly remuneration and mentor session payouts) and
  purchased top-ups are excluded and never appear on the sheet.

**Volunteer hours (est.)** includes only volunteering activities. Prizes and
founder updates advance the level without adding hours. The estimate uses
logged manual-time minutes where they exist
(from 2026-11-21) and otherwise 10 minutes per Roo point. Events attended are
distinct Luma events with a CRM check-in, joined by account or account email.
**Monthly updates shipped** counts approved monthly startup updates, so a
founder can ship several in one month. Mentoring counts completed sessions
given and received. Monthly updates shipped and Mentoring sessions received
repeat facts that the private monthly-update (`pulse.*`) and mentee
(`mentee.done`, `mentee.booked` and `mentee.variety`) badges hold, so each shows only when the member published their
profile and lets others see at least one badge of that family (a private
badge they chose to show, never one they hid). Otherwise the cell is empty. Badges earned and Latest badge use only badges other
members can see, for members who published their profile: private badges the
member hasn't chosen to show and badges the member hid are left out. The
publication requirement is stricter than the members-only profile view, which
shows badges whether or not the profile is published, because a Wrapped sheet
feeds a shareable video that leaves the member community. They
count badges awarded (or, when undated, recorded) in the year. Busiest month
counts days with earned Roo credits, volunteer check-ins, co-working bookings,
visible badges and event check-ins; paid points and purchases don't count. Rank names
come from the volunteer ladder. The three names still awaiting a committee
decision (`PENDING_RANK_NAMES` in `community_chat/volunteer/ladder.py`) are
kept, and each member holding one is listed in the review as "rank name
pending committee decision". A zero leaves the cell empty, so media-intel shows no card
for it. The `… standing` columns give "Top N%" within the exported group only.
media-intel accepts at most 5,000 rows; a larger selection returns a 400 (the
command exits with an error) asking for a narrower scope.

### Send to media-intel

`POST /api/v1/community-chat/admin/wrapped-stats/media-intel/` builds the same
sheet and uploads it to media-intel as a stat sheet in one step, so an admin
doesn't download and re-upload the CSV. It uses the same gate, the same
parameters (as a JSON body: `{"year": 2026, "scope": "committee", "member": []}`),
the same columns and the same privacy rules as the export above, and answers
with `Cache-Control: no-store`.

The sheet is named `MLAI Wrapped <year> - <group>` (`Committee`,
`Selected members` or `All members`). A `201` returns the export's fields
except `csv` (`year`, `scope`, `as_of`, `selection`, `columns`, `rows`,
`review`, `notes`) plus `media_intel`: the stat sheet's `id`, `name` and
`rows`, the row names media-intel `matched` to someone in its People,
`unmatched` (nobody has that name) and `ambiguous` (more than one person has
it), `without_name` (CSV line numbers) and `repeated` names. media-intel never
guesses a match; fix names in the sheet's source or in media-intel's People
and send again, which creates a new sheet.

media-intel accepts personal access tokens only on its MCP endpoint, so the
backend calls the `upload_stat_sheet` tool with one JSON-RPC `tools/call` POST
to `<MEDIA_INTEL_BASE_URL>/api/mcp`. media-intel saves the sheet in one
transaction: a refused upload saves nothing.

| Setting | Meaning |
| --- | --- |
| `MEDIA_INTEL_BASE_URL` | media-intel's origin, for example `https://media-intel.example` |
| `MEDIA_INTEL_WORKSPACE_ID` | The media-intel workspace UUID that receives the sheets |
| `MEDIA_INTEL_ACCESS_TOKEN` | Secret. A media-intel personal access token (`mi_pat_…`) of a workspace editor or owner with access to the whole workspace, at the token's suggest level or above. Never logged or returned. |
| `MEDIA_INTEL_TIMEOUT_SECONDS` | Request timeout, default 20 |

Errors answer `{"error": <code>, "message": <admin-facing text>}`:

| Status | `error` | Meaning |
| --- | --- | --- |
| 503 | `media_intel_not_connected` | A setting above is missing. Nothing is read or sent; the CSV export still works. |
| 400 | `media_intel_sheet_too_large` | The CSV is over media-intel's 1 MiB limit. Nothing is sent. |
| 502 | `media_intel_unauthorised` | media-intel rejected the token. Nothing is saved. |
| 502 | `media_intel_refused` | media-intel refused the sheet, with its reason. Nothing is saved. |
| 502 | `media_intel_unavailable` | media-intel couldn't be reached or answered with a 4xx status (nothing saved), or answered with a 5xx status or unreadably (the sheet may have been saved: check before sending again). |
| 504 | `media_intel_timeout` | No answer in time: the sheet may or may not have been saved, so check media-intel's stat sheets before sending again. |

Validation and gate failures answer as the export does (400 and 403).
