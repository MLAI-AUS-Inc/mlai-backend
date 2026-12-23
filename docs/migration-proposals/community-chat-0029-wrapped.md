# MLAI Wrapped self-serve schema proposal

File `community_chat/migrations/0029_wrapped.py`, depending on
`community_chat.0028_channel_section_override`. It backs the member Wrapped
endpoints in [`community-chat-wrapped.md`](../community-chat-wrapped.md).

- Create `WrappedRequest` with a UUID primary key and a foreign key to the
  account (cascade). It holds the year, state, the name at opt-in, the optional
  pixel-character choice, the consent wording version, the photo attempt count,
  storage references (object key and generation) for the photo, video and
  poster, the photo's deletion deadline, the stats and badge snapshot, the
  public share code (unique, null while sharing is off), view, invitation and
  report counters, the failure code and message, the pending admin alert kind
  and timestamps. A conditional unique constraint allows one row per account
  and year that is not withdrawn. Indexes cover the admin queue
  (`state`, `created_at`) and the photo deadline.
- Create `WrappedEvent`, an append-only record of who acted on a request
  (request foreign key with cascade, actor foreign key set to null on deletion,
  kind, small detail object, time). It holds no photo, name or stat.
- Create `WrappedCleanup` with a unique storage prefix and a due time. Rows
  survive the request and the account, so private media is still removed after
  a cascade.
- Alter `CommunityMemberConsent.purpose` to add the choices
  `wrapped_photo_match` and `wrapped_pixel_character`. Only the choices change.
  The column type and length stay the same, so PostgreSQL runs no statement
  for it.
- These are three new tables with their constraints and indexes. No existing
  row changes and no backfill runs.
- Rollback: turn `COMMUNITY_CHAT_WRAPPED_ENABLED` off, withdraw or delete
  every request so the cleanup worker empties storage, wait for
  `WrappedCleanup` to drain, then reverse the migration, which drops the three
  tables. Consent rows with the two new purposes stay as evidence. Do not
  reverse while objects remain under `wrapped/` in storage.

Approval: on 23 December 2026 the user approved creating this file as
proposed and running its tests against a disposable local SQLite database.
Applying it to any shared, staging or production database is not approved and
needs its own approval of the target migration plan.

The generated 0029 file has SHA-256
`27fc73bcd11055e3ec706d56b98404230fe425b3a0ef6e25bd771d10f08837da`. It applied
cleanly when Django built a disposable SQLite test database from the whole
migration chain. It has not been applied to PostgreSQL.
