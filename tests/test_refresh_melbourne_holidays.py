import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import yaml

from scripts import refresh_melbourne_holidays as refresh


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/refresh_melbourne_holidays.py"
BOT_REF = f"refs/heads/{refresh.BRANCH}"


def event(day, name, extra=""):
    return (
        f"BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:{day:%Y%m%d}\r\n"
        f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}\r\n"
        f"SUMMARY:{name}\r\n{extra}END:VEVENT\r\n"
    )


def ical(*events):
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + "".join(events) + "END:VCALENDAR\r\n"


def published_days(year):
    days = {
        date(year, 1, 1): "New Year's Day", date(year, 1, 26): "Australia Day",
        date(year, 3, 13): "Labour Day", date(year, 4, 14): "Good Friday",
        date(year, 4, 15): "Saturday before Easter Sunday", date(year, 4, 16): "Easter Sunday",
        date(year, 4, 17): "Easter Monday", date(year, 4, 25): "ANZAC Day",
        date(year, 6, 12): "King's Birthday", date(year, 11, 7): "Melbourne Cup",
        date(year, 12, 25): "Christmas Day", date(year, 12, 26): "Boxing Day",
    }
    for month, day in ((1, 1), (1, 26), (12, 25), (12, 26)):
        actual = date(year, month, day)
        if actual.weekday() >= 5:
            observed = actual + timedelta(days=7 - actual.weekday())
            while observed in days:
                observed += timedelta(days=1)
            days[observed] = days[actual]
            if (month, day) == (1, 26):
                del days[actual]
    return [event(day, name) for day, name in days.items()]


class ImportTests(unittest.TestCase):
    def test_substitute_dates_pending_afl_and_unknown_events(self):
        original = json.dumps({"2027": {"2027-10-01": refresh.AFL}})
        feed = ical(
            *published_days(2027), *published_days(2028),
            event(date(2027, 9, 25), refresh.AFL),
            event(date(2028, 9, 29), refresh.AFL, "DESCRIPTION:Subject to\r\n  AFL schedule\r\n"),
            event(date(2028, 7, 15), "School holidays"),
        )
        updated, notes = refresh.refresh(original, feed, 2027)
        calendar = json.loads(updated)
        self.assertEqual(calendar["2027"]["2027-10-01"], refresh.AFL)
        self.assertNotIn("2027-09-25", calendar["2027"])
        self.assertNotIn("2028-09-29", calendar["2028"])
        self.assertNotIn("2028-07-15", calendar["2028"])
        self.assertEqual(calendar["2028"]["2028-01-03"], "Additional public holiday for New Year's Day")
        self.assertEqual(calendar["2027"]["2027-12-27"], "Additional public holiday for Christmas Day")
        self.assertEqual(calendar["2027"]["2027-12-28"], "Additional public holiday for Boxing Day")
        self.assertIn("2028 AFL holiday is provisional", "\n".join(notes))
        self.assertIn("School holidays", "\n".join(notes))
        self.assertEqual(refresh.refresh(updated, feed, 2027)[0], updated)

    def test_conflicting_confirmed_date_keeps_checked_in_date(self):
        original = json.dumps({"2027": {"2027-10-01": refresh.AFL}})
        feed = ical(*published_days(2027), event(
            date(2027, 9, 24), refresh.AFL,
            "DESCRIPTION:The holiday typically falls in September. The AFL have announced the date.\r\n",
        ))
        updated, notes = refresh.refresh(original, feed, 2026)
        self.assertNotIn("2027-09-24", json.loads(updated)["2027"])
        self.assertIn("kept 2027-10-01, feed lists 2027-09-24", "\n".join(notes))

    def test_missing_or_cancelled_substitute_day_is_incomplete(self):
        observed = date(2028, 1, 3)
        events = [item for item in published_days(2028) if f"DTSTART;VALUE=DATE:{observed:%Y%m%d}" not in item]
        for feed in (ical(*events), ical(*events, event(observed, "New Year's Day", "STATUS:CANCELLED\r\n"))):
            with self.subTest(cancelled="CANCELLED" in feed):
                with self.assertRaisesRegex(ValueError, "2028 feed: missing Additional public holiday"):
                    refresh.refresh('{"2027":{"2027-01-01":"New Year"}}', feed, 2027)

    def test_discovers_current_public_holiday_link_without_school_terms(self):
        html = ('<a href="/sites/default/files/new/Victorian-public-holiday-dates.ics">Public</a>'
                '<a href="/sites/default/files/new/School-term-dates.ics">School</a>')
        with patch.dict(os.environ, {"MELBOURNE_HOLIDAY_FEED_URL": ""}), patch.object(
            refresh, "download", side_effect=[html, "feed"],
        ) as download:
            self.assertEqual(refresh.fetch_feed(), "feed")
        self.assertEqual(download.call_args.args, (
            "https://www.vic.gov.au/sites/default/files/new/Victorian-public-holiday-dates.ics",
        ))

    def test_download_timeout_is_bounded(self):
        with patch.object(refresh, "urlopen", side_effect=TimeoutError) as urlopen:
            with self.assertRaises(TimeoutError):
                refresh.download("https://www.vic.gov.au/fixture.ics")
        urlopen.assert_called_once_with("https://www.vic.gov.au/fixture.ics", timeout=15)


class ScriptRerunTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        temp = Path(temp).resolve()
        self.repo = temp / "repo"
        self.remote = temp / "remote.git"
        self.bin = temp / "bin"
        self.bin.mkdir()
        self.state = temp / "gh-state.json"
        self.trace = temp / "git-trace.log"
        self.state.write_text(json.dumps({"creates": 0, "open": False, "fail": False}))
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "TEST_GH_STATE": str(self.state),
                    "NO_PROXY": "127.0.0.1"}
        self.env.pop("GITHUB_STEP_SUMMARY", None)
        gh = self.bin / "gh"
        gh.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
path = Path(os.environ["TEST_GH_STATE"])
state = json.loads(path.read_text())
url = "https://github.example/pull/1"
if sys.argv[1:3] == ["pr", "list"]:
    print(json.dumps([{"url": url}] if state["open"] else []))
elif sys.argv[1:3] == ["pr", "create"]:
    if state["fail"]:
        sys.exit(1)
    state.update(open=True, creates=state["creates"] + 1)
    path.write_text(json.dumps(state))
    print(url)
else:
    sys.exit(2)
''')
        gh.chmod(0o755)
        self.git("init", "--bare", str(self.remote), cwd=temp)
        self.git("init", "-b", "main", str(self.repo), cwd=temp)
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("remote", "add", "origin", str(self.remote))
        year = datetime.now(ZoneInfo("Australia/Melbourne")).year
        self.next_year = year + 1
        calendar = self.repo / refresh.CALENDAR
        calendar.parent.mkdir()
        calendar.write_text(json.dumps({str(year): {f"{year}-01-01": "New Year's Day"}}) + "\n")
        self.git("add", ".")
        self.git("commit", "-m", "Calendar A")
        self.git("push", "origin", "main")
        self.base = self.git("rev-parse", "HEAD")

        self.body = ical(*published_days(self.next_year))
        self.status = 200
        self.requests = 0
        test = self

        class FeedHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.requests += 1
                self.send_response(test.status)
                self.end_headers()
                self.wfile.write(test.body.encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), FeedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.env["MELBOURNE_HOLIDAY_FEED_URL"] = f"http://127.0.0.1:{server.server_port}/fixture.ics"

    def git(self, *args, cwd=None):
        result = subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env, text=True,
                                capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def bot_head(self):
        return self.git("--git-dir", str(self.remote), "rev-parse", "--verify", BOT_REF)

    def run_script(self, *args, expected=0):
        self.trace.write_text("")
        result = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=self.repo,
                                env={**self.env, "GIT_TRACE": str(self.trace)}, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout

    def test_identical_fetches_before_and_after_merge_publish_once(self):
        self.assertIn("Opened refresh PR", self.run_script("--base", "main", "--publish"))
        head = self.bot_head()
        proposed = self.git("--git-dir", str(self.remote), "show", f"{head}:{refresh.CALENDAR}")
        self.assertIn(str(self.next_year), json.loads(proposed))
        self.assertIn("Reused refresh PR", self.run_script("--base", "main", "--publish"))
        self.assertNotRegex(self.trace.read_text(), r"built-in: git (commit|push)\b")
        self.assertEqual(self.bot_head(), head)
        self.assertEqual(self.requests, 2)
        self.assertEqual(json.loads(self.state.read_text())["creates"], 1)
        self.git("fetch", "origin", BOT_REF)
        self.git("merge", "--ff-only", "FETCH_HEAD")
        self.git("push", "origin", "main")
        self.state.write_text(json.dumps({"creates": 1, "open": False, "fail": False}))
        self.assertIn("Calendar is unchanged", self.run_script("--base", "main", "--publish"))
        self.assertNotRegex(self.trace.read_text(), r"built-in: git (commit|push)\b")
        self.assertEqual(self.bot_head(), head)
        self.assertEqual(self.requests, 3)
        self.assertEqual(json.loads(self.state.read_text())["creates"], 1)

    def test_changed_feed_updates_existing_pr(self):
        self.run_script("--base", "main", "--publish")
        first = self.bot_head()
        self.body = ical(*published_days(self.next_year),
                         event(date(self.next_year, 9, 22), "National Day of Mourning"))
        self.assertIn("Updated refresh PR", self.run_script("--base", "main", "--publish"))
        self.assertNotEqual(self.bot_head(), first)
        self.assertEqual(json.loads(self.state.read_text())["creates"], 1)

    def test_retry_after_push_creates_pr_without_replacing_commit(self):
        self.state.write_text(json.dumps({"creates": 0, "open": False, "fail": True}))
        self.run_script("--base", "main", "--publish", expected=1)
        head = self.bot_head()
        self.state.write_text(json.dumps({"creates": 0, "open": False, "fail": False}))
        self.assertIn("Opened refresh PR", self.run_script("--base", "main", "--publish"))
        self.assertEqual(self.bot_head(), head)

    def test_dry_run_and_failed_fetches_leave_repository_unchanged(self):
        self.assertIn("Dry run", self.run_script())
        self.status = 503
        self.assertIn("HTTP Error 503", self.run_script("--publish", expected=1))
        self.status = 200
        self.body = "<html>not a calendar</html>"
        self.assertIn("Malformed", self.run_script("--publish", expected=1))
        self.body = ical(event(date(self.next_year, 1, 1), "New Year's Day"))
        self.assertIn("Incomplete", self.run_script("--publish", expected=1))
        self.assertEqual(self.git("--git-dir", str(self.remote), "for-each-ref", "--format=%(refname)"),
                         "refs/heads/main")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(json.loads(self.state.read_text())["creates"], 0)


class WorkflowTests(unittest.TestCase):
    def test_schedule_and_commands(self):
        workflow = yaml.load((ROOT / ".github/workflows/refresh-melbourne-holidays.yml").read_text(),
                             Loader=yaml.BaseLoader)
        self.assertEqual(workflow["on"]["schedule"],
                         [{"cron": "17 9 1 12 *", "timezone": "Australia/Melbourne"}])
        self.assertEqual(workflow["on"]["workflow_dispatch"]["inputs"]["publish"]["default"], "false")
        self.assertEqual(workflow["concurrency"]["cancel-in-progress"], "false")
        self.assertEqual(workflow["jobs"]["preview"]["steps"][-1]["run"],
                         "python scripts/refresh_melbourne_holidays.py")
        self.assertEqual(workflow["jobs"]["publish"]["steps"][-1]["run"],
                         'python scripts/refresh_melbourne_holidays.py --base "$DEFAULT_BRANCH" --publish')
