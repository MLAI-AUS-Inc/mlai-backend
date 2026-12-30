# Private Roo reviews with Hermes

A small, optional set of routes under `/api/v1/agent-runtime/` uses the existing agent runtime records. The general agent OAuth, event, webhook, action, public web and file endpoints stay outside this mount. The companion Roo repository contains `docs/community-hermes.md` for the controller and public request path.

## Prerequisites

Production reads the review settings from the optional root-owned
`/etc/mlai/private-reviews/runtime.env` (mode 0600). Only the two web
slots read this file. Keep the review credentials out of the shared
`.env`. GitHub manages the global `AGENT_RUNTIME_ENABLED` switch.
Recreate the web slots through the standard release to apply changes.

- Confirm existing agent runtime schema readiness with the operator before enabling anything. No new model or migration is part of this change. The database-free tests cannot verify installed schema or locking under concurrent production load.
- Set `AGENT_RUNTIME_ENABLED`, `AGENT_RUNTIME_HERMES_TASKS_ENABLED` and `AGENT_RUNTIME_SLACK_READ_ENABLED` only for an approved pilot. Restart the backend to mount or unmount the routes. Set `AGENT_RUNTIME_ISSUER` to the HTTPS API origin and restrict `AGENT_RUNTIME_SLACK_WORKSPACES` and `AGENT_RUNTIME_SLACK_CHANNEL_IDS` to the intended public workspace and channels. Match Public Roo's allowlist.
- Provide two independent random secrets of 32–512 printable non-space ASCII characters. Share `AGENT_RUNTIME_ADMISSION_KEY` only with Public Roo's dedicated task admission client. Share `AGENT_RUNTIME_WORKER_KEY` only with the isolated controller. Use unique values unrelated to application, admin, event, OAuth or model credentials.
- Configure `AGENT_RUNTIME_MODEL_BASE_URL` for HTTPS chat completions, `AGENT_RUNTIME_MODEL_API_KEY`, `AGENT_RUNTIME_MODEL_NAME` and positive `AGENT_RUNTIME_MODEL_INPUT_MICROUNITS_PER_MILLION` and `AGENT_RUNTIME_MODEL_OUTPUT_MICROUNITS_PER_MILLION`. Missing pricing blocks model use. Verify tool calling and model budget with an authorised test account and isolated controller before enabling Roo admission.
- Optional `AGENT_RUNTIME_HERMES_SCHEDULES_ENABLED` permits a separate scheduling consent. It starts no jobs on its own. A valid worker claim poll considers at most one due schedule. Ordinary runtime ticks and workers exclude this application.

## Member controls and authority

Configure up to 100 public channels across the selected workspaces. For a
multi-channel rollout the picker intersects this list with up to three pages
of 200 public memberships from the member's verified personal Slack connection
per workspace. Further pages can leave the list incomplete. Consent, reads
and result access each recheck the selected channel directly. Shared channels
and channels from another workspace are excluded.

Sign in with an existing MLAI account, connect a personal Slack account with `channels:read` and `channels:history`, then visit `/api/v1/agent-runtime/connected/`. An existing MLAI Chat connection can qualify even when linked to a startup. Roo checks the exact active Chat member, user token, public read permission, startup membership and verified Slack identity. It never borrows another member’s connection or activates message mirroring. Pausing Chat processing or losing the account binding blocks use of this connection. Choose one eligible channel. The seven-day permission belongs to the account and channel and is bound to the current Slack identity and disconnect generation. Missing consent evidence, stale generations or a changed connection fail closed. Fresh consent is required. A grant never covers private channels or DMs.

Owner sessions can inspect the latest 50 tasks after live source validation, cancel a specific task and revoke an entire grant even after source access is lost. Owners who separately opted in can schedule one review or repeat every 24 hours. The scheduler coalesces missed runs. Stopping a schedule cancels its queued and running tasks. Revocation invalidates leases and credentials, hides previous results and deactivates schedules. Expiry and revocation do not delete historical records.

## Service contract

Public Roo checks readiness before enabling a channel. An authenticated
`GET internal/tasks/admit-slack/?team=T1&channel=C1` checks both allowlists,
the configured model and a controller poll or heartbeat within 60 seconds.
Only the admission key can perform this check. Rotation of the controller key
invalidates the previous heartbeat. The probe never claims a task or reads Slack.
The initial rollout keeps schedules disabled. A heartbeat alone cannot establish
end-to-end model or source access.

| Endpoint | Caller and purpose |
| --- | --- |
| `internal/tasks/admit-slack/` | Admission service only. A verified direct Slack mention or verified bridge event supplies the exact workspace, actor, channel, source event and instruction. The backend resolves the account and one live consent. Event reuse is idempotent, and conflicting reuse fails. No raw response text goes into the public acknowledgement. |
| `internal/tasks/claim/` and per-task `heartbeat/`, `complete/`, `fail/` | Dedicated controller only. Claims select personal `roo-hermes-text` grants and empty delivery targets. Mutations require the current lease token and epoch. Completed results are private text. The controller can retry an identical completion after an ambiguous receipt. |
| `mcp/` | A task-only credential permits channel listing, channel pages, thread pages and page-local search inside one grant. Live OAuth and public membership are checked during reads. |
| `model/v1/chat/completions` | A separately scoped task credential uses the server-selected model. The broker checks authority before and after upstream inference. It reserves cost and tokens before contacting the provider. |

Each attempt needs a successful message read on its own lease, recorded model
usage and a final response matching the model broker's digest. A successful
ACP exit alone cannot complete a review. The result excludes progress text.
For GPT-5 Chat Completions with tools, the proxy uses the provider's default
reasoning setting. It validates and reserves the original request budget before
inference. A failed model request can still consume a reservation.
Previous private results are not fed into later reviews. The default task budget is 300 seconds, 20 calls and 50,000 model tokens, also constrained by daily task and cost caps. The worker cannot post messages. This path is independent of Public Roo's ambient room context.

Before an authorised pilot, exercise task submission, duplicated requests, expiry, owner changes, a disconnected Slack account, stopped schedules and cancellation during inference. Confirm that an unavailable worker leaves work visibly queued. Disable new public submissions first during rollback, revoke outstanding grants, stop the controller, then disable the mount. The offline suite is `agent_runtime.tests.test_hermes` through `scripts/test_without_database.py`.
