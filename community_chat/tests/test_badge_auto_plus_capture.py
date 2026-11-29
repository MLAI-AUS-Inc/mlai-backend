"""Auto+ capture (B10a): member-set photo time, team joins, the details confirmer, the signed-in guess link.

Every capture is off unless ``COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED`` is on.
All names, addresses and ids are synthetic.
"""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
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


@override_settings(HEALTH_HACK_ACTIVE_CASE_ID=1, HEALTH_HACK_OPEN_CASE_IDS=[1],
                   HEALTH_HACK_API_KEY="test-game-worker", COMMUNITY_CHAT_ALLOWED_ORIGINS=[ORIGIN],
                   HEALTH_HACK_BADGE_ELIGIBLE_FROM="2020-01-01T00:00:00+00:00",
                   COMMUNITY_CHAT_BADGES_AUTO_PLUS_ENABLED=True)
class SignedInGuessLinkTests(TestCase):
    url = "/api/v1/hackathons/hospital/sim-guess/link/"
    ticket_url = "/api/v1/hackathons/hospital/sim-guess/link-ticket/"

    def setUp(self):
        from community_chat.account_cookies import ACCESS_COOKIE

        cache.clear()
        self.member = make_user()
        self.client = APIClient()
        self.client.cookies[ACCESS_COOKIE] = credentials_for(self.member, web=True).access_token
        self.client.credentials(HTTP_ORIGIN=ORIGIN, HTTP_X_MLAI_PUBLIC_KEY="a" * 64)
        self.game = APIClient()
        self.game.credentials(HTTP_X_API_KEY="test-game-worker")
        self.guess = self.winning_guess()

    def winning_guess(self, **kwargs):
        from hospital.models import SimParticipant

        participant = SimParticipant.objects.create()
        guess = f.sim_guess(None, BASE, client_id=participant.pk, **kwargs)
        guess.participant = participant
        guess.save(update_fields=["participant"])
        return guess

    def ticket(self, guess):
        return self.game.post(self.ticket_url, {"case_id": guess.case_id, "client_id": guess.client_id},
                              format="json")

    def link(self, proof):
        return self.client.post(self.url, {"ticket": proof}, format="json")

    def test_verified_game_participant_to_signed_in_chat_account(self):
        ticket = self.ticket(self.guess)
        self.assertEqual(ticket.status_code, 200)
        self.assertEqual(ticket["Cache-Control"], "no-store")
        proof = ticket.data["ticket"]
        self.assertEqual(self.link(proof).data, {"linked": True, "already_linked": False})
        self.guess.refresh_from_db()
        claimed = self.guess.user_claimed_at
        self.assertIsNotNone(claimed)
        self.assertEqual(self.guess.user_id, self.member.pk)
        self.assertEqual(self.link(proof).data, {"linked": True, "already_linked": True})
        self.guess.refresh_from_db()
        self.assertEqual(self.guess.user_claimed_at, claimed)
        self.assertEqual(self.guess.email, "")
        self.assertEqual(self.guess.outcome, "pending_claim")

    def test_daily_runner_awards_the_claim_to_the_same_member_once(self):
        from community_chat.volunteer.badges import daily, keys
        from community_chat.volunteer.badges.rules import REGISTRY
        from community_chat.volunteer.badges.rules.base import MELBOURNE
        from community_chat.volunteer.badges.state import state_for
        from community_chat.volunteer.models import VolunteerSourceReceipt

        proof = self.ticket(self.guess).data["ticket"]
        self.assertEqual(self.link(proof).status_code, 200)
        rule = REGISTRY["events.health_hack_diagnosis"]
        now = timezone.now().astimezone(MELBOURNE)
        morning = (now + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
        state = state_for(rule, now)
        state.live_from = now - timedelta(days=1)
        state.save(update_fields=["live_from"])
        with override_settings(COMMUNITY_CHAT_BADGES_DAILY_ENABLED=True, COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=True), \
                patch.object(daily, "ordered_rules", return_value=[rule]), \
                patch.object(daily, "delivery_enabled", return_value=False):
            self.assertEqual(daily.run_badge_daily(morning)["status"], "completed")
            self.assertEqual(daily.run_badge_daily(morning)["status"], "already_ran")
        receipt = VolunteerSourceReceipt.objects.get(source_key=keys.grant_key(self.member.pk, "hack.diagnosis"))
        self.assertEqual((receipt.actor_id, receipt.status), (self.member.pk, keys.AWARDED))

    def test_pre_rollout_incorrect_and_unbound_guesses_have_no_ticket(self):
        from hospital.models import SimDiagnosisGuess

        with override_settings(HEALTH_HACK_BADGE_ELIGIBLE_FROM=(timezone.now() - timedelta(days=1)).isoformat()):
            SimDiagnosisGuess.objects.filter(pk=self.guess.pk).update(created_at=timezone.now() - timedelta(days=2))
            self.assertEqual(self.ticket(self.guess).status_code, 404)
        self.assertEqual(self.ticket(self.winning_guess(correct=False)).status_code, 404)
        self.assertEqual(self.ticket(f.sim_guess(None, BASE)).status_code, 404)

    def test_disabled_closed_or_unconfigured_returns_no_claim(self):
        proof = self.ticket(self.guess).data["ticket"]
        with override_settings(**OFF):
            self.assertEqual(self.ticket(self.guess).status_code, 404)
            self.assertEqual(self.link(proof).status_code, 404)
        with override_settings(HEALTH_HACK_BADGE_ELIGIBLE_FROM=""):
            self.assertEqual(self.link(proof).status_code, 404)
        with override_settings(HEALTH_HACK_OPEN_CASE_IDS=[2], HEALTH_HACK_ACTIVE_CASE_ID=2):
            self.assertEqual(self.ticket(self.guess).status_code, 409)
            self.assertEqual(self.link(proof).status_code, 409)

    def test_worker_and_member_credentials_are_separate(self):
        payload = {"case_id": self.guess.case_id, "client_id": self.guess.client_id}
        self.assertEqual(self.client.post(self.ticket_url, payload, format="json").status_code, 403)
        self.assertEqual(self.client.post(self.url, payload, format="json").status_code, 400)
        self.assertIn(self.game.post(self.url, {"ticket": self.ticket(self.guess).data["ticket"]},
                                     format="json").status_code, (401, 403))

    def test_expired_ticket(self):
        import time

        proof = self.ticket(self.guess).data["ticket"]
        with patch("django.core.signing.time.time", return_value=time.time() + 901):
            self.assertEqual(self.link(proof).status_code, 400)
        self.guess.refresh_from_db()
        self.assertIsNone(self.guess.user_id)

    def test_one_claim_per_member_per_case_and_no_transfer(self):
        proof = self.ticket(self.guess).data["ticket"]
        second_proof = self.ticket(self.winning_guess()).data["ticket"]
        self.assertEqual(self.link(proof).status_code, 200)
        self.assertEqual(self.link(second_proof).data["code"], "already_linked_case")
        self.client.force_authenticate(make_user())
        self.assertEqual(self.link(proof).data["code"], "linked_elsewhere")
        self.assertEqual(self.ticket(self.guess).status_code, 404)
