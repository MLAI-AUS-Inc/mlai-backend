# Backend PostgreSQL recovery

This is a logical recovery point for the production `medhack` database and its roles. The daily timer runs at 03:35 Australia/Melbourne with up to ten minutes of jitter. It keeps 14 days with successful snapshots. Changes after the latest dump require a newer backup or separately configured WAL archiving.

Each snapshot contains a PostgreSQL custom-format database archive, password-free role definitions and an encrypted-at-rest verification manifest. The archive and its financial evidence share an exported read-only snapshot. Format 2 records the source type and version, isolated recovery image and platform, extension versions, public table/index/sequence totals, migration inventory and the reader's explicit database, schema, relation, column and default grants. The Roo checks include account balance buckets in microroo, ledger totals by kind and source, and purchase points and cents by status and currency. Ledger idempotency keys, checkout request IDs, Apple IAP transactions and notification replay IDs, Office Manager refund provenance, booking refunds, boost and service charges, holds and redemption receipts contribute keyed financial fingerprints. Order-independent keyed-row fingerprints also detect changes that cancel out in the totals, such as moving a balance between members. Only aggregate evidence leaves PostgreSQL in the manifest. Full row contents remain in the encrypted archive. Earlier format 1 snapshots still verify against their original evidence. The backup job uses a private staging directory on the database host. It validates the dump before uploading and removes temporary files. Interrupted uploads and failed dumps do not advance retention. Restic encrypts the repository. Store its recovery password and a retrieval credential independently of the source host. Preserve application credentials in their existing secret store for re-establishing role passwords during disaster recovery.

## Install

Use a **dedicated private off-host repository**. Scope the storage credential to that repository. Run as root on the production database host with Docker, Python 3 and restic 0.16.4 or later. The default source uses the existing production database container and local socket authentication. Installations keep their existing schedule when upgrading the single executable.

1. Install `backup.py` as mode 0755 at `/usr/local/lib/mlai-postgres-backup/backup.py`. Install both unit files at `/etc/systemd/system/`.
2. Create root-owned directory `/etc/mlai-postgres-backup` with mode 0700 and files `restic-password` and `repository.env` with mode 0600. Use systemd-compatible shell assignments in the environment file. Set `RESTIC_REPOSITORY` to the dedicated repository. For an S3-compatible repository, also supply its scoped `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_DEFAULT_REGION`. Keep secret values out of shell history, source and logs.
3. In a private root shell, run the following to load the configuration. For a new dedicated repository, use `restic init` once. For an existing repository, use `restic snapshots` and verify its identity before installation.

   ```sh
   set -a
   . /etc/mlai-postgres-backup/repository.env
   set +a
   export RESTIC_PASSWORD_FILE=/etc/mlai-postgres-backup/restic-password
   ```

4. Run `systemctl daemon-reload`, then `systemctl start mlai-postgres-backup.service`. Read the full uploaded snapshot ID from `journalctl -u mlai-postgres-backup.service`. Complete the restore rehearsal below before enabling the schedule with `systemctl enable --now mlai-postgres-backup.timer`.
5. Check `systemctl list-timers mlai-postgres-backup.timer`, the last service result and the timestamp of the newest matching snapshot. A missed backup leaves the previous snapshots accessible.

## Managed PostgreSQL

Install native PostgreSQL clients (`psql`, `pg_dump`, `pg_restore`) of the source server's major version on the backup host. Set an explicit service `PATH` with the matching client directory first if the host has multiple client majors. Allow it to reach the managed primary's direct private DNS endpoint. The snapshot exporter and dump need concurrent database sessions on the same primary. Use the backend database owner login `medhack` with its password in a mode 0600 operator-owned libpq passfile. Install the provider CA certificate locally. Provision the managed application database and name both application roles as on the source. The database and its application tables belong to `medhack`. `medhack` and `readonly` are ordinary login roles. Review any additional memberships or privileged role flags first.

Pull a known PostgreSQL image with the same server major and extension versions. Record its registry digest and platform and verify them on the separate recovery host. Configure these non-secret assignments in the service environment alongside the existing restic settings:

```ini
MLAI_BACKUP_SOURCE=managed
MLAI_BACKUP_PGHOST=<private-primary-DNS-name>
MLAI_BACKUP_PGPORT=25060
MLAI_BACKUP_PGCA=/etc/mlai-postgres-backup/managed-ca.crt
MLAI_BACKUP_PGPASSFILE=/etc/mlai-postgres-backup/managed.pgpass
MLAI_MANAGED_RESTORE_IMAGE=<pgvector-repository>@sha256:<verified-digest>
```

Use a passfile entry for the exact host, port, database and user. The client enforces TLS with certificate and hostname verification. The dump preserves application object owners and access grants. The rehearsal creates password-free application logins and inert, no-login placeholders for other explicitly referenced ownership or ACL identities. Provider-wide users and administrative powers remain under the provider's control. Full server role scripts from the old VM are for isolated rehearsal. Applying them directly to the managed service can create incorrect permissions or fail on provider-owned roles.

On the initial format upgrade, run `backup.py backup --skip-retention` from the private backup environment. It uploads and verifies the exact snapshot ID without expiring previous recovery points. Restore this new ID before putting the upgraded executable on the scheduled path.

Keep the final frozen-source dump through the rollback window. Run `backup.py backup --hold --skip-retention` after the write fence. This applies the hold at creation, so the printed ID is final and no existing snapshots can be pruned by this run. Restic may expire an earlier snapshot when two successful runs occur on the same day. To protect an already-created, untagged snapshot, apply `restic tag --add cutover-hold FULL_SNAPSHOT_ID`, record the replacement full snapshot ID using `restic snapshots --json --host mlai-backend --tag backend-postgresql,cutover-hold`, and verify recovery with that ID. The retention job keeps snapshots tagged `cutover-hold`. Once the owner closes the rollback window, remove that tag from the specified receipt with `restic tag --remove cutover-hold FULL_HELD_SNAPSHOT_ID` to resume normal retention. Retagging changes a snapshot's ID.

Before an endpoint switch, capture `backup.py proof` on the write-fenced source and the fully restored candidate using each endpoint's source configuration. Save receipts privately and compare the Roo, grant and schema evidence. This command executes a single consistent read-only SQL statement. After the switch, install the updated `backup.py` at the existing service path, change the service environment to the managed endpoint, start the service and restore the resulting snapshot by its full ID. Check the encrypted manifest's source mode and host against the write primary. A successful old-VM dump after a switch can protect a stale copy. Keep both the managed provider recovery policy and the independent restic schedule under monitoring.

## Restore rehearsal

Run the following in a root shell with the same repository environment and recovery password. The command downloads the actual off-host snapshot and uses a disposable database container with no network, no host ports, one CPU, 1 GiB memory and a fresh anonymous Docker volume. It does not connect to the production database. Allow room on Docker's filesystem for a full restored database, indexes and temporary WAL. On another host, pull the digest recorded in the manifest for the recorded source/rehearsal platform and set `MLAI_RESTORE_IMAGE` to that reference. Its local image identity must match the manifest. For multi-architecture indexes, format 2 records the parent image ID, platform and exact child manifest. The drill uses the locally cached platform from that immutable parent and verifies the started container digest before retrieving database data. For a historical format 1 snapshot on another CPU architecture, set `MLAI_RESTORE_PLATFORM` to the recorded source host architecture (e.g. `linux/amd64`). The Docker daemon must support running that architecture. Disk space is checked on an anonymous daemon volume, including with Docker Desktop.

```sh
/usr/local/lib/mlai-postgres-backup/backup.py restore FULL_SNAPSHOT_ID
```

A successful run prints the snapshot ID and verified manifest format. Business totals, fingerprints and member identifiers stay out of service logs. Restore errors stop the rehearsal and the disposable container and volume are removed. Store the result and date with the backup receipt. If an operator or the host is killed abruptly, inspect containers with the `mlai_restore_` name prefix and remove only the rehearsal container and its anonymous volume. Application promotion, authentication reset and traffic cutover require a separate recovery operation.

To stop future backups, run `systemctl disable --now mlai-postgres-backup.timer`. Retain the repository and its recovery credentials.

## Synthetic verification

Run `python3.11 -m unittest discover -s ops/postgres-backup -v` from the repository root. To include an actual TLS dump, encrypted restic repository and isolated format 1 and 2 restores, set `MLAI_TEST_PGVECTOR_IMAGE` to a locally pulled, digest-pinned pgvector image matching the installed PostgreSQL client major. The test binds a disposable source to a random loopback port and uses synthetic fixtures. It requires Docker, openssl, restic, native PostgreSQL clients and enough Docker volume space for the 2 GiB reserve.
