# Private Articles recovery

This is an opt-in pilot for a stalled website setup. The switches default to off. The existing repair workers, access and publishing decisions, retained drafts, paid-item settlement and staff deadlines keep their owners.

## Rollout

1. Upgrade both readers before negotiating observations. Follow [the versioned setup contract](article-setup-repair-facts-v1.md). Check the B5 cohort separately. Its fact marker is pinned at dispatch. Older runs cannot be enrolled retroactively.
2. Configure `ARTICLES_RECOVERY_ORGANIZATIONS` with explicit organization IDs. Start with `ARTICLES_RECOVERY_SHADOW_ENABLED` only. This produces category counts on reads. It cannot create a repair action. Verify the non-enrolled control.
3. Deploy compatible Chat clients. Enable `ARTICLES_RECOVERY_ENABLED` for the cohort. For human support configure the existing Roo escalation account and cutoff, verify the private recipient separately, then set `ARTICLES_RECOVERY_SUPPORT_ENABLED`. An acknowledgement is required for a notified claim.
4. Qualify the worker before enabling private requests. Set `CONTENT_FACTORY_ARTICLE_RECOVERY_CHECK=1` on the matching Content Factory API and default Celery worker. The worker must have the pinned verifier image, offline build inputs, sandbox capacity and the shared result backend. Keep Docker access away from the API. Confirm behavior with disposable data before setting `ARTICLES_RECOVERY_CHECK_ENABLED`.
5. Check the existing goal, event wakes, setup consent, browser preview requirement, write policy and billing controls. Set `ARTICLES_RECOVERY_CONTINUE_ENABLED` only after proving that the recheck can return to rendered review. Continue uses the saved allowance and ordinary preparation worker. It cannot authorize a new charge, merge, approval or deployment. It can run normal preparation under existing consent, so test using isolated substitutes only.
6. Separately qualify each private route, enroll only approved IDs in `ARTICLES_RECOVERY_PROVIDERS` and enable `ARTICLES_RECOVERY_SEND_ENABLED`. Dot uses its current private conversation. Grok Bot uses its routine. Muse and Claude Duet use paired inboxes. Optional Grok and Muse direct transport also requires `ARTICLES_RECOVERY_DIRECT_PROVIDERS` and the underlying provider pilot. IDs are `openai-dot`, `grok-bot`, `meta-muse` and `claude-duet`. All are advice only. A token never grants workspace access.

Check actual configuration and credentials before enabling anything. These are operations for a separately authorized release. No live provider was qualified by the fixture suite.

## Client contract

Both marketing bootstrap views advertise `articleSetupExperience: 2`. This describes the server's Articles sequencing contract. It grants no access to the private pilot. Older servers without this field still require the legacy entry points. The live overlay returns `articleGithubOwnerApproval` as `waiting`, `ambiguous` or `expired` only for the current actor’s request on the selected company. All other reads return null.

When a preview stops, check `websiteJourney.operation.previewRecovery`. The same object appears on `websiteStatus` when that projection is enabled and describes the same saved operation. The server rechecks the current site and child setup. A read never contacts Roo or creates a support request.

| State | Founder action |
| --- | --- |
| `review_required` | Open the named `runId` for review or use the validated `reviewUrl` on the selected GitHub repository. Neither is evidence of a rendered preview. |
| `paused` | Show the stop. Offer only actions available from the private recovery endpoint. Uncertain delivery also pauses and must never be replayed. |
| `queued` | A durable request awaits delivery. Show the opaque `reference` when present. |
| `acknowledged` | Roo confirmed posting to the configured admin. This establishes delivery only. There is no inferred staff response or deadline. |

The winning preparation lease may reserve a Roo incident for an exhausted staff repair or a verified, terminal content-files handoff with no review, pending work or pull request. This uses the existing escalation recipient, eligibility date and scheduler. A founder’s support request for the same handoff reuses the same incident. Historical stops remain read-only until an authorized action. A handoff alone grants no private agent, recheck, billing or publishing authority. Terminal operations have no `nextAttemptAt`. Only display a scheduled retry when the operation is pending or running and the server supplies a timestamp.

The owner bootstrap can include `articleRecoveryEnabled`. Read the selected company via `GET /api/v1/my-startup/vibe-marketing/website-connection/recovery/?company_id=…` using the existing Chat session and device. Keep the envelope out of shared bootstrap caches. Responses carry version 1, companyId and one case or null. A deliberate refresh can request `refresh=1`. A read cannot dispatch, reserve, approve or record a reply as verification.

POST to the same path with JSON containing only `caseId`, `revision`, `idempotencyKey` (UUID v4) and `action`. Only `send` takes another field, the per-choice `token`. The server recomputes the message and current recipient. Do not accept user-supplied destinations, URLs, code, claims or model instructions. `support` requests one private staff incident. `check` requests an independent source observation. `continue` consumes one fresh proof and reserves a successor. On a conflict refetch the current company. Never replay an ambiguous request with a new key.

## Evidence and limits

* A public build request needs a paired, current compiler observation. The first implementation can independently replay a locked npm build at the selected application. Missing provenance, incomplete inputs, standalone typechecks and generic failures remain with MLAI. Other categories have schema and client coverage only. Host-only changes, credentials, new services and manually supplied files are outside the proof.
* The saved branch must advance from the original pin with a relevant change. A broker claim has a six-minute lease. Client requests are separated by at least 15 seconds, with at most eight observations and two verification attempts per case. Only status reads follow the first submission. A late webhook invalidates the old proof. A recorded source-only change can permit a new bounded check of that same commit. Uncertain outcomes cannot retry automatically.
* The worker receives a single-use challenge scoped to the predecessor run, operation, branch, repository, host, target and changed commit. It must reauthorize, reproduce the build and compare signed-out browser observations from two independent copies. Only matching, current evidence can authorize a handback for 30 minutes. Credentials are read-only and revocation is attempted by operation after settlement or lease expiry.
* Paid or staff-controlled work can remain held even after a successful free check. Continue is limited to the review-only setup target with explicit consent, known remaining allowance, no outstanding effects and a current rendered-review requirement. The old receipt remains intact. A verified original cannot stand in for an article or its review.
* For a private preview, Continue checks the saved destination against the owner's sealed choice and the original source. Only the new preparation adopts the verified commit. Its fresh inventory must still support the exact page and mode before dispatch. An ordinary push, a changed page or an unverified commit cannot move this choice automatically.
* The existing scheduler runs `article_rechecks`. The read-only management command `article_recovery_report` counts observed stops, attempts, confirmed originals and reserved continuations. Current exact offers count only matching successors awaiting approval. An offer cannot prove a founder opened the preview. Unknown costs and rendered-review conversions remain null. Track message delivery, founder-visible review and publication independently.

## Stop and rollback

Disable sends and continuations first. Stop new checks and turn off the CF verifier. Disable the cohort and UI if necessary. The scheduler settles abandoned claims. Keep the compatible B5 readers for previously negotiated attempts and the regular billing, staff and cleanup workers running. Never clear unknown delivery receipts to retry and never replay a paid operation as a recheck. A previously authorized ordinary continuation remains the responsibility of its existing worker. Investigate by staff reference without sending a private conversation, setup files, raw logs or provider credentials.

## Local checks

Run `python scripts/check_run_writer_retirement.py` after changing preparation or recovery. The review in `contracts/run-writer-retirement-v1.json` covers the inherited recovery changes and the new preview-only path. Owned repair observations retain result metadata under a ticket and version check. Preparation updates operation receipts and still waits for owner review before publishing a preview-only setup. The static check detects changes to reviewed functions. Exercise admission, callback ordering, cancellation and explicit approval separately in the tests below.

The backend uses `content_factory.tests_article_recovery`, `content_factory.tests_article_recovery_agents` and `content_factory.tests_article_roo_alerts_unit`. Run the concurrency test with independent PostgreSQL connections. Follow the repository migration rules. The opt-in paired test is `RecoveryJourneyTests.test_opt_in_cross_service_real_browser`. Set `RECOVERY_CF_BACKEND` to a clean Content Factory backend directory, `RECOVERY_CF_PYTHON` to its test interpreter, `RUN_ARTICLE_RECOVERY_BROWSER_TESTS=1`, `CONTENT_FACTORY_SANDBOX_DOCKER_SOCKET` to the local Unix socket and `CONTENT_FACTORY_SANDBOX_IMAGE` to the immutable local image ID. No app credentials or provider keys are needed. The test refuses checkout-local .env files. It replaces remote boundaries and generation with disposable fixtures. The test stops at owner review.

For the Chat interop test, set `ARTICLE_RECOVERY_FIXTURE_DIR` to a new empty private directory for the opted-in paired test and the Chat web test. After checking the four images, the backend test writes a single synthetic `recovery-preview.json` there with mode 0600. It refuses to replace an existing file. From the Chat desktop directory run the web E2E build and then `pnpm exec playwright test -c playwright.web.config.ts tests/browser/article-recovery-render.spec.ts`. The Chat runner uses the real captured PNGs with simulated API responses. Remove this disposable fixture after use.
