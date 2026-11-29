"""Auto+ capture (B10a): member-set photo time, team joins, the details confirmer, the signed-in guess link.

Every capture is off unless ``COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED`` is on.
All names, addresses and ids are synthetic.
"""

from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from community_chat.serializers import profile_version_for_user
from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, make_user
from community_chat.tests.test_account_profiles import ORIGIN, credentials_for

ON = dict(COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED=True)
OFF = dict(COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED=False)


@override_settings(COMMUNITY_CHAT_ALLOWED_ORIGINS=[ORIGIN, "mlaichat://callback"])
class MemberSetPhotoTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="photo@example.test", first_name="Sam", last_name="Synthetic",
            avatar_url="https://media.example.test/from-slack.png",
        )
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {credentials_for(self.user).access_token}")

    def patch(self, **changes):
        self.user.refresh_from_db()
        return self.client.patch(reverse("community_chat_account"),
                                 {"profile_version": profile_version_for_user(self.user), **changes}, format="json")

    def test_off_records_nothing(self):
        with override_settings(**OFF):
            self.assertEqual(self.patch(avatar_url="https://media.example.test/mine.png").status_code, 200)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.avatar_set_by_member_at)

    def test_on_records_a_new_photo_and_clears_on_removal(self):
        with override_settings(**ON):
            self.assertEqual(self.patch(avatar_url="https://media.example.test/mine.png").status_code, 200)
            self.user.refresh_from_db()
            first = self.user.avatar_set_by_member_at
            self.assertIsNotNone(first)
            self.assertEqual(self.patch(about="Only the bio changes here, the photo stays.").status_code, 200)
            self.user.refresh_from_db()
            self.assertEqual(self.user.avatar_set_by_member_at, first)
            self.assertEqual(self.patch(avatar_url="https://media.example.test/mine.png").status_code, 200)
            self.user.refresh_from_db()
            self.assertEqual(self.user.avatar_set_by_member_at, first)   # same photo: unchanged
            self.assertEqual(self.patch(avatar_url=None).status_code, 200)
            self.user.refresh_from_db()
            self.assertIsNone(self.user.avatar_set_by_member_at)


class TeamJoinTests(TestCase):
    def test_off_records_no_join(self):
        from generic_hackathons.models import GenericHackathonTeamJoin

        member = make_user()
        with override_settings(**OFF):
            f.generic_team().members.add(member)
        self.assertFalse(GenericHackathonTeamJoin.objects.exists())

    def test_generic_joins_from_either_side_keep_the_first_time(self):
        from generic_hackathons.models import GenericHackathonTeamJoin

        member, other = make_user(), make_user()
        team, second = f.generic_team(), f.generic_team()
        with override_settings(**ON):
            team.members.add(member, other)
            first = GenericHackathonTeamJoin.objects.get(team=team, user=member).joined_at
            team.members.remove(member)
            team.members.add(member)
            member.generic_hackathon_teams.add(second)
        self.assertEqual(GenericHackathonTeamJoin.objects.get(team=team, user=member).joined_at, first)
        self.assertEqual(set(GenericHackathonTeamJoin.objects.values_list("team_id", "user_id")),
                         {(team.pk, member.pk), (team.pk, other.pk), (second.pk, member.pk)})

    def test_health_hack_joins_are_recorded(self):
        from hospital.models import TeamJoin

        member = make_user()
        team = f.hospital_team()
        with override_settings(**ON):
            team.members.add(member)
        self.assertEqual(list(TeamJoin.objects.values_list("team_id", "user_id")), [(team.pk, member.pk)])


class DetailsConfirmerTests(TestCase):
    def state(self, org):
        from content_factory.models import OrganizationContentConfig

        config = OrganizationContentConfig.objects.get(organization=org)
        return config.pillar_strategy["founder_first_profile"]

    def test_confirm_saves_the_confirmer_only_when_on(self):
        from content_factory import startup_onboarding

        member = make_user()
        org = f.company_for(member).organization
        with override_settings(**OFF):
            startup_onboarding.confirm(org, user=member)
        self.assertNotIn("confirmedBy", self.state(org))
        with override_settings(**ON):
            startup_onboarding.confirm(org, user=member)
        self.assertEqual(self.state(org)["confirmedBy"], member.pk)
        self.assertIn("confirmedAt", self.state(org))


@override_settings(HEALTH_HACK_ACTIVE_CASE_ID=1, HEALTH_HACK_OPEN_CASE_IDS=[1])
class SignedInGuessLinkTests(TestCase):
    url = "/api/v1/hackathons/hospital/sim-guess/link/"

    def setUp(self):
        self.member = make_user()
        self.client = APIClient()
        self.client.force_authenticate(self.member)
        self.client_id = uuid4()
        self.guess = f.sim_guess(None, BASE, client_id=self.client_id)

    def link(self, client_id=None, case_id=1):
        return self.client.post(self.url, {"case_id": case_id, "client_id": str(client_id or self.client_id)},
                                format="json")

    def test_off_is_not_found(self):
        with override_settings(**OFF):
            response = self.link()
        self.assertEqual(response.status_code, 404)
        self.guess.refresh_from_db()
        self.assertIsNone(self.guess.user_id)

    def test_links_the_request_account_once(self):
        with override_settings(**ON):
            response = self.link()
            self.assertEqual((response.status_code, response.data["already_linked"]), (200, False))
            again = self.link()
        self.assertEqual((again.status_code, again.data["already_linked"]), (200, True))
        self.guess.refresh_from_db()
        self.assertEqual(self.guess.user_id, self.member.pk)
        self.assertIsNotNone(self.guess.user_claimed_at)

    def test_never_moves_to_a_second_account(self):
        with override_settings(**ON):
            self.link()
            other = APIClient()
            other.force_authenticate(make_user())
            response = other.post(self.url, {"case_id": 1, "client_id": str(self.client_id)}, format="json")
        self.assertEqual((response.status_code, response.data["code"]), (409, "linked_elsewhere"))
        self.guess.refresh_from_db()
        self.assertEqual(self.guess.user_id, self.member.pk)

    def test_one_linked_guess_per_case_and_only_correct_open_guesses(self):
        second = uuid4()
        f.sim_guess(None, BASE, client_id=second)
        wrong = uuid4()
        f.sim_guess(None, BASE, client_id=wrong, correct=False)
        with override_settings(**ON):
            self.link()
            self.assertEqual(self.link(client_id=second).data["code"], "already_linked_case")
            self.assertEqual(self.link(client_id=wrong).status_code, 404)
            self.assertEqual(self.link(case_id=7).data["code"], "inactive_case")

    def test_signed_out_is_refused(self):
        with override_settings(**ON):
            response = APIClient().post(self.url, {"case_id": 1, "client_id": str(self.client_id)}, format="json")
        self.assertIn(response.status_code, (401, 403))
