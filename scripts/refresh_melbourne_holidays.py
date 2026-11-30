"""Propose updates to the checked-in Melbourne coworking holiday calendar."""

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin, urlsplit
from urllib.request import urlopen
from zoneinfo import ZoneInfo


SOURCE_PAGE = "https://www.vic.gov.au/ical"
CALENDAR = Path("roo/melbourne_public_holidays.json")
BRANCH = "automation/melbourne-public-holidays"
AFL = "Friday before the AFL Grand Final"
REQUIRED = frozenset({
    "New Year's Day", "Australia Day", "Labour Day", "Good Friday", "Easter Saturday",
    "Easter Sunday", "Easter Monday", "Anzac Day", "King's Birthday", "Melbourne Cup Day",
    "Christmas Day", "Boxing Day",
})
PUBLISHED_HOLIDAYS = REQUIRED | {AFL, "National Day of Mourning"}
ALIASES = {
    "Saturday before Easter Sunday": "Easter Saturday",
    "ANZAC Day": "Anzac Day",
    "Queen's Birthday": "King's Birthday",
    "Melbourne Cup": "Melbourne Cup Day",
}
FIXED_WITH_SUBSTITUTES = {
    "New Year's Day": (1, 1), "Australia Day": (1, 26),
    "Christmas Day": (12, 25), "Boxing Day": (12, 26),
}


class FeedLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = set()

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href")
        if tag != "a" or not href:
            return
        url = urljoin(SOURCE_PAGE, href)
        parts = urlsplit(url)
        if (
            parts.scheme == "https" and parts.netloc == "www.vic.gov.au"
            and re.search(r"/[^/]*public[-_]holiday[^/]*\.ics$", parts.path, re.IGNORECASE)
        ):
            self.urls.add(url)


def download(url):
    with urlopen(url, timeout=15) as response:
        payload = response.read(2_000_001)
    if len(payload) > 2_000_000:
        raise ValueError("Calendar source exceeded the download size limit")
    return payload.decode("utf-8-sig")


def fetch_feed():
    fixture_url = os.environ.get("MELBOURNE_HOLIDAY_FEED_URL")
    if fixture_url:
        return download(fixture_url)
    links = FeedLinks()
    links.feed(download(SOURCE_PAGE))
    if len(links.urls) != 1:
        raise ValueError("Expected one Victorian public holiday iCal link on vic.gov.au/ical")
    return download(links.urls.pop())


def holiday_name(name, day):
    name = ALIASES.get(name, name)
    fixed = FIXED_WITH_SUBSTITUTES.get(name)
    if fixed and fixed != (day.month, day.day):
        return f"Additional public holiday for {name}"
    return name


def parse_feed(feed, current_year):
    # The official feed uses single-day, all-day VEVENTs. Unfold long iCal properties.
    feed = re.sub(r"\r?\n[ \t]", "", feed).replace("\r\n", "\n").strip()
    events = re.findall(r"^BEGIN:VEVENT\n(.*?)^END:VEVENT$", feed, re.MULTILINE | re.DOTALL)
    if (
        not feed.startswith("BEGIN:VCALENDAR\n") or not feed.endswith("\nEND:VCALENDAR")
        or not events or len(events) != feed.count("\nBEGIN:VEVENT\n")
        or len(events) != feed.count("\nEND:VEVENT\n")
    ):
        raise ValueError("Malformed Victorian public holiday iCal feed")

    years = defaultdict(dict)
    pending_afl = set()
    unknown = set()
    for event in events:
        fields = dict(line.split(":", 1) for line in event.splitlines() if ":" in line)
        name = fields.get("SUMMARY", "").strip()
        canonical = ALIASES.get(name, name)
        if canonical not in PUBLISHED_HOLIDAYS:
            if name:
                unknown.add(name)
            continue
        start = fields.get("DTSTART;VALUE=DATE", "")
        end = fields.get("DTEND;VALUE=DATE", "")
        if not re.fullmatch(r"[0-9]{8}", start) or not re.fullmatch(r"[0-9]{8}", end):
            raise ValueError(f"Expected all-day dates for {canonical}")
        day = date.fromisoformat(start)
        if date.fromisoformat(end) != day + timedelta(days=1):
            raise ValueError(f"Expected one calendar day for {canonical} on {day}")
        if day.year < current_year:
            continue
        status = fields.get("STATUS", "").upper()
        if status == "CANCELLED":
            continue
        if canonical == AFL and (
            day.weekday() != 4 or status == "TENTATIVE"
            or re.search(r"subject to|will be updated|tentative|provisional|to be confirmed",
                         fields.get("DESCRIPTION", ""), re.IGNORECASE)
        ):
            pending_afl.add(day.year)
            continue
        key = holiday_name(canonical, day)
        day_key = day.isoformat()
        holidays = years[day.year]
        existing_name = holidays.get(day_key)
        if existing_name is not None and existing_name != key:
            raise ValueError(f"Conflicting public holidays on {day}")
        if existing_name is None and key in holidays.values():
            raise ValueError(f"Multiple dates for {key} in {day.year}")
        holidays[day_key] = key
    return years, pending_afl, unknown


def required_holidays(year):
    required = set(REQUIRED)
    for name, (month, day) in FIXED_WITH_SUBSTITUTES.items():
        if date(year, month, day).weekday() >= 5:
            required.add(f"Additional public holiday for {name}")
    # The published feed only lists the observed Australia Day when 26 January is a weekend.
    if date(year, 1, 26).weekday() >= 5:
        required.remove("Australia Day")
    return required


def refresh(original, feed, current_year):
    calendar = json.loads(original)
    if not isinstance(calendar, dict) or not calendar:
        raise ValueError("Expected checked-in Melbourne public holidays grouped by year")
    for year, holidays in calendar.items():
        if not isinstance(holidays, dict) or not holidays or any(
            date.fromisoformat(day).isoformat() != day or day[:4] != year
            or not isinstance(name, str) or not name.strip()
            for day, name in holidays.items()
        ):
            raise ValueError(f"Invalid checked-in holiday data for {year}")
    years, pending_afl, unknown = parse_feed(feed, current_year)
    next_year = current_year + 1
    gaps = {
        year: required_holidays(year).difference(years.get(year, {}).values())
        for year in years.keys() | {next_year}
    }
    if gaps[next_year]:
        raise ValueError(f"Incomplete {next_year} feed: missing {', '.join(sorted(gaps[next_year]))}")

    notes = []
    if unknown:
        notes.append(f"Unrecognised feed entries for review: {', '.join(sorted(unknown))}")
    changed = False
    for year, holidays in sorted(years.items()):
        if gaps[year]:
            notes.append(f"Skipped incomplete feed entries for {year}.")
            continue
        existing = calendar.setdefault(str(year), {})
        checked_in = {holiday_name(name, date.fromisoformat(day)): day for day, name in existing.items()}
        for day, name in sorted(holidays.items()):
            existing_day = checked_in.get(name)
            if existing_day and existing_day != day:
                notes.append(f"{year} {name}: kept {existing_day}, feed lists {day}.")
            elif day in existing and holiday_name(existing[day], date.fromisoformat(day)) != name:
                notes.append(f"{day}: kept {existing[day]}, feed lists {name}.")
            elif day not in existing:
                existing[day] = name
                changed = True
        if year in pending_afl:
            notes.append(f"{year} AFL holiday is provisional in the feed. Verify before changing it.")
        elif AFL not in existing.values():
            notes.append(f"{year} AFL holiday is pending publication.")
    if not changed:
        return original, notes
    return json.dumps(calendar, indent=2, sort_keys=True, ensure_ascii=False) + "\n", notes


def run(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE).stdout


def publish(base, base_commit, updated):
    ref = f"refs/heads/{BRANCH}"
    remote_head = run("git", "ls-remote", "--heads", "origin", ref).strip()
    expected = ""
    remote_calendar = None
    if remote_head:
        run("git", "fetch", "--no-tags", "origin", ref)
        expected = run("git", "rev-parse", "FETCH_HEAD").strip()
        remote_calendar = run("git", "show", f"{expected}:{CALENDAR}")

    prs = json.loads(run("gh", "pr", "list", "--state", "open", "--base", base,
                         "--head", BRANCH, "--json", "url"))
    if remote_calendar != updated:
        with TemporaryDirectory() as temp:
            worktree = Path(temp) / "refresh"
            run("git", "worktree", "add", "--detach", str(worktree), base_commit)
            try:
                (worktree / CALENDAR).write_text(updated, encoding="utf-8")
                run("git", "add", "--", str(CALENDAR), cwd=worktree)
                run("git", "-c", "user.name=github-actions[bot]", "-c",
                    "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                    "commit", "-m", "Refresh Melbourne coworking public holidays", cwd=worktree)
                commit = run("git", "rev-parse", "HEAD", cwd=worktree).strip()
                run("git", "push", f"--force-with-lease={ref}:{expected}", "origin",
                    f"{commit}:{ref}")
            finally:
                run("git", "worktree", "remove", str(worktree))

    if prs:
        return f"{'Reused' if remote_calendar == updated else 'Updated'} refresh PR {prs[0]['url']}"
    url = run("gh", "pr", "create", "--base", base, "--head", BRANCH,
              "--title", "Refresh Melbourne coworking public holidays",
              "--body", f"Review the Melbourne holiday dates proposed from {SOURCE_PAGE}.").strip()
    return f"Opened refresh PR {url}"


def report(lines):
    summary = "\n".join(lines)
    print(summary)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(summary + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="main", help="Default GitHub branch")
    parser.add_argument("--publish", action="store_true", help="Push a changed calendar and open a PR")
    args = parser.parse_args()
    notes = []
    try:
        current_year = datetime.now(ZoneInfo("Australia/Melbourne")).year
        feed = fetch_feed()
        if args.publish:
            run("git", "fetch", "--no-tags", "origin", f"refs/heads/{args.base}")
            base_commit = run("git", "rev-parse", "FETCH_HEAD").strip()
            original = run("git", "show", f"{base_commit}:{CALENDAR}")
        else:
            original = CALENDAR.read_text(encoding="utf-8")
        updated, notes = refresh(original, feed, current_year)
        if updated == original:
            notes.append("Calendar is unchanged. No publication needed.")
        else:
            diff = difflib.unified_diff(original.splitlines(), updated.splitlines(),
                                        fromfile=str(CALENDAR), tofile=str(CALENDAR), lineterm="")
            notes.extend(["Proposed calendar diff:", "```diff", *diff, "```"])
            notes.append(publish(args.base, base_commit, updated) if args.publish
                         else "Dry run. No changes published.")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        report([*notes, f"Calendar refresh failed: {error}"])
        return 1
    report(notes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
