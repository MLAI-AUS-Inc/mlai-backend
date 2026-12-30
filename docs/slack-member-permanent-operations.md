# Permanent Slack member strategy

This document specifies the permanent strategy. A merged source change does not
prove its production deployment; release evidence records exact running sources.

## Runtime contract

Community rooms retain their UUIDs, open audience and history. Members rooms use
current authorized Slack members and all verified devices within the 1,000-key
room limit. Existing consent is retained. Private, archived, excluded, held and
Slack Connect sources remain closed.

Every ordinary channel content read and callback requires current member read
authority. No-reader or uncertain membership means a recoverable hold with
checkpoints retained. A newly available reader resumes through the normal worker;
a changed consent/OAuth/membership scope restarts its cursor safely. Provider
cooldowns choose another eligible reader or delay work, never the bot.

Linked members post as themselves. Approved active, verified, AI-consenting
unlinked accounts retain bot posting. Edits, deletes and reactions preserve the
original actor. Bot posting also requires a current channel member for source checks,
mention validation and uncertain-write reconciliation. Losing that reader holds
the request; choosing another reader never changes the recorded bot posting actor.
Neither cleanup nor recovery replays an uncertain write or
changes its immutable request.

The former four rollout variables are no longer inputs. Keep production
`MESSAGE_SYNC_ENABLED=true`, `SLACK_OWNER_INVENTORY_ENABLED=true` and
`COMMUNITY_BRIDGE_PRODUCTION_ENABLED=true`. The optional
`SLACK_MEMBER_CHANNEL_ALLOWED_IDS` restriction remains supported. Retire old
repository/environment variables only after every last consumer is upgraded.

## Health and recovery

Run `python manage.py message_sync_status --check --local-worker` in the current
bridge worker, then inspect the normal content-free status report. Verify all
required lanes, current reader holds, retry cooldowns and backlog trends. The
Community report is read-only and covers current mappings, without a frozen
fifteen-channel comparison cohort or fabricated observation duration.

For delayed public messages, inspect `community_verification` in the full
`python manage.py message_sync_status` output. The `held_callbacks` count
and `oldest_held_callback_age_seconds` cover encrypted inbox rows waiting for
Community source authority, including rows waiting for a reader. The
`pending_jobs` count and `oldest_job_age_seconds` measure eligible channel
checks from their first request, including leased and delayed retries. Many
callbacks can share one check. Compare these values with reader holds,
provider cooldowns, local deferrals and reported Slack rate limits before
changing budgets. A healthy heartbeat alone cannot establish timely delivery.

For a live sample, compare Slack's message timestamp with inbox receipt,
delivery creation, availability and relay receipt in the intended active room.
Exclude history imports and report any missing destinations separately. An
unchanged availability time does not tell you when a worker claimed the job.
Avoid recording message text, access tokens or private room IDs.

The public worker fills up to four delivery slots. It checks for work in
other rooms while a slow send occupies a slot. Existing leases still order
each room. For private callbacks, a successful source check may omit the
latest activity time. In that case the staged worker keeps activity unknown
and continues the membership and device checks without repeating the source
request. Directory discovery can still request missing activity separately.

After five minutes without a fresh public observation, an authenticated
member callback can wake one foreground `conversations.info` check per room.
One history slot checks this queue first. Other rooms continue to rotate
during a hold. A successful check refreshes metadata only. The inbox retries
delivery with current permissions, and history still reconciles missed events.
Older Community registrations can omit the destination workspace label when
the configured Slack workspace, source channel and Chat room UUID are valid.
Preserve those registrations and their message links during recovery.

See the [Slack sync plan](../plans/2026-12-14-slack-live-sync.md) for the
release checks, delivery latency target and rollback procedure.

`MESSAGE_SYNC_ENABLED=false` is the existing incident processing pause, not a
rollout strategy. Apply an explicitly authorized pause coherently to all
consumers; preserve privacy reductions, queued work and receipts. Resume with the
same identities and current member authority. Routine cleanup deployment keeps
processing enabled. Prefer a compatible image rollback or forward fix that
retains enabled member behavior; an obsolete bot-mode variable cannot restore a
removed implementation.

Historical comparison receipt decoding stays until retained data no longer needs
it, including privacy purge. Do not delete queues, receipts, snapshots or room
registrations as code cleanup. No database migration is part of this change.

## Release evidence and remaining cleanup

Desktop 0.5.57 and internal TestFlight 1.0.0 build 97 contain the Members protocol
and delivery changes. Build 97 has not been submitted to public App Store review.
The owner passed desktop smoke checks and waived/deferred iOS/human checks; the
latter remain unperformed. A separate desktop release carries the subsequent
ctutils security patch. Server strategy removal changes no client protocol.

The owner requested expedited all-on cleanup on 23 October 2026. The earlier
seven-day comparison and fourteen-day stability gates were superseded, not passed.
Full relevant tests, exact-source release verification, registry preservation,
worker health and control continuity still supply the operational evidence.

Content, directory, display metadata, file previews and retained co-working
mention enrichment now use current member authority. Legacy thread/avatar/mention
replay commands are removed; [bounded repair](slack-member-repair.md) queues work
for the same durable worker. The duplicate reconciler service, comparison writer,
comparison reports and rollout choices are removed. The closed historical receipt
decoder remains for retention and privacy purge.

Deployment completion still requires a coordinated backend/relay/adapter backup,
recorded restore verification, the obsolete reconciler's absence, healthy current
workers and removal of obsolete environment inputs after all consumers upgrade.
Audit Slack bot subscriptions separately against remaining consumers. Keep
independent Roo/co-working consumers, app-level authorization metadata and bot
posting credentials. These are supported features, not legacy content readers.
