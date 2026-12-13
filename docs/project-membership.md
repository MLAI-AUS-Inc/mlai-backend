# Review private project membership

Use the [membership operator](../integrations/services/chat_projects/membership.py) for a private imported tracker team on `chat.mlai.au`. Each run handles one project and either Chat or Slack. It previews by default. There is no automatic task, membership inference, migration, direct SQL write or message forwarding. The [loopback pilot](project-slack.md) remains separate.

## Review the people first

1. Ask the project owner for the exact lead, builders, clients and approved access to historical work and conversations. Record the native project ID and latest version, team, community and relay public key from the trusted deployment record. Use current verified Chat device keys. Check that each person appears once. Stop for a missing, ambiguous or unverified person. Do not promote a person to an administrator.
2. Check Studio's confirmed client account and won deal, the exact delivery project URL, and explicit contact roles where available. Treat these as evidence to take to the owner. A billing contact, issue assignment, historic project lead, Slack channel name, project group or existing room membership does not establish consent. An unconfirmed project stays with its current audience.
3. Use one owner-controlled directory outside the repository with mode 0700. Keep a separate, backed-up 0700 receipts directory shared by the operators of this deployment. All input and receipt files must be owner-only. Use an authorized operator signing installation scoped to this administration task. Never extract another person's device key or make it available to a web process. The Chat relay enforces its normal account and device permissions, including invite policy.
4. For each client save the owner's confirmation in a private JSON file. Pin its exact SHA-256 in the review and name the file `client-<sha256>.evidence` beside it. The operator verifies the substance of the owner's confirmation, including permission to see history. The tool verifies the digest, project, client device and explicit access flags. A changed recipient or project needs new evidence.

```json
{
  "community_id": "<community UUID>",
  "channel_id": "<tracker UUID>",
  "project": "<native project UUID>",
  "device": "<confirmed client device public key>",
  "allow_project_history": true,
  "allow_private_slack": false,
  "owner_confirmation": "<private record of owner approval, date and scope>"
}
```

## Scope Chat before admitting a person

Prepare `chat.json`. Replace all placeholders, use a real version and set the expiry to a Unix timestamp within 24 hours. Empty builders are allowed. Clients must be confirmed and nonempty. List every person who should retain access. This replaces the entire role list.

```json
{
  "action": "chat",
  "community_id": "<community UUID>",
  "channel_id": "<tracker UUID>",
  "organization": "<organization>",
  "actor": "<operator>",
  "relay": "<relay public key>",
  "device": "<authorized operator device public key>",
  "expires_at": 0,
  "project": "<native project UUID>",
  "version": 1,
  "lead": "<lead device public key>",
  "clients": ["<confirmed client device public key>"],
  "builders": [],
  "client_confirmations": {"<confirmed client device public key>": "<evidence SHA-256>"}
}
```

```sh
D=/path/to/private/review
R=/path/to/private/receipts
project_review() {
  python -m integrations.services.chat_projects.membership \
    --organization "$ORGANIZATION" --actor "$OPERATOR" \
    --key-file "$SIGNER_FILE" --receipts "$R" "$@"
}
project_review --review "$D/chat.json"
```

The operator reads the signed private tracker metadata, members, scoping and project events (39000, 39002, 39100 and 39101) with NIP-98. Review `scope_team` carefully. **First activation restricts all unassigned work and projects without roles in this team to team owners and admins.** Existing admins keep access. A new ordinary member can see team metadata, roster and team catalogs plus only the projects explicitly assigned to that device. Check those shared fields before approval.

Only after explicit approval of the complete action and digest, use the separately enabled apply in the same controlled shell.

```sh
MLAI_PROJECT_MEMBERSHIP_APPLY=chat project_review --review "$D/chat.json" \
  --apply-sha256 "$APPROVED_CHAT_PLAN_SHA256"
```

For a new device the matching Chat relay must support `44005.audience_review`. Only a pinned team owner or that owner's approved team-admin device can expand a closed import. The command includes the current project base, explicit scoping confirmation, roles, exact device list and client evidence hashes. The relay checks active account bindings and updates the approved audience, team scoping and project access atomically. It does not add a member in that transaction. Only after re-reading the scoped project does the operator submit native 9000 events for those specific keys. Clients join as guests, builders and leads as members. An older relay rejects the review. Never bypass the import guard or add someone to an unscoped team.

If an operation is interrupted, review the current signed state first. A fresh approval at the current version with an already-matching ACL resumes only missing admissions. A changed role or conflicting account needs a fresh review. Removing someone from this project does not remove them from other projects, revoke their device, demote a team administrator or remove them from the team. For full offboarding review all assignments and use normal Chat removal and account controls.

## Review Slack separately

Confirm permission to see this private channel's history and set `allow_private_slack` to true in the applicable evidence. Recompute its digest. Copy the review to `slack.json` with the new version, the new confirmation digests, `"action": "slack"` and this additional top-level field.

```json
{
  "slack": {
    "workspace": "<Slack workspace ID>",
    "bot": "<dedicated bot user ID>",
    "name": "project-example",
    "members": {
      "<lead device public key>": "<lead Slack ID>",
      "<client device public key>": "<client Slack ID>"
    },
    "existing_channels_reviewed": true,
    "channel": null,
    "previous_approval": null,
    "remove": []
  }
}
```

Review all potential conflicts in the managed catalog and source channel hints before setting `existing_channels_reviewed`. Do not create a duplicate, make a private conversation public or adopt an existing channel by name. The command requires a distinct account-backed, active Slack ID for **every** role, including all builders. Guests, bots, Slack Connect users, external or restricted users and conflicting links are held. It refuses shared, pending shared, public, renamed, archived and non-bot-created rooms.

Use a read-only backend identity directory and the dedicated workspace bot with `users:read`, `groups:read` and `groups:write`. See the [private channel scope guide](project-slack.md) and Slack's [member removal API](https://docs.slack.dev/reference/methods/conversations.kick/). The preview checks the authenticated bot, active users and full paginated membership without writing to Slack.

```sh
export DJANGO_SETTINGS_MODULE=mlai.settings
project_review --review "$D/slack.json" --token-file "$BOT_TOKEN_FILE"
# Only after separate workspace approval
MLAI_PROJECT_MEMBERSHIP_APPLY=slack project_review --review "$D/slack.json" \
  --token-file "$BOT_TOKEN_FILE" --apply-sha256 "$APPROVED_SLACK_PLAN_SHA256"
```

On creation the bot saves a private receipt before inviting anyone. Use the saved `*.channel.json` ID as `channel` on all subsequent runs. Retain the returned `approval_sha256` with the approved review and `*.members.json` receipt. The latter also gives the exact managed Chat section fragment. Slack's [custom sidebar sections](https://slack.com/help/articles/360043207674-Organize-your-sidebar-with-custom-sections) are personal. A user can put their rooms in **Projects** without sharing a cross-project invitation.

For a membership change, update Chat first, refresh the signed project version and review the Slack audience again. To remove a former member, specify their Slack ID in `remove` and the receipt's previous approval digest in `previous_approval`. Only exact former IDs present in that project and channel's prior receipt may be removed. Unexpected people block all changes. Removals precede invitations. The tool checks membership after each action and pins removal intent to the preview. Slack and Chat cannot commit together. Inspect any partial result promptly, then obtain a fresh review and digest before retrying. If a user is revoked and a new valid roster cannot be supplied, contact the workspace owner for immediate containment.

## Local tests

```sh
python scripts/test_without_database.py integrations.tests_project_memberships integrations.tests_project_slack integrations.tests_chat_projects
```
