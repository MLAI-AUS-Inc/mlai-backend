"""No-database integration coverage for the origin web handoff."""

import http.client
import json
import os
from pathlib import Path
import shutil
import shlex
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


ROOT = Path(__file__).resolve().parents[1]
SWITCH = ROOT / "ops/backend-api/switch-web-upstream.sh"
TEMPLATE = ROOT / "ops/backend-api/nginx-api.conf.template"
NGINX = shutil.which("nginx")
DEPLOY = (ROOT / "deploy.sh").read_text()


class DatabaseContinuityTests(unittest.TestCase):
    def test_application_release_does_not_replace_database_dependency(self):
        # APP_RELEASE and many feature flags share the database's env_file.
        # Compose otherwise recreates a healthy Postgres container on each
        # code release, even before the web handoff begins.
        commands = [
            line.strip().split("docker compose up -d ", 1)[1]
            for line in DEPLOY.splitlines()
            if "docker compose up -d " in line and "#" not in line
        ]
        self.assertGreaterEqual(len(commands), 2)
        database = [line for line in commands if line.endswith(" db")]
        self.assertEqual(database, ["--no-recreate db"])
        for command in commands:
            if command not in database:
                self.assertIn("--no-deps", command)
        self.assertLess(
            DEPLOY.index("docker compose up -d --no-recreate db"),
            DEPLOY.index("compose_run_web python manage.py migrate --check --noinput"),
        )
        self.assertIn("APPROVED_MIGRATION_PLAN_SHA256", DEPLOY)
        self.assertIn("compose_run_web python manage.py migrate --noinput", DEPLOY)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class WebHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def send_json(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/slow":
            self.server.slow_started.set()
            self.server.release_slow.wait(15)
        self.send_json(
            {
                "status": "ok",
                "release": self.server.release,
                "forwarded_proto": self.headers.get("X-Forwarded-Proto"),
                "forwarded_for": self.headers.get("X-Forwarded-For"),
                "cf_connecting_ip": self.headers.get("CF-Connecting-IP"),
                "host": self.headers.get("Host"),
            }
        )

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(size)
        self.send_json({"size": len(body)})


@unittest.skipUnless(NGINX, "nginx is required for the live route-flip test")
class WebHandoffIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_dir = self.root / "conf.d"
        self.config_dir.mkdir()
        self.vhost = self.config_dir / "mlai-backend-api.conf"
        real_ip_config = self.root / "cloudflare-real-ip.conf"
        real_ip_config.write_text("set_real_ip_from 203.0.113.1;\n")
        self.servers = []
        # Bind the two upstreams before selecting a listener for Nginx. An
        # ephemeral port is free again as soon as the probing socket closes.
        self.old = self.start_web(0, "old")
        self.candidate = self.start_web(0, "new")
        self.web_port = self.old.server_port
        self.candidate_port = self.candidate.server_port
        self.proxy_port = free_port()
        self.nginx_config = self.root / "nginx.conf"
        self.nginx_config.write_text(
            "worker_processes 2;\n"
            f"pid {self.root / 'nginx.pid'};\n"
            f"error_log {self.root / 'error.log'} notice;\n"
            "events { worker_connections 1024; }\n"
            "http { access_log off; "
            f"include {self.config_dir}/*.conf; }}\n"
        )
        wrapper = self.root / "nginx-wrapper"
        wrapper.write_text(
            "#!/bin/sh\n"
            'case " $* " in *" -c "*) '
            f'exec "{NGINX}" -p "{self.root}/" "$@" ;; '
            f'*) exec "{NGINX}" -p "{self.root}/" -c "{self.nginx_config}" "$@" ;; '
            'esac\n'
        )
        wrapper.chmod(0o755)
        self.env = {
            **os.environ,
            "MLAI_API_NGINX_CONFIG_PATH": str(self.vhost),
            "MLAI_API_NGINX_TEMPLATE_PATH": str(TEMPLATE),
            "MLAI_API_NGINX_BIN": str(wrapper),
            "MLAI_API_NGINX_LISTEN_PORT": str(self.proxy_port),
            "MLAI_API_WEB_PORT": str(self.web_port),
            "MLAI_API_CANDIDATE_PORT": str(self.candidate_port),
            "MLAI_API_REAL_IP_CONFIG_PATH": str(real_ip_config),
        }
        self.nginx(["-t"])
        self.nginx([])
        self.addCleanup(self.stop_nginx)

    def nginx(self, args):
        return subprocess.run(
            [self.env["MLAI_API_NGINX_BIN"], *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def stop_nginx(self):
        try:
            self.nginx(["-s", "quit"])
        except subprocess.SubprocessError:
            pass

    def switch(self, operation, target=None, *, check=True, env=None):
        result = subprocess.run(
            ["bash", str(SWITCH), operation, *([target] if target else [])],
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if check and result.returncode:
            self.fail(f"route helper failed: {result.stderr}")
        return result

    def start_web(self, port, release):
        server = ThreadingHTTPServer(("127.0.0.1", port), WebHandler)
        server.release = release
        server.slow_started = threading.Event()
        server.release_slow = threading.Event()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.servers.append((server, thread))
        self.addCleanup(self.stop_web, server, thread)
        return server

    @staticmethod
    def stop_web(server, thread):
        server.release_slow.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    def request(self, path="/healthz/ready", method="GET", body=None, *, forwarded_proto="https", extra_headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy_port, timeout=5)
        headers = {"Host": "api.mlai.au"}
        if forwarded_proto is not None:
            headers["X-Forwarded-Proto"] = forwarded_proto
        headers.update(extra_headers or {})
        connection.request(
            method,
            path,
            body=body,
            headers=headers,
        )
        response = connection.getresponse()
        payload = json.loads(response.read())
        headers = dict(response.getheaders())
        status = response.status
        connection.close()
        return status, payload, headers

    def wait_route(self, expected_release, expected_slot):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                status, payload, headers = self.request()
            except (OSError, http.client.HTTPException, json.JSONDecodeError):
                time.sleep(0.05)
                continue
            if (
                status == 200
                and payload["release"] == expected_release
                and headers.get("X-MLAI-Origin-Web-Slot") == expected_slot
            ):
                return payload
            time.sleep(0.05)
        self.fail(f"Proxy never routed to {expected_slot}/{expected_release}")

    def test_two_live_slots_flip_and_rollback_on_bad_config(self):
        old = self.old
        candidate = self.candidate
        self.switch("validate", "web")
        self.switch("switch", "web")
        payload = self.wait_route("old", "web")
        self.assertEqual(payload["forwarded_proto"], "https")
        self.assertEqual(payload["host"], "api.mlai.au")
        self.assertEqual(payload["forwarded_for"], "127.0.0.1")
        self.assertEqual(self.request(forwarded_proto=None)[1]["forwarded_proto"], "http")
        spoofed = self.request(extra_headers={"X-Forwarded-For": "1.2.3.4", "CF-Connecting-IP": "8.8.8.8"})[1]
        self.assertEqual(spoofed["forwarded_for"], "127.0.0.1")
        self.assertEqual(spoofed["cf_connecting_ip"], "127.0.0.1")

        slow_result = []
        slow_thread = threading.Thread(target=lambda: slow_result.append(self.request("/slow")))
        slow_thread.start()
        self.assertTrue(old.slow_started.wait(5))
        self.switch("switch", "candidate")
        self.wait_route("new", "candidate")
        old.release_slow.set()
        slow_thread.join(timeout=5)
        self.assertEqual(slow_result[0][1]["release"], "old")

        self.stop_web(old, next(thread for server, thread in self.servers if server is old))
        self.start_web(self.web_port, "new")
        self.switch("switch", "web")
        self.wait_route("new", "web")
        self.stop_web(candidate, next(thread for server, thread in self.servers if server is candidate))
        self.wait_route("new", "web")

        status, body, _headers = self.request("/upload", "POST", b"x" * (2 * 1024 * 1024))
        self.assertEqual(status, 200)
        self.assertEqual(body["size"], 2 * 1024 * 1024)

        broken = self.root / "broken-template"
        broken.write_text("server { this-is-invalid; }\n")
        bad_env = {**self.env, "MLAI_API_NGINX_TEMPLATE_PATH": str(broken)}
        result = self.switch("switch", "candidate", check=False, env=bad_env)
        self.assertNotEqual(result.returncode, 0)
        self.wait_route("new", "web")
        self.assertIn("target=web", self.vhost.read_text())

    def test_first_adoption_stages_without_stealing_direct_port(self):
        direct = self.start_web(0, "old")
        self.proxy_port = direct.server_port
        self.env["MLAI_API_NGINX_LISTEN_PORT"] = str(self.proxy_port)
        self.switch("validate", "candidate")
        self.assertFalse(self.vhost.exists())
        self.assertEqual(self.request()[1]["release"], "old")
        self.stop_web(direct, next(thread for server, thread in self.servers if server is direct))
        self.switch("switch", "candidate")
        self.wait_route("new", "candidate")
        self.switch("remove")
        self.assertFalse(self.vhost.exists())
        # Old Nginx workers must exit before Docker can reclaim the port.
        deadline = time.monotonic() + 8
        while True:
            try:
                restored = self.start_web(self.proxy_port, "old")
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        self.assertEqual(self.request()[1]["release"], restored.release)


class WebHandoffRollbackTests(unittest.TestCase):
    def run_rollback(self, *, prior_proxy, replacement_started, new_workers=False, stop_status=0,
                     previous_inventory="true", files="docker-compose.yml"):
        begin = DEPLOY.index("    restore_runtime_on_error() {")
        end = DEPLOY.index("\n    # A code-only release", begin)
        function = DEPLOY[begin:end].replace("\\$", "$")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "api.conf"
            config.write_text(
                "# managed-mlai-backend-api target="
                + ("web" if prior_proxy else "candidate")
                + "\n"
            )
            manifest = root / "manifest"
            manifest.write_text(
                "web|old-image|mlai-backend-web|rollback-web\n"
                "scheduler|old-scheduler|mlai-backend-web|rollback-scheduler\n"
            )
            events = root / "events"
            script = "\n".join(
                [
                    "set -euo pipefail",
                    f"web_proxy_config={shlex.quote(str(config))}",
                    f"rollback_manifest={shlex.quote(str(manifest))}",
                    f"events={shlex.quote(str(events))}",
                    f"writer_pause_sentinel={shlex.quote(str(root / 'writers-paused'))}",
                    "web_proxy_script=/unused",
                    "APP_RELEASE=" + "b" * 40,
                    "previous_app_release=" + "a" * 40,
                    "previous_owner_inventory_enabled=" + previous_inventory,
                    "slack_owner_inventory_enabled=false",
                    "migrations_pending=0",
                    "migration_started=0",
                    "runtime_pause_started=0",
                    "runtime_restore_attempted=0",
                    "web_only_rollback=0",
                    "web_candidate_started=1",
                    f"web_proxy_preexisting={int(prior_proxy)}",
                    f"web_proxy_candidate_verified={int(not prior_proxy)}",
                    f"new_runtime_replacement_started={int(replacement_started)}",
                    "web_proxy_switch_attempted=1",
                    "web_proxy_staged=1",
                    "web_direct_stopped=1",
                    "previous_scheduler_container_id=",
                    "previous_scheduler_image_id=",
                    "previous_scheduler_tick_mtime=0",
                    "previous_runtime_container_ids=()",
                    "COMPOSE_FILE=" + shlex.quote(files),
                    "runtime_services=(web scheduler" + (" jobs-worker password-email-worker analytics-sync" if new_workers else "") + ")",
                    "all_runtime_writer_services=(web scheduler)",
                    "nginx_worker_snapshot() { echo 999999; }",
                    'wait_for_nginx_workers_to_drain() { echo "drain" >> "$events"; }',
                    'wait_for_origin_web_health() { echo "health $1 $2 ${3:-} ${7:-ready}" >> "$events"; }',
                    'upsert_env_value() { echo "env $1 $2" >> "$events"; }',
                    'restore_host_writer_watchdogs() { :; }',
                    'docker() { echo "docker $*" >> "$events"; if [ "$1 $2" = "compose -f" ]; then echo rollback-images-begin >> "$events"; for ((i=2; i<=$#; i++)); do if [ "${!i}" = up ]; then file=$((i-1)); cat "${!file}" >> "$events"; break; fi; done; echo rollback-images-end >> "$events"; fi; if [ "$*" = "compose stop jobs-worker" ]; then return ' + str(stop_status) + '; fi; }',
                    'bash() { echo "route $3" >> "$events"; printf "# managed-mlai-backend-api target=%s\\n" "$3" > "$web_proxy_config"; }',
                    function,
                    "restore_runtime_on_error",
                    "recovery_status=$?",
                    'cat "$events"',
                    'exit "$recovery_status"',
                ]
            )
            result = subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True, timeout=5
            )
            self.assertEqual(result.returncode, stop_status, result.stderr)
            return result.stdout

    def test_failed_replacement_routes_candidate_before_recreating_old_web(self):
        events = self.run_rollback(prior_proxy=True, replacement_started=True)
        self.assertLess(events.index("route candidate"), events.index("docker image tag"))
        self.assertLess(events.index("up -d --no-deps --force-recreate"), events.index("health 8001"))
        self.assertLess(events.index("health 8001"), events.index("route web"))
        self.assertIn("env APP_RELEASE " + "a" * 40, events)

    def test_candidate_only_has_to_answer_while_the_old_version_comes_back(self):
        # "Ready" also wants a round of the scheduler, which was replaced as well. Asked for that, a candidate that serves
        # would stop the way back before the old version is there. The old version has to be ready before it serves.
        events = self.run_rollback(prior_proxy=True, replacement_started=True)
        new, old = "b" * 40, "a" * 40
        self.assertEqual(
            [line.split() for line in events.splitlines() if line.startswith("health")],
            [["health", "8002", new, "live"], ["health", "80", new, "candidate", "live"],
             ["health", "8001", old, "ready"], ["health", "80", old, "web", "ready"]],
        )

    def test_code_only_rollback_restores_actual_inventory_before_recreating_workers(self):
        for enabled in ("true", "false"):
            with self.subTest(previous_inventory=enabled):
                events = self.run_rollback(prior_proxy=True, replacement_started=True,
                                           previous_inventory=enabled)
                update = f"env SLACK_OWNER_INVENTORY_ENABLED {enabled}"
                self.assertIn(update, events)
                self.assertLess(events.index(update), events.index("up -d --no-deps --force-recreate"))
                opposite = "false" if enabled == "true" else "true"
                self.assertNotIn(f"env SLACK_OWNER_INVENTORY_ENABLED {opposite}", events)

    def test_rollback_stops_new_workers_before_restoring_previous_runtime(self):
        events = self.run_rollback(prior_proxy=True, replacement_started=True, new_workers=True)
        restore = events.index("up -d --no-deps --force-recreate web scheduler")
        for service in ("jobs-worker", "password-email-worker", "analytics-sync"):
            self.assertLess(events.index(f"docker compose stop {service}"), restore)
        self.assertLess(restore, events.index("route web"))
        self.assertLess(events.index("route web"), events.index("docker compose stop web-candidate"))

    def test_shared_image_services_restore_their_distinct_saved_images(self):
        events = self.run_rollback(prior_proxy=True, replacement_started=True)
        # Both old containers used the same normal image reference, but their
        # recorded versions differ. Compose must use each saved rollback tag.
        override = events.split("rollback-images-begin\n", 1)[1].split("rollback-images-end", 1)[0]
        self.assertEqual(
            override,
            "services:\n  web:\n    image: rollback-web\n  scheduler:\n    image: rollback-scheduler\n",
        )
        self.assertIn("docker compose -f docker-compose.yml -f ", events)
        self.assertLess(events.index("rollback-images-end"), events.index("health 8001"))

    def test_failed_new_worker_stop_keeps_candidate_serving_for_recovery(self):
        events = self.run_rollback(prior_proxy=True, replacement_started=True, new_workers=True, stop_status=42)
        self.assertIn("route candidate", events)
        self.assertIn("docker compose stop jobs-worker", events)
        self.assertNotIn(" up -d ", events)
        self.assertNotIn("docker compose stop web-candidate", events)
        self.assertNotIn("route web", events)

    def test_rollback_appends_previous_images_to_the_exact_operator_chain(self):
        files = ["/project/docker-compose.yml", "/operator overrides/normal.yml", "/operator/slots.yml"]
        for managed in (False, True):
            selected = files + (["/project/docker-compose.external-db.yml"] if managed else [])
            with self.subTest(managed=managed):
                events = self.run_rollback(prior_proxy=True, replacement_started=True, files=":".join(selected))
                self.assertIn("docker compose -f " + " -f ".join(selected) + " -f ", events)
                self.assertIn("image: rollback-web", events)

    def test_failed_first_adoption_recreates_only_old_web(self):
        events = self.run_rollback(prior_proxy=False, replacement_started=False)
        self.assertIn("up -d --no-deps --force-recreate web", events)
        self.assertNotIn("up -d --no-deps --force-recreate web scheduler", events)
        self.assertNotIn("old-scheduler", events)
        self.assertLess(events.index("health 8001"), events.index("route web"))


class RuntimeStartTests(unittest.TestCase):
    """What starts when, played with stand-ins for Docker, Nginx and the health check."""

    def started(self, *stand_ins, migrations_pending):
        begin = DEPLOY.index('    echo "🌐 Starting runtime services:')
        end = DEPLOY.index('\n    if [ "\\$bridge_worker_enabled" != "1" ]; then\n        echo "🧹', begin)
        script = "\n".join([
            "set -euo pipefail",
            "APP_RELEASE=" + "b" * 40, "previous_app_release=" + "a" * 40,
            f"migrations_pending={migrations_pending}", "web_proxy_preexisting=1", "web_proxy_script=/unused",
            "runtime_services=(web scheduler jobs-worker)", 'runtime_start_services=("${runtime_services[@]}")',
            'docker() { echo "docker $*"; }', 'bash() { echo "route $3"; }',
            'wait_for_origin_web_health() { echo "health $1 ${7:-ready}"; }',
            "verify_current_main_release_on_host() { :; }", "systemctl() { :; }", "nginx() { :; }", "python3() { :; }",
            "nginx_worker_snapshot() { echo 999999; }", "wait_for_nginx_workers_to_drain() { :; }",
            *stand_ins,
            DEPLOY[begin:end].replace("\\$", "$"),
        ])
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [line for line in result.stdout.splitlines() if line.startswith(("docker", "health", "route"))]

    def test_after_a_table_change_the_web_starts_alone_and_answers_first(self):
        start = "docker compose up -d --no-deps --force-recreate"
        self.assertEqual(self.started(migrations_pending=1), [
            f"{start} web", "health 8001 live", f"{start} scheduler jobs-worker", "health 8001 ready", "health 80 ready",
        ])

    def test_after_a_table_change_ready_is_awaited_through_the_schedulers_first_round(self):
        """Asks with the real check a web that answers as the live one does.

        It serves as soon as it runs. It is ready only after the scheduler's
        first round, here at the 101st look: 3 min 30 s when each takes 2.1 s.
        """
        check = DEPLOY[DEPLOY.index("    wait_for_origin_web_health() {"):DEPLOY.index("\n    runtime_restore_attempted=0\n")]
        with tempfile.TemporaryDirectory() as folder:
            events = self.started(
                f"state={folder}", 'touch "$state/started" "$state/asked"',
                'docker() { echo "docker $*"; echo "$*" >> "$state/started"; }',
                'python3() { local said; said=$(cat); [ -n "$said" ] && command python3 "$@" <<< "$said"; }', "sleep() { :; }",
                '''curl() {
                    grep -q " web" "$state/started" || return 7
                    if [[ "$*" == */healthz/ready ]]; then
                        grep -q scheduler "$state/started" || return 22
                        echo >> "$state/asked"
                        [ "$(wc -l < "$state/asked")" -gt 100 ] || return 22
                    fi
                    while [ "$1" != "-D" ]; do shift; done
                    echo "X-MLAI-Origin-Web-Slot: web" > "$2"
                    echo '{"status": "ok", "release": "bbbbbbbbbbbb"}'
                }''',
                check.replace("\\$", "$"),
                migrations_pending=1,
            )
        start = "docker compose up -d --no-deps --force-recreate"
        self.assertEqual(events, [f"{start} web", f"{start} scheduler jobs-worker"])

    def test_a_recovery_waits_for_the_schedulers_first_round(self):
        """24 looks ended after 2 min 34 s. No first round on 24 December 2026 was that quick."""
        begin = DEPLOY.index("    verify_scheduler_recovery_tick() {")
        script = "\n".join([
            "set -euo pipefail", "looks=$(mktemp)", "sleep() { :; }",
            '''docker() {
                case "$*" in
                    "compose ps -q scheduler") echo >> "$looks"; echo container ;;
                    *State.Running*) echo true ;;
                    *Health*) if [ "$(wc -l < "$looks")" -gt 50 ]; then echo healthy; else echo starting; fi ;;
                    "exec container"*) echo 100 ;;
                    *) echo image ;;
                esac
            }''',
            DEPLOY[begin:DEPLOY.index("\n    }\n", begin) + len("\n    }\n")].replace("\\$", "$"),
            'verify_scheduler_recovery_tick "" "" 0', 'rm "$looks"',
        ])
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("fresh successful tick", result.stdout)

    def test_a_code_release_hands_over_and_replaces_everything_at_once(self):
        start = "docker compose up -d --no-deps --force-recreate"
        self.assertEqual(self.started(migrations_pending=0), [
            "health 80 ready", f"{start} web-candidate", "health 8002 ready", "route candidate", "health 80 ready",
            f"{start} web scheduler jobs-worker", "health 8001 ready", "route web", "health 80 ready",
        ])

    def test_a_red_end_after_a_table_change_says_how_its_pause_ends(self):
        """The host's watchdog stays off until a person starts it, so the log has to name it."""
        told = DEPLOY[DEPLOY.index("    say_how_the_writer_pause_ends() {"):DEPLOY.index("    pause_runtime_writers_for_migration() {")]
        begin = DEPLOY.index("    restore_runtime_on_error() {")
        script = "\n".join([
            "set -euo pipefail", "runtime_restore_attempted=0", "migrations_pending=1", "migration_started=1",
            "schema_transition_completed=1", "runtime_pause_started=1", "new_runtime_replacement_started=1",
            "web_candidate_started=0", "slack_owner_inventory_enabled=true", "runtime_services=(web scheduler)",
            "writer_pause_sentinel=/run/paused", "writer_watchdog_units_to_restore=(mlai-watchdog.service)",
            "upsert_env_value() { :; }", "docker() { :; }", "verify_scheduler_recovery_tick() { return 1; }",
            (told + DEPLOY[begin:DEPLOY.index("\n    # A code-only release", begin)]).replace("\\$", "$"),
            "restore_runtime_on_error",
        ])
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=5)
        self.assertIn("writer watchdog remains paused", result.stderr)
        self.assertIn("rm /run/paused\n", result.stderr)
        self.assertIn("systemctl start mlai-watchdog.service\n", result.stderr)


if __name__ == "__main__":
    unittest.main()
