"""Exercise effective production Compose files without starting containers or a database."""

from contextlib import chdir
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from mlai.database_topology import CA_PATH, validate_external
from scripts.check_database_deployment import check_running, compose_files, effective_config, validate_services
from scripts.install_chat_turnstile import install

ROOT = Path(__file__).resolve().parents[1]
HOST = "private-db.example.test"
URL = f"postgresql://user:fixture@{HOST}:25060/medhack?sslmode=verify-full&sslrootcert={CA_PATH}"
BASE = "docker-compose.yml"
EXTERNAL = "docker-compose.external-db.yml"


class DatabaseDeploymentTests(unittest.TestCase):
    def render(self, *, database, managed, preexisting=None, reviews=False, turnstile=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for filename in (BASE, EXTERNAL):
                shutil.copy(ROOT / filename, root / filename)
            isolated = root / "runtime.env"
            muse = root / "muse.env"
            widget = root / "turnstile.env"
            (root / BASE).write_text((root / BASE).read_text().replace(
                "/etc/mlai/private-reviews/runtime.env", str(isolated)).replace(
                "/etc/mlai/muse-review/runtime.env", str(muse)).replace(
                "/etc/mlai/chat-turnstile/runtime.env", str(widget)))
            if turnstile:
                with patch("scripts.install_chat_turnstile.validate_secret") as validate:
                    install(f"native-signin\n0x{'a'*22}\n0x{'b'*33}\n", widget)
                    validate.assert_called_once()
                self.assertEqual(widget.stat().st_mode & 0o777, 0o600)
            if reviews:
                isolated.write_text("AGENT_RUNTIME_WORKER_KEY=fixture-only\n")
                muse.write_text("MLAI_MCP_MUSE_REVIEW_PASSWORDS=fixture-only\n")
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

    def test_turnstile_credentials_only_reach_both_web_slots(self):
        config = self.render(database=URL, managed=True, turnstile=True)
        for name, service in config["services"].items():
            env = service.get("environment", {})
            if name in {"web", "web-candidate"}:
                self.assertTrue(env["TURNSTILE_SECRET"])
                self.assertEqual(env["TURNSTILE_HOSTNAMES"], "api.mlai.au")
                self.assertEqual(env["COMMUNITY_CHAT_TURNSTILE_ENABLED"], "true")
                self.assertEqual(env["COMMUNITY_CHAT_TURNSTILE_LEGACY_NATIVE_SIGNIN"], "true")
            else:
                self.assertNotIn("TURNSTILE_SECRET", env)

    @patch("scripts.install_chat_turnstile.HTTPSConnection")
    def test_turnstile_bad_deploy_preserves_settings_and_rollback_works_offline(self, connect):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private" / "runtime.env"
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"success":false,"error-codes":["invalid-input-response"]}'
            config = f"strict\n0x{'a'*22}\n0x{'b'*33}\n"
            install(config, path)
            saved = path.read_text()
            self.assertIn("COMMUNITY_CHAT_TURNSTILE_LEGACY_NATIVE_SIGNIN=false", saved)
            response.read.return_value = b'{"success":false,"error-codes":["invalid-input-secret"]}'
            install(config, path)
            connect.assert_called_once()
            for bad in ("native-signin\n\n\n", config.replace("strict", "invalid"),
                        config.replace("strict", "native-signin"), config + "INJECTED=yes\n"):
                with self.assertRaises(ValueError):
                    install(bad, path)
                self.assertEqual(path.read_text(), saved)
            install("off\n\n\n", path)
            self.assertEqual(path.read_text(), "COMMUNITY_CHAT_TURNSTILE_ENABLED=false\n")

    def test_private_reviews_config_reaches_only_web_slots(self):
        for enabled in (False, True):
            config = self.render(database=URL, managed=True, reviews=enabled)
            for key in ("AGENT_RUNTIME_WORKER_KEY", "MLAI_MCP_MUSE_REVIEW_PASSWORDS"):
                received = {name for name, s in config["services"].items() if key in s.get("environment", {})}
                self.assertEqual(received, {"web", "web-candidate"} if enabled else set())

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

    def test_operator_chain_preserves_web_slots_and_checks_each_local_and_managed_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mlai-backend"
            root.mkdir()
            for filename in (BASE, EXTERNAL):
                shutil.copy(ROOT / filename, root / filename)
            slots = Path(tmp) / "normal web slots.yml"
            slots.write_text("services:\n  web:\n    image: operator-web\n    environment:\n"
                             "      GUNICORN_TIMEOUT: '125'\n  web-candidate:\n    profiles: [deploy]\n"
                             "    image: operator-candidate\n")
            extra = root / "tuning.yml"
            extra.write_text("services:\n  web-candidate:\n    environment:\n      GUNICORN_TIMEOUT: '130'\n")
            for managed in (False, True):
                selected = [str(root / BASE), str(slots), extra.name] + ([str(root / EXTERNAL)] if managed else [])
                url = URL if managed else "postgres://u:fixture@db/medhack"
                (root / ".env").write_text(f"COMPOSE_FILE={':'.join(selected)}\nDATABASE_URL={url}\n"
                                          f"MLAI_MANAGED_DATABASE_HOST={HOST}\n")
                environment = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
                with self.subTest(managed=managed), chdir(root), patch.dict(os.environ, environment, clear=True):
                    config = effective_config()
                    self.assertEqual(validate_services(config)[0], "external" if managed else "local")
                    for name, image, timeout in [("web", "operator-web", "125"),
                                                  ("web-candidate", "operator-candidate", "130")]:
                        self.assertEqual(config["services"][name]["image"], image)
                        self.assertEqual(config["services"][name]["environment"]["GUNICORN_TIMEOUT"], timeout)
                    self.assertEqual(config["services"]["web-candidate"]["profiles"], ["deploy"])
                    with patch.dict(os.environ, {"COMPOSE_PROJECT_NAME": "wrong-project"}):
                        with self.assertRaisesRegex(ValueError, "project resources"):
                            effective_config()
                    original = extra.read_text()
                    for unsafe in ("services: {db: {image: unrelated}}",
                                   "services: {web-candidate: {environment: {RUN_MIGRATIONS_ON_START: '1'}}}",
                                   "services: {scheduler: {profiles: [other]}}",
                                   "services: {unrelated: {image: unrelated}}", "name: wrong-project"):
                        with self.subTest(unsafe=unsafe):
                            extra.write_text(unsafe + "\n")
                            with self.assertRaisesRegex(ValueError, "changes"):
                                effective_config()
                    extra.write_text(original)

    def test_file_selection_rejects_duplicate_and_misplaced_project_or_db_files(self):
        root = Path("/project")
        for configured in ["/other/docker-compose.yml", f"{BASE}:./{BASE}", f"{BASE}::{EXTERNAL}",
                           f"{BASE}:{EXTERNAL}:operator.yml", f"{BASE}:/elsewhere/{EXTERNAL}",
                           f"{BASE}:operator.yml:operator.yml", f"{BASE}:../other/{BASE}", f"{BASE}:-"]:
            with self.subTest(files=configured), self.assertRaises(ValueError):
                compose_files(root, configured, ":")
        with self.assertRaisesRegex(ValueError, "colon-separated"):
            compose_files(root, BASE, "|")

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
