"""Exercise the rank, booking and privacy reports without creating a database."""

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID

from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import admin_member_progress as reporting
from community_chat.admin_member_progress_data import (
    BADGE_TRACKS, CATEGORY_DEFINITIONS, Activity, Person, _manual_track, _wallet_track, badge_category, categories,
    coworking_activities,
)
from community_chat.admin_member_progress_views import AdminMemberProgressView, MemberProgressParameters
from community_chat.volunteer.badges.catalogue import badge_catalogue
from core.models import User

URL = "/api/v1/community-chat/admin/member-progress/"
NOW = datetime(2026, 11, 23, 1, tzinfo=timezone.utc)
TODAY = date(2026, 11, 23)
# The 50 badges in the catalogue before the badge engine added any.
ORIGINAL_50 = frozenset({
    "hello.intro", "hello.attend", "hello.induct", "hello.deliver", "hello.steady",
    "event.crew", "event.lead", "event.speak", "event.series", "event.handoff",
    "build.bug", "build.report", "build.qa", "build.ship", "build.release", "build.durable",
    "design.ux", "design.discovery", "design.finding", "design.access", "design.loop",
    "community.induct", "community.manage", "community.connect",
    "mentor.session", "mentor.repeat", "mentor.successor",
    "content.story", "content.recap", "content.article", "content.teach", "content.reuse",
    "ops.chair", "ops.money", "ops.process", "ops.logistics", "ops.continuity",
    "partner.intro", "partner.sponsor", "partner.ship", "partner.repeat", "partner.train",
    "data.clean", "data.eval", "data.reuse", "care.access", "care.support", "care.teach",
    "build.finalist", "content.guide",
})


def filters(**params):
    serializer = MemberProgressParameters(data=params)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def person(number, region, current=None, opening=None):
    return Person(number, {number}, str(UUID(int=number)), f"Member {number}", region, (current, opening))


class MemberProgressTest(SimpleTestCase):
    def test_reconciles_booking_days_in_calendar_and_region_windows(self):
        sam = person(1, "VIC", 25_000_000, 12_000_000)
        lee = person(2, "NSW", 22_300_000_000, 22_300_000_000)
        no_region = person(3, None)
        sam.activity.append(Activity(TODAY, "roo", "award", 150_000, "community"))
        coworking_activities({1: sam, 4: sam, 2: lee}, [
            (1, TODAY), (4, TODAY), (1, date(2026, 10, 31)), (2, TODAY), (2, date(2026, 11, 22)),
        ])
        with patch.object(reporting, "load_people", return_value=[sam, lee, no_region]):
            overview = reporting.member_progress(filters(month="2026-11"), NOW)
            location = reporting.member_progress(filters(view="locations", days=7), NOW)
        self.assertEqual(len(overview["levels"]), 201)
        self.assertEqual((overview["levels"][2], overview["levels"][200]), (1, 1))
        self.assertEqual(overview["summary"]["members"], 3)
        self.assertEqual(overview["booking_summary"], {"bookings": 4, "members": 2, "active_days": 3})
        november = overview["months"][-1]
        self.assertEqual(november["bookings"], 3)
        self.assertEqual(november["roo"], Decimal(".15"))
        self.assertEqual(november["tracks"]["community"]["roo"], Decimal(".15"))
        self.assertIsNone(november["badges"])
        self.assertEqual([row["bookings"] for row in overview["month_members"]], [1, 2])
        self.assertEqual(location["region"], "VIC")
        self.assertEqual(location["coverage"], dict(known_regions=2, not_provided=0, other_answers=1, total=3))
        self.assertEqual(location["booking_summary"], dict(bookings=1, members=1, active_days=1))
        self.assertEqual(location["summary"]["check_ins"], 0)

    def test_badge_category_mapping_and_multi_track_wallet(self):
        catalogue = badge_catalogue()
        counts = {row["id"]: row["badge_count"] for row in categories()}
        self.assertEqual(sum(counts.values()), len(catalogue))
        expected = {key: 0 for key in CATEGORY_DEFINITIONS}
        for definition in catalogue.values():
            expected[next(
                key for key, (_, tracks) in CATEGORY_DEFINITIONS.items() if definition["track"] in tracks
            )] += 1
        self.assertEqual(counts, expected)
        existing = [definition for key, definition in catalogue.items() if key in ORIGINAL_50]
        self.assertEqual(len(existing), 50)
        original = Counter(BADGE_TRACKS[definition["track"]] for definition in existing)
        self.assertEqual((original["data-engineering"], original["community"], original["design-product"]), (10, 9, 5))
        self.assertEqual(_manual_track({"action_ids": ["tech.test", "data.evaluate"]}), "data-engineering")
        self.assertEqual(_manual_track({"action_ids": ["event.plan", "community.cover"]}), "multiple-tracks")
        self.assertEqual(_manual_track({"action_ids": ["other"]}), "unassigned")

    def test_every_catalogue_track_is_a_report_category(self):
        for key, definition in badge_catalogue().items():
            with self.subTest(badge=key):
                self.assertIn(definition["track"], BADGE_TRACKS)

    def test_community_tracks_are_merged(self):
        tracks = {definition["track"] for definition in badge_catalogue().values()}
        self.assertFalse(tracks & {"Community and mentoring", "Community care"})
        self.assertEqual(CATEGORY_DEFINITIONS["community"], ("Community", ("Community",)))
        community = sorted(key for key, value in badge_catalogue().items() if value["track"] == "Community")
        self.assertEqual(community, sorted([
            "care.access", "care.support", "care.teach", "community.connect", "community.induct",
            "community.manage", "mentor.repeat", "mentor.session", "mentor.successor",
            # The new Community auto badges of 01 §10.2 loaded in B10.
            "community.answer", "community.regular", "cowork.first", "cowork.regular", "mentor.approved",
            "mentor.calendar", "mentor.many", "mentor.thanks",
            # The Community Confirm badge of 01 §10 loaded in B14.
            "community.welcome",
            "chat.channel", "chat.huddle",
        ]))

    def test_unmapped_track_falls_back_instead_of_failing_the_report(self):
        self.assertEqual(badge_category("Not a track"), "unassigned")
        self.assertEqual(badge_category("Community"), "community")

    def test_badge_holders_are_reported_separately_from_published_profiles(self):
        holder = person(1, "VIC")
        holder.badge_collection = [dict(id="event.crew", category="events", awarded_on=None)]
        published = person(2, "VIC", 25_000_000, 12_000_000)
        published.published = True
        published.badge_collection = []
        both = person(3, "VIC", 25_000_000, 12_000_000)
        both.published = True
        both.badge_collection = [dict(id="event.lead", category="events", awarded_on=None)]
        with patch.object(reporting, "load_people", return_value=[holder, published, both, person(4, None)]):
            summary = reporting.member_progress(filters(), NOW)
        self.assertEqual(summary["badge_holders"], 2)
        self.assertEqual(summary["profiles_published"], 2)
        self.assertEqual(summary["badges_published"], summary["profiles_published"])

    def test_current_level_coverage_and_filtered_member_totals_are_distinct(self):
        contributor = person(1, "VIC", 25_000_000, None)
        contributor.has_wallet_earnings = True
        contributor.activity = [Activity(TODAY, "roo", "reward", 3_250_000)]
        holder = person(2, "VIC")
        holder.badge_collection = [dict(id="event.crew", category="events", awarded_on=None)]
        holder.activity = [Activity(TODAY, "check_in", "event")]
        with patch.object(reporting, "load_people", return_value=[contributor, holder]):
            summary = reporting.member_progress(filters(), NOW)["summary"]
            location = reporting.member_progress(filters(view="locations"), NOW)["summary"]
            filtered = reporting.member_progress(filters(view="members", category="events", metric="attendance"), NOW)
            no_matches = reporting.member_progress(filters(view="members", q="unknown"), NOW)
        self.assertEqual((summary["members"], summary["wallet_earners"], summary["badge_only_members"]), (2, 1, 1))
        self.assertEqual((location["current_levels_known"], location["level_gain_coverage"], location["level_gains"]),
                         (1, 0, None))
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["summary"], dict(members=1, active=1, roo=0, check_ins=1, bookings=0))
        self.assertEqual(no_matches["summary"]["members"], 0)
        self.assertEqual(no_matches["summary"]["roo"], 0)

    def test_reference_type_alone_can_identify_several_wallet_activities(self):
        for reference, expected in (("MENTOR_SESSION", "community"), ("MLAI_ARCADE", "rewards"),
                                    ("MONTHLY_UPDATE_DRAFT", "programme-rewards"), ("POINTS_REQUEST", "unassigned")):
            with self.subTest(reference=reference):
                self.assertEqual(_wallet_track(dict(pk=7, reference_type=reference), {}, {}), expected)

    def test_a_badge_tier_counts_as_activity(self):
        member = person(1, "VIC")
        member.badge_collection = [dict(id="event.crew", category="events", awarded_on=None)]
        member.activity.append(Activity(TODAY, "badge_tier", "event.crew:5", track="events", label="Event crew · 5"))
        with patch.object(reporting, "load_people", return_value=[member]):
            rows = reporting.member_progress(filters(view="members"), NOW)
        self.assertEqual(rows["members"][0]["last_activity"], TODAY)
        self.assertEqual(rows["members"][0]["badges_earned"], 0)
        self.assertEqual(rows["summary"]["active"], 1)

    def test_leadership_uses_distinct_dated_badge_evidence_within_90_days(self):
        anchor = dict(id="event.series", awarded_on=date(2026, 9, 1))
        outcome = dict(id="event.handoff", awarded_on=TODAY)
        ready = person(1, "VIC")
        historical = person(2, "VIC")
        ready.badge_collection = [anchor, outcome]
        historical.badge_collection = [{**anchor, "awarded_on": None}, outcome]
        with patch.object(reporting, "load_people", return_value=[ready, historical]):
            report = reporting.member_progress(filters(view="leadership"), NOW)
        self.assertEqual([row["id"] for row in report["emerging"]], [ready.id])
        self.assertEqual(len(report["hard_earned"]), 2)
        self.assertEqual(report["undated_badges"], 1)

    def test_missing_rank_and_booking_only_activity_are_distinct(self):
        missing = person(1, "UNKNOWN")
        coworking_activities({1: missing}, [(1, TODAY)])
        with patch.object(reporting, "load_people", return_value=[missing]):
            location = reporting.member_progress(filters(view="locations", region="UNKNOWN"), NOW)
            members = reporting.member_progress(filters(view="members", level="pending", metric="bookings"), NOW)
        self.assertEqual(location["summary"]["active"], 0)
        self.assertIsNone(location["summary"]["level_gains"])
        self.assertEqual(members["members"][0]["bookings"], 1)
        self.assertIsNone(members["members"][0]["level"])

    def test_follow_up_distinguishes_previously_active_from_no_activity(self):
        quiet, never, active = [person(uid, "VIC") for uid in (1, 2, 3)]
        prior = TODAY - timedelta(days=30)
        quiet.activity.extend([Activity(prior, "badge", "grant"), Activity(TODAY, "booking", "desk")])
        active.activity.extend([Activity(prior, "badge", "prior"), Activity(TODAY, "check_in", "recent")])
        with patch.object(reporting, "load_people", return_value=[quiet, never, active]) as load:
            follow_up = reporting.member_progress(filters(view="members", engagement="went_quiet"), NOW)
            no_history = reporting.member_progress(filters(view="members", engagement="no_recent_history"), NOW)
        self.assertEqual([row["name"] for row in follow_up["members"]], [quiet.name])
        self.assertEqual(follow_up["members"][0]["previous_activity"], dict(day=prior, kind="badge"))
        self.assertEqual([row["name"] for row in no_history["members"]], [never.name])
        self.assertEqual(load.call_args.args[0], TODAY - timedelta(days=59))

    def test_route_and_request_filters(self):
        self.assertIs(resolve(URL).func.view_class, AdminMemberProgressView)
        self.assertEqual(filters(view="members", level="200")["level"], 200)
        for invalid in (dict(days=999), dict(months=24), dict(level=201), dict(view="member"), dict(region="AUS")):
            with self.subTest(invalid=invalid):
                self.assertFalse(MemberProgressParameters(data=invalid).is_valid())

    @override_settings(COMMUNITY_CHAT_MEMBER_PROGRESS_LOCATION_ACCOUNT_IDS={"8"})
    def test_location_filters_require_separate_permission_on_every_route(self):
        view = resolve(URL).func
        factory = APIRequestFactory()

        def get(params, account, role, verified=True):
            request = factory.get(URL, params)
            force_authenticate(request, user=User(pk=account, email="admin@example.test", is_active=True))
            with patch("community_chat.admin_access.has_verified_installation", return_value=verified), \
                 patch("community_chat.admin_access.is_mlai_admin_user", return_value=bool(role)), \
                 patch("community_chat.admin_access.mlai_admin_role", return_value=role), \
                 patch("community_chat.admin_access.CommitteePortfolioMembership.objects.filter") as committee:
                committee.return_value.exists.return_value = False
                return view(request)

        with patch("community_chat.admin_member_progress_views.member_progress", return_value={"example": True}) as report:
            self.assertEqual(get({}, 8, "committee").status_code, 403)
            self.assertEqual(get({}, 8, "admin", verified=False).status_code, 403)
            self.assertEqual(get(dict(view="locations"), 9, "superuser").status_code, 403)
            self.assertEqual(get(dict(view="members", region="VIC"), 9, "admin").status_code, 403)
            report.assert_not_called()
            response = get(dict(view="locations"), 8, "admin")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Cache-Control"], "no-store")
