"""Signed Approve and Skip from the daily badge report, decided through Roo (B13, 02 §8.5 v2).

DB-backed (SQLite lane). All names, Slack ids, secrets and addresses are synthetic.
"""

import time
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from community_chat.tests.test_badge_digest_render import run
from community_chat.tests.test_badge_readers import COMMUNITY
from community_chat.volunteer.badges import actions
from community_chat.volunteer.badges.digest import render_blocks
from community_chat.volunteer.badges.proposals import nominate
from community_chat.volunteer.models import VolunteerSourceReceipt

KEY = "synthetic-roo-key-0123456789"
SECRET = "synthetic-badge-action-secret-0123456789"
FLAGS = dict(
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY,
    COMMUNITY_CHAT_BADGES_SLACK_DECISIONS_ENABLED=True,
    BADGE_ACTION_SIGNING_SECRET=SECRET,
    ROO_API_KEY=KEY,
    APPLE_IAP_SANDBOX_ACCOUNT_TOKENS=[],
    COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test",
)


def url(proposal_id):
    return f"/api/v1/community-chat/volunteer/internal/badge-proposals/{proposal_id}/decision/"


@override_settings(**FLAGS)
class TokenTests(TestCase):
    def test_round_trip_and_refusals(self):
        pid = str(uuid.uuid4())
        token = actions.issue_token(pid, "approve", "UAPPROVER1", now=1_000_000)
        action = actions.verify_token(token, now=1_000_001)
        self.assertEqual((action.proposal_id, action.decision, action.recipient_slack_id), (pid, "approve", "UAPPROVER1"))
        encoded, signature = token.split(".")
        for bad in ("", "x", f"{encoded}.", f"{encoded}.{signature[:-2]}AA", f"{encoded}x.{signature}",
                    "a" * 2001, f"{encoded}.{signature}.extra"):
            with self.assertRaises(actions.BadgeActionTokenError) as caught:
                actions.verify_token(bad, now=1_000_001)
            self.assertEqual(caught.exception.code, "invalid_token")
        with self.assertRaises(actions.BadgeActionTokenError) as caught:
            actions.verify_token(token, now=1_000_000 + actions.MAX_TTL_SECONDS)
        self.assertEqual(caught.exception.code, "expired_token")
        with self.assertRaises(actions.BadgeActionTokenError) as caught:
            actions.verify_token(token, now=1_000_000 - 31)
        self.assertEqual(caught.exception.code, "invalid_token")
        with (override_settings(BADGE_ACTION_SIGNING_SECRET="another-synthetic-secret-0123456789"),
              self.assertRaises(actions.BadgeActionTokenError)):
            actions.verify_token(token, now=1_000_001)

    def test_issuing_refuses_bad_inputs(self):
        for args in (("maybe", "UAPPROVER1"), ("approve", "approver"), ("approve", "")):
            with self.assertRaises(actions.BadgeActionTokenError):
                actions.issue_token(str(uuid.uuid4()), *args)
        with self.assertRaises(actions.BadgeActionTokenError):
            actions.issue_token(str(uuid.uuid4()), "approve", "UAPPROVER1", ttl_seconds=actions.MAX_TTL_SECONDS + 1)

    def test_off_without_the_switch_or_a_long_secret(self):
        self.assertTrue(actions.enabled())
        with override_settings(COMMUNITY_CHAT_BADGES_SLACK_DECISIONS_ENABLED=False):
            self.assertFalse(actions.enabled())
            self.assertIsNone(actions.signer_for("UAPPROVER1"))
        with override_settings(BADGE_ACTION_SIGNING_SECRET="short"):
            self.assertFalse(actions.enabled())
        self.assertIsNone(actions.signer_for("not-a-slack-id"))


@override_settings(**FLAGS)
class ReportButtonTests(TestCase):
    def waiting_run(self, pid):
        return run(waiting=dict(total=1, rows=[dict(proposal_id=pid, user_id=1, badge_id="community.welcome",
                                                    nominated_by="Committee")]))

    def test_buttons_are_signed_for_the_recipient(self):
        pid = str(uuid.uuid4())
        _, blocks = render_blocks(self.waiting_run(pid), {"source": "owner"}, sign=actions.signer_for("UAPPROVER1"))
        elements = [element for block in blocks if block["type"] == "actions" for element in block["elements"]]
        by_action = {element.get("action_id"): element for element in elements}
        self.assertEqual(set(by_action), {None, actions.APPROVE_ACTION, actions.SKIP_ACTION})
        approve = actions.verify_token(by_action[actions.APPROVE_ACTION]["value"])
        skip = actions.verify_token(by_action[actions.SKIP_ACTION]["value"])
        self.assertEqual((approve.proposal_id, approve.decision, approve.recipient_slack_id),
                         (pid, "approve", "UAPPROVER1"))
        self.assertEqual(skip.decision, "skip")

    def test_review_link_only_while_off(self):
        with override_settings(COMMUNITY_CHAT_BADGES_SLACK_DECISIONS_ENABLED=False):
            _, blocks = render_blocks(self.waiting_run(str(uuid.uuid4())), {"source": "owner"},
                                      sign=actions.signer_for("UAPPROVER1"))
        elements = [element for block in blocks if block["type"] == "actions" for element in block["elements"]]
        self.assertEqual([element["text"]["text"] for element in elements], ["Review"])

    def test_an_unsignable_row_keeps_its_review_link(self):
        _, blocks = render_blocks(self.waiting_run("not-a-uuid"), {"source": "owner"},
                                  sign=actions.signer_for("UAPPROVER1"))
        elements = [element for block in blocks if block["type"] == "actions" for element in block["elements"]]
        self.assertEqual([element["text"]["text"] for element in elements], ["Review"])


@override_settings(**FLAGS)
class DecisionRouteTests(TestCase):
    def setUp(self):
        cache.clear()  # shared community_chat_home throttle bucket
        self.addCleanup(cache.clear)
        from roo.models import PointsAdmin

        users = get_user_model().objects
        self.nominator = users.create_user(email="nominator@example.test", slack_id="UNOMINATE1")
        PointsAdmin.objects.create(slack_user_id="UNOMINATE1", user=self.nominator, role="committee")
        self.approver = users.create_user(email="approver@example.test", slack_id="UAPPROVER1")
        PointsAdmin.objects.create(slack_user_id="UAPPROVER1", user=self.approver, role="committee")
        self.member = users.create_user(email="member@example.test", slack_id="UMEMBER1")
        PointsAdmin.objects.create(slack_user_id="UMEMBER1", user=self.member, role="committee")
        self.outsider = users.create_user(email="outsider@example.test", slack_id="UOUTSIDE1")
        nominate(self.nominator, self.member, "community.welcome", note="Welcomed every new member",
                 idempotency_key="synthetic-key-1")
        self.proposal = VolunteerSourceReceipt.objects.get(community=COMMUNITY, kind="badge_proposal")
        self.pid = str(self.proposal.pk)
        self.client = APIClient()
        self.client.credentials(HTTP_X_API_KEY=KEY)

    def decide(self, decision="approve", clicker="UAPPROVER1", token=None, pid=None, signed_for=None,
               signed_decision=None):
        pid = pid or self.pid
        token = token if token is not None else actions.issue_token(
            self.pid, signed_decision or decision, signed_for or clicker)
        return self.client.post(url(pid), {"slack_user_id": clicker, "decision": decision, "token": token},
                                format="json")

    def grants(self):
        return VolunteerSourceReceipt.objects.filter(community=COMMUNITY, kind="badge_grant", actor=self.member)

    def test_approve_awards_once_and_a_repeat_changes_nothing(self):
        response = self.decide()
        self.assertEqual((response.status_code, response.data), (200, {"outcome": "awarded"}))
        self.assertEqual(self.grants().count(), 1)
        again = self.decide()
        self.assertEqual(again.status_code // 100, 2)
        self.assertEqual(self.grants().count(), 1)
        other = self.decide("skip")
        self.assertEqual((other.status_code, other.data["error"]), (409, "already_decided"))

    def test_skip(self):
        response = self.decide("skip")
        self.assertEqual((response.status_code, response.data), (200, {"outcome": "skipped"}))
        self.assertFalse(self.grants().exists())

    def test_refusals_award_nothing(self):
        from roo.models import PointsAdmin

        expired = actions.issue_token(self.pid, "approve", "UAPPROVER1", now=time.time() - actions.MAX_TTL_SECONDS - 5)
        cases = [
            (dict(token="forged.token"), 403, "invalid_token"),
            (dict(token=expired), 403, "expired_token"),
            (dict(clicker="UOUTSIDE1", signed_for="UAPPROVER1"), 403, "invalid_token"),
            (dict(decision="approve", signed_decision="skip"), 403, "invalid_token"),
            (dict(pid=str(uuid.uuid4())), 403, "invalid_token"),
            (dict(clicker="UNOBODY1"), 404, "account_not_found"),
            (dict(clicker="UOUTSIDE1"), 403, "not_permitted"),
            (dict(clicker="UNOMINATE1"), 403, "nominator_cannot_approve"),
            (dict(clicker="UMEMBER1"), 403, "self_approval_forbidden"),
        ]
        for kwargs, status, code in cases:
            with self.subTest(code=code, **kwargs):
                response = self.decide(**kwargs)
                self.assertEqual((response.status_code, response.data.get("error")), (status, code))
        PointsAdmin.objects.filter(slack_user_id="UAPPROVER1").delete()
        self.approver.slack_id = "UAPPROVER1"
        self.approver.save(update_fields=["slack_id"])
        response = self.decide()
        self.assertEqual((response.status_code, response.data.get("error")), (403, "not_permitted"))
        self.assertFalse(self.grants().exists())
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, "proposed")

    def test_a_missing_proposal(self):
        pid = str(uuid.uuid4())
        token = actions.issue_token(pid, "approve", "UAPPROVER1")
        response = self.client.post(url(pid), {"slack_user_id": "UAPPROVER1", "decision": "approve",
                                               "token": token}, format="json")
        self.assertEqual(response.status_code, 404)
        self.assertIn(response.data["error"], {"not_found", "proposal_not_found"})

    def test_off_or_without_the_roo_key(self):
        with override_settings(COMMUNITY_CHAT_BADGES_SLACK_DECISIONS_ENABLED=False):
            response = self.decide()
        self.assertEqual((response.status_code, response.data["error"]), (503, "badges_disabled"))
        anonymous = APIClient().post(url(self.pid), {"slack_user_id": "UAPPROVER1", "decision": "approve",
                                                     "token": actions.issue_token(self.pid, "approve", "UAPPROVER1")},
                                     format="json")
        self.assertIn(anonymous.status_code, (401, 403))
        self.assertFalse(self.grants().exists())
