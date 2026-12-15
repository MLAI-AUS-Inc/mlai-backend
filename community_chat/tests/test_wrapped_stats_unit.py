"""MLAI Wrapped stat sheet: points split, volunteer hours, CSV shape and the admin gate, without a database."""

import csv
import io
import json
from datetime import date, datetime, timezone
from unittest.mock import patch
from uuid import UUID

from django.core.management import CommandError, call_command
import requests
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import wrapped_stats_data as data
from community_chat.admin_member_progress_data import Activity, Person
from community_chat.admin_wrapped_stats_views import AdminWrappedStatsSendView, AdminWrappedStatsView
from community_chat.volunteer.badges.member import visible_to_others
from community_chat.wrapped_stats import (
    EARNED, HEADINGS, MAX_CELL, MAX_HEADING, MAX_ROWS, MAX_STAT_COLUMNS, PAID, PURCHASED, WrappedPerson,
    hours, points_bucket, sheet, standing,
)
from core.models import User

URL = "/api/v1/community-chat/admin/wrapped-stats/"
NOW = datetime(2026, 11, 28, 1, tzinfo=timezone.utc)
ROO = 1_000_000


def credit(**row):
    return {"source": "MANUAL", "reference_type": None, "description": "", **row}


def parse(text):
    return list(csv.reader(io.StringIO(text)))


class PointsSplitTest(SimpleTestCase):
    def test_paid_points_are_remuneration_and_never_volunteering(self):
        self.assertEqual(points_bucket(credit(description="Weekly committee points remuneration")), (PAID, False))
        self.assertEqual(points_bucket(credit(reference_type="MENTOR_SESSION")), (PAID, False))
        self.assertEqual(points_bucket(credit(source="purchased_topup")), (PURCHASED, False))
        self.assertEqual(points_bucket(credit(reference_type="APPLE_IAP")), (PURCHASED, False))

    def test_earned_points_count_toward_volunteering_only_when_they_count_toward_level(self):
        self.assertEqual(points_bucket(credit(reference_type="TASK_SUBMISSION")), (EARNED, True))
        self.assertEqual(points_bucket(credit(reference_type="POINTS_REQUEST")), (EARNED, True))
        self.assertEqual(points_bucket(credit(reference_type="VOLUNTEER_CONTRIBUTION"), "event_setup"), (EARNED, True))
        self.assertEqual(
            points_bucket(credit(reference_type="VOLUNTEER_CONTRIBUTION"), "monthly_startup_update"), (EARNED, False),
        )
        self.assertEqual(points_bucket(credit(description="link-love")), (EARNED, False))
        self.assertEqual(points_bucket(credit(source="STARTUP_UPDATE")), (EARNED, False))
        self.assertEqual(points_bucket(credit(reference_type="VOLUNTEER_LEVEL_BONUS")), (EARNED, False))

    def test_volunteer_minutes_prefer_logged_time_then_ten_minutes_a_point(self):
        person = WrappedPerson(id="p", name="Ada")
        person.add_credit(6 * ROO, EARNED, True)
        person.add_credit(3 * ROO, EARNED, True, logged_minutes=45)
        person.add_credit(5 * ROO, EARNED, False)
        person.add_credit(100 * ROO, PAID, False)
        person.add_credit(50 * ROO, PURCHASED, False)
        self.assertEqual((person.volunteer_minutes, person.logged_minutes), (105, 45))
        self.assertEqual(person.roo_earned_microroo, 14 * ROO)
        self.assertEqual(str(hours(105)), "1.8")
        self.assertEqual(str(hours(120)), "2")


class SheetTest(SimpleTestCase):
    def people(self):
        ada = WrappedPerson(
            id=str(UUID(int=1)), name="Ada Lovelace", roo_earned_microroo=120_400_000,
            volunteer_minutes=600, events_attended=9, coworking_days=20, badges=2, latest_badge="Mic Is On",
            level=12, rank="Prompt Wrangler", levels_climbed=7,
            active_days=[date(2026, 3, 1), date(2026, 3, 9), date(2026, 5, 1)],
        )
        first = WrappedPerson(id=str(UUID(int=2)), name="Sam Lee", roo_earned_microroo=10 * ROO, events_attended=9)
        second = WrappedPerson(id=str(UUID(int=3)), name=" sam  LEE ", name_source="chat_profile")
        unnamed = WrappedPerson(id=str(UUID(int=4)), name="MLAI member", name_source="missing")
        return [ada, first, second, unnamed]

    def test_csv_matches_the_media_intel_stat_sheet_contract(self):
        result = sheet(self.people())
        rows = parse(result["csv"])
        self.assertEqual(rows[0][0], "Name")
        self.assertLessEqual(len(rows[0]) - 1, MAX_STAT_COLUMNS)
        self.assertTrue(all(len(heading) <= MAX_HEADING for heading in rows[0]))
        self.assertEqual(len(set(rows[0])), len(rows[0]))
        self.assertEqual(rows[0], list(HEADINGS))
        self.assertNotIn("Roo points paid", rows[0])
        self.assertTrue(all(len(cell) <= MAX_CELL for row in rows for cell in row))
        self.assertEqual(result["rows"], 4)
        self.assertNotIn("@", result["csv"])
        for person in self.people():
            self.assertNotIn(person.id, result["csv"])

    def test_values_words_blanks_and_standings(self):
        rows = parse(sheet(self.people())["csv"])
        by_name = {row[0]: dict(zip(rows[0], row)) for row in rows[1:]}
        ada = by_name["Ada Lovelace"]
        self.assertEqual(ada["Name"], "Ada Lovelace")
        self.assertEqual(ada["Roo points earned"], "120")
        self.assertEqual(ada["Volunteer hours (est.)"], "10")
        self.assertEqual(ada["Latest badge"], "Mic Is On")
        self.assertEqual(ada["Rank"], "Prompt Wrangler")
        self.assertEqual(ada["Busiest month"], "March")
        self.assertEqual(ada["Roo points earned standing"], "Top 25%")
        self.assertEqual(ada["Events attended standing"], "Top 25%")
        self.assertEqual(ada["Volunteer hours standing"], "Top 25%")
        sam = by_name["Sam Lee"]
        self.assertEqual(sam["Events attended standing"], "Top 25%")
        self.assertEqual(sam["Roo points earned standing"], "Top 50%")
        self.assertEqual(sam["Mentoring sessions given"], "")
        self.assertEqual(sam["Days coworking standing"], "")

    def test_same_names_stay_separate_and_are_flagged_for_review(self):
        result = sheet(self.people())
        names = [row[0] for row in parse(result["csv"])[1:]]
        self.assertEqual(sorted(names), sorted(["Ada Lovelace", "Sam Lee", " sam  LEE ", "MLAI member"]))
        [collision] = result["review"]["name_collisions"]
        self.assertEqual({m["id"] for m in collision["members"]}, {str(UUID(int=2)), str(UUID(int=3))})
        self.assertEqual(result["review"]["needs_name"], [
            dict(id=str(UUID(int=4)), name="MLAI member", reason="no name on record"),
        ])

    def test_pending_rank_names_are_kept_and_listed_for_review(self):
        pending = WrappedPerson(id=str(UUID(int=5)), name="Grace Hopper", level=28, rank="Hype Debugger")
        result = sheet([*self.people(), pending])
        rows = parse(result["csv"])
        by_name = {row[0]: dict(zip(rows[0], row)) for row in rows[1:]}
        self.assertEqual(by_name["Grace Hopper"]["Rank"], "Hype Debugger")
        self.assertEqual(result["review"]["pending_ranks"], [dict(
            id=str(UUID(int=5)), name="Grace Hopper", rank="Hype Debugger",
            reason="rank name pending committee decision",
        )])

    def test_standing_is_relative_to_the_exported_group(self):
        self.assertEqual(standing([5, 3, 3, 0], 3), "Top 50%")
        self.assertEqual(standing([5, 3, 3, 0], 5), "Top 25%")
        self.assertEqual(standing([5, 3, 3, 0], 0), "")
        self.assertEqual(standing([5], 5), "")


def roster_person(number, *activity, ranks=(None, None), badges=None, published=True):
    person = Person(number, {number, number + 100}, str(UUID(int=number)), f"Member {number}", ranks=ranks)
    person.activity.extend(activity)
    person.badge_collection = badges
    person.published = published
    return person


class WrappedPeopleTest(SimpleTestCase):
    def run_export(self, people, visibility=None, mentoring=({(1, "s1")}, set()), **kwargs):
        ledger = {
            1: credit(reference_type="TASK_SUBMISSION"),
            2: credit(description="Weekly committee points remuneration"),
            3: credit(source="STARTUP_UPDATE"),
            4: credit(reference_type="POINTS_REQUEST"),
        }
        with patch.object(data, "load_people", return_value=people) as load, \
             patch.object(data, "committee_account_ids", return_value={101}), \
             patch.object(data, "preferred_names", side_effect=lambda chosen, _: {
                 p.account_id: (p.name, "account") for p in chosen}), \
             patch.object(data, "_ledger_facts", return_value=(ledger, {}, {4: 25})), \
             patch.object(data, "_event_check_ins", return_value={(1, "evt"): date(2026, 6, 2)}), \
             patch.object(data, "_mentoring", return_value=mentoring), \
             patch.object(data, "_badge_visibility", return_value=visibility or {}):
            result = data.wrapped_people(2026, NOW, **kwargs)
        return result, load

    def test_committee_year_reduces_activity_to_counts(self):
        badges = [
            dict(id="a", name="Camera Goblin", awarded_on=date(2026, 11, 2), recorded_on=date(2026, 11, 20)),
            dict(id="b", name="Folding Chair Union", awarded_on=None, recorded_on=date(2026, 11, 21)),
            dict(id="c", name="Old News", awarded_on=date(2025, 6, 1), recorded_on=date(2026, 11, 20)),
            dict(id="d", name="Topped Up the Pouch", awarded_on=date(2026, 11, 25), recorded_on=date(2026, 11, 25)),
        ]
        member = str(UUID(int=1))
        visibility = {(member, "a"): True, (member, "b"): True, (member, "c"): True, (member, "d"): False,
                      (member, "pulse.first"): True}
        committee = roster_person(
            1,
            Activity(date(2026, 2, 3), "roo", "1", 12 * ROO),
            Activity(date(2026, 2, 10), "roo", "2", 100 * ROO),
            Activity(date(2026, 3, 1), "roo", "3", 5 * ROO),
            Activity(date(2026, 11, 22), "roo", "4", 3 * ROO),
            Activity(date(2026, 4, 1), "booking", "2026-04-01"),
            Activity(date(2026, 9, 9), "check_in", "volunteer-evt"),
            ranks=(25_000_000, 12_000_000), badges=badges,
        )
        other = roster_person(2, Activity(date(2026, 2, 3), "roo", "1", ROO))
        (people, selection), load = self.run_export([committee, other], visibility)
        start, end_at = load.call_args.args[0], load.call_args.args[2]
        self.assertEqual(start, date(2026, 1, 1))
        self.assertEqual(end_at, NOW)
        [person] = people
        self.assertEqual(person.roo_earned_microroo, 20 * ROO)
        self.assertEqual((person.volunteer_minutes, person.logged_minutes), (145, 25))
        self.assertEqual(person.monthly_updates, 1)
        self.assertEqual((person.coworking_days, person.volunteer_check_ins, person.events_attended), (1, 1, 1))
        self.assertEqual((person.mentoring_given, person.mentoring_received), (1, 0))
        self.assertEqual((person.badges, person.latest_badge), (2, "Folding Chair Union"))
        self.assertEqual((person.level, person.levels_climbed), (2, 1))
        self.assertTrue(person.rank)
        self.assertEqual(selection, dict(unknown_profile_ids=[], without_qualifying_record=[]))

    def test_busiest_month_ignores_paid_points_and_hidden_badges(self):
        person = roster_person(
            1,
            *(Activity(date(2026, 1, day), "roo", "2", 100 * ROO) for day in (5, 12, 19, 26)),
            *(Activity(date(2026, 3, day), "roo", "1", ROO) for day in (2, 9)),
            Activity(date(2026, 5, 1), "badge", "hidden"),
            Activity(date(2026, 5, 2), "badge", "hidden"),
            Activity(date(2026, 5, 3), "badge", "hidden"),
            badges=[dict(id="hidden", name="Dear Investors", awarded_on=date(2026, 5, 1),
                         recorded_on=date(2026, 5, 1))],
        )
        (people, _), _ = self.run_export([person], {(str(UUID(int=1)), "hidden"): False})
        [wrapped] = people
        rows = parse(sheet(people)["csv"])
        self.assertEqual(dict(zip(rows[0], rows[1]))["Busiest month"], "March")
        self.assertEqual((wrapped.badges, wrapped.latest_badge), (0, ""))

    def test_mentee_and_update_columns_follow_badge_consent(self):
        member = str(UUID(int=1))
        cases = (
            ("chose to show", True, {"mentee.done": "shown", "pulse.first": "shown"}, ("1", "1")),
            ("not opted in", True, {"mentee.done": None, "pulse.first": None}, ("", "")),
            ("hidden", True, {"mentee.done": "hidden", "pulse.streak": "hidden"}, ("", "")),
            ("unpublished", False, {"mentee.done": "shown", "pulse.first": "shown"}, ("", "")),
            ("no badge held", True, {}, ("", "")),
            ("only a review badge shown", True, {"mentee.feedback": "shown"}, ("", "")),
        )
        for label, published, held, expected in cases:
            with self.subTest(label):
                person = roster_person(1, Activity(date(2026, 3, 1), "roo", "3", 5 * ROO), published=published)
                visibility = {(member, badge): visible_to_others(badge, value) for badge, value in held.items()}
                (people, _), _ = self.run_export([person], visibility, mentoring=(set(), {(1, "s1")}))
                rows = parse(sheet(people)["csv"])
                cells = dict(zip(rows[0], rows[1]))
                self.assertEqual((cells["Mentoring sessions received"], cells["Monthly updates shipped"]), expected)

    def test_unpublished_members_show_no_badges(self):
        person = roster_person(1, badges=[dict(id="a", name="Camera Goblin", awarded_on=date(2026, 11, 2),
                                               recorded_on=date(2026, 11, 2))], published=False)
        (people, _), _ = self.run_export([person], {(str(UUID(int=1)), "a"): True})
        self.assertEqual((people[0].badges, people[0].latest_badge), (None, ""))

    def test_year_window_closes_at_the_end_of_a_finished_year(self):
        start, end_at = data.year_bounds(2026, datetime(2027, 2, 1, tzinfo=timezone.utc))
        self.assertEqual(start, date(2026, 1, 1))
        self.assertEqual(data.local_day(end_at), date(2026, 12, 31))

    def test_scope_all_ignores_committee_selection(self):
        (people, _), _ = self.run_export([roster_person(1), roster_person(2)], scope="all")
        self.assertEqual(len(people), 2)
        with self.assertRaises(ValueError):
            data.wrapped_people(2026, NOW, scope="everyone")


class ExportSurfaceTest(SimpleTestCase):
    def test_command_rejects_bad_selection_before_reading(self):
        with patch.object(data, "load_people") as load:
            for args in (
                ["--year", "2024"], ["--year", "2030"], ["--year", "2026", "--member", "nope"],
                ["--year", "2026", "--scope", "members"], ["--year", "2026", "--name", "x"],
            ):
                with self.subTest(args=args), self.assertRaises(CommandError):
                    call_command("export_wrapped_stats", *args, stdout=io.StringIO(), stderr=io.StringIO())
            load.assert_not_called()

    def test_command_and_endpoint_reject_more_rows_than_media_intel_accepts(self):
        self.assertEqual(MAX_ROWS, 5000)
        crowd = ([WrappedPerson(id=str(UUID(int=n)), name=f"Member {n}") for n in range(5001)],
                 dict(unknown_profile_ids=[], without_qualifying_record=[]))
        with patch("community_chat.management.commands.export_wrapped_stats.wrapped_people", return_value=crowd), \
             self.assertRaisesMessage(CommandError, "narrow the scope"):
            call_command("export_wrapped_stats", "--year", "2026", "--scope", "all",
                         stdout=io.StringIO(), stderr=io.StringIO())
        request = APIRequestFactory().get(URL, dict(year=2026, scope="all"))
        force_authenticate(request, user=User(pk=8, email="admin@example.test", is_active=True))
        with patch("community_chat.admin_views.is_mlai_admin_request", return_value=True), \
             patch("community_chat.admin_wrapped_stats_views.member_progress_capabilities",
                   return_value={"member_progress"}), \
             patch("community_chat.admin_wrapped_stats_views.wrapped_people", return_value=crowd):
            response = resolve(URL).func(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("narrow the scope", str(response.data["scope"]))

    def test_command_writes_csv_to_stdout_and_review_to_stderr(self):
        person = WrappedPerson(id=str(UUID(int=9)), name="Ada Lovelace", events_attended=3)
        pending = WrappedPerson(id=str(UUID(int=10)), name="Grace Hopper", rank="Department of Actually Shipping")
        out, err = io.StringIO(), io.StringIO()
        with patch("community_chat.management.commands.export_wrapped_stats.wrapped_people",
                   return_value=([person, pending], dict(unknown_profile_ids=[], without_qualifying_record=[]))) as run:
            call_command("export_wrapped_stats", "--year", "2026", "--name", f"{UUID(int=9)}=Ada L.",
                         stdout=out, stderr=err)
        self.assertEqual(run.call_args.kwargs["overrides"], {str(UUID(int=9)): "Ada L."})
        self.assertEqual(run.call_args.kwargs["scope"], "committee")
        self.assertEqual(parse(out.getvalue())[1][0], "Ada Lovelace")
        self.assertNotIn(str(UUID(int=9)), out.getvalue())
        self.assertIn(str(UUID(int=9)), err.getvalue())
        self.assertIn("rank name pending committee decision", err.getvalue())
        self.assertIn("Grace Hopper", err.getvalue())

    def test_endpoint_is_gated_like_member_progress(self):
        self.assertIs(resolve(URL).func.view_class, AdminWrappedStatsView)
        view = resolve(URL).func
        factory = APIRequestFactory()

        def get(params, role, verified=True):
            request = factory.get(URL, params)
            force_authenticate(request, user=User(pk=8, email="admin@example.test", is_active=True))
            with patch("community_chat.admin_access.has_verified_installation", return_value=verified), \
                 patch("community_chat.admin_access.is_mlai_admin_user", return_value=bool(role)), \
                 patch("community_chat.admin_access.mlai_admin_role", return_value=role), \
                 patch("community_chat.admin_access.CommitteePortfolioMembership.objects.filter") as committee:
                committee.return_value.exists.return_value = False
                return view(request)

        empty = ([], dict(unknown_profile_ids=[], without_qualifying_record=[]))
        with patch("community_chat.admin_wrapped_stats_views.wrapped_people", return_value=empty) as run:
            self.assertEqual(get(dict(year=2026), "committee").status_code, 403)
            self.assertEqual(get(dict(year=2026), "admin", verified=False).status_code, 403)
            self.assertEqual(get(dict(year=2026), None).status_code, 403)
            run.assert_not_called()
            self.assertEqual(get({}, "admin").status_code, 400)
            self.assertEqual(get(dict(year=2030), "admin").status_code, 400)
            self.assertEqual(get(dict(year=2026, scope="members"), "admin").status_code, 400)
            run.assert_not_called()
            response = get(dict(year=2026, member=str(UUID(int=5))), "admin")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response.data["scope"], "members")
        self.assertEqual(run.call_args.kwargs["member_ids"], [str(UUID(int=5))])
        self.assertTrue(response.data["csv"].startswith("Name,"))


SEND_URL = "/api/v1/community-chat/admin/wrapped-stats/media-intel/"
TOKEN = "mi_pat_test-secret-token"
CONNECTED = dict(
    MEDIA_INTEL_BASE_URL="https://media-intel.example.test",
    MEDIA_INTEL_WORKSPACE_ID=str(UUID(int=77)),
    MEDIA_INTEL_ACCESS_TOKEN=TOKEN,
    MEDIA_INTEL_TIMEOUT_SECONDS=7,
)


def mcp_answer(result, status=200, stream=False):
    message = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result})
    response = requests.Response()
    response.status_code = status
    if stream:
        progress = json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}})
        response.headers["Content-Type"] = "text/event-stream"
        response._content = f"event: message\ndata: {progress}\n\nevent: message\ndata: {message}\n\n".encode()
    else:
        response.headers["Content-Type"] = "application/json"
        response._content = message.encode()
    return response


def uploaded_sheet():
    value = dict(
        sheet_id=str(UUID(int=900)), name="MLAI Wrapped 2026 - Committee", key_column="Name", rows=2,
        matched=[dict(name="Ada Lovelace", person_id=str(UUID(int=901)))], unmatched=["Grace Hopper"],
        ambiguous=[], without_name=[], repeated=[],
    )
    return {"content": [{"type": "text", "text": json.dumps(value)}], "structuredContent": value, "isError": False}


@override_settings(**CONNECTED)
class SendToMediaIntelTest(SimpleTestCase):
    people = ([
        WrappedPerson(id=str(UUID(int=9)), name="Ada Lovelace", events_attended=3),
        WrappedPerson(id=str(UUID(int=10)), name="Grace Hopper", rank="Department of Actually Shipping"),
    ], dict(unknown_profile_ids=[], without_qualifying_record=[]))

    def send(self, body, mcp=None, capabilities=("member_progress",), admin=True):
        request = APIRequestFactory().post(SEND_URL, body, format="json")
        force_authenticate(request, user=User(pk=8, email="admin@example.test", is_active=True))
        with patch("community_chat.admin_views.is_mlai_admin_request", return_value=admin), \
             patch("community_chat.admin_wrapped_stats_views.member_progress_capabilities",
                   return_value=set(capabilities)), \
             patch("community_chat.admin_wrapped_stats_views.wrapped_people", return_value=self.people) as run, \
             patch("community_chat.media_intel.requests.post", **(mcp or {})) as post:
            response = resolve(SEND_URL).func(request)
        return response, run, post

    def test_one_post_uploads_the_sheet_and_returns_media_intels_matches_with_the_review(self):
        self.assertIs(resolve(SEND_URL).func.view_class, AdminWrappedStatsSendView)
        response, run, post = self.send(dict(year=2026), dict(return_value=mcp_answer(uploaded_sheet())))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(run.call_args.kwargs["scope"], "committee")
        url, = post.call_args.args
        self.assertEqual(url, "https://media-intel.example.test/api/mcp")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(post.call_args.kwargs["timeout"], 7)
        call = post.call_args.kwargs["json"]
        self.assertEqual((call["method"], call["params"]["name"]), ("tools/call", "upload_stat_sheet"))
        arguments = call["params"]["arguments"]
        self.assertEqual(arguments["workspace_id"], str(UUID(int=77)))
        self.assertEqual(arguments["name"], "MLAI Wrapped 2026 - Committee")
        rows = parse(arguments["csv"])
        self.assertEqual([row[0] for row in rows], ["Name", "Ada Lovelace", "Grace Hopper"])
        self.assertNotIn(str(UUID(int=9)), arguments["csv"])
        sent = response.data["media_intel"]
        self.assertEqual(sent["id"], str(UUID(int=900)))
        self.assertEqual(sent["rows"], 2)
        self.assertEqual(sent["matched"], ["Ada Lovelace"])
        self.assertEqual(sent["unmatched"], ["Grace Hopper"])
        self.assertEqual(sent["ambiguous"], [])
        self.assertEqual(response.data["rows"], 2)
        self.assertEqual(response.data["review"]["pending_ranks"][0]["name"], "Grace Hopper")
        self.assertNotIn("csv", response.data)
        self.assertNotIn(TOKEN, json.dumps(response.data, default=str))

    def test_an_event_stream_answer_is_read_like_a_json_one(self):
        response, _, _ = self.send(dict(year=2026), dict(return_value=mcp_answer(uploaded_sheet(), stream=True)))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["media_intel"]["id"], str(UUID(int=900)))
        self.assertEqual(response.data["media_intel"]["unmatched"], ["Grace Hopper"])

    def test_sheet_name_follows_the_chosen_group(self):
        _, _, post = self.send(dict(year=2026, member=[str(UUID(int=5))]),
                               dict(return_value=mcp_answer(uploaded_sheet())))
        self.assertEqual(post.call_args.kwargs["json"]["params"]["arguments"]["name"],
                         "MLAI Wrapped 2026 - Selected members")

    def test_unconfigured_says_media_intel_isnt_connected_and_reads_nothing(self):
        for missing in ("MEDIA_INTEL_BASE_URL", "MEDIA_INTEL_WORKSPACE_ID", "MEDIA_INTEL_ACCESS_TOKEN"):
            with self.subTest(missing=missing), override_settings(**{missing: ""}):
                response, run, post = self.send(dict(year=2026))
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.data["error"], "media_intel_not_connected")
                run.assert_not_called()
                post.assert_not_called()

    def test_media_intel_errors_become_clear_admin_errors(self):
        refused = {"content": [{"type": "text", "text": "Your role can't upload stat sheets."}], "isError": True}
        cases = [
            (dict(return_value=mcp_answer(refused)), 502, "media_intel_refused", "Your role can't upload"),
            (dict(return_value=mcp_answer(None, status=401)), 502, "media_intel_unauthorised", "access token"),
            (dict(return_value=mcp_answer(None, status=404)), 502, "media_intel_unavailable", "Nothing was saved"),
            (dict(return_value=mcp_answer(None, status=500)), 502, "media_intel_unavailable", "may or may not"),
            (dict(return_value=mcp_answer(None, status=504)), 502, "media_intel_unavailable", "may or may not"),
            (dict(return_value=mcp_answer({"content": []})), 502, "media_intel_unavailable", "may or may not"),
            (dict(side_effect=requests.ConnectionError("boom")), 502, "media_intel_unavailable", "Nothing was saved"),
            (dict(side_effect=requests.Timeout()), 504, "media_intel_timeout", "may or may not"),
        ]
        for mcp, status, code, words in cases:
            with self.subTest(code=code, words=words), self.assertLogs("community_chat", "WARNING") as logs:
                response, _, _ = self.send(dict(year=2026), mcp)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.data["error"], code)
                self.assertIn(words, response.data["message"])
                self.assertNotIn(TOKEN, response.data["message"])
                self.assertNotIn(TOKEN, "\n".join(logs.output))

    def test_send_is_gated_like_member_progress_and_validated_before_reading(self):
        for kwargs in (dict(admin=False), dict(capabilities=())):
            with self.subTest(**kwargs):
                response, run, post = self.send(dict(year=2026), **kwargs)
                self.assertEqual(response.status_code, 403)
                run.assert_not_called()
                post.assert_not_called()
        for body in ({}, dict(year=2030), dict(year=2026, scope="members"),
                     dict(year=2026, member=str(UUID(int=5)))):
            with self.subTest(body=body):
                response, run, post = self.send(body)
                self.assertEqual(response.status_code, 400)
                run.assert_not_called()
                post.assert_not_called()

    def test_get_is_not_allowed_on_send_and_export_keeps_working_unconfigured(self):
        request = APIRequestFactory().get(URL, dict(year=2026))
        force_authenticate(request, user=User(pk=8, email="admin@example.test", is_active=True))
        with override_settings(MEDIA_INTEL_ACCESS_TOKEN=""), \
             patch("community_chat.admin_views.is_mlai_admin_request", return_value=True), \
             patch("community_chat.admin_wrapped_stats_views.member_progress_capabilities",
                   return_value={"member_progress"}), \
             patch("community_chat.admin_wrapped_stats_views.wrapped_people", return_value=self.people), \
             patch("community_chat.media_intel.requests.post") as post:
            response = resolve(URL).func(request)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["csv"].startswith("Name,"))
        post.assert_not_called()
        request = APIRequestFactory().get(SEND_URL, dict(year=2026))
        force_authenticate(request, user=User(pk=8, email="admin@example.test", is_active=True))
        with patch("community_chat.admin_views.is_mlai_admin_request", return_value=True):
            self.assertEqual(resolve(SEND_URL).func(request).status_code, 405)

    def test_oversized_sheet_is_not_sent(self):
        with patch("community_chat.media_intel.MAX_CSV_CHARS", 10):
            response, _, post = self.send(dict(year=2026))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["error"], "media_intel_sheet_too_large")
        post.assert_not_called()
