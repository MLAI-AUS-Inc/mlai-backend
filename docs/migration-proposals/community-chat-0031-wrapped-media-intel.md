# MLAI Wrapped media-intel maker schema proposal

File `community_chat/migrations/0031_wrapped_media_intel.py`, depending on
`community_chat.0030_personal_social_accounts`. It backs the media-intel maker
in [`community-chat-wrapped.md`](../community-chat-wrapped.md#made-by-media-intel)
(`community_chat/wrapped_media_intel.py`).

**Status: created, not applied to any shared database.** On 28 December 2026
the user approved creating this file as proposed and running the Wrapped tests
against a disposable local SQLite database. Applying it to any shared, staging
or production database is not approved and needs its own approval of the
target migration plan.

The generated file has SHA-256
`1794a7e43fb27c56f4e17fc3303a37ba8216d7385acfec381d1e921e7df7f89a`. Its
PostgreSQL statements match the SQL below. It applied cleanly when Django built
a disposable SQLite test database from the whole migration chain, where
`community_chat.tests.test_wrapped_self_serve` and
`community_chat.tests.test_wrapped_media_intel` pass. It has not been applied
to PostgreSQL.

## Changes

Four nullable or defaulted columns and one index on `WrappedRequest`
(`community_chat_wrappedrequest`):

- `maker`, `varchar(16)`, not null, default `''`. Empty for an operator-made
  request; `media_intel` for one a media-intel show makes. Every existing row
  becomes an operator request, which is what it is.
- `show_id`, `uuid`, null. The media-intel show while one exists.
- `show`, `jsonb`, null. The member-facing slice of the show's last answer:
  ids, bands, events, the queue and the stage. It holds no link, name, score or
  face box.
- `sync_after`, `timestamp with time zone`, null. When the worker next sends
  the photo or reads the show.
- Index `chat_wrapped_sync` on `sync_after`, for the worker's due query.

No other table changes. `WrappedCleanup` is reused unchanged: a media-intel
show still to be withdrawn is recorded as the prefix
`media-intel:wrapped-show/<show id>`, and every show for a request whose start
may have reached media-intel unanswered as
`media-intel:wrapped-show/ref:<request id>` (withdrawn by `external_ref`).

## SQL (PostgreSQL)

What Django 5.2 generates for these operations, in the order
`makemigrations --check --dry-run` lists them (add `maker`, `show`, `show_id`,
`sync_after`, then the index).

```sql
BEGIN;
ALTER TABLE "community_chat_wrappedrequest" ADD COLUMN "maker" varchar(16) DEFAULT '' NOT NULL;
ALTER TABLE "community_chat_wrappedrequest" ALTER COLUMN "maker" DROP DEFAULT;
ALTER TABLE "community_chat_wrappedrequest" ADD COLUMN "show" jsonb NULL;
ALTER TABLE "community_chat_wrappedrequest" ADD COLUMN "show_id" uuid NULL;
ALTER TABLE "community_chat_wrappedrequest" ADD COLUMN "sync_after" timestamp with time zone NULL;
CREATE INDEX "chat_wrapped_sync" ON "community_chat_wrappedrequest" ("sync_after");
COMMIT;
```

On PostgreSQL 11 or later, adding a column with a constant default does not
rewrite the table. The table holds one row per Wrapped request, so the index
builds at once.

## Rollback

Turn `COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED` off and wait until
`process_wrapped --status` shows `shows_live` and `shows_to_withdraw` at zero
(withdraw any request still being made by media-intel, or mark it `failed`).
Then reverse the migration, which drops the four columns and the index.
Reversing while a show is live loses the link to it, and its photo and video
would stay in media-intel until an owner withdraws it there.
