"""Confirm-badge nominations from Roo (B14, plan 4.10) and the catalogue's Confirm rows.

DB-backed (SQLite lane). All names, Slack ids and addresses are synthetic.
"""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from community_chat.tests.test_badge_readers import COMMUNITY, grant
from community_chat.volunteer.access import VolunteerError
from community_chat.volunteer.badges.catalogue import badge_catalogue, definition
from community_chat.volunteer.badges.proposals import decide_proposal
from community_chat.volunteer.models import VolunteerSourceReceipt

URL = "/api/v1/community-chat/volunteer/internal/badge-nominations/"
KEY = "synthetic-roo-key-0123456789"
FLAGS = dict(
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY,
    COMMUNITY_CHAT_BADGES_NOMINATIONS_ENABLED=True,
    ROO_API_KEY=KEY,
    APPLE_IAP_SANDBOX_ACCOUNT_TOKENS=[],
)
CONFIRM = {"event.lead", "event.speak", "community.connect", "content.teach", "build.finalist",
           "community.welcome", "event.suggest", "studio.apply"}


class ConfirmCatalogueTests(TestCase):
    def test_eight_confirm_badges_with_no_rule_and_staff_allowed(self):
        found = {badge_id for badge_id, entry in badge_catalogue().items() if entry["mode"] == "confirm"}
        self.assertEqual(found, CONFIRM)
        for badge_id in CONFIRM:
            self.assertEqual((definition(badge_id)["rule"], definition(badge_id)["staff_ok"]), (None, True))
        self.assertEqual(len(badge_catalogue()), 106)


@override_settings(**FLAGS)
class NominationTests(TestCase):
    def setUp(self):
        cache.clear()  # shared community_chat_home throttle bucket
        self.addCleanup(cache.clear)
        from roo.models import PointsAdmin

        users = get_user_model().objects
        self.committee = users.create_user(email="nominator@example.test", first_name="Kim")
        PointsAdmin.objects.create(slack_user_id="UCOMMITTEE1", user=self.committee, role="committee")
        self.second = users.create_user(email="second@example.test", first_name="Lee", slack_id="USECOND1")
        PointsAdmin.objects.create(slack_user_id="USECOND1", user=self.second, role="committee")
        self.member = users.create_user(email="member@example.test", first_name="Sam", slack_id="UMEMBER1")
        self.outsider = users.create_user(email="outsider@example.test", slack_id="UOUTSIDE1")
        self.client = APIClient()
        self.client.credentials(HTTP_X_API_KEY=KEY)

    def nominate(self, nominator="UCOMMITTEE1", member="UMEMBER1", badge="community.welcome",
                 reason="Welcomed every new member at the meetup", key="synthetic-key-1"):
        return self.client.post(URL, {"nominator_slack_user_id": nominator, "member_slack_user_id": member,
                                      "badge_id": badge, "reason": reason, "idempotency_key": key}, format="json")

    def proposals(self):
        return VolunteerSourceReceipt.objects.filter(community=COMMUNITY, kind="badge_proposal")

    def test_a_committee_nomination_creates_one_proposal(self):
        response = self.nominate()
        self.assertEqual((response.status_code, response.data["outcome"]), (201, "proposed"))
        row = self.proposals().get()
        self.assertEqual((row.actor_id, row.status, row.metadata["nominated_by"]),
                         (self.member.pk, "proposed", self.committee.pk))
        self.assertEqual(row.metadata["nomination_note"], "Welcomed every new member at the meetup")
        self.assertNotIn("meetup", row.metadata["public_reason"])
        self.assertEqual(str(row.pk), response.data["proposal_id"])

    def test_a_redelivery_returns_the_same_proposal_and_a_new_nomination_exists(self):
        first = self.nominate()
        again = self.nominate()
        self.assertEqual((again.status_code, again.data), (200, {"outcome": "proposed",
                                                                 "proposal_id": first.data["proposal_id"]}))
        other = self.nominate(nominator="USECOND1", key="synthetic-key-2")
        self.assertEqual((other.status_code, other.data["outcome"]), (200, "exists"))
        self.assertEqual(self.proposals().count(), 1)

    def test_a_held_badge_exists(self):
        grant(self.member, "community.welcome")
        self.assertEqual(self.nominate().data["outcome"], "exists")
        self.assertFalse(self.proposals().exists())

    def test_refusals(self):
        cases = [
            (dict(nominator="UOUTSIDE1"), 403, "not_permitted"),
            (dict(nominator="UNOBODY1"), 404, "nominator_not_found"),
            (dict(member="UNOBODY2"), 404, "member_not_found"),
            (dict(member="UCOMMITTEE1"), 403, "self_nomination_forbidden"),
            (dict(badge="design.zebra"), 404, "unknown_badge"),
            (dict(badge="hello.intro"), 409, "not_confirm_badge"),
            (dict(badge="design.ux"), 409, "not_confirm_badge"),
            (dict(reason="  "), 400, "invalid_reason"),
            (dict(reason="x" * 501), 400, "invalid_reason"),
            (dict(key="short"), 400, "invalid_idempotency_key"),
        ]
        for changes, status, code in cases:
            with self.subTest(code=code, changes=changes):
                response = self.nominate(**changes)
                self.assertEqual((response.status_code, response.data.get("error")), (status, code))
        self.assertFalse(self.proposals().exists())

    def test_an_inactive_member_is_not_found_and_a_banned_one_ineligible(self):
        from core.models import AccountBan

        get_user_model().objects.filter(pk=self.member.pk).update(is_active=False)
        self.assertEqual(self.nominate().data["error"], "member_not_found")
        get_user_model().objects.filter(pk=self.member.pk).update(is_active=True)
        AccountBan.objects.create(user=self.member, email=self.member.email, reason="synthetic")
        response = self.nominate()
        self.assertEqual((response.status_code, response.data["error"]), (409, "ineligible"))

    def test_the_nominator_cannot_approve_their_own_nomination(self):
        proposal_id = self.nominate().data["proposal_id"]
        with self.assertRaises(VolunteerError) as refused:
            decide_proposal(proposal_id, self.committee, "approve")
        self.assertEqual(refused.exception.code, "self_decision")
        self.assertEqual(decide_proposal(proposal_id, self.second, "approve").outcome, "approved")

    def test_the_wrong_key_and_the_off_switch(self):
        self.assertEqual(APIClient().post(URL, {}, format="json").status_code, 403)
        wrong = APIClient()
        wrong.credentials(HTTP_X_API_KEY="not-the-key")
        self.assertEqual(wrong.post(URL, {}, format="json").status_code, 403)
        with override_settings(COMMUNITY_CHAT_BADGES_NOMINATIONS_ENABLED=False):
            response = self.nominate()
        self.assertEqual((response.status_code, response.data["error"]), (503, "badges_disabled"))
        self.assertFalse(self.proposals().exists())
