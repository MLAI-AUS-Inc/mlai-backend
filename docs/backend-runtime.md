# Backend runtime and dependency contract

This describes the checkout, not a verified production deployment. Changes to
production processes remain subject to the deployment rules in [AGENTS](../AGENTS.md).

## Process ownership

[`scripts/runtime-services.sh`](../scripts/runtime-services.sh) is deployment's
application-writer inventory. Tests compare it with the production Compose
services so adding a service without including it in stop/rollback handling fails.

| Group | Services | Startup selection |
| --- | --- | --- |
| Required | web, scheduler, mentor-booking-worker, jobs-worker, memory-worker, memory-scheduler, password-email-worker, community-email-worker | Every normal deployment |
| Bridge | bridge-worker, bridge-retention | Member-authorized durable sync and adapter credential checks |
| Analytics | analytics-sync | Existing complete analytics configuration checks |
| Handoff | web-candidate | Explicitly managed during code-only web handoff |

Code-only releases keep writers serving during checks and use the
[two-slot web handoff](backend-api-web-handoff.md) for replacement. The candidate
is not part of normal runtime startup. The retired committee remuneration container is stopped and removed by its
exact Compose project/service labels before any migration transition. On code-only rollback,
newly introduced writers with no prior image are stopped before restoring the
previous runtime.

All application writers participate in deployment's stop and rollback inventory,
including optional services that were running before a configuration change.
If stopping any writer fails, deployment aborts before applying migrations.
An incomplete migration transition keeps writers stopped for forward recovery,
including after a partially committed credential backfill. Once the full graph
is applied and checked, recovery may recreate the new image and verify a fresh scheduler tick. Recovery preserves the failure exit
status; it never rolls back to a plaintext-writing image after migration begins.
Adding a service also requires its Compose definition, settings inventory, tests,
and an owning subsystem contract. The database is infrastructure, not an
application writer.

## Backend PostgreSQL deployment modes

Follow the [database cutover and recovery runbook](../ops/database-cutover/README.md) for the maintenance window.

An existing production installation uses the local Compose service `db` and its
`postgres_data` volume. App releases start a missing local database with
`--no-recreate`. An external database deployment uses the same app images and
writer inventory. Configure the backend host's protected `.env` during the
approved writer freeze. Preserve the existing ordered `COMPOSE_FILE` paths and append the
project’s `docker-compose.external-db.yml` last. The example assumes a base-only
installation. Relative and absolute paths are supported. Existing operator files
may pin web and candidate images and tune their `GUNICORN_TIMEOUT`. The deploy
profile, project resources and every other service setting stay canonical.

```dotenv
COMPOSE_FILE=docker-compose.yml:docker-compose.external-db.yml
MLAI_MANAGED_DATABASE_HOST=private-cluster.example.test
DATABASE_URL=postgresql://APP_ROLE:ENCODED_PASSWORD@private-cluster.example.test:25060/medhack?sslmode=verify-full&sslrootcert=/run/secrets/backend_postgres_ca
```

Use the provider's actual private hostname, direct primary port, database name
and percent-encoded credentials. Install the provider CA certificate on the host
at `/etc/mlai/postgres/ca.crt` before activation. Compose mounts it read-only
in each web slot and worker. The host's Compose version must support YAML
`!reset` and optional service env files. Test the actual host CLI against the
overlay before the maintenance window.

* Before cutover, restore the full archive into an isolated managed instance.
  Establish the required owners, grants, sequences, `vector` and `btree_gist`
  extensions. Test Django reads, Roo ledger and balances, and verify the backup
  destination and ability to restore the new primary. The operator runbook for
  the existing archive is [PostgreSQL recovery](../ops/postgres-backup/README.md).
* Pause deployments, external ingress, all writers, optional workers and host
  watchdogs. Close any support tunnels to the old `db` service. Drain sessions and fence the old database, including independent
  consumers outside this Compose project. Capture and compare the agreed final
  checkpoint before introducing the managed settings. Keep the source volume.
* From the backend project directory, run `python3 scripts/check_database_deployment.py`.
  It reads the effective Compose configuration in memory and reports `local`
  or `external`. It rejects mixed targets and a switch while project clients
  still point at the former endpoint. Run the same preflight on the staging
  host first. Printing the full Compose configuration exposes service secrets.
* With the matching application image available and writers still paused, run
  `docker compose run --rm -T --no-deps web python manage.py deploy_preflight`.
  Managed mode checks TLS, a writable primary and both required extensions on
  the connection. Run cutover acceptance and release writers deliberately. The
  normal deploy script can perform independently approved schema changes and
  restart runtime writers; it is not the freeze or data transfer procedure.
* Code rollbacks keep the selected database and CA. To abandon a cutover
  before the first managed write, stop all clients and restore the previous
  host configuration under the same freeze. Once the target accepts writes,
  reconcile or replicate the new transactions before changing the primary.
  App and watchdog restarts inherit the host `COMPOSE_FILE`. Keep independent
  clients on the active DSN and update their backup and restore checks.

## Shared images and retired features

Deployment builds two images: `web` targets the common `runtime` stage and all
non-browser workers reuse `mlai-backend-web`; `jobs-worker` targets `jobs`, adding
Chromium. Compiler tools stay in the dependency builder. Rollback generates
per-service image overrides from the saved manifest so every writer gets its
exact former image even when services share a normal image tag.

The rsync payload and Docker context omit tests, docs, generated static assets
and workstation files. Static assets are still collected and verified in the
common image. Release checks no longer rebuild every memory search vector or
write Firebase bucket CORS: those existing commands are explicit maintenance.
The governed Admin Brain rollout operations remain unchanged.

Victor intake/applicant reporting and committee weekly payouts are retired.
Models, historical migrations and financial evidence remain. Release the Roo
consumer retirement and closed Victor website before the backend removes their
endpoints. See [`feature-lifecycle.md`](feature-lifecycle.md) for removed
features.

## Scheduling and Jobs

`run_scheduled_discovery` calls the bounded `enqueue_daily_jobs` entry point.
The dedicated `run_jobs_worker` command consumes persisted queued runs. Its
`--once` mode consumes at most one run; normal mode polls every five seconds.
Both manual API jobs and scheduled jobs use the existing persisted run settings.
`run_periodic_command` keeps discovery and memory scheduling in one Django
process each, closes stale connections around every tick and preserves failure
handling: discovery exits and clears its health marker on failure; memory waits
and retries. Local discovery retains its previous retry behavior.
The historical `run_daily_jobs_scheduler` service retains synchronous execution
by default for explicit callers; the shared scheduler deliberately uses its
enqueue-only wrapper.

The scheduled staff alert scan uses [a read-only Pulse projection](../content_factory/run_read_projection.py).
It leaves draft and evidence checkpoints in PostgreSQL while preserving failure
codes, cancellation evidence, ownership, incident identity and alert details.
The scan hands off read-only views. The incident writer re-reads and locks the
complete run before persisting any receipt. Worker recovery uses a separate
projection that retains its required checkpoints.

The daily-run endpoint authenticates the opaque Jobs Bearer token or the existing
Roo API-key forms through a service authenticator. Browser JWT parsing must not
intercept these keys. Invalid or missing service credentials return 401; a valid
service key queues a run and returns 202.

Returned runner failures, nested queued-run failures, positive failure counts,
and halted scheduling now produce an overall command failure while allowing the
other selectors to run. Each selector logs its name, returned status and duration.

Ship the scheduler and Jobs worker together. A scheduler upgraded without its
worker will leave runs queued. Single-worker operation is the current baseline;
there is no new fencing token, heartbeat, or automatic recovery for a process
killed after marking a run running. Do not blindly retry such a run: publication
may already have happened. A durable lease and side-effect idempotency design is
still required. Other scheduler runners also still need latency review.

## Aggregate queue health

`python manage.py queue_health --max-pending-seconds 300 --fail-on-degraded`
is a read-only aggregate check. It reports due password-email backlog age,
expired email claims, queued Jobs age, and running Jobs count. It returns a
nonzero exit code when an email claim has expired or a due/queued item exceeds
the age threshold. Without `--fail-on-degraded` it always reports the JSON result.
It does not output recipients, tokens, request payloads, or financial data.

This command does not prove a worker is alive when its queue is empty and does
not detect abandoned running Jobs. Connect it to the owning environment's
monitoring only during an authorised operations change. It has not been run
against production as part of this refactor.

## Python dependencies

Python 3.11.5 is the minimum supported runtime in the 3.11 series. Both requirements source files resolve into
[`requirements.lock`](../requirements.lock), installed with hash verification
by CI and Docker. The framework target is Django 5.2.17 with DRF 3.18.2 and
SimpleJWT 5.5.1. The psycopg binary distribution avoids an implicit dependency on
a machine's locally installed libpq for Python imports.

Static storage uses Django's `STORAGES` configuration. Production and the
`DJANGO_STATIC_BUILD` image-build mode select WhiteNoise's compressed manifest
storage, while local debug mode uses ordinary static storage. Image builds verify
hashed Django Admin and DRF assets before any deployment or migration starts.

Regenerate the lock after intentionally editing either requirements input:

```sh
env -u UV_INDEX_URL -u UV_EXTRA_INDEX_URL uv --no-config pip compile requirements.txt requirements-engine.txt --python-version 3.11.5 --universal --generate-hashes --no-emit-index-url --default-index https://pypi.org/simple --output-file requirements.lock
python scripts/check_dependency_lock.py --record-inputs
python scripts/check_dependency_lock.py
```

Review the dependency diff and run the applicable checks before accepting it.
The input-signature check detects an edited source file paired with an old lock;
it is not a dependency security audit. Hash verification fixes Python package
resolution. The Docker base tag, apt packages, Chromium installation and
production image build are not yet one immutable artifact tested by CI.

## Test assignment

`scripts/check_test_assignment.py` compares repository test modules with CI's
explicit commands. New modules outside the selected lanes fail the check.
Class/method-only selections are reported as partial. Existing omissions are
listed in [`tests/ci-unassigned-baseline.json`](../tests/ci-unassigned-baseline.json)
with a review date of 14 October 2026. This is selection debt, not evidence that
those tests pass or a quarantine of verified failures. Extending the date alone
does not resolve the omissions. The check does not measure assertions, branch
coverage, or detect a newly omitted method inside an already partial module.

`scripts/test_without_database.py` runs explicitly selected unittest and
SimpleTestCase modules with synthetic settings, dotenv disabled, and in-process
database/network connection guards. It rejects Django database test cases.
Tests requiring their own standalone settings should use their documented
runner, as the editorial unit lane does. Database-backed tests still require
specific migration approval before local execution.

## CI test databases

Every database lane in `.github/workflows/deploy.yml` sets
`MLAI_TEST_DATABASE_TEMPLATE`, which selects `mlai/test_runner.py`. The first
`manage.py test` command in a job applies the whole migration chain and saves a
copy; each later command starts from that copy and still runs Django's own
keep-database setup. SQLite keeps the copy as a private file and loads it into
the in-memory test database. PostgreSQL keeps it as a template database. The
copy is keyed on the migration files, the installed apps and the Django
version. That key does not cover project code that migrations import, which
cannot change within one CI job but can between two local runs, so leave the
variable unset locally to keep Django's default runner. A command that selects
no database test neither loads nor saves a copy.

The `postgres-search` and `migration-tests` lanes hold the PostgreSQL data
directory in memory, because emptying every table after each
`TransactionTestCase` was bound by disk syncs. Their first step checkpoints
often, since each emptied table leaves an empty file until the next checkpoint
and an in-memory filesystem holds a limited number of files. The option and the
step belong together. `p2-performance` keeps a disk-backed database so its
timed tick is measured as before.

`Run migration tests` passes `--parallel=auto`, because those tests spend their
time planning migrations in Python on one core. Each worker runs whole test
classes against its own clone of the migrated database. The job installs
`tblib` from `.github/requirements-ci.lock` first, which Django needs to carry a
failure's traceback back from a worker. The other commands stay serial: several
of their suites depend on timing.

The six Slack founder-link migration classes carry `@tag("postgres-only")`,
like some other PostgreSQL-specific tests. The main SQLite regression command
is the only one that excludes that tag, and the `migration-tests` lane selects
the six classes by name. Production runs PostgreSQL only. A contract test fails
when a class or method with that tag is not selected by a PostgreSQL command,
so a newly tagged test cannot drop out of every lane unnoticed.

Each pull request has its own run group, where a later run cancels the one in
progress: normally a newer push replacing the commit before it. A run in
progress on `main` or a manual release is never cancelled; a run still waiting
for its turn there gives way to a newer one, as before. A main push reuses only
a fully successful run on the pull request's final commit, so a cancelled run
is never read, and a main push that finds no such run runs every lane.

The proposed [26 September disposable-test inventory](refactor-release-test-migrations-2026-09-26.json)
is enforced by `scripts/test_refactor_database.py`. The harness requires recorded
approval, an exact file set and SHA-256 match (including the new migrations), and
a graph without conflicting leaves. Until the proposed scope is approved, the
harness refuses replay. The previous September inventories remain historical
records; they do not cover the current integrated graph.

After that scope is approved, the harness creates its own temporary PostgreSQL
cluster with Unix-socket access only, or a fresh temporary SQLite database, with
synthetic settings, dotenv disabled and external networking blocked. `--replay`
seeds plaintext at Content Factory 0038; `--replay-from-main` instead seeds an
existing 0041 editorial record, preserves that branch while applying credential
compatibility, and verifies the final merge leaves both editorial content and
encrypted credentials intact. Run the two modes in separate invocations. The
harness rejects existing database URLs and removes its database files after
stopping the cluster. This remains scoped test approval, not production approval.

## Legacy profile avatar uploads

The authenticated `PATCH /api/v1/auth/update-profile/` and
`PATCH /api/v1/auth/update_user/` endpoints accept multipart `avatar` and
`team_avatar` fields. Team uploads still require membership in the eligible
team for the requested app. Each image must be at most 10 MiB, 24 million
pixels and 8,192 pixels on either side. The stored derivative fits within
300 × 300 pixels. Rejected images return HTTP 400 with `error` and `field`.
Storage failures return HTTP 503 with the same fields. A failed avatar request
leaves the saved profile and avatar URLs unchanged.
