"""Synthetic PostgreSQL recovery tests. The end-to-end test uses an opt-in, digest-pinned local image."""
from importlib import import_module
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

backup = import_module("ops.postgres-backup.backup")


class ConfigurationTests(unittest.TestCase):
    def test_classic_content_addressed_image(self):
        flat = {"Id": "sha256:classic", "Os": "linux", "Architecture": "amd64"}
        with patch.object(backup, "output", return_value=json.dumps([flat])) as inspect:
            resolved = backup.resolve_image("fixture", expected=flat["Id"], platform="linux/amd64")
            self.assertEqual(resolved["child"], flat["Id"])
            self.assertFalse(resolved["is_index"])
            inspect.assert_called_once()
            with self.assertRaises(ValueError):
                backup.resolve_image("fixture", expected="sha256:other")

    def test_index_requires_explicit_platform_when_native_variant_is_absent(self):
        parent = {"Id": "sha256:index", "Descriptor": {"mediaType": "application/vnd.oci.image.index.v1+json"}}
        with patch.object(backup, "output", return_value=json.dumps([parent])):
            with self.assertRaisesRegex(ValueError, "original image platform"):
                backup.resolve_image("fixture", expected=parent["Id"])

    def test_managed_source_rejects_plaintext_and_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            ca, password = [Path(tmp) / path for path in ("ca", "password")]
            ca.touch()
            password.touch(mode=0o600)
            with patch.dict(os.environ, {
                "MLAI_BACKUP_SOURCE": "managed", "MLAI_BACKUP_PGHOST": "db.test",
                "MLAI_BACKUP_PGCA": str(ca), "MLAI_BACKUP_PGPASSFILE": str(password),
                "PGSSLMODE": "disable", "PGPASSWORD": "unwanted", "PGSERVICE": "other",
            }):
                source = backup.Source()
                self.assertEqual(source.env["PGSSLMODE"], "verify-full")
                self.assertNotIn("PGPASSWORD", source.env)
                self.assertNotIn("PGSERVICE", source.env)
                password.chmod(0o644)
                with self.assertRaises(ValueError):
                    backup.Source()


@unittest.skipUnless(os.environ.get("MLAI_TEST_PGVECTOR_IMAGE"), "requires a pinned local pgvector Docker image")
class RecoveryTests(unittest.TestCase):
    def test_managed_tls_archive_roles_proof_and_legacy_restore(self):
        image = os.environ["MLAI_TEST_PGVECTOR_IMAGE"]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=False):
            root = Path(tmp)
            # Test secrets live only on the loopback fixture and its temporary filesystem.
            (root / "admin-pass").write_text("fixture-admin-only")
            (root / "openssl.cnf").write_text(
                "[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=localhost\n"
                "[ext]\nsubjectAltName=DNS:localhost\nbasicConstraints=critical,CA:TRUE\n")
            subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
                            "-config", str(root / "openssl.cnf"), "-keyout", str(root / "key"),
                            "-out", str(root / "cert")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=True)
            container = backup.output("docker", "run", "-d", "--rm", "-p", "127.0.0.1::5432",
                                      "--mount", f"type=bind,src={root},dst=/fixture,readonly",
                                      "-e", "POSTGRES_USER=provider_admin", "-e", "POSTGRES_PASSWORD_FILE=/fixture/admin-pass",
                                      image, "sh", "-ec",
                                      "cp /fixture/key /tmp/test.key; chown postgres /tmp/test.key; chmod 0600 /tmp/test.key; "
                                      "exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/fixture/cert "
                                      "-c ssl_key_file=/tmp/test.key")
            try:
                for _ in range(90):
                    ready = subprocess.run(["docker", "exec", container, "sh", "-ec",
                                            'test "$(cat /proc/1/comm)" = postgres && pg_isready -q'],
                                           stderr=subprocess.DEVNULL)
                    if ready.returncode == 0:
                        break
                    time.sleep(1)
                else:
                    self.fail("synthetic PostgreSQL did not start")
                self.exercise_archive(root, container, image)
            finally:
                subprocess.run(["docker", "rm", "-f", "-v", container], check=True, stdout=subprocess.DEVNULL)

    def exercise_archive(self, root, container, image):
        def admin(db, sql):
            return backup.output(*backup.psql(container, "provider_admin", db), "-c", sql)

        admin("postgres", "CREATE ROLE medhack LOGIN PASSWORD 'fixture-owner-only'; CREATE ROLE readonly LOGIN")
        admin("postgres", "CREATE DATABASE medhack OWNER medhack")
        admin("medhack", "CREATE EXTENSION vector; CREATE EXTENSION btree_gist")
        admin("medhack", """
          SET ROLE medhack;
          CREATE TABLE django_migrations (app text, name text); INSERT INTO django_migrations VALUES ('app','0001');
          CREATE TABLE django_content_type (id serial PRIMARY KEY);
          CREATE TABLE roo_pointsaccount (user_id int PRIMARY KEY, balance int, earned_balance int,
            purchased_topup_balance int, lifetime_earned int, lifetime_purchased_topup int, lifetime_spent int,
            expired_or_reversed_points int, microroo_initialized boolean, """
              + ", ".join(col + " bigint" for col in backup.ACCOUNT_AMOUNTS) + """);
          INSERT INTO roo_pointsaccount (user_id, balance_microroo) VALUES (1,500),(2,100);
          CREATE TABLE roo_ledger (id int PRIMARY KEY, user_id int, slack_user_id text, idempotency_key text,
            reference_type text, reference_id text, refund_of_id int, kind text, source text, """
              + ", ".join(col + " bigint" for col in backup.LEDGER_AMOUNTS) + """);
          INSERT INTO roo_ledger (id,user_id,kind,source,delta_microroo) VALUES (1,1,'EARN','TASK',500);
          CREATE TABLE roo_pointspurchase (id int PRIMARY KEY, user_id int, slack_user_id text, ledger_entry_id int,
            stripe_checkout_session_id text, status text, currency text, points_amount int, amount_cents int,
            checkout_request_id text, pack_id text);
          INSERT INTO roo_pointspurchase VALUES (1,1,'private-id',1,'private-intent','paid','aud',1,150,'request-key','pack');
          GRANT SELECT ON roo_pointspurchase TO readonly;
          GRANT SELECT (id) ON roo_ledger TO readonly;
          ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO readonly;
          GRANT CONNECT ON DATABASE medhack TO readonly
        """)
        for table, columns in backup.RECEIPTS.items():
            definitions = ", ".join(col + " text" for col in columns.split())
            admin("medhack", f"SET ROLE medhack; CREATE TABLE roo_{table} ({definitions})")
        admin("medhack", "INSERT INTO roo_officemanagerrefundreversalprovenance "
              "(id,assignment_id,reversal_ledger_id,purchased_microroo) VALUES ('1','1','7','500')")
        port = backup.output("docker", "port", container, "5432/tcp").split(":")[-1]
        password = root / "pgpass"
        password.write_text(f"localhost:{port}:medhack:medhack:fixture-owner-only\n")
        password.chmod(0o600)
        os.environ.update(MLAI_BACKUP_SOURCE="managed", MLAI_BACKUP_PGHOST="localhost", MLAI_BACKUP_PGPORT=port,
                          MLAI_BACKUP_PGCA=str(root / "cert"), MLAI_BACKUP_PGPASSFILE=str(password),
                          MLAI_MANAGED_RESTORE_IMAGE=image, STATE_DIRECTORY=str(root / "state"),
                          RESTIC_REPOSITORY=str(root / "repo"), RESTIC_PASSWORD="fixture-only",
                          RESTIC_CACHE_DIR=str(root / "restic-cache"))
        wrong_ca = root / "wrong-ca"
        wrong_ca.write_text("invalid CA\n")
        with patch.dict(os.environ, MLAI_BACKUP_PGCA=str(wrong_ca)):
            with self.assertRaises(subprocess.CalledProcessError):
                backup.Source().query("SELECT 1")
        backup.output("restic", "init")
        backup.backup()
        snapshot = json.loads(backup.output("restic", "snapshots", "--json"))[0]["id"]
        manifest = json.loads(backup.output("restic", "dump", snapshot, "/manifest.json"))
        self.assertEqual(manifest["format"], 2)
        self.assertNotIn("private-id", json.dumps(manifest))
        self.assertEqual(manifest["proof"]["roo"]["ledger"][0]["delta_microroo"], 500)
        self.assertEqual(manifest["proof"]["roo"]["purchases"][0]["amount_cents"], 150)
        roles = backup.output("restic", "dump", snapshot, "/roles.sql")
        self.assertIn("CREATE ROLE medhack LOGIN;", roles)
        self.assertNotIn("SUPERUSER", roles)
        self.assertNotIn("PASSWORD", roles)
        account = manifest["proof"]["roo"]["accounts"][0]
        admin("medhack", "UPDATE roo_pointsaccount SET balance_microroo=600-balance_microroo")
        changed = json.loads(backup.Source().query(backup.PROOF))["roo"]["accounts"][0]
        self.assertEqual(account["balance_microroo"], changed["balance_microroo"])
        self.assertNotEqual(account["fingerprint"], changed["fingerprint"])
        admin("medhack", "UPDATE roo_officemanagerrefundreversalprovenance SET reversal_ledger_id='8'")
        new_receipts = json.loads(backup.Source().query(backup.PROOF))["roo"]
        self.assertNotEqual(manifest["proof"]["roo"]["officemanagerrefundreversalprovenance"],
                            new_receipts["officemanagerrefundreversalprovenance"])
        backup.restore(snapshot)

        # Simulate the already-installed format 1 using the same custom archive.
        old = root / "v1"
        old.mkdir()
        for name in ("database.dump", "roles.sql"):
            with (old / name).open("wb") as data:
                subprocess.run(["restic", "dump", snapshot, "/" + name], check=True, stdout=data)
        (old / "manifest.json").write_text(json.dumps({
            "format": 1, "source_image": manifest["restore_image"], "database_bytes": manifest["database_bytes"],
            "proof": {k: v for k, v in manifest["proof"].items() if k not in ("roo", "readonly_acl")},
        }))
        subprocess.run(["restic", "backup", "--host", backup.HOST, "--tag", backup.TAG, *backup.FILES],
                       check=True, cwd=old, stdout=subprocess.DEVNULL)
        historical = next(row["id"] for row in json.loads(backup.output("restic", "snapshots", "--json"))
                          if row["id"] != snapshot)
        backup.restore(historical)
        backup.output("restic", "tag", "--add", "cutover-hold", historical)
        held = json.loads(backup.output("restic", "snapshots", "--json", "--tag", backup.TAG + ",cutover-hold"))[0]["id"]

        # Existing units have no source setting and use the production Docker socket path.
        del os.environ["MLAI_BACKUP_SOURCE"]
        admin("medhack", "ALTER ROLE medhack SUPERUSER")
        with patch.object(backup, "DB_CONTAINER", container):
            before = {row["id"] for row in json.loads(backup.output("restic", "snapshots", "--json"))}
            backup.backup(hold=True, skip_retention=True)
            after = {row["id"] for row in json.loads(backup.output("restic", "snapshots", "--json"))}
            self.assertTrue(before <= after)
            current, = after - before
            vm_manifest = json.loads(backup.output("restic", "dump", current, "/manifest.json"))
            self.assertEqual(vm_manifest["source"]["mode"], "container")
            self.assertEqual(vm_manifest["proof"]["roo"]["accounts"], [changed])
            backup.restore(current)
            backup.backup()
            kept = json.loads(backup.output("restic", "snapshots", "--json", "--tag", backup.TAG + ",cutover-hold"))
            self.assertEqual({row["id"] for row in kept}, {held, current})


if __name__ == "__main__":
    unittest.main()
