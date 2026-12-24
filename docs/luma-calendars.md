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
