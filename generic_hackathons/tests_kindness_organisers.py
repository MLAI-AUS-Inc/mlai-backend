"""Random join codes, participant locations, and organiser tools (deadline, all teams)."""
import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Hackathon
from .models import GenericHackathonJoinRequest, GenericHackathonParticipant, GenericHackathonTeam


User = get_user_model()
SLUG = "kindness"
BASE = f"/api/v1/hackathons/{SLUG}/app"


class KindnessOrganiserTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.hackathon = Hackathon.objects.create(
            name="Hacks of Kindness",
            slug=SLUG,
            description="",
            start_date="2026-12-04",
            end_date="2026-12-05",
        )
        self.leader = User.objects.create_user(email="leader@example.com")
        self.member = User.objects.create_user(email="member@example.com")
        self.outsider = User.objects.create_user(email="outsider@example.com")
        self.staff = User.objects.create_user(email="staff@example.com", is_staff=True)
        self.team = GenericHackathonTeam.objects.create(
            hackathon=self.hackathon, team_name="Kind Coders", leader=self.leader,
        )
        self.team.members.add(self.leader, self.member)

    # Join codes

    def test_new_teams_get_random_letter_codes(self):
        codes = {
            GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name=f"T{i}").join_code
            for i in range(20)
        }
        self.assertEqual(len(codes), 20)
        for code in codes:
            self.assertRegex(code, r"^[ABCDEFGHJKMNPQRSTUVWXYZ]{6}$")
        self.assertRegex(self.team.code, r"^[A-Z]{6}$")

    def test_join_with_code_ignores_case_and_spaces(self):
        self.client.force_authenticate(self.outsider)
        typed = f" {self.team.join_code[:3].lower()} {self.team.join_code[3:].lower()} "
        response = self.client.post(f"{BASE}/teams/join/", {"code": typed}, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertTrue(GenericHackathonJoinRequest.objects.filter(team=self.team, user=self.outsider).exists())

    def test_old_sequential_code_no_longer_finds_a_team(self):
        self.client.force_authenticate(self.outsider)
        response = self.client.post(f"{BASE}/teams/join/", {"code": f"TEAM{self.team.team_id}"}, format="json")
        self.assertEqual(response.status_code, 404)

    def test_team_list_hides_codes_from_non_members(self):
        self.client.force_authenticate(self.outsider)
        rows = self.client.get(f"{BASE}/teams/").data
        self.assertEqual([row["code"] for row in rows], [None])
        self.client.force_authenticate(self.member)
        self.assertEqual(self.client.get(f"{BASE}/teams/").data[0]["code"], self.team.join_code)

    # Participant location

    def test_location_starts_empty_and_can_be_set_and_changed(self):
        self.client.force_authenticate(self.member)
        self.assertEqual(self.client.get(f"{BASE}/me/").data, {"location": None})
        self.assertEqual(self.client.put(f"{BASE}/me/", {"location": "Sydney"}, format="json").data, {"location": "sydney"})
        self.assertEqual(self.client.put(f"{BASE}/me/", {"location": "virtual"}, format="json").data, {"location": "virtual"})
        self.assertEqual(GenericHackathonParticipant.objects.get(user=self.member).location, "virtual")

    def test_location_must_be_one_of_the_three(self):
        self.client.force_authenticate(self.member)
        for bad in ["", "perth", None]:
            response = self.client.put(f"{BASE}/me/", {"location": bad}, format="json")
            self.assertEqual(response.status_code, 400)
        self.assertFalse(GenericHackathonParticipant.objects.exists())

    def test_location_needs_sign_in(self):
        self.assertEqual(self.client.get(f"{BASE}/me/").status_code, 401)

    # Deadline

    def test_staff_can_move_and_clear_the_deadline(self):
        self.client.force_authenticate(self.staff)
        response = self.client.patch(f"{BASE}/", {"submission_deadline": "2026-12-05T15:30:00+11:00"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.hackathon.refresh_from_db()
        self.assertEqual(
            self.hackathon.submission_deadline,
            datetime.datetime(2026, 12, 5, 4, 30, tzinfo=datetime.timezone.utc),
        )
        response = self.client.patch(f"{BASE}/", {"submission_deadline": None}, format="json")
        self.assertEqual(response.status_code, 200)
        self.hackathon.refresh_from_db()
        self.assertIsNone(self.hackathon.submission_deadline)

    def test_deadline_needs_a_timezone(self):
        self.client.force_authenticate(self.staff)
        for bad in ["2026-12-05T15:30:00", "tomorrow"]:
            response = self.client.patch(f"{BASE}/", {"submission_deadline": bad}, format="json")
            self.assertEqual(response.status_code, 400)

    def test_participants_cannot_move_the_deadline(self):
        self.client.force_authenticate(self.leader)
        response = self.client.patch(f"{BASE}/", {"submission_deadline": "2027-01-01T00:00:00Z"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.hackathon.refresh_from_db()
        self.assertIsNone(self.hackathon.submission_deadline)

    # All teams

    def test_staff_see_every_team_with_members_and_locations(self):
        GenericHackathonParticipant.objects.create(hackathon=self.hackathon, user=self.leader, location="melbourne")
        GenericHackathonParticipant.objects.create(hackathon=self.hackathon, user=self.outsider, location="virtual")
        GenericHackathonJoinRequest.objects.create(team=self.team, user=self.outsider)
        self.client.force_authenticate(self.staff)
        response = self.client.get(f"{BASE}/staff/teams/")
        self.assertEqual(response.status_code, 200)
        [team] = response.data["teams"]
        self.assertEqual(team["code"], self.team.join_code)
        self.assertEqual(team["pending_requests"], 1)
        self.assertEqual(
            [(m["email"], m["role"], m["location"]) for m in team["members"]],
            [("leader@example.com", "leader", "melbourne"), ("member@example.com", "member", None)],
        )
        self.assertEqual(
            response.data["participants"],
            {"with_location": 2, "by_location": {"melbourne": 1, "sydney": 0, "virtual": 1}, "without_team": 1},
        )

    def test_participants_cannot_see_all_teams(self):
        self.client.force_authenticate(self.leader)
        self.assertEqual(self.client.get(f"{BASE}/staff/teams/").status_code, 403)
