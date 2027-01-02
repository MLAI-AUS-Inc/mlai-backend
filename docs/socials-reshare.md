# One LinkedIn Page reshare after a personal post

The [Socials calendar](socials-calendar.md) schedules the original on the member's LinkedIn account.
A [Zernio LinkedIn reshare](https://docs.zernio.com/platforms/linkedin/posts#repost) needs its
published URL or URN. The Page authors a second post with the original embedded and no commentary.
The arrival time depends on the original finishing publication.

This operator command handles one pair of accounts and one signed Chat post. It installs no
timer, webhook or database migration. Until publication starts, Chat shows only the original.
Use the command for an explicitly authorised reshare. Only run production operations after
approval, with the normal backend release installed. Use the running `web` container, which
has the existing restricted Socials keys. Keep credentials and private arguments out of logs.

Both preparation and delivery check the Page’s [daily slot](socials-calendar.md#daily-slots).
This command cannot override an occupied day. If the Page is already booked,
schedule the reshare for a later free day in Chat once the original has published.

## Prepare before the original goes live

1. Verify the personal profile and intended organisation in Chat and Zernio. Confirm the original
   caption, video, author and time. The actor must be an active MLAI admin, committee member or
   superuser with current publishing rights to both destinations. The personal grant must belong
   to the actor and use a separate Zernio profile from the organisation.
2. Use the numeric Django user ID for `ACTOR_ID`, the signed Chat job's provider ID for `POST_ID`
   and the two Socials account IDs for `MEMBER_ID` and `PAGE_ID`. Set `WHEN` to the exact original
   scheduled timestamp with an explicit offset or `Z`. Run the read-only check.

```sh
python manage.py reshare_social_linkedin \
  --actor-id "$ACTOR_ID" --post-id "$POST_ID" \
  --member-account-id "$MEMBER_ID" --page-account-id "$PAGE_ID" \
  --scheduled-for "$WHEN" --dry-run
```

3. Expect JSON with `status` equal to `prepared`, a UTC timestamp and a signed `digest`. Store the
   digest as `DIGEST` with the same private arguments for the one-shot invocation. It binds the
   source identity, content, attachment references, schedule, actor and target grant. Use a stable
   media URL. The check cannot detect changed bytes served from an unchanged URL.

## Run once at the original's scheduled instant

Arrange the following invocation with an authorised one-shot timer. Use the same absolute instant
as the original and disable automatic restarts. The command will refuse to publish early or ten
minutes or more after that instant. It does not follow a moved post. For a move, disable the old
timer, review the new schedule and prepare again. For cancellation, disable the timer and cancel
the original in Chat before publication.

```sh
python manage.py reshare_social_linkedin \
  --actor-id "$ACTOR_ID" --post-id "$POST_ID" \
  --member-account-id "$MEMBER_ID" --page-account-id "$PAGE_ID" \
  --scheduled-for "$WHEN" --publish --digest "$DIGEST"
```

The command waits for the provider job, checking every 12 seconds. If the key cannot read Jobs,
it reads the signed post instead. It rechecks the actor, both live accounts, destination defaults,
digest and original publication before sending one immediate request. A deterministic signed Page
marker doubles as the [v2 idempotency key](https://docs.zernio.com/v2/posts/create-post).
The command checks for an existing job with that marker before creation and after a lost response.
It sends no replacement when delivery is uncertain.

A successful result includes `status` equal to `published` and the Page's `post_id`. Check both
published posts in the calendar and on LinkedIn. A nonzero exit may mean the provider already
accepted the request. Inspect both queues and live posts before any further action. Letting the
window expire or stopping the timer does not cancel a request already sent.

## Offline test

```sh
python scripts/test_without_database.py community_chat.tests.test_socials_reshare
```

The tests use simulated provider responses. They do not schedule or publish any real posts.
