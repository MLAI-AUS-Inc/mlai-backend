from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat.models import CommunityChatDevice
from community_chat.volunteer import ladder
from community_chat.volunteer.badges import keys
from community_chat.volunteer.models import (
    VolunteerAttendance, VolunteerMemberState, VolunteerOpeningEntry, VolunteerRecognition,
    VolunteerSourceReceipt,
)
from community_chat.volunteer.profile_milestones import profile_milestones
from community_chat.volunteer.views import ProfileMilestonesView
from core.models import UserEmailAlias
from crm.models import Contact, CrmEvent, EventRegistration
from roo.models import Ledger

NOW = datetime(2026, 12, 3, 14, 30, tzinfo=tz.utc)
COMMUNITY = "fixture.community"


@override_settings(
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY,
    COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_FROM="",
    COMMUNITY_CHAT_BADGES_MEMBER_API_ENABLED=True,
    COMMUNITY_CHAT_BADGE_REVEAL_ENABLED=True,
    COMMUNITY_CHAT_BADGE_REVEAL_FROM="2026-11-28T00:00:00+00:00",
)
class ProfileMilestonesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(email="member@example.test", email_verified_at=NOW)
        cls.other = get_user_model().objects.create_user(email="other@example.test", email_verified_at=NOW)
        cls.state = VolunteerMemberState.objects.create(community=COMMUNITY, user=cls.user, historical_microroo=0)

    def ledger(self, *, days=0, kind="EARN", amount=3, owner=None, **kwargs):
        row = Ledger.objects.create(user=owner or self.user, kind=kind, delta=amount, **kwargs)
        Ledger.objects.filter(pk=row.pk).update(created_at=NOW - timedelta(days=days))
        row.refresh_from_db()
        return row

    def receipt(self, source_key, *, at=NOW, **kwargs):
        return VolunteerSourceReceipt.objects.create(
            community=kwargs.pop("community", COMMUNITY), source_key=source_key,
            actor=kwargs.pop("actor", self.user), occurred_at=at, **kwargs,
        )

    def read(self, filter_="all"):
        with patch("community_chat.volunteer.profile_milestones.timezone.now", return_value=NOW):
            return profile_milestones(self.user, filter_)

    def test_store_top_ups_and_reversals_appear_once_outside_earnings_and_spending(self):
        for provider in ("APPLE_IAP", "PLAY_IAP"):
            for delta in (5_000_000, -5_000_000):
                self.ledger(kind="ADJUST", amount=0, reference_type=provider, digital_delta_microroo=delta)
        self.assertEqual(
            [(row["title"], row["amount"]) for row in self.read()["items"]],
            [("Roo Points top-up reversed", "-5"), ("Bought Roo points", "5")] * 2,
        )
        self.assertEqual(self.read("earned")["items"], [])
        self.assertEqual(self.read("spent")["items"], [])

    def test_filtered_window_reads_older_spend_and_uses_stable_ties(self):
        old_spend = self.ledger(days=20, kind=None, amount=-50, reference_type="EVENT_DISCOUNT")
        self.ledger(days=19, kind="SPEND", amount=-20, owner=self.other)
        credits = [self.ledger() for _ in range(12)]
        with CaptureQueriesContext(connection) as queries:
            default = self.read()
        self.assertEqual(default["unavailable_sources"], [])
        self.assertEqual([row["id"] for row in default["items"]],
                         [f"ledger:{entry.pk}" for entry in reversed(credits[-10:])])
        self.assertTrue(any('FROM "roo_ledger"' in q["sql"] and "LIMIT 10" in q["sql"] for q in queries))
        self.assertFalse(any('FROM "roo_ledger"' in q["sql"] and "LIMIT" not in q["sql"] for q in queries))
        spends = self.read("spent")["items"]
        self.assertEqual([(row["id"], row["amount"]) for row in spends], [(f"ledger:{old_spend.pk}", "-50")])

    def test_unreconciled_rank_does_not_hide_or_relabel_real_wallet_earnings(self):
        VolunteerMemberState.objects.filter(pk=self.state.pk).update(historical_microroo=None)
        self.ledger(reference_type="FIRST_CHANNEL_POST")
        row, = self.read("earned")["items"]
        self.assertEqual(row["unit"], "roo")
        self.assertEqual(row["amount"], "3")

    def test_refund_original_spend_does_not_expose_another_account(self):
        owned = self.ledger(days=2, kind="SPEND", amount=-50, reference_type="ROO_WARDROBE")
        foreign = self.ledger(days=2, kind="SPEND", amount=-10, owner=self.other)
        refund = self.ledger(days=1, kind="REFUND", amount=50, refund_of=owned)
        unlinked = self.ledger(days=1, kind="REFUND", amount=10, refund_of=foreign)
        self.ledger(kind="EARN", amount=17, source="purchased_topup")
        self.ledger(kind="ADJUST", amount=20)
        self.assertEqual(self.read("earned")["items"], [])
        rows = {row["id"]: row for row in self.read()["items"]}
        self.assertEqual(rows[f"ledger:{refund.pk}"]["destination"], {
            "type": "wallet_spend", "title": "Picked a Roo outfit", "amount": "-50",
            "occurred_at": owned.created_at.isoformat(), "occurred_on": "2026-12-02",
        })
        self.assertNotIn("destination", rows[f"ledger:{unlinked.pk}"])
        self.assertEqual(rows[f"ledger:{refund.pk}"]["categories"], ["refund"])
        self.assertEqual(rows[f"ledger:{refund.pk}"]["unit"], "roo")

    def test_mixed_sources_group_verified_attendance_and_credited_recognition(self):
        event = CrmEvent.objects.create(luma_event_id="evt-1", name="Community Coffee")
        contact = Contact.objects.create(email=self.user.email, source=Contact.Source.CHAT_ACCOUNT, user=self.user)
        CommunityChatDevice.objects.create(user=self.user, public_key="a"*64, status="verified")
        EventRegistration.objects.create(event=event, contact=contact, checked_in_at=NOW - timedelta(hours=3))
        VolunteerAttendance.objects.create(
            community=COMMUNITY, user=self.user, event_id=event.luma_event_id,
            checked_in_at=NOW - timedelta(hours=2), source_id="verified",
        )
        self.assertEqual(self.read("events")["items"][0]["occurred_at"], "2026-12-03T11:30:00+00:00")
        registration_only = CrmEvent.objects.create(luma_event_id="evt-2", name="Upcoming Event")
        EventRegistration.objects.create(event=registration_only, contact=contact)
        credit = self.ledger(days=0, amount=5, reference_type="VOLUNTEER_CONTRIBUTION")
        recognition = VolunteerRecognition.objects.create(
            community=COMMUNITY, user=self.user, action_key="attend_first_event", ledger=credit,
            outcome_key="recognition", source={"event_id": event.luma_event_id}, occurred_at=NOW,
            reward_microroo=5_000_000, status="approved",
        )
        # Use the same Melbourne day for the check-in and its award.
        EventRegistration.objects.filter(event=event).update(checked_in_at=NOW - timedelta(minutes=10))
        VolunteerAttendance.objects.filter(user=self.user, event_id=event.luma_event_id).update(checked_in_at=NOW)
        for filter_ in ("all", "earned", "events"):
            response = self.read(filter_)
            self.assertEqual(response["unavailable_sources"], [])
            row, = response["items"]
            self.assertEqual(row["id"], "event:evt-1")
            self.assertEqual(row["categories"], ["events", "earned"])
            self.assertEqual(row["title"], "Attended Community Coffee")
            self.assertEqual(row["unit"], "contribution")
            self.assertEqual(row["amount"], "5")
            self.assertEqual(row["destination"], {"type": "contribution", "id": str(recognition.pk)})

    def test_attendance_rejects_unverified_aliases_withdrawals_and_other_communities(self):
        CommunityChatDevice.objects.create(user=self.user, public_key="b"*64, status="verified")
        for n, verified in enumerate((True, True, False)):
            UserEmailAlias.objects.create(
                user=self.user, email=f"alias{n}@example.test", verified_at=NOW if verified else None,
            )
        event = CrmEvent.objects.create(luma_event_id="evt-one", name="Meetup")
        for n, removed in enumerate((False, True, False)):
            contact = Contact.objects.create(email=f"alias{n}@example.test", source=Contact.Source.LUMA)
            EventRegistration.objects.create(event=event, contact=contact,
                                             checked_in_at=NOW - timedelta(days=1+n),
                                             removed_at=NOW if removed else None)
        VolunteerAttendance.objects.create(
            community="other", user=self.user, event_id="evt-outside",
            source_id="staff", checked_in_at=NOW - timedelta(hours=1), verifier=self.other,
        )
        row, = self.read("events")["items"]
        self.assertEqual(row["id"], "event:evt-one")
        self.assertEqual(row["occurred_at"], "2026-12-02T14:30:00+00:00")

    def test_badges_use_awarded_day_hide_unrevealed_and_deduplicate_base_tier(self):
        status = {"origin": keys.ORIGIN, "kind": keys.GRANT_KIND, "status": keys.AWARDED}
        common = {"awarded_on": "2026-11-11", "badge_id": "hello.attend", "evidence_ref": "event", "source": "backfill"}
        self.receipt("base", metadata=common, **status)
        tier = self.receipt("tier", origin=keys.ORIGIN, kind=keys.TIER_KIND, status=keys.AWARDED,
                            metadata={**common, "tier": 1, "threshold": 3})
        self.receipt("pending", metadata={**common, "badge_id": "hello.intro", "source": "auto"}, **status)
        self.receipt("precutover", metadata={**common, "badge_id": "event.crew", "source": "auto"}, **status)
        VolunteerSourceReceipt.objects.filter(source_key="precutover").update(created_at=NOW - timedelta(days=8))
        self.receipt("no-date", metadata={"badge_id": "community.answer", "source": "backfill"}, **status)
        self.receipt("malformed-day", metadata={**common, "awarded_on": "2026-11-31"}, **status)
        self.receipt("unshared", metadata={**common, "member_visibility": "hidden"}, **status)
        self.receipt("foreign", actor=self.other, metadata=common, **status)
        self.receipt("revoked", origin=keys.ORIGIN, kind=keys.GRANT_KIND, status=keys.REVOKED, metadata=common)
        response = self.read("badges")
        self.assertEqual(response["unavailable_sources"], [])
        rows = {row["id"]: row for row in response["items"]}
        self.assertEqual(len(rows), 2)
        self.assertTrue(any("Folding Chair Union" in row["title"] for row in rows.values()))
        result = rows[f"badge:{tier.pk}"]
        self.assertEqual(result["detail"], "Tier 1")
        self.assertEqual(result["occurred_on"], "2026-11-11")
        self.assertEqual(result["precision"], "day")
        self.assertIsNone(result["occurred_at"])

    def test_confirmed_levels_only_and_undated_opening_is_omitted(self):
        VolunteerOpeningEntry.objects.create(community=COMMUNITY, user=self.user, source="fixture",
                                            source_key="opening", amount_microroo=7_000_000, evidence_class="B")
        self.receipt(
            f"confirmed-level:{ladder.VERSION}:{self.user.pk}", origin="volunteer_level", kind="confirmed_level",
            status="recorded", metadata={"level": 181},
        )
        round_data = {"origin": "mlai_arcade", "kind": "round"}
        confirmed = self.receipt(
            "claimed", at=NOW - timedelta(days=6), status="revealed",
            source={"trigger": "level", "level": 181},
            metadata={"level_celebration": {"claimed_at": NOW.isoformat()}}, **round_data,
        )
        self.receipt(
            "unconfirmed", at=NOW - timedelta(days=3), status="ready",
            source={"trigger": "level", "level": 182}, metadata={"level_celebration": {}}, **round_data,
        )
        row, = self.read()["items"]
        self.assertEqual(row["id"], f"level:{confirmed.pk}")
        self.assertEqual(row["title"], "Reached level 181")
        self.assertEqual(row["occurred_on"], "2026-12-04")

    def test_partial_source_keeps_available_rows_and_does_not_reclassify_filter(self):
        self.ledger()
        with patch("community_chat.volunteer.profile_milestones._events", side_effect=DatabaseError("fixture")):
            response = self.read()
        self.assertEqual(response["unavailable_sources"], ["events"])
        self.assertEqual(len(response["items"]), 1)
        self.assertNotIn("_attendance_event", response["items"][0])

    def test_endpoint_is_private_ignores_member_override_and_validates_filter(self):
        self.ledger(owner=self.other)
        factory = APIRequestFactory()
        view = ProfileMilestonesView.as_view()
        request = factory.get("/milestones/", {"user_id": str(self.other.pk), "filter": "spent"})
        force_authenticate(request, user=self.user)
        response = view(request)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response.data["items"], [])
        invalid = factory.get("/milestones/", {"filter": "other"})
        force_authenticate(invalid, user=self.user)
        self.assertEqual(view(invalid).data["error"], "invalid_filter")
        self.assertIn(view(factory.get("/milestones/")).status_code, (401, 403))
