"""Approval-linked badges: grants and revokes in ``services.decision()`` and the manual-time pick."""

from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.models import CommunityChatDevice
from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges import keys
from community_chat.volunteer.badges.approval_links import APPROVAL_LINKS, badge_for
from community_chat.volunteer.badges.catalogue import definition
from community_chat.volunteer.models import (
    VolunteerAttendance,
    VolunteerOpportunity,
    VolunteerRecognition,
    VolunteerSourceReceipt,
)
from community_chat.volunteer.policy import MELBOURNE, microroo
from community_chat.volunteer.services import decision, request_recognition
from roo.manual_time_rules import CATALOGUE
from roo.models import PointsAdmin

SETTINGS = dict(
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_RECOGNITION_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_AWARDS_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_BONUSES_ENABLED=False,
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="approval-badge-tests",
    COMMUNITY_CHAT_VOLUNTEER_CHANNELS={"general": "general", "bugs": "bugs"},
    COMMUNITY_CHAT_VOLUNTEER_ACTIVE_FROM="2020-01-01T00:00:00Z",
    COMMUNITY_CHAT_BADGES_APPROVAL_GRANTS_ENABLED=True,
)


def grant_row(user, badge_id):
    return VolunteerSourceReceipt.objects.filter(
        community=community_id(), source_key=keys.grant_key(user.pk, badge_id), kind=keys.GRANT_KIND,
    ).first()


@override_settings(**SETTINGS)
class ApprovalLinkedGrantTests(TestCase):
    def setUp(self):
        cache.clear()  # shared community_chat_home throttle bucket
        self.addCleanup(cache.clear)
        self.member = self.user("member")
        self.reviewer = self.user("reviewer", admin=True)
        self.override = override_settings(COMMUNITY_CHAT_VOLUNTEER_REVIEWER_ID=self.reviewer.pk)
        self.override.enable()
        self.addCleanup(self.override.disable)
        VolunteerAttendance.objects.create(
            community=community_id(), user=self.member, event_id="prior", source_id="synthetic-check-in",
            checked_in_at=timezone.now() - timedelta(days=2),
        )

    def user(self, name, admin=False):
        user = get_user_model().objects.create_user(
            email=f"{name}@example.test", first_name=name, is_superuser=admin, email_verified_at=timezone.now(),
        )
        enrolled = timezone.now() - timedelta(minutes=2)
        device = CommunityChatDevice.objects.create(
            user=user, public_key=uuid4().hex * 2, status="verified", verified_at=enrolled,
        )
        CommunityChatDevice.objects.filter(pk=device.pk).update(created_at=enrolled)
        return user

    def opportunity(self, key, action_key="volunteer_event", kind="event"):
        now = timezone.now()
        return VolunteerOpportunity.objects.create(
            community=community_id(), event_id=key, kind=kind,
            action_key=action_key, title="Synthetic test work", purpose="Test scope",
            description="Synthetic work", guide=self.reviewer, reviewer=self.reviewer,
            source={"channel_id": "general", "thread_root_id": key, "source_id": key},
            starts_at=now - timedelta(hours=3), ends_at=now - timedelta(hours=2),
            reward_microroo=microroo("6" if action_key == "volunteer_event" else "12"),
            reward_max_microroo=microroo("18" if action_key == "volunteer_event" else "24"),
        )

    def request(self, action_key, key, **extra):
        payload = dict(action_key=action_key, note="I did the agreed work", idempotency_key=f"req-{key}",
                       source={"source_id": key}, **extra)
        return request_recognition(self.member, payload)[0]

    def event_request(self, key):
        return self.request("volunteer_event", key, opportunity_id=self.opportunity(key).pk)

    def approve(self, record, *, key="decision-1", amount=None, **extra):
        payload = dict(decision="approve", version=record.version, note="Thank you for the careful work.",
                       idempotency_key=key, **extra)
        if amount is not None:
            payload["reward_roo"] = amount
        return decision(record, self.reviewer, payload)

    def reverse(self, record, key="reverse-1"):
        record.refresh_from_db()
        return decision(record, self.reviewer, dict(decision="reverse", version=record.version,
                                                     note="Recorded in error", idempotency_key=key))[0]

    def test_map_matches_the_catalogue_approval_badges(self):
        approval = {entry_id for entry_id in APPROVAL_LINKS.values()}
        self.assertEqual(len(approval), 7)
        for badge_id in approval:
            self.assertEqual(definition(badge_id)["mode"], "approval", badge_id)
            self.assertTrue(definition(badge_id)["reversible"], badge_id)

    def test_approve_grants_once_and_a_replayed_key_grants_nothing_new(self):
        record = self.request("coworking_induction", "induct")
        record, outcome = self.approve(record)
        self.assertEqual(outcome, "approved")
        row = grant_row(self.member, "hello.induct")
        self.assertEqual(row.status, "awarded")
        self.assertEqual(row.recognition_id, record.pk)
        self.assertEqual(row.metadata["source"], "approval")
        self.assertEqual(row.metadata["evidence_ref"], f"volunteer.recognition:{record.pk}")
        self.assertEqual(row.metadata["awarded_on"], timezone.localtime(record.occurred_at, MELBOURNE).date().isoformat())
        self.assertEqual(row.metadata["public_reason"], definition("hello.induct")["criterion"])
        before = row.metadata
        stale = VolunteerRecognition.objects.get(pk=record.pk)
        stale.version -= 1
        _, again = self.approve(stale)
        self.assertEqual(again, "already_recognised")
        row.refresh_from_db()
        self.assertEqual(row.metadata, before)
        self.assertEqual(VolunteerSourceReceipt.objects.filter(origin=keys.ORIGIN, actor=self.member).count(), 1)

    @override_settings(COMMUNITY_CHAT_BADGES_APPROVAL_GRANTS_ENABLED=False)
    def test_flag_off_grants_nothing_but_a_reversal_still_revokes_the_linked_grant(self):
        # Spec section 3: the flag gates new grants only. A grant linked while
        # the flag was on (or by the backfill) follows its approval's reversal.
        record, _ = self.approve(self.request("coworking_induction", "off"))
        self.assertIsNone(grant_row(self.member, "hello.induct"))
        self.reverse(record)
        self.assertIsNone(grant_row(self.member, "hello.induct"))
        with override_settings(COMMUNITY_CHAT_BADGES_APPROVAL_GRANTS_ENABLED=True):
            record, _ = self.approve(self.event_request("on"), key="decision-2", amount="6")
        self.assertEqual(grant_row(self.member, "event.crew").status, "awarded")
        self.reverse(record, key="reverse-2")
        row = grant_row(self.member, "event.crew")
        self.assertEqual((row.status, row.metadata["revoked_reason"]), ("revoked", "recognition_reversed"))

    def test_reverse_revokes_only_the_linked_grant(self):
        record, _ = self.approve(self.request("coworking_induction", "induct"))
        VolunteerSourceReceipt.objects.create(
            community=community_id(), source_key=keys.grant_key(self.member.pk, "event.crew"),
            origin=keys.ORIGIN, kind=keys.GRANT_KIND, actor=self.member, status="awarded",
            occurred_at=timezone.now(), metadata={"badge_id": "event.crew", "public_reason": "Imported by review"},
        )
        event, _ = self.approve(self.event_request("evt-a"), key="decision-2", amount="6")
        imported = grant_row(self.member, "event.crew")
        self.assertIsNone(imported.recognition_id)
        self.reverse(event)
        imported.refresh_from_db()
        self.assertEqual(imported.status, "awarded")
        self.assertNotIn("history", imported.metadata)
        self.reverse(record, key="reverse-2")
        row = grant_row(self.member, "hello.induct")
        self.assertEqual((row.status, row.metadata["revoked_reason"]), ("revoked", "recognition_reversed"))

    def test_reversal_moves_the_grant_to_other_approved_work_then_reactivates(self):
        first, _ = self.approve(self.event_request("evt-1"), key="d-1", amount="6")
        second, _ = self.approve(self.event_request("evt-2"), key="d-2", amount="6")
        row = grant_row(self.member, "event.crew")
        self.assertEqual(row.recognition_id, first.pk)
        self.reverse(first, key="r-1")
        row.refresh_from_db()
        self.assertEqual((row.status, row.recognition_id), ("awarded", second.pk))
        self.reverse(second, key="r-2")
        row.refresh_from_db()
        self.assertEqual(row.status, "revoked")
        third, _ = self.approve(self.event_request("evt-3"), key="d-3", amount="6")
        row.refresh_from_db()
        self.assertEqual((row.status, row.recognition_id), ("awarded", third.pk))
        self.assertEqual(row.metadata["recognition_id"], str(third.pk))
        self.assertEqual([entry["action"] for entry in row.metadata["history"]],
                         ["relinked_on_reversal", "revoked", "reactivated", "relinked"])

    def test_automatic_approvals_grant_nothing(self):
        record = self.request("coworking_induction", "auto")
        decision(record, None, dict(decision="approve", version=record.version, note="Recorded automatically",
                                    idempotency_key="auto-1"), automatic=True)
        record.refresh_from_db()
        self.assertEqual(record.status, "approved")
        self.assertIsNone(badge_for(record))
        self.assertFalse(VolunteerSourceReceipt.objects.filter(origin=keys.ORIGIN).exists())

    def fix_request(self, key):
        return self.request("fix_bug", key, opportunity_id=self.opportunity(key, "fix_bug", "project").pk)

    def test_fix_bug_needs_the_website_fix_merged_tick(self):
        record, _ = self.approve(self.fix_request("fix-1"), amount="12")
        self.assertIsNone(grant_row(self.member, "build.bug"))
        self.assertIs(record.review_history[-1]["website_fix_merged"], False)
        ticked, _ = self.approve(self.fix_request("fix-2"), key="decision-2", amount="12", website_fix_merged=True)
        self.assertIs(ticked.review_history[-1]["website_fix_merged"], True)
        self.assertEqual(grant_row(self.member, "build.bug").recognition_id, ticked.pk)
        # Reversing the ticked fix does not hand the badge to the unticked one.
        self.reverse(ticked)
        self.assertEqual(grant_row(self.member, "build.bug").status, "revoked")

    def test_review_endpoint_accepts_the_tick_for_fix_bug_only(self):
        record = self.fix_request("fix-api")
        client = APIClient()
        client.force_authenticate(self.reviewer)
        url = f"/api/v1/community-chat/volunteer/manage/contributions/{record.pk}/decision/"
        response = client.post(url, dict(decision="approve", version=record.version, reward_roo="12",
                                         note="Merged and deployed, thanks.", idempotency_key="api-1",
                                         website_fix_merged=True), format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(grant_row(self.member, "build.bug").status, "awarded")
        other = self.request("coworking_induction", "api-induct")
        response = client.post(f"/api/v1/community-chat/volunteer/manage/contributions/{other.pk}/decision/",
                               dict(decision="approve", version=other.version, note="Welcome to the space.",
                                    idempotency_key="api-2", website_fix_merged=True), format="json")
        self.assertEqual(response.status_code, 200, response.data)
        other.refresh_from_db()
        self.assertNotIn("website_fix_merged", other.review_history[-1])
        self.assertEqual(grant_row(self.member, "hello.induct").status, "awarded")

    def test_direct_recognition_carries_the_tick_and_replays_once(self):
        client = APIClient()
        client.force_authenticate(self.reviewer)
        url = "/api/v1/community-chat/volunteer/manage/recognitions/"
        opportunity = self.opportunity("direct-fix", "fix_bug", "project")
        body = dict(action_key="fix_bug", member_id=self.member.pk, opportunity_id=str(opportunity.pk),
                    reward_roo="12", note="Fixed the website.", feedback="Verified the merged fix.",
                    source={"source_id": "direct-fix"},
                    idempotency_key="direct-fix", website_fix_merged=True)
        response = client.post(url, body, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        again = client.post(url, body, format="json")
        self.assertEqual(again.status_code, 200, again.data)
        grant = grant_row(self.member, "build.bug")
        self.assertEqual(grant.status, "awarded")
        self.assertIs(grant.recognition.review_history[-1]["website_fix_merged"], True)
        self.assertEqual(VolunteerSourceReceipt.objects.filter(
            community=community_id(), actor=self.member, kind=keys.GRANT_KIND, status=keys.AWARDED,
        ).count(), 1)

    def test_ineligible_member_keeps_the_approval_without_a_badge(self):
        record = self.request("coworking_induction", "banned")
        from core.models import AccountBan

        AccountBan.objects.create(user=self.member, reason="synthetic")
        record, outcome = self.approve(record)
        self.assertEqual(outcome, "approved")
        self.assertIsNone(grant_row(self.member, "hello.induct"))


@override_settings(
    ROO_MANUAL_TIME_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="approval-badge-tests",
    COMMUNITY_CHAT_BADGES_APPROVAL_GRANTS_ENABLED=True,
)
class ManualTimeBadgePickTests(TestCase):
    chat = "/api/v1/community-chat/volunteer/manual-time/"

    def setUp(self):
        cache.clear()  # shared community_chat_home throttle bucket
        self.addCleanup(cache.clear)
        User = get_user_model()
        self.member = User.objects.create_user(email="volunteer@example.test", slack_id="UMEMBER")
        self.admin = User.objects.create_user(email="reviewer@example.test", slack_id="UADMIN")
        PointsAdmin.objects.create(user=self.admin, slack_user_id="UADMIN", role="admin", weekly_allowance=25)
        self.client = APIClient()

    def submit(self, user=None):
        self.client.force_authenticate(user or self.member)
        response = self.client.post(self.chat, {
            "submission_key": str(uuid4()), "catalog_version": CATALOGUE["version"],
            "action_ids": ["event.door", "event.pack"], "volunteer_minutes": 45, "note": "private fixture note",
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["id"]

    def approve(self, request_id, actor=None, **data):
        self.client.force_authenticate(actor or self.admin)
        return self.client.post(f"{self.chat}{request_id}/", data, format="json")

    def test_picked_candidate_is_granted_on_approval(self):
        request_id = self.submit()
        response = self.approve(request_id, badge_id="event.crew")
        self.assertEqual(response.status_code, 200, response.data)
        row = grant_row(self.member, "event.crew")
        self.assertEqual(row.metadata["source"], "approval")
        self.assertEqual(row.metadata["evidence_ref"], f"roo.pointsrequest:{request_id}")
        self.assertEqual(row.metadata["approved_by"], self.admin.pk)
        self.assertIsNone(row.recognition_id)

    def test_no_pick_grants_nothing(self):
        self.assertEqual(self.approve(self.submit()).status_code, 200)
        self.assertIsNone(grant_row(self.member, "event.crew"))

    def test_badge_outside_the_candidates_is_refused_and_nothing_is_approved(self):
        request_id = self.submit()
        response = self.approve(request_id, badge_id="build.bug")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.approve(request_id).data["status"], "approved")
        self.assertFalse(VolunteerSourceReceipt.objects.filter(origin=keys.ORIGIN).exists())

    def test_approver_cannot_pick_a_badge_for_themselves(self):
        request_id = self.submit(self.admin)
        self.assertEqual(self.approve(request_id, badge_id="event.crew").status_code, 403)
        self.assertIsNone(grant_row(self.admin, "event.crew"))

    @override_settings(COMMUNITY_CHAT_BADGES_APPROVAL_GRANTS_ENABLED=False)
    def test_flag_off_refuses_a_stale_pick_but_accepts_ordinary_approval(self):
        request_id = self.submit()
        self.assertEqual(self.approve(request_id, badge_id="event.crew").status_code, 409)
        self.assertEqual(self.approve(request_id).data["status"], "approved")
        self.assertIsNone(grant_row(self.member, "event.crew"))
