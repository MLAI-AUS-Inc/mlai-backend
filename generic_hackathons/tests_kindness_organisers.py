"""Random join codes, participant locations, and organiser tools (deadline, all teams)."""
import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Hackathon
from .models import GenericHackathonAnnouncement, GenericHackathonJoinRequest, GenericHackathonParticipant, GenericHackathonTeam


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
        self.assertEqual(self.client.get(f"{BASE}/me/").data, {"location": None, "is_judge": False})
        self.assertEqual(self.client.put(f"{BASE}/me/", {"location": "Sydney"}, format="json").data, {"location": "sydney", "is_judge": False})
        self.assertEqual(self.client.put(f"{BASE}/me/", {"location": "virtual"}, format="json").data, {"location": "virtual", "is_judge": False})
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


class KindnessStaffTeamEditingTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.hackathon = Hackathon.objects.create(
            name="Hacks of Kindness", slug=SLUG, description="", start_date="2026-12-04", end_date="2026-12-05",
        )
        self.staff = User.objects.create_user(email="staff@example.com", is_staff=True)
        self.a1 = User.objects.create_user(email="a1@example.com")
        self.a2 = User.objects.create_user(email="a2@example.com")
        self.b1 = User.objects.create_user(email="b1@example.com")
        self.team_a = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name="Alpha", leader=self.a1)
        self.team_a.members.add(self.a1, self.a2)
        self.team_b = GenericHackathonTeam.objects.create(hackathon=self.hackathon, team_name="Beta", leader=self.b1)
        self.team_b.members.add(self.b1)
        self.client.force_authenticate(self.staff)

    def test_move_person_to_another_team_hands_on_leadership(self):
        response = self.client.post(
            f"{BASE}/staff/teams/{self.team_b.pk}/members/", {"email": "A1@example.com"}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["moved_from"], ["Alpha"])
        self.team_a.refresh_from_db()
        self.assertEqual(list(self.team_a.members.all()), [self.a2])
        self.assertEqual(self.team_a.leader, self.a2)
        self.assertTrue(self.team_b.members.filter(id=self.a1.id).exists())
        self.team_b.refresh_from_db()
        self.assertEqual(self.team_b.leader, self.b1)

    def test_adding_clears_pending_join_requests_and_needs_an_account(self):
        loner = User.objects.create_user(email="loner@example.com")
        GenericHackathonJoinRequest.objects.create(team=self.team_a, user=loner)
        self.client.post(f"{BASE}/staff/teams/{self.team_b.pk}/members/", {"email": "loner@example.com"}, format="json")
        self.assertFalse(GenericHackathonJoinRequest.objects.filter(user=loner).exists())
        response = self.client.post(
            f"{BASE}/staff/teams/{self.team_b.pk}/members/", {"email": "nobody@example.com"}, format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_team_size_limit_still_applies(self):
        for i in range(5):
            self.team_b.members.add(User.objects.create_user(email=f"b{i + 2}@example.com"))
        response = self.client.post(f"{BASE}/staff/teams/{self.team_b.pk}/members/", {"email": "a2@example.com"}, format="json")
        self.assertEqual(response.status_code, 409)

    def test_remove_member_and_leader_passes_on(self):
        response = self.client.delete(f"{BASE}/staff/teams/{self.team_a.pk}/members/{self.a1.pk}/")
        self.assertEqual(response.status_code, 200)
        self.team_a.refresh_from_db()
        self.assertEqual(self.team_a.leader, self.a2)
        self.assertEqual(self.client.delete(f"{BASE}/staff/teams/{self.team_a.pk}/members/{self.b1.pk}/").status_code, 404)

    def test_rename_and_change_leader(self):
        response = self.client.patch(
            f"{BASE}/staff/teams/{self.team_a.pk}/", {"team_name": "Alpha Prime", "leader_id": self.a2.pk}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.team_a.refresh_from_db()
        self.assertEqual((self.team_a.team_name, self.team_a.leader), ("Alpha Prime", self.a2))
        self.assertEqual(
            self.client.patch(f"{BASE}/staff/teams/{self.team_a.pk}/", {"team_name": "beta"}, format="json").status_code, 409,
        )
        self.assertEqual(
            self.client.patch(f"{BASE}/staff/teams/{self.team_a.pk}/", {"leader_id": self.b1.pk}, format="json").status_code, 400,
        )

    def test_create_empty_team_then_disband(self):
        response = self.client.post(f"{BASE}/staff/teams/new/", {"team_name": "Gamma"}, format="json")
        self.assertEqual(response.status_code, 201)
        gamma = GenericHackathonTeam.objects.get(pk=response.data["id"])
        self.assertRegex(response.data["code"], r"^[A-Z]{6}$")
        self.assertEqual(self.client.post(f"{BASE}/staff/teams/new/", {"team_name": "gamma"}, format="json").status_code, 409)
        names = [row["team_name"] for row in self.client.get(f"{BASE}/staff/teams/").data["teams"]]
        self.assertIn("Gamma", names)
        self.assertEqual(self.client.delete(f"{BASE}/staff/teams/{self.team_a.pk}/").status_code, 200)
        self.team_a.refresh_from_db()
        self.assertFalse(self.team_a.members.exists())
        self.assertIsNone(self.team_a.leader)
        self.assertTrue(GenericHackathonTeam.objects.filter(pk=gamma.pk).exists())

    def test_staff_can_set_someones_location(self):
        response = self.client.put(f"{BASE}/staff/participants/{self.a1.pk}/", {"location": "Melbourne"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(GenericHackathonParticipant.objects.get(user=self.a1).location, "melbourne")
        self.assertEqual(
            self.client.put(f"{BASE}/staff/participants/{self.a1.pk}/", {"location": "perth"}, format="json").status_code, 400,
        )

    def test_participants_cannot_edit_teams(self):
        self.client.force_authenticate(self.a2)
        for method, path, body in [
            ("post", "staff/teams/new/", {"team_name": "X"}),
            ("patch", f"staff/teams/{self.team_a.pk}/", {"team_name": "X"}),
            ("delete", f"staff/teams/{self.team_b.pk}/", None),
            ("post", f"staff/teams/{self.team_b.pk}/members/", {"email": "a2@example.com"}),
            ("delete", f"staff/teams/{self.team_a.pk}/members/{self.a1.pk}/", None),
            ("put", f"staff/participants/{self.a1.pk}/", {"location": "sydney"}),
        ]:
            response = getattr(self.client, method)(f"{BASE}/{path}", body, format="json")
            self.assertEqual(response.status_code, 403, path)
        self.assertEqual(self.team_b.members.count(), 1)


class KindnessAnnouncementTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.hackathon = Hackathon.objects.create(
            name="Hacks of Kindness", slug=SLUG, description="", start_date="2026-12-04", end_date="2026-12-05",
        )
        self.staff = User.objects.create_user(email="staff@example.com", is_staff=True, first_name="Sam", last_name="Organiser")
        self.person = User.objects.create_user(email="person@example.com")

    def test_staff_post_edit_and_delete_and_everyone_sees_it(self):
        self.client.force_authenticate(self.staff)
        response = self.client.post(
            f"{BASE}/staff/announcements/", {"title": "Lunch is here", "body": "Level 2 kitchen."}, format="json",
        )
        self.assertEqual(response.status_code, 201)
        pk = response.data["id"]
        self.assertEqual(GenericHackathonAnnouncement.objects.get(pk=pk).author, self.staff)

        self.client.force_authenticate(self.person)
        rows = self.client.get(f"{BASE}/announcements/").data
        self.assertEqual([(r["title"], r["body"]) for r in rows], [("Lunch is here", "Level 2 kitchen.")])

        self.client.force_authenticate(self.staff)
        self.client.patch(f"{BASE}/staff/announcements/{pk}/", {"title": "Lunch moved", "body": "Level 3."}, format="json")
        self.assertEqual(GenericHackathonAnnouncement.objects.get(pk=pk).title, "Lunch moved")
        self.assertEqual(self.client.delete(f"{BASE}/staff/announcements/{pk}/").status_code, 200)
        self.assertFalse(GenericHackathonAnnouncement.objects.filter(hackathon=self.hackathon).exists())

    def test_needs_title_and_message(self):
        self.client.force_authenticate(self.staff)
        for body in [{"title": "", "body": "x"}, {"title": "x", "body": "  "}]:
            self.assertEqual(self.client.post(f"{BASE}/staff/announcements/", body, format="json").status_code, 400)

    def test_participants_cannot_post_edit_or_delete(self):
        post = GenericHackathonAnnouncement.objects.create(hackathon=self.hackathon, title="T", body="B")
        self.client.force_authenticate(self.person)
        self.assertEqual(self.client.post(f"{BASE}/staff/announcements/", {"title": "x", "body": "y"}, format="json").status_code, 403)
        self.assertEqual(self.client.patch(f"{BASE}/staff/announcements/{post.pk}/", {"title": "x", "body": "y"}, format="json").status_code, 403)
        self.assertEqual(self.client.delete(f"{BASE}/staff/announcements/{post.pk}/").status_code, 403)
        self.assertTrue(GenericHackathonAnnouncement.objects.filter(pk=post.pk).exists())
