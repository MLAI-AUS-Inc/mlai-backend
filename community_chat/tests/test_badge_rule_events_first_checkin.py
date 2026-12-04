"""Rule ``events.first_checkin`` (``hello.attend``)."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, badge_rows, live_engine, make_user
from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges.rules import REGISTRY


def attendance(user, at, event_id=None):
    from community_chat.volunteer.models import VolunteerAttendance

    row = VolunteerAttendance.objects.create(
        community=community_id(), user=user, event_id=event_id or f"evt-{user.pk}-{int(at.timestamp())}",
        checked_in_at=at, source_id=f"luma:{user.pk}:{at.isoformat()}",
    )
    VolunteerAttendance.objects.filter(pk=row.pk).update(updated_at=at)
    return row.pk


@override_settings(**SETTINGS, COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_FROM="2026-06-01")
class FirstCheckinRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["events.first_checkin"]
    query_budget = 12

    def create(self, user, at):
        return attendance(user, at)

    def test_only_the_first_check_in_counts(self):
        member = make_user()
        attendance(member, BASE)
        attendance(member, BASE + timedelta(days=7))
        self.assertEqual(len(self.scan()[0]), 1)
        self.assertEqual(self.scan(after=(BASE + timedelta(days=1), None))[0], [])

    def test_a_first_check_in_in_crm_history_blocks_a_second_first(self):
        from uuid import uuid4

        from django.utils import timezone

        from community_chat.models import CommunityChatDevice
        from crm.models import Contact, CrmEvent, EventRegistration

        member = make_user(email_verified_at=timezone.now())
        CommunityChatDevice.objects.create(user=member, public_key=uuid4().hex * 2, status="verified",
                                           verified_at=timezone.now() - timedelta(minutes=5))
        event = CrmEvent.objects.create(luma_event_id="evt-history", name="Synthetic past meetup")
        contact = Contact.objects.create(email=member.email, source="luma", user=member)
        EventRegistration.objects.create(event=event, contact=contact, luma_guest_id="gst-history",
                                         checked_in_at=BASE - timedelta(days=200))
        attendance(member, BASE)
        newcomer = make_user()
        attendance(newcomer, BASE + timedelta(minutes=1))
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [newcomer.pk])

    def test_removed_attendance_reverses_the_badge(self):
        from community_chat.volunteer.badges import daily
        from community_chat.volunteer.models import VolunteerAttendance

        member = make_user()
        pk = attendance(member, BASE)
        live_engine(self.rule)
        VolunteerAttendance.objects.filter(pk=pk).delete()
        tally = daily._Tally()
        daily.run_reversals(self.rule, now=BASE + timedelta(days=60), tally=tally)
        grant = badge_rows("hello.attend").get(actor_id=member.pk)
        self.assertEqual((grant.status, grant.metadata["revoked_reason"]), ("revoked", "attendance_removed"))
