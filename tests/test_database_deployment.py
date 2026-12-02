"""Exercise effective production Compose files without starting containers or a database."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from mlai.database_topology import CA_PATH, validate_external
from scripts.check_database_deployment import check_running, validate_services

ROOT = Path(__file__).resolve().parents[1]
HOST = "private-db.example.test"
URL = f"postgresql://user:fixture@{HOST}:25060/medhack?sslmode=verify-full&sslrootcert={CA_PATH}"
BASE = "docker-compose.yml"
EXTERNAL = "docker-compose.external-db.yml"


class DatabaseDeploymentTests(unittest.TestCase):
    def render(self, *, database, managed, preexisting=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for filename in (BASE, EXTERNAL):
                shutil.copy(ROOT / filename, root / filename)
            files = BASE + (":" + EXTERNAL if managed else "")
            (root / ".env").write_text(f"COMPOSE_FILE={files}\nDATABASE_URL={database}\nMLAI_MANAGED_DATABASE_HOST={HOST}\n")
            args = ["docker", "compose", "--profile", "*"]
            if preexisting:
                override = root / "rollback.yml"
                override.write_text("services:\n  web:\n    image: previous-web\n")
                args += ["-f", BASE, "-f", EXTERNAL, "-f", str(override)]
            args += ["config", "--format", "json"]
            env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
            return json.loads(subprocess.check_output(args, cwd=root, env=env))

    def test_local_graph_keeps_database_and_all_existing_dependencies(self):
        config = self.render(database="postgres://u:fixture@db/medhack", managed=False)
        self.assertEqual(validate_services(config), ("local", ("db", 5432, "medhack")))
        self.assertIn("postgres_data", config["volumes"])
        for name, service in config["services"].items():
            if name not in {"db", "web-candidate"}:
                self.assertIn("db", service["depends_on"], name)

    def test_external_graph_includes_every_writer_and_rollback_keeps_the_ca(self):
        local = self.render(database="postgres://u:fixture@db/medhack", managed=False)
        for rollback in (False, True):
            with self.subTest(rollback=rollback):
                config = self.render(database=URL, managed=True, preexisting=rollback)
                self.assertEqual(validate_services(config), ("external", (HOST, 25060, "medhack")))
                self.assertEqual(config["services"].keys(), local["services"].keys() - {"db"})
                self.assertNotIn("postgres_data", config.get("volumes", {}))
                self.assertEqual(config["secrets"]["backend_postgres_ca"]["file"], "/etc/mlai/postgres/ca.crt")
                for name, service in config["services"].items():
                    dependencies = set(local["services"][name].get("depends_on", {})) - {"db"}
                    self.assertEqual(set(service.get("depends_on", {})), dependencies)
                if rollback:
                    self.assertEqual(config["services"]["web"]["image"], "previous-web")

    def test_wrong_topology_and_per_worker_disagreement_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "external Compose file"):
            validate_services(self.render(database=URL, managed=False))
        config = self.render(database=URL, managed=True)
        config["services"]["scheduler"]["environment"]["DATABASE_URL"] = URL.replace("medhack?", "other?")
        with self.assertRaisesRegex(ValueError, "different database"):
            validate_services(config)

    def test_block_weaker_tls_ambiguous_targets_and_environment_override(self):
        for rejected in (URL.replace("verify-full", "require"), URL.replace(CA_PATH, "/tmp/ca"),
                         URL.replace(HOST, "db"), URL.replace(HOST, "other.test"),
                         URL.replace(HOST, "127.0.0.1"), URL + "&host=other.test",
                         URL + "&sslmode=require", URL + "&hostaddr=127.0.0.1",
                         URL.replace("25060", "invalid"), URL.replace("user:fixture@", "")):
            with self.subTest(rejected=rejected):
                with self.assertRaises(ValueError) as reason:
                    validate_external({"DATABASE_URL": rejected, "MLAI_MANAGED_DATABASE_HOST": HOST})
                self.assertNotIn("fixture", str(reason.exception))
        with self.assertRaisesRegex(ValueError, "override"):
            validate_external({"DATABASE_URL": URL, "MLAI_MANAGED_DATABASE_HOST": HOST, "PGSERVICE": "other"})

    def test_stale_support_inspection_cannot_open_a_tunnel_to_old_local_db(self):
        # Run the actual remote half with a fake Docker CLI. A retained local db
        # is still present. The current web configuration points at managed PG.
        script = (ROOT / "scripts/local-live-db/start-db-tunnel.sh").read_text()
        remote = script.split("<<'REMOTE'\n", 1)[1].split("\nREMOTE", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = root / "docker"
            docker.write_text("#!/bin/sh\n" +
                'case "$*" in\n*version*) exit 0;;\n*config*) cat "$FIXTURE_CONFIG";;\n'
                '*) touch "$UNEXPECTED"; exit 1;;\nesac\n')
            docker.chmod(0o755)
            fixture = root / "config.json"
            fixture.write_text(json.dumps({"services": {"web": {"environment": {"DATABASE_URL": URL}}}}))
            unexpected = root / "unexpected"
            env = {"PATH": f"{root}:{os.environ['PATH']}", "FIXTURE_CONFIG": str(fixture), "UNEXPECTED": str(unexpected)}
            for previously_running in ("true", "false"):
                proc = subprocess.run(["bash", "-s", "--", directory, BASE, "15432", "test", previously_running],
                                      input=remote, text=True, capture_output=True, env=env)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("refresh the inspection", proc.stderr)
                self.assertNotIn("fixture@", proc.stderr)
                self.assertFalse(unexpected.exists())

    def test_all_running_clients_must_use_the_requested_endpoint(self):
        config = {"name": "mlai-backend"}
        target = (HOST, 25060, "medhack")
        def container(name, url):
            return {"Config": {"Labels": {"com.docker.compose.service": name}, "Env": [f"DATABASE_URL={url}"]}}
        running = [container("db", "postgres://u:fixture@db/medhack"), container("web", URL)]
        with patch("scripts.check_database_deployment.subprocess.check_output", return_value="one two"), \
                patch("scripts.check_database_deployment.json_output", return_value=running):
            check_running(config, target)
            running.append(container("roo-points-worker", "postgres://u:fixture@db/medhack"))
            with self.assertRaisesRegex(ValueError, "Fence all writers"):
                check_running(config, target)
