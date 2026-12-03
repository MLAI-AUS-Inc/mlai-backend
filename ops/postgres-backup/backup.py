#!/usr/bin/env python3
"""Back up the MLAI Backend database and rehearse recovery into an isolated database."""
import argparse
import hashlib
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

HOST = "mlai-backend"
TAG = "backend-postgresql"
DATABASE = "medhack"
DB_CONTAINER = "mlai-backend-db-1"
FILES = ("manifest.json", "database.dump", "roles.sql")
LEGACY_PROOF = """
SELECT jsonb_build_object(
    'database', current_database(),
    'server_major', current_setting('server_version_num')::integer / 10000,
    'extensions', (SELECT jsonb_object_agg(extname, extversion) FROM pg_extension),
    'db_owner', (SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database()),
    'ledger_owner', (SELECT pg_get_userbyid(relowner) FROM pg_class
                     WHERE oid='public.roo_pointspurchase'::regclass),
    'readonly_ledger_select', has_table_privilege('readonly','public.roo_pointspurchase','SELECT'),
    'readonly_ledger_insert', has_table_privilege('readonly','public.roo_pointspurchase','INSERT'),
    'public_tables', (SELECT count(*) FROM pg_class
                      WHERE relnamespace='public'::regnamespace AND relkind IN ('r','p')),
    'public_indexes', (SELECT count(*) FROM pg_class
                       WHERE relnamespace='public'::regnamespace AND relkind IN ('i','I')),
    'public_sequences', (SELECT count(*) FROM pg_class
                         WHERE relnamespace='public'::regnamespace AND relkind='S'),
    'django_migrations', (SELECT count(*) FROM public.django_migrations),
    'migration_names_md5', (SELECT md5(string_agg(app || '/' || name, ',' ORDER BY app COLLATE "C", name COLLATE "C"))
                            FROM public.django_migrations),
    'django_content_types', (SELECT count(*) FROM public.django_content_type),
    'roo_purchases', (SELECT count(*) FROM public.roo_pointspurchase)
)
"""


# Each group uses a constant-memory, order-independent fingerprint of its keyed
# financial records. Identity values only enter the hash inside PostgreSQL.
ACCOUNT_AMOUNTS = (
    "balance_microroo", "earned_balance_microroo", "purchased_topup_balance_microroo",
    "digital_balance_microroo", "digital_refund_debt_microroo", "lifetime_earned_microroo",
    "lifetime_purchased_topup_microroo", "lifetime_spent_microroo", "expired_or_reversed_microroo",
)
LEDGER_AMOUNTS = ("delta", "points_delta", "delta_microroo", "points_delta_microroo",
                  "digital_delta_microroo", "purchased_delta_microroo")


def finance_query(table, groups, amounts, identifiers, counts=()):
    columns = ", ".join((*identifiers, *groups, *amounts))
    fingerprint = ("bit_xor(('x' || left(encode(sha256(convert_to(jsonb_build_array("
                   + columns + ")::text, 'UTF8')), 'hex'), 32))::bit(128))::text AS fingerprint")
    fields = [*groups, "count(*) AS rows", *[f"sum({col}) AS {col}" for col in amounts],
              *[f"count({col}) AS {col}_count" for col in counts], fingerprint]
    group_cols = ", ".join(groups)
    group_sql = " GROUP BY " + group_cols if groups else ""
    order_sql = " ORDER BY " + ", ".join(col + ' COLLATE "C"' for col in groups) if groups else ""
    return ("(SELECT coalesce(jsonb_agg(to_jsonb(g)" + order_sql + "), '[]'::jsonb) FROM (SELECT "
            + ", ".join(fields) + " FROM public." + table + group_sql + ") g)")


# pg_restore reassigns catalog OIDs. Use names for stable ACL evidence, including
# per-column grants and future-object defaults. Do not materialize table rows.
READER_ACL = """
(SELECT jsonb_build_object('grants', count(*), 'fingerprint',
    bit_xor(('x' || left(encode(sha256(convert_to(
        jsonb_build_array(a.object_key, pg_get_userbyid(p.grantor),
                          CASE WHEN p.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(p.grantee) END,
                          p.privilege_type, p.is_grantable)::text, 'UTF8')), 'hex'), 32))::bit(128))::text)
 FROM (
   SELECT jsonb_build_array('database',datname) AS object_key,datacl AS acl
     FROM pg_database WHERE datname=current_database()
   UNION ALL SELECT jsonb_build_array('schema',nspname), nspacl FROM pg_namespace WHERE nspname='public'
   UNION ALL SELECT jsonb_build_array('relation',relname),relacl
     FROM pg_class WHERE relnamespace='public'::regnamespace
   UNION ALL SELECT jsonb_build_array('column',c.relname,a.attname),a.attacl
     FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
     WHERE c.relnamespace='public'::regnamespace AND a.attacl IS NOT NULL AND NOT a.attisdropped
   UNION ALL SELECT jsonb_build_array('default',pg_get_userbyid(d.defaclrole),n.nspname,d.defaclobjtype),
                    d.defaclacl FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid=d.defaclnamespace
     WHERE d.defaclrole='medhack'::regrole
 ) a CROSS JOIN LATERAL aclexplode(a.acl) p WHERE p.grantee='readonly'::regrole)
"""
# Financial replay authorities outside the primary wallet and ledger. Hash only
# receipt identity, linkage and settlement fields. Large text, messages and third-
# party payloads are unnecessary to compare a debit with its refund.
RECEIPTS = {
    "appleiaptransaction": ("id user_id environment transaction_id original_transaction_id account_token product_id "
                            "quantity granted_microroo price_milliunits currency status grant_ledger_id reversal_ledger_id "
                            "payload_digest revoked_at latest_signed_at"),
    "appleiapnotification": "id transaction_id environment notification_type subtype status signed_at payload_digest",
    "officemanagerprovenancereconciliation": "id booking_id debit_ledger_id purchased_microroo assignment_refund_snapshot",
    "officemanagerprovenancebucketrepair": "id reconciliation_id ledger_id purchased_microroo account_before",
    "officemanagerrefundreversalprovenance": "id assignment_id reversal_ledger_id purchased_microroo",
    "officemanagerassignment": ("id booking_id user_id status points_refunded purchased_points_refunded_microroo "
                                "refund_ledger_entry_id refund_reversal_ledger_entry_id"),
    "officemanagerclaimattempt": "attempt_id assignment_id generation booking_date outcome points_refunded",
    "coworkingbooking": "id user_id status points_cost purchased_points_cost_microroo ledger_entry_id refund_ledger_entry_id",
    "coworkingbookingoperation": "id kind request_fingerprint http_status",
    "meetingroombooking": ("id user_id status client_request_id points_cost purchased_points_cost_microroo "
                           "ledger_entry_id refund_ledger_entry_id"),
    "boostpostadmission": "id user_id submission_key status charged_points ledger_entry_id",
    "cybertestcheckout": "id user_id status test_mode audit_id binding_sha256 points spend_ledger_id refund_ledger_id",
    "eventdiscountredemption": "id user_id status request_id reserved_microroo purchased_microroo ledger_entry_id",
    "codingturn": "id user_id idempotency_key status reserved_microroo settled_microroo released_microroo",
    "codingmodelcall": "id turn_id call_id status reserved_microroo charged_microroo ledger_entry_id",
    "pointsrequest": "id manual_time_key native_event_id status points ledger_entry_id",
    "rewardredemption": "id user_id reward_id quantity status ledger_entry_id",
}
FINANCIAL_PROOF = {
    "accounts": finance_query("roo_pointsaccount", (), ACCOUNT_AMOUNTS, (
        "user_id", "balance", "earned_balance", "purchased_topup_balance", "lifetime_earned",
        "lifetime_purchased_topup", "lifetime_spent", "expired_or_reversed_points", "microroo_initialized")),
    "ledger": finance_query("roo_ledger", ("kind", "source"), LEDGER_AMOUNTS, (
        "id", "user_id", "slack_user_id", "idempotency_key", "reference_type", "reference_id", "refund_of_id"),
        counts=("idempotency_key", "refund_of_id")),
    "purchases": finance_query("roo_pointspurchase", ("status", "currency"), ("points_amount", "amount_cents"),
                               ("id", "user_id", "slack_user_id", "ledger_entry_id", "stripe_checkout_session_id",
                                "checkout_request_id", "pack_id"), counts=("checkout_request_id", "ledger_entry_id")),
    **{table: finance_query("roo_" + table, (), (), columns.split()) for table, columns in RECEIPTS.items()},
}
# Stable serialization for receipt timestamps regardless of host, role or database settings.
PROOF = "SET TIME ZONE 'UTC'; SET DateStyle='ISO,YMD'; " + LEGACY_PROOF + " || jsonb_build_object('roo', jsonb_build_object(" + ", ".join(
    f"'{name}', {query}" for name, query in FINANCIAL_PROOF.items()
) + "), 'readonly_acl', " + READER_ACL + ")"


# Managed PostgreSQL supplies its own administrator and maintenance roles. Only
# the application identities are login roles in the isolated rehearsal.
MANAGED_ROLES = """
WITH db AS (SELECT * FROM pg_database WHERE datname=current_database()),
roles_needed(oid) AS (
    SELECT 'medhack'::regrole::oid UNION SELECT 'readonly'::regrole::oid
    UNION SELECT refobjid FROM pg_shdepend s, db WHERE s.dbid=db.oid AND s.refclassid='pg_authid'::regclass
    UNION SELECT datdba FROM db
    UNION SELECT a.grantor FROM db CROSS JOIN LATERAL aclexplode(db.datacl) a
    UNION SELECT a.grantee FROM db CROSS JOIN LATERAL aclexplode(db.datacl) a
)
SELECT format('CREATE ROLE %I %s;',r.rolname,
              CASE WHEN r.rolname IN ('medhack','readonly') THEN 'LOGIN' ELSE 'NOLOGIN' END)
FROM pg_roles r JOIN roles_needed n ON r.oid=n.oid WHERE left(r.rolname,3)<>'pg_' ORDER BY r.rolname
"""


def output(*args, env=None):
    return subprocess.check_output(args, text=True, env=env).strip()


def psql(container, role, db):
    return ["docker", "exec", "-i", container, "psql", "-XqAtw", "-v", "ON_ERROR_STOP=1",
            "--username", role, "--dbname", db]


def image_platform(image):
    if not image.get("Os") or not image.get("Architecture"):
        return None
    platform = image["Os"] + "/" + image["Architecture"]
    return platform + "/" + image["Variant"] if image.get("Variant") else platform


def container_manifest(container):
    return json.loads(output("docker", "inspect", "-f", "{{json .ImageManifestDescriptor}}", container))


def resolve_image(reference, *, expected=None, platform=None, container=None, expected_child=None):
    parent = json.loads(output("docker", "image", "inspect", reference))[0]
    if expected is not None and parent["Id"] != expected:
        raise ValueError("Restore image differs from the recorded identity; retrieve the recorded digest")
    media_type = (parent.get("Descriptor") or {}).get("mediaType", "")
    is_index = media_type.endswith(("image.index.v1+json", "manifest.list.v2+json"))
    if is_index and container:
        running = container_manifest(container)
        plat = running["platform"]
        platform = "/".join(filter(None, (plat["os"], plat["architecture"], plat.get("variant"))))
        expected_child = running["digest"]
    platform = platform or image_platform(parent)
    if not platform or not re.fullmatch(r"[a-z0-9]+/[a-z0-9]+(?:/[a-z0-9]+)?", platform):
        raise ValueError("Supply the original image platform, e.g. MLAI_RESTORE_PLATFORM=linux/amd64")
    if is_index:
        # Resolve from the immutable parent, even if the provided reference was a tag.
        child = json.loads(output("docker", "image", "inspect", "--platform", platform, parent["Id"]))[0]
    else:
        child = parent
    if image_platform(child) != platform:
        raise ValueError("Docker image architecture differs from the requested restore platform")
    child_digest = (child.get("Descriptor") or {}).get("digest") or child["Id"]
    if expected_child and expected_child != child_digest:
        raise ValueError("Resolved platform image differs from the recorded image manifest")
    return {"id": parent["Id"], "child": child_digest, "platform": platform, "is_index": is_index,
            "repo_digests": parent.get("RepoDigests") or []}


class Source:
    def __init__(self):
        self.mode = os.environ.get("MLAI_BACKUP_SOURCE", "container")
        self.env = None
        if self.mode == "container":
            self.exec = ["docker", "exec", "-i", DB_CONTAINER]
        elif self.mode == "managed":
            self.exec = []
            # Discard ambient libpq credentials, service overrides and TLS defaults.
            self.env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
            host = os.environ["MLAI_BACKUP_PGHOST"]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host):
                raise ValueError("Expected a single managed PostgreSQL DNS hostname")
            port = str(int(os.environ.get("MLAI_BACKUP_PGPORT", "25060")))
            ca = Path(os.environ["MLAI_BACKUP_PGCA"])
            passfile = Path(os.environ["MLAI_BACKUP_PGPASSFILE"])
            if not (ca.is_absolute() and ca.is_file() and passfile.is_absolute()
                    and passfile.is_file() and passfile.stat().st_uid == os.geteuid()
                    and not passfile.stat().st_mode & 0o077):
                raise ValueError("Expected a CA file and a private operator-owned PostgreSQL passfile")
            self.env.update(PGHOST=host, PGPORT=port, PGSSLMODE="verify-full", PGSSLROOTCERT=str(ca),
                            PGPASSFILE=str(passfile), PGGSSENCMODE="disable", PGCONNECT_TIMEOUT="15",
                            PGAPPNAME="mlai-postgres-backup")
        else:
            raise ValueError("Unknown MLAI_BACKUP_SOURCE")
        self.psql = [*self.exec, "psql", "-XqAtw", "-v", "ON_ERROR_STOP=1",
                     "--username", DATABASE, "--dbname", DATABASE]

    def query(self, sql):
        return output(*self.psql, "-c", sql, env=self.env)

    def describe_image(self):
        if self.mode == "managed":
            image_ref = os.environ["MLAI_MANAGED_RESTORE_IMAGE"]
            if not re.fullmatch(r"[^@\s]+@sha256:[a-f0-9]{64}", image_ref):
                raise ValueError("Pin the managed rehearsal image by registry digest")
        else:
            image_ref = output("docker", "inspect", "-f", "{{.Image}}", DB_CONTAINER)
        return resolve_image(image_ref, container=DB_CONTAINER if self.mode == "container" else None,
                             platform=os.environ.get("MLAI_MANAGED_RESTORE_PLATFORM") if self.mode == "managed" else None)

    def validate(self):
        sql = ("SELECT (SELECT count(*) FROM pg_tablespace WHERE spcname NOT IN ('pg_default','pg_global'))"
               " + (SELECT count(*) FROM pg_class WHERE relpersistence='u' AND relkind IN ('r','m'));")
        if self.query(sql) != "0":
            raise ValueError("Custom tablespaces or unlogged tables require a revised recovery plan")
        if self.mode == "managed":
            db_major = int(self.query("SHOW server_version_num")) // 10000
            match = re.search(r"PostgreSQL\) (\d+)", output("pg_dump", "--version", env=self.env))
            if not match or int(match.group(1)) != db_major:
                raise ValueError("Use a managed pg_dump client matching the database major version")
            # Membership or a privileged reader cannot be replayed as two plain logins.
            valid = self.query("""
                SELECT current_database()='medhack' AND current_user='medhack'
                  AND (SELECT pg_get_userbyid(datdba)='medhack' FROM pg_database WHERE datname=current_database())
                  AND (SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid())
                  AND (SELECT count(*)=2 FROM pg_roles WHERE rolname IN ('medhack','readonly')
                      AND rolcanlogin AND rolinherit AND NOT (rolsuper OR rolcreatedb OR rolcreaterole
                          OR rolreplication OR rolbypassrls))
                  AND NOT EXISTS (SELECT 1 FROM pg_auth_members
                      WHERE member IN ('medhack'::regrole,'readonly'::regrole))
                  AND NOT EXISTS (SELECT 1 FROM pg_class c WHERE c.relnamespace='public'::regnamespace
                      AND c.relowner<>'medhack'::regrole AND NOT EXISTS (SELECT 1 FROM pg_depend d
                      WHERE d.classid='pg_class'::regclass AND d.objid=c.oid AND d.deptype='e'))
            """)
            if valid != "t":
                raise ValueError("Managed source ownership, TLS or application roles require review")


def require_space(directory, required):
    if shutil.disk_usage(directory).free < required + 2 * 1024**3:
        raise ValueError("Insufficient free space for a backup or restore with a 2 GiB reserve")


def create_files(directory):
    source = Source()
    source.validate()
    source_bytes = int(source.query("SELECT pg_database_size(current_database())"))
    require_space(directory, source_bytes)
    image = source.describe_image()
    with subprocess.Popen(source.psql, env=source.env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as session:
        try:
            session.stdin.write("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
                                "SET LOCAL max_parallel_workers_per_gather=0;\n"
                                "SELECT pg_export_snapshot();\n" + PROOF + ";\n")
            session.stdin.flush()
            snapshot = session.stdout.readline().strip()
            if not re.fullmatch(r"[0-9A-Fa-f]+-[0-9A-Fa-f]+-[0-9]+", snapshot):
                raise ValueError("Could not export a PostgreSQL snapshot")
            proof = json.loads(session.stdout.readline())
            if proof["django_migrations"] < 1 or "vector" not in proof["extensions"]:
                raise ValueError("Source does not match the Backend database")
            if source.mode == "managed":
                # Preserve ACLs/owners in the archive, including references to
                # provider identities, without recovering provider login powers.
                roles = source.query("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; "
                                     f"SET TRANSACTION SNAPSHOT '{snapshot}'; " + MANAGED_ROLES)
                (directory / "roles.sql").write_text(roles + "\n")
            else:
                with (directory / "roles.sql").open("wb") as roles:
                    subprocess.run([*source.exec, "pg_dumpall", "-w", "--roles-only", "--no-role-passwords",
                                    "--username", DATABASE, "--database", DATABASE], check=True, stdout=roles)
            with (directory / "database.dump").open("wb") as dump:
                subprocess.run([*source.exec, "nice", "-n", "15", "pg_dump", "-w", "-Fc", "-Z1",
                                "--lock-wait-timeout=30s", "--snapshot", snapshot,
                                "--username", DATABASE, "--dbname", DATABASE], check=True, stdout=dump,
                               env=source.env)
        finally:
            session.stdin.close()
        if session.wait() != 0:
            raise RuntimeError("Snapshot exporter failed")
    with (directory / "database.dump").open("rb") as dump:
        subprocess.run([*source.exec, "pg_restore", "--list"], stdin=dump, stdout=subprocess.DEVNULL,
                       check=True, env=source.env)
    identity = {"mode": source.mode, "server_version": source.query("SHOW server_version"),
                "database": DATABASE, "role": DATABASE}
    if source.mode == "managed":
        identity.update(host=source.env["PGHOST"], port=source.env["PGPORT"],
                        ca_sha256=hashlib.sha256(Path(source.env["PGSSLROOTCERT"]).read_bytes()).hexdigest())
    else:
        identity.update(container=DB_CONTAINER, image=image["id"])
    (directory / "manifest.json").write_text(json.dumps({
        "format": 2, "source": identity, "restore_image": image["id"], "restore_child": image["child"],
        "restore_platform": image["platform"], "image_digests": image["repo_digests"],
        "database_bytes": source_bytes, "proof": proof,
    }, sort_keys=True) + "\n")



def backup(*, hold=False, skip_retention=False):
    state = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/mlai-postgres-backup"))
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.is_symlink() or state.stat().st_uid != os.geteuid() or state.stat().st_mode & 0o077:
        raise ValueError("Backup scratch directory must be owned by the operator and private")
    with (state / "backup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pending = state / "pending"
        # Remove only this job's known artifacts if a power failure interrupted the last dump.
        if pending.exists():
            if pending.is_symlink() or not pending.is_dir() or set(p.name for p in pending.iterdir()) - set(FILES):
                raise ValueError("Unexpected backup scratch contents")
            for name in FILES:
                (pending / name).unlink(missing_ok=True)
            pending.rmdir()
        pending.mkdir(mode=0o700)
        try:
            create_files(pending)
            if any((pending / n).stat().st_size == 0 for n in FILES):
                raise ValueError("Refusing to upload an empty backup file")
            tags = ["--tag", TAG]
            if hold:
                tags.extend(["--tag", "cutover-hold"])
            proc = subprocess.run(["restic", "backup", "--host", HOST, *tags, "--json", "--", *FILES], cwd=pending, stdout=subprocess.PIPE,
                                  text=True, check=True)
            snapshot = next(json.loads(l)["snapshot_id"] for l in proc.stdout.splitlines()
                            if json.loads(l).get("message_type") == "summary")
            options = ["--host", HOST, "--tag", TAG]
            candidates = json.loads(output("restic", "snapshots", "--json", *options))
            matches = [row["id"] for row in candidates if row["id"].startswith(snapshot)]
            if len(matches) != 1:
                raise ValueError("Could not identify the uploaded snapshot")
            print("Uploaded snapshot", matches[0], flush=True)
        finally:
            shutil.rmtree(pending)
        if skip_retention:
            print("Retention skipped for this run", flush=True)
            return
        subprocess.run(["restic", "forget", *options, "--group-by", "host,tags",
                        "--keep-daily", "14", "--keep-last", "1", "--keep-tag", "cutover-hold", "--prune"], check=True)


def restore_member(snapshot, member, command):
    # A restore error may include COPY row contents. Keep client stderr out of shared logs.
    with subprocess.Popen(["restic", "dump", snapshot, "/" + member], stdout=subprocess.PIPE) as src:
        try:
            destination = subprocess.run(command, stdin=src.stdout, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
        finally:
            src.stdout.close()
        if src.wait() != 0 or destination.returncode != 0:
            raise RuntimeError("Failed to download or restore " + member)


def restore(snapshot):
    if not re.fullmatch(r"[a-f0-9]{64}", snapshot):
        raise ValueError("Use the full snapshot ID from the backup receipt")
    candidates = json.loads(output("restic", "snapshots", "--json", "--host", HOST, "--tag", TAG))
    if snapshot not in {r["id"] for r in candidates}:
        raise ValueError("The requested snapshot is outside this deployment's backups")
    manifest = json.loads(output("restic", "dump", snapshot, "/manifest.json"))
    if manifest["format"] not in (1, 2) or manifest["proof"]["database"] != DATABASE:
        raise ValueError("Unexpected backup manifest")
    # The image must already be available locally. Use a verified digest even on another host.
    expected_image = manifest["source_image"] if manifest["format"] == 1 else manifest["restore_image"]
    image = os.environ.get("MLAI_RESTORE_IMAGE") or expected_image
    platform = manifest["restore_platform"] if manifest["format"] == 2 else os.environ.get("MLAI_RESTORE_PLATFORM")
    resolved = resolve_image(image, expected=expected_image, platform=platform, expected_child=manifest.get("restore_child"))
    # The parent digest plus verified platform pins the exact child even in
    # containerd stores that cannot run the child manifest as a standalone ID.
    docker_run = ["docker", "run", "--pull", "never", "--rm", "--network", "none",
                  "--platform", resolved["platform"], "--volume", "/var/lib/postgresql/data"]
    # The daemon can live in another VM or on a remote host. Probe free bytes
    # on an anonymous Docker volume, using the same image/filesystem as the drill.
    disk = output(*docker_run, "--entrypoint", "df", resolved["id"], "-Pk", "/var/lib/postgresql/data")
    free_kib = int(disk.splitlines()[-1].split()[-3])
    if free_kib * 1024 < 2 * manifest["database_bytes"] + 2 * 1024**3:
        raise ValueError("Insufficient space on the Docker restore volume (includes 2 GiB reserve)")
    role = "mlai_restore_" + uuid.uuid4().hex[:16]
    container = output(*docker_run, "--detach", "--cpus", "1",
                       "--memory", "1024m", "--memory-swap", "1024m", "--pids-limit", "128",
                       "--name", role, "--env", "POSTGRES_USER=" + role, "--env", "POSTGRES_DB=postgres",
                       "--env", "POSTGRES_HOST_AUTH_METHOD=trust",
                       resolved["id"], "postgres", "-c", "listen_addresses=",
                       "-c", "max_parallel_maintenance_workers=0", "-c", "max_parallel_workers_per_gather=0")
    try:
        if resolved["is_index"] and container_manifest(container)["digest"] != resolved["child"]:
            raise ValueError("Docker started a different platform manifest; refusing to download the database")
        # The entrypoint's temporary initialization server also accepts pg_isready. Wait for final PID 1.
        for _ in range(120):
            ready = subprocess.run(["docker", "exec", container, "sh", "-ec",
                                    'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U "$POSTGRES_USER" -d postgres'],
                                   stderr=subprocess.DEVNULL)
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("Isolated PostgreSQL failed to start")
        restore_member(snapshot, "roles.sql", psql(container, role, "postgres"))
        restore_member(snapshot, "database.dump", ["docker", "exec", "-i", container, "pg_restore", "-w",
                       "--exit-on-error", "--create", "--username", role, "--dbname", "postgres"])
        proof_sql = LEGACY_PROOF if manifest["format"] == 1 else PROOF
        restored = json.loads(output(*psql(container, role, DATABASE), "-c", proof_sql))
        if restored != manifest["proof"]:
            raise ValueError("Restored database differs from the snapshot proof")
        print("Restore verified", snapshot, "manifest format", manifest["format"], flush=True)
    finally:
        subprocess.run(["docker", "rm", "--force", "--volumes", container], check=True,
                       stdout=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("backup")
    create.add_argument("--hold", action="store_true", help="Tag this snapshot for retention through cutover")
    create.add_argument("--skip-retention", action="store_true", help="Upload without forgetting or pruning any snapshots")
    commands.add_parser("proof")
    commands.add_parser("restore").add_argument("snapshot_id")
    args = parser.parse_args()
    os.umask(0o077)
    # The systemd service terminates the whole control group and allows finally blocks to clean up.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    if args.command == "backup":
        backup(hold=args.hold, skip_retention=args.skip_retention)
    elif args.command == "proof":
        source = Source()
        source.validate()
        print(source.query(PROOF))
    else:
        restore(args.snapshot_id)


if __name__ == "__main__":
    main()
