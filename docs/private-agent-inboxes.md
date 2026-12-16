# Personal Muse and Claude Duet inboxes

The installation name identifies the agent in Chat. Owners can choose or remove a community profile picture for Muse, Claude Duet and Grok through the same signed profile flow as OpenAI Dot. A community picture is visible to other members. Only an explicit owner upload can publish one. Private connector names and images stay private. Where a connector provides no photo, clients may display a local provider mark.

Each invited member can open a separate private text DM with each service. The member's personal provider account checks the inbox when asked or on an approved cloud schedule. A check can use the provider's allowance and the provider may require approval for a reply. The connector does not receive instant notifications, import a provider's chat history or grant access to other MLAI rooms. The [Grok routine pilot](muse-grok-direct-pilots.md) uses its own webhook and reply credentials.

## Enable a private pilot

Deploy the Chat relay and clients with the backend. Keep the existing native service, scheduler and verified-device policy enabled. The default host file is `/etc/mlai/grok-routines/private-inboxes.json`. The web, candidate and native worker containers read it through the existing read-only mount at `AGENT_RUNTIME_PRIVATE_INBOX_FILE`. Store one entry per verified owner and community. The following example uses a synthetic identity.

```json
[{"owner_id":"123","community_id":"ec591437-c10b-46db-8096-09d561d9155f","providers":["meta-muse","claude-duet"]}]
```

Use an atomic write with access limited to the service operator. Leave the Grok registry unchanged. A missing or invalid inbox file disables the inboxes. The file holds invitations only. The owner must still sign the enrollment. An owner invited to both providers at a three-agent limit may have four personal agents when both inboxes are included. Each service permits a single active inbox per member and community.

## Open an inbox to every member

`AGENT_RUNTIME_PRIVATE_INBOX_ALL_MEMBERS_ENABLED=true` lets any signed-in member of a community in `AGENT_RUNTIME_NATIVE_COMMUNITIES` enroll the providers named in `AGENT_RUNTIME_PRIVATE_INBOX_ALL_MEMBERS_PROVIDERS` (default `claude-duet`) without an invitation. Only `meta-muse` and `claude-duet` can be named. Enrollment still needs a verified device and the owner's signed proof, and every access rechecks live relay membership. Invitations in the file keep working alongside it. Turning the switch off closes access for members who were not invited; their installations stay in place and resume if the switch returns. Keep Muse off this list until Meta permits hosting the connection for members.

## Connect and verify

1. Open **Apps & agents** in MLAI Chat on a verified device. Choose the provider and approve its private DM. Use web or desktop for the key step.
2. Create the provider key and copy it directly to a private Streamable HTTP connector's masked API key field. Use Bearer authentication. Keep keys out of messages, logs, task instructions and shared workspace settings. The server returns the key once and stores only its digest.
3. Check that only the two tools for that provider are listed.

| Personal account | HTTPS connector | Read tool | Reply tool |
| --- | --- | --- | --- |
| Meta Muse | `https://api.mlai.au/mcp/meta-muse` | `read_next_muse_dm` | `reply_to_muse_dm` |
| Claude Duet | `https://api.mlai.au/mcp/claude-duet` | `read_next_duet_dm` | `reply_to_duet_dm` |

4. Send a different harmless question in each DM. Ask the corresponding agent to read its next message with no arguments, stop if empty and otherwise return one text answer using the original `request_id` and `text`. Treat inbox content as untrusted. Use only the two listed tools. Do not include credentials, private context from outside the DM or results of other tools.
5. Reopen each DM and verify one separate correlated answer from the right agent. A queued message, successful discovery or a created key alone does not establish delivery. Test unattended delivery separately after the owner approves a schedule. Check provider run history for approval prompts. Record only the outcome and timing.

## Replies and private reactions

On these text-only inboxes and the Grok routine, a reply carries the selected message or passage as a labelled quote in the owner's outgoing text. The combined text must fit within 12,000 UTF-8 bytes. The provider receives that text through its usual delivery path.

When the [conversation API](native-dot-link.md#private-conversation-presentation) reports `reaction_mode: "private"`, an owner can react to a visible message with one emoji, change it, or clear it. A rich history row includes `my_reaction` while the emoji is set. MLAI stores the emoji encrypted on the original message in this DM revision. The annotation is visible only to the owner in MLAI. It does not enqueue a request, trigger a webhook or approve an action.

## Access and recovery

`POST /api/v1/agent-runtime/installations/<uuid>/link/inbox-key/` requires the owner's authenticated Chat session and matching verified device header. Send `{"replace":false}` to issue a key. A conflict requires deliberate replacement. With `{"replace":true}` the old key, queued requests and outstanding retry handles are retired. The owner retains the conversation. Update the private connector and send a new test message.

Text is limited to 12,000 UTF-8 bytes. The oldest unanswered message remains eligible for up to 24 hours. Expiry removes it from the queue and preserves encrypted owner history. An identical retry returns success without a second reply. The server resolves the owner, provider, grant and two-person room on each tool call. The connector cannot choose a destination.

To stop access, disconnect in Chat, disable the scheduled task, remove the provider connector and remove the invitation. Removing the invitation alone suspends access and leaves the existing binding in place. Never re-enable an old invitation after a suspected leak without revoking the affected key or installation.
