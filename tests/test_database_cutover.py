"""Run the offline cutover verifier on socket-isolated synthetic data."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "ops/database-cutover"
VERIFY = str(TOOLS / "verify.py")


class OperatorGuardTests(unittest.TestCase):
    def test_holds_precede_deployment_sync_activation_and_watchdog_restarts(self):
        deploy = (ROOT / "deploy.sh").read_text()
        self.assertLess(deploy.index("test ! -e /etc/mlai/postgres/cutover-in-progress"), deploy.index("rsync -avz"))
        activation = (ROOT / "scripts/activate_admin_brain.sh").read_text()
        self.assertLess(activation.index("cutover-in-progress"), activation.index('compose[@]}" run'))
        with tempfile.TemporaryDirectory() as tmp:
            hold = Path(tmp, "hold")
            hold.touch()
            script = (ROOT / "ops/docker-health-watchdog.sh").read_text().split("while true; do", 1)[0]
            result = subprocess.run(["bash", "-c", script + "\nwriters_paused\n"], cwd=ROOT, env={"PATH": os.environ["PATH"], "WATCHDOG_SERVICE_NAME": "web",
                                  "WATCHDOG_CUTOVER_HOLD": str(hold)}, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_host_gate_rejects_pending_schema_approval_and_migrating_services(self):
        spec = importlib.util.spec_from_file_location("verify_host", TOOLS / "check-host.py")
        check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(check)
        web = {"RUN_MIGRATIONS_ON_START": "0"}
        config = {"name": "mlai-backend", "services": {"web": {"environment": web}, "db": {}}}
        check.check_config(config, "mlai-backend")
        for key, value in (("RUN_MIGRATIONS_ON_START", "1"), ("APPROVED_MIGRATION_PLAN_SHA256", "existing")):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    check.check_config({"name": "mlai-backend", "services": {"web": {"environment": {**web, key: value}}}},
                                       "mlai-backend")


class CutoverPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="cutover-test-", dir="/tmp")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.bin = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
        cls.env = {"PATH": os.environ["PATH"], "LC_ALL": "C", "PGHOST": str(cls.root),
                   "PGPORT": "5432", "PGUSER": "fixture"}
        def setup_tool(*args):
            return subprocess.run(args, env=cls.env, check=True, capture_output=True)
        setup_tool(cls.bin / "initdb", "-D", cls.root / "db", "-A", "trust", "-U", "fixture", "--no-locale", "--encoding=UTF8")
        setup_tool(cls.bin / "pg_ctl", "-D", cls.root / "db", "-l", cls.root / "server.log", "-w",
                   "-o", f"-h '' -k {cls.root} -p 5432 -c max_prepared_transactions=2", "start")
        cls.addClassCleanup(setup_tool, cls.bin / "pg_ctl", "-D", cls.root / "db", "-m", "immediate", "-w", "stop")
        for db in ("source", "target"):
            setup_tool(cls.bin / "createdb", db)
        cls.sql("source", """
            CREATE SCHEMA "Reward Events";
            CREATE TABLE "Reward Events".ledger(id serial PRIMARY KEY, delta numeric NOT NULL);
            INSERT INTO "Reward Events".ledger(delta) VALUES (123),(-23);
            CREATE UNIQUE INDEX unique_delta ON "Reward Events".ledger(delta);
            CREATE SEQUENCE "Reward Events".unused START 22;
            CREATE SEQUENCE "Reward Events".used START 22;
            SELECT nextval('"Reward Events".used');
            ALTER TABLE "Reward Events".ledger ADD CONSTRAINT nonzero CHECK (delta<>0) NOT VALID;
            CREATE MATERIALIZED VIEW "Reward Events".empty_cache AS SELECT delta FROM "Reward Events".ledger WITH NO DATA;
            CREATE TABLE "Reward Events".days(id int) PARTITION BY RANGE(id);
            CREATE TABLE "Reward Events".week PARTITION OF "Reward Events".days FOR VALUES FROM (0) TO (7);
            INSERT INTO "Reward Events".days VALUES (5);
        """)
        archive = cls.root / "archive"
        setup_tool(cls.bin / "pg_dump", "-Fc", "-f", archive, "source")
        setup_tool(cls.bin / "pg_restore", "--exit-on-error", "-d", "target", archive)

    @classmethod
    def sql(cls, db, command, check=True):
        return subprocess.run([cls.bin / "psql", "-wXqAt", "-v", "ON_ERROR_STOP=1", "-d", db, "-c", command],
                              env=cls.env, check=check, text=True, capture_output=True)

    def run_verifier(self, *args, ok=True):
        result = subprocess.run([sys.executable, VERIFY, *args], capture_output=True, text=True, env=self.env)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def take(self, db, path, ok=True):
        return self.run_verifier("capture", str(path), "--", str(self.bin / "psql"), "-d", db, ok=ok)

    def test_capture_restore_comparison_and_drift(self):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            source, target = (Path(directory, n) for n in ("source", "target"))
            self.take("source", source)
            self.take("target", target)
            self.assertEqual(source.stat().st_mode & 0o777, 0o600)
            self.assertIn("Parity verified", self.run_verifier("compare", str(source), str(target)).stdout)
            self.run_verifier("compare", str(source), str(source), ok=False)
            rows = {(kind, *name): value for kind, name, value in (json.loads(line) for line in source.read_text().splitlines())}
            self.assertEqual(rows["sequence state", "Reward Events", "unused"], [22, False])
            self.assertEqual(rows["sequence state", "Reward Events", "used"], [22, True])
            self.assertEqual(rows["row count", "Reward Events", "days"], 0)
            self.assertEqual(rows["row count", "Reward Events", "week"], 1)
            self.assertEqual(rows["row count", "Reward Events", "empty_cache"], "unpopulated")
            self.assertFalse(rows["constraint", "Reward Events", "ledger", "nonzero"][1])
            self.sql("target", """
                SELECT setval('"Reward Events".unused',22,true);
                SELECT setval('"Reward Events".used',27,true);
                INSERT INTO "Reward Events".ledger(delta) VALUES (-1);
                ALTER TABLE "Reward Events".ledger VALIDATE CONSTRAINT nonzero;
                DROP INDEX "Reward Events".unique_delta;
            """)
            difference = Path(directory, "different")
            self.take("target", difference)
            report = self.run_verifier("compare", str(source), str(difference), ok=False).stdout
            for key in (("sequence state", "Reward Events", "unused"), ("sequence state", "Reward Events", "used"),
                        ("row count", "Reward Events", "ledger"), ("constraint", "Reward Events", "ledger", "nonzero"),
                        ("index", "Reward Events", "ledger", "unique_delta")):
                self.assertIn(json.dumps(key), report)
            self.take("source", source, ok=False)
            incomplete = Path(directory, "incomplete")
            incomplete.write_text(source.read_text().splitlines()[0] + "\n")
            self.run_verifier("compare", str(source), str(incomplete), ok=False)

    def test_fence_detects_existing_client_and_prepared_work(self):
        psql = [str(self.bin / "psql"), "-d", "source"]
        self.run_verifier("check-fence", "--", *psql)
        with subprocess.Popen([*psql, "-XqAtw"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, env=self.env) as client:
            client.stdin.write("SELECT 1;\n")
            client.stdin.flush()
            self.assertEqual(client.stdout.readline().strip(), "1")
            held = self.run_verifier("check-fence", "--", *psql, ok=False)
            self.assertGreater(json.loads(held.stdout)["other_sessions"], 0)
            client.stdin.close()
        self.sql("source", "BEGIN; SELECT 1; PREPARE TRANSACTION 'cutover-fixture';")
        try:
            held = self.run_verifier("check-fence", "--", *psql, ok=False)
            self.assertEqual(json.loads(held.stdout)["prepared_transactions"], 1)
        finally:
            self.sql("source", "ROLLBACK PREPARED 'cutover-fixture'")

    def test_invalid_index_fails_capture_without_publishing_a_receipt(self):
        # A failed concurrent unique build leaves a real invalid index in PostgreSQL.
        self.sql("source", "CREATE TABLE public.invalid_fixture(id int); INSERT INTO public.invalid_fixture VALUES (1),(1);")
        try:
            self.assertNotEqual(self.sql("source", "CREATE UNIQUE INDEX CONCURRENTLY invalid_idx ON public.invalid_fixture(id)", check=False).returncode, 0)
            path = self.root / "must-not-exist"
            result = self.take("source", path, ok=False)
            self.assertIn("Invalid, unready or non-live index", result.stderr)
            self.assertFalse(path.exists())
        finally:
            self.sql("source", "DROP TABLE public.invalid_fixture")
