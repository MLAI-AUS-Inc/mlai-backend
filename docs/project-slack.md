# Private Slack channels for Chat Projects

For imported teams on the hosted relay, use [project membership](project-membership.md) for signed admission and separately approved Slack changes. This page describes the loopback pilot.

The [operator command](../integrations/services/chat_projects/slack.py) handles one explicitly approved native project at a time. The default preview reads only the [signed loopback trial](chat-projects-trial.md). It needs no Slack token or database. A separate, disabled-by-default apply can create a new private channel and invite the project's verified members, or send **one** report request to its lead. No worker, webhook or production routing is enabled. Existing conversations stay independent.

## Review the roster

1. Verify the community, tracker team, native project UUID, project version and access with the project owner. Agree on one lead, every client and every builder. Review a neutral channel name beginning with `project-`. Even a private channel name can appear in notifications.
2. The relay's current, signed 39101 state must contain exactly these roles. Legacy projects without explicit access, archived projects, and changed versions require fresh review. Client contacts on a Studio deal or account can help the owner review candidates. A billing contact, deal owner, original lead, issue assignee or matching name does not authorize access.
3. Review each Chat public key and workspace Slack ID against [account-backed identity links](../integrations/services/community_bridge/identity.py). Each member must have a distinct, active verified key and human Slack account. On apply the backend checks active device ownership, the active account link, the configured Slack workspace and the current Slack user profile. A revoked key, legacy link, guest, external account, conflicting ID or missing member blocks the whole apply. Never omit somebody to make the check pass.
4. Hold any project lacking confirmed client contacts. The project owner must confirm each client and their permission to see this private project's history. Keep the reviewed evidence outside source control alongside the approval file as `client-<sha256>.evidence` with mode 0600, up to 8 MiB per file. Pin that file's SHA-256 against each confirmed client key. An owner can confirm multiple clients in one document. The hash proves that the reviewed evidence has not changed. The owner must verify what the evidence says. An empty client list, incomplete mapping, missing evidence or changed file blocks preview and apply.
5. Use a fresh, approved [trial binding](chat-projects-trial.md) with `read` and `rooms`, its disposable device key, and a separate approval document. Copy the first seven fields below from that binding. Secure all files outside source control with mode 0600 in a private 0700 directory. Replace every placeholder and the example version. The Slack bot's **user** ID is distinct from its app ID. Enable `allow_reports` only with approval for private Slack delivery of client notes.

```json
{
  "community_id": "<community UUID>",
  "channel_id": "<tracker team UUID>",
  "organization": "<approved organization>",
  "actor": "<approved operator>",
  "relay": "<relay signer hex>",
  "device": "<device signer hex>",
  "expires_at": 0,
  "project": "<native project UUID>",
  "version": 1,
  "workspace": "<Slack workspace ID>",
  "bot": "<Slack bot user ID>",
  "name": "project-example",
  "lead": "<lead public key>",
  "clients": ["<client public key>"],
  "builders": ["<builder public key>"],
  "members": {
    "<lead public key>": "<lead Slack user ID>",
    "<client public key>": "<client Slack user ID>",
    "<builder public key>": "<builder Slack user ID>"
  },
  "client_confirmations": {"<client public key>": "<reviewed evidence SHA-256>"},
  "allow_reports": false
}
```

## Preview

Run from the backend with the Python 3.11 dependencies. The CLI prints counts and the exact approval digest. It never prints human identities or notes. Independently review the private approval file and confirm its SHA-256, including any final newline. Preview verifies the native access policy. Slack identities and the database directory are checked only during an authorized apply.

```sh
export MLAI_CHAT_PROJECTS_PILOT=1
D=/path/to/private-project
project_slack_review() {
  python -m integrations.services.chat_projects.slack \
    --binding "$D/binding.json" --key-file "$D/tester.hex" \
    --actor "$OPERATOR" --organization "$ORGANIZATION" \
    --approval "$D/approval.json" "$@"
}
project_slack_review
project_slack_review --report-id "$REQUEST_EVENT_ID"
```

The optional report ID selects a signed 44010 by its full event ID from the authenticated relay. The requester must be a current client, the project and team must match and the recipient must be the current lead. The request can specify hours or a breakdown, both ISO calendar dates or neither, and an optional note of at most 2,048 UTF-8 bytes. Forwarding delivers a plain-text request in a verified one-to-one bot DM. The shared project channel receives no report, financial data or note. No timesheets, invoices or payments are created.

## Separately authorized apply

Use only a dedicated approved workspace bot. The command checks [bot and workspace identity](https://docs.slack.dev/reference/methods/auth.test/) and [users](https://docs.slack.dev/reference/methods/users.info/) with `users:read`. Private channel operations need `groups:read` and `groups:write` for [creation](https://docs.slack.dev/reference/methods/conversations.create/), [channel details](https://docs.slack.dev/reference/methods/conversations.info/), [membership](https://docs.slack.dev/reference/methods/conversations.members/) and [invites](https://docs.slack.dev/reference/methods/conversations.invite/). Slack report delivery also needs `im:write` for [opening the DM](https://docs.slack.dev/reference/methods/conversations.open/) and `chat:write` for [posting](https://docs.slack.dev/reference/methods/chat.postMessage/). Do not use a personal OAuth reader or reuse a production bot for trials.

After explicit approval, use the backend's read-only identity directory and one stable, backed-up 0700 receipt directory for all operators and grants. Configure the backend in a controlled shell. Do not put these switches in web or worker environments.

```sh
export DJANGO_SETTINGS_MODULE=mlai.settings
export MLAI_CHAT_PROJECTS_SLACK_APPLY=1
project_slack_apply() {
  project_slack_review --apply-sha256 "$APPROVED_SHA256" \
    --receipts "$PRIVATE_RECEIPTS" --token-file "$D/bot.token" "$@"
}
# Only the intended action, with separate authorization for each
project_slack_apply
# Or, for one approved request after provisioning
project_slack_apply --report-id "$REQUEST_EVENT_ID"
unset MLAI_CHAT_PROJECTS_SLACK_APPLY
```

- A lock serializes actions in this receipt directory. The command saves the channel ID before any invites. A name collision never adopts an existing channel. Each run verifies the bot-created channel is still private, local to the workspace, active and unshared. It compares the full paginated roster with the approved people plus the bot. It invites only missing members in batches and verifies each result.
- Unexpected members or changed roles stop the operation. Slack access is additive. Removing a Chat role does not automatically revoke Slack membership. Review removals, historic message exposure and any partial invitations with the workspace owner immediately. A new roster requires fresh approval. Slack and Chat do not provide a single atomic transaction.
- A lost reply, failure or rate limit requires inspecting the private receipts and Slack before retry. Creation and DM intent files deliberately remain after success. A pending intent without a matching confirmation blocks another send or creation until a human reconciles it. A partial invite can be resumed against the same confirmed channel. Never bypass receipts by choosing another directory. Do not delete a channel or remove people as automatic rollback.
- The private `*.members.json` receipt includes the exact `MANAGED_CHANNEL_SLACK_SECTIONS` fragment for the [existing managed Chat catalog](managed-channel-sections.md). Merge approved IDs into the existing configuration, preserving other entries. This classifies only already-authorized private mirrors. The command never changes worker configuration or forces a mirror.
- In Slack, [custom sidebar sections](https://slack.com/help/articles/360043207674-Organize-your-sidebar-with-custom-sections) are personal on paid plans. Each person can create **Projects** from the Channels menu and drag their authorized channels into it. Avoid sharing a section across projects because it may invite people to additional channels.

## Synthetic checks

```sh
python -B -m unittest integrations.tests_project_slack integrations.tests_chat_projects
```

These tests use disposable signers, an in-memory directory and a fake Slack client. They exercise no real Slack workspace, Django database, production relay or migration.
