# Australian AI and MLAI calendars

[Australian AI](https://luma.com/australian-ai) is the primary community directory.
Keep MLAI connected for existing listings, registrations, check-ins and history.
A shared event keeps its original ID and registration URL. Listing an event does
not confer guest access, payment rights or permission to issue coupons.

## Configuration

| Source | Calendar ID | Credential | CRM source ID |
| --- | --- | --- | --- |
| Australian AI | `cal-6pbDQirawtBYeVZ` | `LUMA_AUSTRALIAN_AI_API_KEY` | `australian_ai` |
| MLAI | `cal-gl037DQRq7lOnFs` | `LUMA_API_KEY` | `community` |

1. Verify each key with `GET /v1/calendars/get` before enabling the source. Store credentials in protected deployment settings. Keep `LUMA_LEGACY_SYNC_ENABLED=true` and set `LUMA_CALENDAR_URL=https://luma.com/australian-ai`. The public website has separate Worker secrets and Roo has separate public calendar feeds.
2. Configure both [webhook signing secrets and the existing room installation](managed-channel-sections.md#move-luma-event-rooms-to-australian-ai). Preserve its original scope and community. Apply settings to web, scheduled jobs and workers together.
3. Verify the existing MLAI organisation and Luma connection against the original calendar key. Set `LUMA_COMMUNITY_ORGANIZATION_ID` and `LUMA_COMMUNITY_CONNECTION_ID` to those database IDs. Both default to zero, disabling pairing. Only that matching connection with a matching credential can use both calendars for reporting, Pulse, organisation memory and [ticket attribution](stripe-xero-reconciliation.md). A disconnected or mismatched pin cannot silently select another account. Other organisations continue using isolated connections.
4. Check [Chat Home](community-chat-home.md) and the website against the union of public listing IDs. Check one hosted event on each calendar and one partner listing. Private copies veto public projection. Confirm one room binding per event, a successful [CRM](crm.md) pass and one managing source per guest read. Check existing [discounts](roo-event-discounts.md) without issuing new coupons.

Calendar scans must complete before updating the catalogue. Community event
pickers use a combined cursor. Restart at page one if a previous single-calendar
cursor is rejected. Preserve existing consent and suppression history. This
transition does not import subscribers, send invitations or transfer events.

## Rollback and retirement

To roll back, keep legacy sync enabled, remove the primary key and
`primary_calendar_id` together, restore the original public URL and restart the
affected services. Disable the new webhook if rolling back its verifier.
Restore the website and Roo independently. Preserve all registration, receipt
and room records.

Before retiring MLAI, reconcile remaining events, approvals, check-ins, active
coupons, refunds, reporting and recap windows. Reconnect the pinned account
with the verified Australian AI key before removing its old credential.
If this creates a new connection, update the configured connection ID and
verify the selected reporting and organisation memory accounts. Review any
separately selected CRM sources. Set `LUMA_LEGACY_SYNC_ENABLED=false`
in each applicable runtime, leave room scope unchanged, check the first
complete runs and then retire the old subscription and key. Historical records
must remain available even after live queries stop.

## Roo event setup

`POST /api/v1/integrations/luma/event-setup` accepts JSON from Public Roo over
the isolated `X-API-Key` service boundary. The service verifies the original
message. This endpoint checks the current workspace and active roster on
every request. Only `admin` and `committee` qualify. Reporting access, a
bootstrap account or an unrelated role grants no event permissions.

All calls carry `slack_team_id`, `slack_user_id`, `channel_id`, the inbound
`event_id` and `action`. A verified Slack DM uses a D channel and Ev delivery
ID. Verified Chat uses `mlai-chat:` plus the 64-character source hash and the
verified DM or `private-chat`. Roo supplies these fields from authenticated
ingress. The organiser and the model cannot choose identity or calendar.

| Action | Extra JSON field | Result |
| --- | --- | --- |
| `preview` | `details` object | Collect missing fields or return a 30-minute review after read-only calendar and duplicate checks. Set `continue_draft` for partial edits in this DM. |
| `create` | `token` from the preview | Recompute the plan, prepare artwork, create one unlisted event with registration closed and verify it. Only a matching draft receives a separate publication code. |
| `publish` | `token` from the verified draft | Within 24 hours, recheck the calendar, timing, copy, guest controls and tickets. Set public visibility and open registration with update emails suppressed. Verify again before reporting success. |

A brief contains `name`, `summary`, local ISO `start_at` and `end_at`, integer
`capacity`, and either `venue` or `meeting_url`. An Australian IANA `timezone`
defaults to Melbourne. Optional fields include `speaker`, `agenda`, `cover_url`,
`banner_url`, `free`, AUD cents and per-tier allocations, and a local `cutoff`.
See [the playbook](../integrations/services/luma_event_playbook.py) and
[Ryan’s checklist](https://app.notion.com/p/3e09c67419c880dea3fdf3b2815b0acb).
The backend owns the versioned defaults. It never fetches instructions from
a user-provided URL. Only original Luma image URLs can supply artwork.

Success and expected validation errors return a `message`. Return 400 for
invalid input, 403 for unauthorised access, 409 for review conflicts or an
uncertain write and 503 for disabled setup or unavailable dependencies.
Never log tokens, private briefs, provider response bodies or signed URLs.

### Operations

- Use the existing isolated `ROO_API_KEY`, `COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID`,
  `LUMA_AUSTRALIAN_AI_API_KEY` and shared Redis cache. The writer requires
  launched calendar `cal-6pbDQirawtBYeVZ` with slug `australian-ai`. It cannot
  fall back to the historical calendar. Paid events require working payments
  on Australian AI. Roo never changes payout accounts or assigns hosts.
- Deploy this endpoint before the Roo skill. The switch
  `ROO_LUMA_EVENT_SETUP_ENABLED` defaults to true. Set it to false and restart
  the web workers to stop new requests. This preserves existing listings.
  The feature adds no database migrations.
- Reviews, delivery claims and write receipts use the cache. Eviction can end
  a review early. Separate workers must share a cache with atomic add.
  A normalised title and UTC start determine a stable slug. A second organiser
  cannot claim the same slug for a duplicate draft. Ignore expired commands
  and check Luma before starting a fresh review.
- A timeout may leave an uploaded asset or an existing event. Inspect the
  original listing, ticket windows, approval, visibility and registration.
  Never blindly repeat a provider write. If a returned event ID was saved,
  the same create code rechecks that draft. After an attempted publish,
  repeating the publication code performs readback only. Resolve changed
  settings or an unconfirmed result on the original listing in Luma.
- Validate offline with `python scripts/test_without_database.py tests.test_luma_event_setup_unit tests.test_luma_event_writer_unit tests.test_luma_event_art_unit`.
  For a separately authorised live check, inspect an intended organiser’s
  unlisted event, files, guest view and host setup before allowing publication.
  See [Luma’s event creation API](https://docs.luma.com/reference/post_v1-events-create)
  for team calendar host behaviour.
