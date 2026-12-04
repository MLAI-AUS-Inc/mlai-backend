"""Live Zoom pitch slots: rooms, shuffled running order, publishing and team view."""
import datetime
import random
from collections import Counter

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from core.models import Hackathon
from .models import GenericHackathonPitchRoom, GenericHackathonTeam
from .models import GenericHackathonParticipant
from .pitches import build_schedule, team_location


User = get_user_model()
SLUG = "kindness"
BASE = f"/api/v1/hackathons/{SLUG}/app"
START = datetime.datetime(2026, 12, 5, 2, 0, tzinfo=datetime.timezone.utc)  # 1pm AEDT


class BuildScheduleTests(SimpleTestCase):
    def test_round_robin_across_parallel_rooms(self):
        schedule = build_schedule(list(range(7)), ["A", "B", "C"], START, 10, rng=random.Random(1))
        self.assertEqual(sorted(team for team, *_ in schedule), list(range(7)))
        self.assertEqual(Counter(room for _, room, *_ in schedule), {"A": 3, "B": 2, "C": 2})
        slots = {(room, order): at for _, room, at, order in schedule}
        self.assertEqual(slots[("A", 1)], START)
        self.assertEqual(slots[("B", 1)], START)
        self.assertEqual(slots[("C", 2)], START + datetime.timedelta(minutes=10))
        self.assertEqual(slots[("A", 3)], START + datetime.timedelta(minutes=20))

    def test_order_is_shuffled(self):
        orders = {
            tuple(team for team, *_ in build_schedule(list(range(10)), ["A"], START, 5, rng=random.Random(seed)))
            for seed in range(5)
        }
        self.assertGreater(len(orders), 1)

    def test_needs_a_room(self):
        with self.assertRaises(ValueError):
            build_schedule([1], [], START, 5)

    def test_team_location_is_where_most_members_are(self):
        self.assertEqual(team_location(["sydney", "sydney", "virtual"]), "sydney")
        self.assertEqual(team_location(["melbourne", None]), "melbourne")
        self.assertEqual(team_location(["sydney", "melbourne"]), "virtual")
        self.assertEqual(team_location([None, None]), "virtual")
        self.assertEqual(team_location([]), "virtual")

    def test_teams_only_go_to_rooms_for_their_location(self):
        teams = [("syd", i) for i in range(5)] + [("mel", i) for i in range(2)] + [("vir", i) for i in range(3)]
        rooms = [("S1", "sydney"), ("S2", "sydney"), ("M1", "melbourne"), ("V1", "virtual")]
        where = {"syd": "sydney", "mel": "melbourne", "vir": "virtual"}
        schedule = build_schedule(
            teams, rooms, START, 10, rng=random.Random(3),
            location_of_team=lambda team: where[team[0]], location_of_room=lambda room: room[1],
        )
        placed = {team: room[0] for team, room, *_ in schedule}
        self.assertTrue(all(placed[t] in ("S1", "S2") for t in teams if t[0] == "syd"))
        self.assertTrue(all(placed[t] == "M1" for t in teams if t[0] == "mel"))
        self.assertTrue(all(placed[t] == "V1" for t in teams if t[0] == "vir"))
        self.assertEqual(Counter(placed[t] for t in teams if t[0] == "syd"), {"S1": 3, "S2": 2})
        self.assertEqual(sorted(order for _, room, _, order in schedule if room[0] == "V1"), [1, 2, 3])
        self.assertEqual(
            max(at for _, room, at, _ in schedule if room[0] == "V1"), START + datetime.timedelta(minutes=20),
        )

    def test_location_without_a_room_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "no room for Melbourne teams"):
            build_schedule(
                ["t"], [("S1", "sydney")], START, 10,
                location_of_team=lambda team: "melbourne", location_of_room=lambda room: room[1],
            )


class KindnessPitchApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.hackathon = Hackathon.objects.create(
            name="Hacks of Kindness", slug=SLUG, description="", start_date="2026-12-04", end_date="2026-12-05",
        )
        self.staff = User.objects.create_user(email="staff@example.com", is_staff=True)
        self.alice = User.objects.create_user(email="alice@example.com")
        self.bob = User.objects.create_user(email="bob@example.com")
        self.loner = User.objects.create_user(email="loner@example.com")
        self.teams = []
        for index, user in enumerate([self.alice, self.bob, None, None, None]):
            team = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name=f"Team {index}")
            team.members.add(user or User.objects.create_user(email=f"member{index}@example.com"))
            self.teams.append(team)

    def as_staff(self):
        self.client.force_authenticate(self.staff)

    def save_rooms(self, rooms=None):
        self.as_staff()
        return self.client.put(
            f"{BASE}/staff/pitches/rooms/",
            {"rooms": rooms or [
                {"name": "Room 1", "url": "https://zoom.us/j/111", "location": "virtual"},
                {"name": "Room 2", "url": "https://zoom.us/j/222", "location": "virtual"},
            ]},
            format="json",
        )

    def shuffle(self, minutes=8, **extra):
        self.as_staff()
        return self.client.post(
            f"{BASE}/staff/pitches/schedule/",
            {"start_at": "2026-12-05T13:00:00+11:00", "minutes_per_team": minutes, **extra},
            format="json",
        )

    def publish(self, value=True):
        self.as_staff()
        return self.client.post(f"{BASE}/staff/pitches/publish/", {"published": value}, format="json")

    def my_pitch(self, user):
        self.client.force_authenticate(user)
        return self.client.get(f"{BASE}/team/pitch/")

    def test_shuffle_assigns_every_team_once_across_rooms(self):
        self.save_rooms()
        response = self.shuffle()
        self.assertEqual(response.status_code, 200)
        pitches = [team["pitch"] for team in response.data["teams"]]
        self.assertTrue(all(pitches))
        self.assertEqual(Counter(p["room_name"] for p in pitches), {"Room 1": 3, "Room 2": 2})
        times = sorted({p["pitch_at"] for p in pitches})
        self.assertEqual(times[0], START)
        self.assertEqual(times[-1], START + datetime.timedelta(minutes=16))
        self.assertEqual(response.data["minutes"], 8)

    def test_members_see_nothing_until_published_then_their_own_slot(self):
        self.save_rooms()
        self.shuffle()
        unpublished = self.my_pitch(self.alice)
        self.assertEqual(unpublished.data, {"published": False})
        self.assertEqual(unpublished["Cache-Control"], "private, no-store")
        self.assertEqual(self.publish().status_code, 200)
        team = GenericHackathonTeam.objects.get(pk=self.teams[0].pk)
        data = self.my_pitch(self.alice).data
        self.assertTrue(data["published"])
        self.assertEqual(data["room"], {"name": team.pitch_room.name, "url": team.pitch_room.url})
        self.assertEqual(data["pitch_at"], team.pitch_at)
        self.assertEqual(data["order"], team.pitch_order)
        self.assertEqual(data["room_size"], team.pitch_room.teams.count())
        self.assertEqual(data["minutes"], 8)

    def test_no_team_gets_404_and_never_a_link(self):
        self.save_rooms()
        self.shuffle()
        self.publish()
        response = self.my_pitch(self.loner)
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("zoom", str(response.data))

    def test_reshuffle_hides_the_schedule_again(self):
        self.save_rooms()
        self.shuffle()
        self.publish()
        self.assertTrue(self.my_pitch(self.alice).data["published"])
        self.shuffle()
        self.assertEqual(self.my_pitch(self.alice).data, {"published": False})

    def test_cannot_publish_an_empty_schedule(self):
        self.assertEqual(self.publish().status_code, 400)

    def test_shuffle_needs_rooms_and_valid_input(self):
        self.assertEqual(self.shuffle().status_code, 400)
        self.save_rooms()
        self.as_staff()
        for body in [
            {"start_at": "2026-12-05T13:00:00", "minutes_per_team": 5},
            {"start_at": "2026-12-05T13:00:00+11:00", "minutes_per_team": 0},
            {"start_at": "2026-12-05T13:00:00+11:00", "minutes_per_team": 61},
        ]:
            self.assertEqual(self.client.post(f"{BASE}/staff/pitches/schedule/", body, format="json").status_code, 400)

    def test_rooms_need_names_and_https_links(self):
        for rooms in [
            [{"name": "Room 1", "url": "http://zoom.us/j/1", "location": "virtual"}],
            [{"name": "", "url": "https://zoom.us/j/1", "location": "virtual"}],
            [{"name": "Room 1", "url": "javascript:alert(1)", "location": "virtual"}],
            [{"name": f"R{i}", "url": "https://zoom.us/j/1", "location": "virtual"} for i in range(21)],
            [{"name": "Room 1", "url": "https://zoom.us/j/1"}],
        ]:
            self.assertEqual(self.save_rooms(rooms).status_code, 400)
        self.as_staff()
        self.assertEqual(self.client.put(f"{BASE}/staff/pitches/rooms/", {"rooms": []}, format="json").status_code, 400)
        self.assertFalse(GenericHackathonPitchRoom.objects.exists())

    def test_removing_a_room_clears_its_teams(self):
        rooms = self.save_rooms().data["rooms"]
        self.shuffle()
        keep = rooms[0]
        response = self.save_rooms([{"id": keep["id"], "name": "Main room", "url": keep["url"], "location": "virtual"}])
        self.assertEqual([r["name"] for r in response.data["rooms"]], ["Main room"])
        rooms_now = Counter(t["pitch"]["room_name"] if t["pitch"] else None for t in response.data["teams"])
        self.assertEqual(rooms_now, {"Main room": 3, None: 2})

    def test_moving_one_team_renumbers_both_rooms(self):
        rooms = self.save_rooms().data["rooms"]
        self.shuffle()
        team = GenericHackathonTeam.objects.filter(pitch_room_id=rooms[0]["id"]).order_by("pitch_order").first()
        self.as_staff()
        response = self.client.patch(
            f"{BASE}/staff/pitches/teams/{team.pk}/",
            {"room_id": rooms[1]["id"], "pitch_at": "2026-12-05T12:55:00+11:00"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        team.refresh_from_db()
        self.assertEqual((team.pitch_room_id, team.pitch_order), (rooms[1]["id"], 1))
        for room_id in (rooms[0]["id"], rooms[1]["id"]):
            orders = list(
                GenericHackathonTeam.objects.filter(pitch_room_id=room_id).order_by("pitch_at").values_list("pitch_order", flat=True)
            )
            self.assertEqual(orders, list(range(1, len(orders) + 1)))

    def test_clearing_a_team_slot(self):
        self.save_rooms()
        self.shuffle()
        team = self.teams[0]
        self.as_staff()
        self.client.patch(f"{BASE}/staff/pitches/teams/{team.pk}/", {"room_id": None}, format="json")
        team.refresh_from_db()
        self.assertIsNone(team.pitch_room)
        self.publish()
        self.assertEqual(self.my_pitch(self.alice).data, {"published": False})

    def test_staff_only(self):
        self.client.force_authenticate(self.alice)
        for method, path, body in [
            ("get", "staff/pitches/", None),
            ("put", "staff/pitches/rooms/", {"rooms": [{"name": "R", "url": "https://zoom.us/j/1", "location": "virtual"}]}),
            ("post", "staff/pitches/schedule/", {"start_at": "2026-12-05T13:00:00+11:00", "minutes_per_team": 5}),
            ("post", "staff/pitches/publish/", {"published": True}),
            ("patch", f"staff/pitches/teams/{self.teams[0].pk}/", {"room_id": None}),
        ]:
            response = getattr(self.client, method)(f"{BASE}/{path}", body, format="json")
            self.assertEqual(response.status_code, 403, path)
        self.assertFalse(GenericHackathonPitchRoom.objects.exists())

    def test_signed_out_cannot_see_a_pitch(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f"{BASE}/team/pitch/").status_code, 401)

    def test_staff_teams_list_includes_pitch(self):
        self.save_rooms()
        self.shuffle()
        self.as_staff()
        rows = self.client.get(f"{BASE}/staff/teams/").data["teams"]
        self.assertTrue(all(row["pitch"]["room_name"].startswith("Room") for row in rows))

    def test_empty_teams_are_not_scheduled(self):
        empty = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name="Empty")
        self.save_rooms()
        response = self.shuffle()
        names = [team["team_name"] for team in response.data["teams"]]
        self.assertNotIn("Empty", names)
        empty.refresh_from_db()
        self.assertIsNone(empty.pitch_room)

    def test_shuffle_respects_room_locations(self):
        GenericHackathonParticipant.objects.create(hackathon=self.hackathon, user=self.alice, location="melbourne")
        GenericHackathonParticipant.objects.create(hackathon=self.hackathon, user=self.bob, location="sydney")
        self.save_rooms([
            {"name": "Melbourne room", "url": "https://zoom.us/j/1", "location": "melbourne"},
            {"name": "Sydney room", "url": "https://zoom.us/j/2", "location": "Sydney"},
            {"name": "Virtual room", "url": "https://zoom.us/j/3", "location": "virtual"},
        ])
        response = self.shuffle()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["location"] for r in response.data["rooms"]], ["melbourne", "sydney", "virtual"])
        rows = {team["team_name"]: team for team in response.data["teams"]}
        self.assertEqual(rows["Team 0"]["location"], "melbourne")
        self.assertEqual(rows["Team 0"]["pitch"]["room_name"], "Melbourne room")
        self.assertEqual(rows["Team 1"]["pitch"]["room_name"], "Sydney room")
        for name in ["Team 2", "Team 3", "Team 4"]:
            self.assertEqual(rows[name]["location"], "virtual")
            self.assertEqual(rows[name]["pitch"]["room_name"], "Virtual room")
        self.assertEqual(rows["Team 0"]["members"], [{"id": self.alice.id, "full_name": self.alice.full_name or self.alice.email, "leader": False}])

    def test_shuffle_refuses_when_a_location_has_no_room(self):
        GenericHackathonParticipant.objects.create(hackathon=self.hackathon, user=self.alice, location="melbourne")
        self.save_rooms([{"name": "Sydney room", "url": "https://zoom.us/j/2", "location": "sydney"}])
        self.publish_state = None
        response = self.shuffle()
        self.assertEqual(response.status_code, 400)
        self.assertIn("Melbourne and Virtual", response.data["error"])
        self.assertFalse(GenericHackathonTeam.objects.filter(pitch_room__isnull=False).exists())

    def test_shuffle_any_room_ignores_locations(self):
        GenericHackathonParticipant.objects.create(hackathon=self.hackathon, user=self.alice, location="melbourne")
        GenericHackathonParticipant.objects.create(hackathon=self.hackathon, user=self.bob, location="sydney")
        self.save_rooms([
            {"name": "Room A", "url": "https://zoom.us/j/1", "location": "virtual"},
            {"name": "Room B", "url": "https://zoom.us/j/2", "location": "virtual"},
        ])
        response = self.shuffle(any_room=True)
        self.assertEqual(response.status_code, 200)
        rooms = [team["pitch"]["room_name"] for team in response.data["teams"]]
        self.assertEqual(len(rooms), 5)
        self.assertEqual(sorted(set(rooms)), ["Room A", "Room B"])
        self.assertEqual(sorted(rooms.count(name) for name in ["Room A", "Room B"]), [2, 3])

    def test_shuffle_prefers_same_city_rooms_and_keeps_rooms_even(self):
        GenericHackathonParticipant.objects.create(hackathon=self.hackathon, user=self.alice, location="melbourne")
        GenericHackathonParticipant.objects.create(hackathon=self.hackathon, user=self.bob, location="melbourne")
        self.save_rooms([
            {"name": "Room A", "url": "https://zoom.us/j/1", "location": "sydney"},
            {"name": "Room B", "url": "https://zoom.us/j/2", "location": "melbourne"},
            {"name": "Room C", "url": "https://zoom.us/j/3", "location": "virtual"},
        ])
        response = self.shuffle(prefer_location=True)
        self.assertEqual(response.status_code, 200)
        rows = {team["team_name"]: team for team in response.data["teams"]}
        self.assertEqual(rows["Team 0"]["pitch"]["room_name"], "Room B")
        self.assertEqual(rows["Team 1"]["pitch"]["room_name"], "Room B")
        counts = sorted([team["pitch"]["room_name"] for team in response.data["teams"]].count(n) for n in ["Room A", "Room B", "Room C"])
        self.assertEqual(counts, [1, 2, 2])
        self.assertEqual(sum(1 for t in response.data["teams"] if t["pitch"]["room_name"] == "Room C"), 2)

    def test_room_location_must_be_known(self):
        response = self.save_rooms([{"name": "R", "url": "https://zoom.us/j/1", "location": "perth"}])
        self.assertEqual(response.status_code, 400)
