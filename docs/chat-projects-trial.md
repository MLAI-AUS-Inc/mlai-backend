# Chat Projects backend rehearsal

The [adapter](../integrations/services/chat_projects/) is a standalone Python 3.11 module for an isolated trial. It contacts only `http://127.0.0.1:55930` and uses the existing `coincurve` and `requests` dependencies. Web, workers, OAuth, Slack, Linear, Plane and MCP behavior stays unchanged. This rehearsal command never starts Django, opens a database, applies migrations, delivers messages or calls financial services. The [separate Slack operator command](project-slack.md) requires its own approval to provision a private channel or notify a lead.

## Access and setup

Use a disposable relay and a private local directory with mode 0700. Create files with mode 0600. Keep keys, grants, exports, reports and receipts outside the repository. The operator must have read permission on the **entire private tracker team**. A preview selects one project within that team. Never bind a device whose owner may see only part of the team.

1. Approve one short-lived local grant per organization, actor, team and device. Confirm the community UUID, team UUID and relay signing key independently with the trial operator. The user and organization labels are local operator checks. The signed device and the relay's current membership policy enforce access. This is a local administrative command and cannot serve as an authentication layer for a web request.
2. Use the disposable tester key file (64 lowercase hex characters) for this trial only. Use a separate operator session for each person. Never use the relay key, importer key or a production identity.
3. Review the importer’s `tracker_import_refs` export for this exact community and team. The file is a flat JSON array of rows with exactly `community_id`, `channel_id`, `source`, `entity`, `external_id`, `entity_id`. The source is `linear` or `plane`. Pin the SHA-256 of the reviewed bytes, including any final newline. Multiple original IDs may bind to one canonical item. Ambiguous source IDs, duplicate rows, mismatched communities or teams, changed bytes and unknown requested IDs stop the trial for review. Names, aliases and links never establish identity.
4. Save a grant matching this template as `binding.json`. Replace each placeholder and set `expires_at` to a Unix timestamp less than 24 hours ahead. Include only the necessary scopes. Start with `read`.

```json
{
  "organization": "sandbox",
  "actor": "tester",
  "community_id": "<community UUID>",
  "channel_id": "<private tracker team UUID>",
  "device": "<tester public key>",
  "relay": "<pinned relay public key>",
  "expires_at": 0,
  "refs_sha256": "<reviewed SHA-256>",
  "scopes": ["read", "replay", "pulse", "roo", "memory", "studio", "rooms"]
}
```

Run the command in a disposable local shell with the backend dependencies active.

```sh
export MLAI_CHAT_PROJECTS_PILOT=1
D=/path/to/private-trial
projects_trial() {
  python -m integrations.services.chat_projects \
    --binding "$D/binding.json" --key-file "$D/tester.hex" --refs "$D/refs.json" \
    --organization sandbox --actor tester "$@"
}
projects_trial inventory
projects_trial --output "$D/first.json" replay
projects_trial replay --previous "$D/first.json"
projects_trial preview roo --source linear --project "$ORIGINAL_PROJECT_UUID"
projects_trial preview pulse --source linear --project "$ORIGINAL_PROJECT_UUID" --start "$START_SECONDS" --end "$END_SECONDS"
projects_trial preview memory --source plane --project "$PLANE_PROJECT_UUID"
projects_trial preview studio --source linear --project "$ORIGINAL_PROJECT_UUID" --month-end "$D/reviewed-month.json"
projects_trial rooms --export "$D/discussions.json" --sha256 "$REVIEWED_ROOMS_SHA256"
```

The command prints counts only. `--output` before a read command creates a new private JSON report with the underlying project information. Never share these reports, including unredacted terminal traces. A failed read, missing page or changed state must be retried from a fresh snapshot. There is no cached fallback to another organization, user, provider or endpoint.

- The adapter signs the exact URL and request body per NIP-98, verifies each event ID and Schnorr signature, checks team and address tags, and pins relay authors for state and history. Member-signed project updates cannot claim another author. It reads full history, including same-second page boundaries. Two reads of the current state must agree.
- Replay is an inventory of committed 44009 changes. It preserves source IDs, timestamps, versions, command IDs and the item references. The checkpoint covers the grant identity and previously observed event IDs, including backdated imports. An immediate second replay should contain zero changes. Save the new checkpoint only after processing succeeds. Never send imported events as commands or use replay as evidence of hours worked. Missing history or an incompatible checkpoint requires review.
- Roo and Pulse previews cover selected project issues. Pulse also includes updates in a half-open UTC interval. Memory previews are private, marked non-indexable and scoped to one project. Studio previews expose size and labels separately. The optional month-end input contains reviewed `hours` and a `linear_ids` map from row ID to original Linear issue UUID. The adapter preserves rows and hour units exactly and checks bindings. The separate Chat as-of verifier must still prove historical builder, project, evidence and allocation before any comparison can pass.
- The discussions export joins scoped managed references to managed rooms. Each private, active row has exactly `community`, `provider`, `scope` (original workspace UUID), `external_id`, `entity_id` (managed entity), `channel_id` (existing room) and `visibility` (`private`). Pin the export separately. Both provider references must agree on the existing entity and discussion. This check never adopts or creates a room, infers audience access, or changes a Slack mirror.

## Optional synthetic writes

A write needs the `write` scope on the approved grant and a separate explicit shell switch. Use a synthetic trial project. The operator supplies a private JSON request with a new stable `request_id` UUID and the original project UUID for `source`. A create requires a title. An edit additionally names the native `item_id` and its positive integer `base` version. Supported fields are title, description, priority, native workflow state UUID, due_date and size.

```json
{
  "request_id": "<new UUID>",
  "source": "linear",
  "project_id": "<original Linear project UUID>",
  "fields": {"title": "Synthetic rehearsal"}
}
```

```sh
MLAI_CHAT_PROJECTS_TRIAL_WRITES=1 projects_trial write --request "$D/create.json"
```

A private, exclusive receipt is written beside the grant before publication. Keep all receipts and the grant directory together. Re-running the same request checks its exact signed history and returns the original confirmed version. Reusing an ID with different fields, changing scope, using a stale edit, or losing an acknowledgement without matching history stops for review. Do not delete receipts, rotate request IDs or retry uncertain writes automatically. Inspect the relay history and reconcile first. Removing the shell switches and expiring the grant disables the pilot. Revoke the disposable tester on the relay and retire its local key when finished.

## Dependency inventory and cutover gates

| Existing path | Pilot coverage | Required before any switch |
| --- | --- | --- |
| [Linear OAuth and sync](../integrations/services/external_connectors.py), [Pulse](../startup_updates/services.py), [activity selection](../startup_updates/activity_scope.py), [Vibe Raising](../vibe_raising/views.py) | Selected project preview, period-filtered issues and updates, original references | Compare full periods and source citations. Keep third-party founder OAuth and selected organizations isolated. Verify preflight, deletion, revoked scopes and worker cursors. |
| [Roo channel issues, meeting approvals, project updates and sizing](../integrations/services/linear_meeting_actions.py), [API permissions](../integrations/api_views_connectors.py) | Project issue preview and separately authorized create/edit with signed receipts | Preserve channel and requester bindings, strict write authentication, throttles, existing approval receipts, status/label mapping, comment threads and uncertain-write recovery. No automatic routing of current Slack calls. |
| [Org memory reads](../org_memory/connectors/linear.py), [events](../org_memory/provider_events.py), [writes](../org_memory/action_adapters.py) | Private, non-indexable selected-project preview and ordered change replay | Approve each source, prove ACLs and tombstones, protect private URLs on publication, retain approval/audit and compensation behavior. Provider webhooks still serve existing owners. |
| [Managed channels](managed-channel-sections.md) and [registry](../integrations/services/managed_channels/registry.py) | Check stable existing private discussion UUIDs from reviewed exports | Recheck device rosters, workspace identity and private/public policy. Keep both original references and stop source writers only after authority is explicitly transferred. |
| [Studio sources](../integrations/services/studio_treasury_sources.py), [meetings](../integrations/services/studio_meetings.py), [submissions](../integrations/services/studio_submissions.py), [closed reports](studio-report-source.md) | Original item and project joins, separate size and labels, unchanged reviewed hour rows | Compare an entire fortnight and a prior closed month, preserving original IDs, dates, approvals, actual time and contractual units. Keep sealed reports, treasury, Xero invoice references and balances untouched. |
| [MLAI MCP](mlai-mcp.md), [Valley MCP](valley-mcp.md), [community consent](../community_chat/mcp_relay.py) | No new tool, scope or automatic grant | Public-channel consent does not permit private tracker access. Require a distinct reviewed consent path and invocation-bound access. External agents may hold their own Linear credentials. |
| [Identity matching](../community_chat/tracker_people.py) and [device revocation](../community_chat/device_revocation.py) | Disposable signer, pinned relay, live membership checks | Verify active device bindings, aliases, revoked sessions, assignment transfers and all unresolved identities. |
| [Deployment validation](../scripts/validate_linear_channel_issue_deploy_config.py) and [settings](../mlai/settings.py) | No deployment changes | Inventory every remaining OAuth owner, API key, webhook, worker and client before removing any secret, provider or resource. |

Validate without Django or migrations using `python -m unittest integrations.tests_chat_projects`. Run the isolated trial against disposable data separately. This rehearsal creates no authority to switch existing users, change a payment, remove infrastructure or retire Linear.
