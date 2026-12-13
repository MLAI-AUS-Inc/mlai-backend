# Agent runtime: isolated task workers

Status: routes mounted, switched off. Nothing calls them in production.

A task worker is a separate host that runs one agent task at a time inside a
locked-down container. The backend stays the authority: it decides which task
runs, for which grant, with which tools, on what budget. The worker only
executes.

## Routes

All under `/api/v1/agent-runtime/`, defined in `agent_runtime/worker_urls.py`.

| Route | Caller | Credential |
| --- | --- | --- |
| `POST internal/tasks/claim/` | worker controller | worker key |
| `POST internal/tasks/<id>/heartbeat/` | worker controller | worker key + lease |
| `POST internal/tasks/<id>/complete/` | worker controller | worker key + lease |
| `POST internal/tasks/<id>/fail/` | worker controller | worker key + lease |
| `POST mcp/` | task container, through the worker's broker | task tool credential |
| `POST model/v1/chat/completions` | task container, through the worker's broker | task model credential |

A claim returns the task, its lease and two short-lived credentials bound to
that task: one for tools, one for the model. Both stop working when the task
ends, its lease lapses or the grant is revoked. The `mcp/` route here accepts
only a task tool credential; a member's own access token is refused.

The rest of `agent_runtime/urls.py` (member task APIs, Slack admission, event
ingest, the OAuth server) is still not mounted.

## Switches

| Setting | Default | Meaning |
| --- | --- | --- |
| `AGENT_RUNTIME_ENABLED` | `false` | The runtime as a whole. Already used by registered Dots. |
| `AGENT_RUNTIME_WORKER_ENABLED` | `false` | Opens the routes above. Needs the first switch too. |
| `AGENT_RUNTIME_WORKER_KEY` | empty | Shared secret for the controller routes. Under 32 characters fails closed. |
| `AGENT_RUNTIME_WORKER_RATE` | `600/minute` | Per-address limit for these routes, separate from `AGENT_RUNTIME_RATE`. |

With `AGENT_RUNTIME_WORKER_ENABLED` off every route answers 404 before any
credential is read or query made.

A task cannot finish without these, which already exist and are empty by
default:

| Setting | Needed for |
| --- | --- |
| `AGENT_RUNTIME_MODEL_BASE_URL`, `AGENT_RUNTIME_MODEL_API_KEY`, `AGENT_RUNTIME_MODEL_NAME` | The model route. The URL must be HTTPS. Unset answers 503 `model_provider_not_configured`. |
| `AGENT_RUNTIME_MODEL_INPUT_MICROUNITS_PER_MILLION`, `AGENT_RUNTIME_MODEL_OUTPUT_MICROUNITS_PER_MILLION` | Costing each model call. Zero answers 503 `model_pricing_not_configured`. |
| `AGENT_RUNTIME_ARTIFACT_ROOT` | Storing files a task returns. Unset refuses a completion that carries a file. |

The provider key stays on the backend. The task's model credential is checked
here and never forwarded.

## Model budget

Each model call reserves the request's size in bytes plus 4,096 plus its
output limit against the task's `max_model_tokens` (default 50,000), then
settles to the provider's reported `usage`. The pinned Hermes agent sends about
15 KB of fixed prompt per call, so a call reserves about 24,000. With a
provider that reports usage a default task has room for its 20 calls. With one
that does not, the reservation is kept and the third call is refused with 429
`model_budget_exhausted`. Use a provider that returns `usage`, or raise the
task's limit.

## Before switching on

- Restrict `/api/v1/agent-runtime/internal/` at the proxy to the worker host's
  private address. The worker key is a second check, not the only one.
- Generate the worker key on the backend host and place it on the worker host
  directly. It must never enter a task container.
- The production scheduler (`run_agent_scheduler --native --webhooks`) does not
  run the `--schedule` stage, so no responsibility creates tasks yet.
- Tasks are still owned by one member's grant. A shared community agent cannot
  own a task until that is designed and reviewed.

## What has been run

9 December 2026, on a throwaway database in a development session (no
production data, no real model; the provider behind the model route was
scripted). Roo's worker, its Hermes 1.0.0 task container and its broker ran
against this code through `roo-standalone/hermes/lab/real/run.sh` in the Roo
repository, three times from a clean start, 27 of 27 checks each time:

- One task from queue to a stored file: claim, lease, tool call recorded,
  model use settled, both task credentials revoked at completion.
- A repeated enqueue under one idempotency key returned the same task, and a
  different request under that key was refused.
- The controller was killed mid-task. No other worker could claim the task
  while its lease was live; after it lapsed the task was recovered and finished
  on a second attempt with a new lease epoch.
- The owner's grant was revoked mid-task. The task was cancelled, its
  credentials stopped working, and the worker stopped at its next heartbeat.
- A task past its token budget had its next model call refused and was
  recorded as failed.
- Tools opened only to the task's tool credential (401 otherwise) and the
  model only to its model credential (403 otherwise).

Not yet run: a real model, a task with channel access, schedules, approvals,
or any of this on a deployed host.

## Rollback

Set `AGENT_RUNTIME_WORKER_ENABLED=false` and restart the web service. Running
tasks lose their lease and are recovered or failed by the scheduler's normal
lease recovery; no schema or data change is involved.
