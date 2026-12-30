# Slack delivery and channel verification

## Goal and evidence

Aim for normal public Slack posts and replies to reach MLAI Chat within ten
seconds of Slack creation. Measure actual latency, delayed work and any missing
messages separately. The goal applies to eligible messages with a current
reader and healthy providers.

On 14 December the bridge received an Events reply within a second. Its first
633 processing attempts waited for channel verification, then Chat accepted it
about nine seconds after enqueueing. The recorded Slack API counters showed
local deferrals and zero observed rate-limit responses during that interval.
All 69 public creates in the initial 36-hour bridge sample had active relay
matches. This sample cannot detect a Slack message the bridge never received.

## Implementation sequence

1. Verify legacy room identity against the active relay and adapter registries.
   The reviewed mappings for random-and-memes and tech_volunteers have blank
   destination workspace labels. Support that legacy shape using the configured
   Slack workspace, persisted Community mapping and Chat room UUID. Preserve the
   original labels, room IDs, audience, cursor scope and message links. The
   archived room stays excluded. Require fresh provider verification for reads.
2. When an authenticated member callback encounters expired public metadata,
   enqueue one durable verification per room using the existing authority job
   kind. Duplicate callbacks share its lease and retry deadline. Give one of the
   four workers first choice of these jobs, falling back to history when idle.
   Give other workers a different room while that check is due. Keep the
   normal history wake for reconciliation. Avoid parallel discovery for stale
   edits and reactions when a joined reader can perform the pending check.
3. Reuse the current reader, consent, source identity and lease checks for a
   foreground Slack conversations.info request. Stop after verifying metadata.
   Preserve the encrypted callback for the existing idempotent inbox retry.
   A refusal, missing reader, privacy change or Slack Connect response must
   block delivery. Honour local budgets and provider Retry-After across workers.
4. Count a room-specific hold as a scheduling turn so other rooms progress.
   Preserve quota scheduling, attempt limits, cursors and the single active
   lease per room. Keep verification work out of message coverage accounting.
5. Expose pending verification count, oldest wait and held callbacks through
   the existing content-free operator status. Use aggregate counts only.

## Validation and release

- Reproduce a stale callback, an active lease, duplicate notifications, a
  restricted source, an absent reader, provider cooldown and a blocked room
  with many threads competing against a healthy room. Verify one active
  delivery, no duplicate history request, and no false scan completion.
- Run the database-free routing and quota suites. Run the transaction suites
  against authorised disposable databases and check the complete diff. The
  existing schema supports this change.
- Release via normal backend review and checks. Confirm worker health and
  inspect verification age, public delivery status, history progress, local
  deferrals and Slack 429 counters. Compare recent eligible Slack posts and
  replies by source ID against signed active Chat events. Report sample size,
  median, p95, worst delay and unresolved cases. Check a burst and a quiet
  channel after the five-minute proof expires before declaring the goal met.
- If verification fails or an audience changes unexpectedly, pause release
  and use the previous reviewed backend image through the release process.
  Retain inbox rows, consent, deadlines, history and message identities.
  Older workers only claim head, archive and thread work. One-shot checks
  resume on the corrected version.
