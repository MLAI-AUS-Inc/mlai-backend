"""Synthetic publication, ladder, member-isolation and wallet replay regressions."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import close_old_connections, connection, connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat import arcade, arcade_passes, arcade_welcome
from community_chat.volunteer.credits import record_wallet_credit
from community_chat.volunteer.services import contribution_total
from organizations.models import Organization
from roo.models import Ledger, PointsAccount
from roo.services import PointsService
from startup_updates.models import MonthlyUpdateDraft
from startup_updates.rewards import award_completion

API = "/api/v1/community-chat/arcade/rounds/"
FLAGS = dict(COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="arcade-tests",
             COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True,
             COMMUNITY_CHAT_VOLUNTEER_AWARDS_ENABLED=False)


def verified_sponsor():
    """Treat the member's sponsor code as verified; verification has its own tests."""
    decide = arcade_welcome.decide
    return patch.object(arcade_welcome, "decide",
                        side_effect=lambda *args, **kwargs: replace(decide(*args, **kwargs), eligible=True))


class ArcadeOddsTests(SimpleTestCase):
    def test_receipt_request_filters_the_current_accounts_rounds_before_pagination(self):
        from community_chat.arcade_views import ArcadeRoundsView

        user = Mock()
        view = ArcadeRoundsView()
        view.request = Mock(user=user, query_params={"passes": "1", "trigger": "pulse", "updateId": "215"})
        with patch.object(arcade, "rounds_for") as owned:
            rows = owned.return_value.order_by.return_value.filter.return_value
            match = rows.filter.return_value.first
            match.return_value = None
            self.assertEqual(view.get(view.request).data, {"rounds": []})
            owned.assert_called_once_with(user)
            rows.filter.assert_called_once_with(source_key="arcade:pulse:215", source__trigger="pulse")
            match.return_value = Mock(status="acknowledged", metadata={"prize": "roo_points", "points": 5})
            self.assertEqual(view.get(view.request).data, {
                "rounds": [], "completed": {"updateId": 215, "points": 5},
            })

    def test_completed_pulse_play_has_no_redemption_details(self):
        row = Mock(metadata={"prize": "event_ticket", "ticketCode": "private"})
        self.assertEqual(arcade.completed_pulse_play(row, 42), {"updateId": 42})
        row.metadata = {"prize": "roo_points", "points": 5, "ledgerId": 1}
        self.assertEqual(arcade.completed_pulse_play(row, 42), {"updateId": 42, "points": 5})

    def test_pulse_round_matches_only_its_recorded_update(self):
        row = Mock(pk="play", status="revealed", source={"trigger": "pulse"},
                   source_key="arcade:pulse:42", metadata={"arcade_source": {"draft": 42, "scope": 7}})
        self.assertEqual(arcade.round_payload(row), {
            "id": "play", "trigger": "pulse", "prize": None, "updateId": 42,
        })
        for origin in (None, {}, {"draft": 43}, {"draft": "42"}):
            row.metadata["arcade_source"] = origin
            self.assertNotIn("updateId", arcade.round_payload(row))

    def test_cutoffs_and_all_real_prizes(self):
        with patch.object(arcade.secrets, "randbelow", side_effect=range(100)):
            self.assertEqual(Counter(arcade.draw_prize() for _ in range(100)),
                             {("codex_credits", 0): 1, ("event_ticket", 0): 8,
                              ("roo_points", 10): 7, ("roo_points", 5): 19,
                              ("roo_points", 1): 30, ("none", 0): 35})
        with patch.object(arcade.secrets, "randbelow", side_effect=range(100)):
            self.assertEqual(Counter(arcade.draw_prize(passes=True) for _ in range(100)),
                             {("codex_credits", 0): 1, ("event_ticket", 0): 8,
                              ("roo_points", 10): 7, ("roo_points", 5): 19,
                              ("roo_points", 1): 29, ("mentorship", 0): 15,
                              ("security_scan", 0): 1, ("coworking", 0): 20})

    @override_settings(MLAI_ARCADE_WELCOME_SHADOW=False)
    def test_pass_spin_saves_once_and_requires_verification_and_client_support(self):
        user = Mock(pk=1)
        for bucket, prize in zip((65, 79, 80), arcade_passes.PRIZES):
            for supported, verified in ((True, True), (False, True), (True, False), (False, False)):
                eligible = supported and verified
                row = Mock(pk="play", status="ready", source={"trigger": "pulse"}, metadata={})
                with (
                    self.subTest(prize=prize, supported=supported, verified=verified),
                    patch.object(arcade, "get_object_or_404", side_effect=[user, row, user, row]),
                    patch.object(arcade, "rounds_for"),
                    patch.object(arcade_welcome, "decide", return_value=arcade_welcome.Decision(0, verified, False, 0)),
                    patch.object(arcade_welcome, "record_play") as record,
                    patch.object(arcade.secrets, "randbelow", return_value=bucket) as draw,
                    patch.object(arcade.PointsService, "award") as credit,
                ):
                    result = arcade.spin.__wrapped__(user, row.pk, passes=supported)
                    self.assertEqual(result["prize"], prize if eligible else "none")
                    self.assertEqual(result.get("passAvailable", False), eligible)
                    self.assertEqual(arcade.spin.__wrapped__(user, row.pk, passes=supported), result)
                    row.save.assert_called_once()
                    draw.assert_called_once_with(100)
                    record.assert_called_once()
                    credit.assert_not_called()

    def test_pass_price_boundaries(self):
        for prize, price, allowed in (
            ("mentorship", 99, True), ("mentorship", 100, False),
            ("security_scan", 200, True), ("security_scan", 201, False),
            ("coworking", 8, True), ("event_ticket", 8, False),
        ):
            with self.subTest(prize=prize, price=price):
                self.assertEqual(arcade_passes.eligible(prize, price), allowed)
        for invalid in (0, -1, 1.5, None, True, "10"):
            for prize in arcade_passes.PRIZES:
                self.assertFalse(arcade_passes.eligible(prize, invalid))

    def test_pass_retry_and_late_cancellation_do_not_spend_or_release_a_second_pass(self):
        for prize in arcade_passes.PRIZES:
            first, second = [
                Mock(created_at=when, source={"trigger": "pulse"}, metadata={
                    "pass": {"available": True}, "prize": prize,
                })
                for when in (1, 2)
            ]
            user = Mock()
            with self.subTest(prize=prize), patch.object(
                arcade_passes, "_locked_wins", return_value=[second, first],
            ):
                for _ in range(2):
                    self.assertTrue(arcade_passes.redeem(user, prize, 60, "a"))
                first.save.assert_called_once()
                second.save.assert_not_called()
                self.assertFalse(arcade.round_payload(first)["passAvailable"])
                self.assertNotIn("reference", arcade.round_payload(first))
                self.assertFalse(arcade_passes.redeem(user, prize, 61, "a"))
                self.assertTrue(arcade_passes.redeem(user, prize, 80, "b"))
                self.assertFalse(arcade_passes.redeem(user, prize, 80, "c"))
                self.assertFalse(arcade_passes.restore(user, prize, "other"))
                self.assertTrue(arcade_passes.restore(user, prize, "a"))
                self.assertTrue(arcade.round_payload(first)["passAvailable"])
                self.assertFalse(arcade_passes.redeem(user, prize, 60, "a"))
                self.assertTrue(arcade_passes.redeem(user, prize, 80, "c"))
                self.assertTrue(arcade_passes.restore(user, prize, "a"))
                self.assertFalse(arcade_passes.redeem(user, prize, 80, "d"))


@override_settings(**FLAGS)
class ArcadeTests(TestCase):
    def setUp(self):
        cache.clear()  # Isolate the shared community_chat_home request budget.
        self.addCleanup(cache.clear)
        self.member = get_user_model().objects.create_user(email="arcade-member@example.test")
        self.other = get_user_model().objects.create_user(email="arcade-other@example.test")
        self.client = APIClient()
        self.client.force_authenticate(self.member)

    def test_pass_survives_dismissal_and_can_only_be_used_by_its_owner(self):
        from community_chat import level_up

        for draft, prize in enumerate(arcade_passes.PRIZES):
            row = arcade.earn_pulse_round(self.member, draft)
            path = f"{API}{row.pk}/spin/"
            with verified_sponsor(), patch.object(arcade, "draw_prize", return_value=(prize, 0)) as draw:
                result = self.client.post(path + "?passes=1").data
                self.assertEqual(result, {"id": str(row.pk), "trigger": "pulse", "prize": prize,
                                          "passAvailable": True})
                self.assertEqual(self.client.post(path + "?passes=1").data, result)
                draw.assert_called_once()
            self.assertEqual(self.client.get(API).data["rounds"], [])
            self.assertEqual(self.client.get(API + "?passes=1").data["rounds"], [result])
            self.assertEqual(self.client.post(path).status_code, 409)
            self.assertEqual(self.client.post(f"{API}{row.pk}/acknowledge/").status_code, 204)
            self.assertEqual(level_up.summary(self.member)["passes"], {prize: 1})
            self.assertFalse(arcade_passes.redeem(self.other, prize, 35, "booking"))
            self.assertTrue(arcade_passes.redeem(self.member, prize, 35, "booking"))
            self.assertFalse(arcade_passes.available(self.member, prize, 35))
            self.assertFalse(self.client.post(path + "?passes=1").data["passAvailable"])
            self.assertFalse(arcade_passes.redeem(self.member, prize, 35, "another"))
            self.assertTrue(arcade_passes.restore(self.member, prize, "booking"))
            self.assertTrue(arcade_passes.redeem(self.member, prize, 35, "another"))
        self.assertFalse(Ledger.objects.filter(user=self.member).exists())

    def test_unverified_and_legacy_draws_keep_their_previous_odds(self):
        with patch.object(arcade.secrets, "randbelow", return_value=79):
            legacy = arcade.earn_pulse_round(self.member, 1)
            self.assertEqual(self.client.post(f"{API}{legacy.pk}/spin/").data["prize"], "none")
            current = arcade.earn_pulse_round(self.member, 2)
            result = self.client.post(f"{API}{current.pk}/spin/?passes=1").data
            self.assertEqual(result["prize"], "none")
        self.assertEqual(arcade_passes.counts(self.member), {})

    def test_new_publication_once_and_only_for_its_author(self):
        from community_chat.volunteer.policy import MELBOURNE
        from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
        from startup_updates.evidence_contract import content_hash
        from startup_updates.models import MonthlyEvidenceSnapshot
        from startup_updates.revisions import approve_and_publish, save_revision

        org = Organization.objects.create(name="Arcade startup", domain="arcade.example.test")
        profile = VibeRaisingProfile.objects.create(user=self.member, role="founder")
        company = VibeRaisingCompany.objects.create(
            profile=profile, organization=org, name=org.name, domain=org.domain,
            registered=True, abn="89000000019", entity_type_code="OIE", abr_verified_at=timezone.now(),
        )
        month = timezone.localdate(timezone=MELBOURNE).replace(day=1)
        draft = MonthlyUpdateDraft.objects.create(organization=org, month=month)
        with self.assertRaises(ValueError):
            award_completion(self.member, company, draft, newly_approved=True)
        self.assertFalse(arcade.rounds_for(self.member).exists())
        payload = {"period": {"timezone": MELBOURNE.key}, "metrics": [], "events": []}
        snapshot = MonthlyEvidenceSnapshot.objects.create(
            organization=org, month=month, payload=payload, content_hash=content_hash(payload),
        )
        revision = save_revision(
            draft, {"highlights": ["Three schools completed their first teacher training sessions."]},
            snapshot=snapshot, validation={"groundedness_status": "founder_asserted"},
        )
        draft = approve_and_publish(
            draft, actor=self.member, revision_id=revision.pk, revision_hash=revision.content_hash,
            audience_visibility=["just_me"],
        )
        self.assertTrue(award_completion(self.member, company, draft, newly_approved=True)["awarded"])
        award_completion(self.other, company, draft, newly_approved=False)
        self.assertEqual(arcade.rounds_for(self.member).get().source, {"trigger": "pulse"})
        self.assertFalse(arcade.rounds_for(self.other).exists())

    def test_level_jump_uses_profile_thresholds_independent_of_bonuses(self):
        # Exactly 25 Roo reaches profile ladder level two (12 then 13).
        ledger, _ = PointsService.award(
            user=self.member, delta=25, source="TASK", description="Reviewed contribution",
            created_by_slack_id="reviewer", reference_type="TASK_ASSIGNMENT",
            reference_id="synthetic", idempotency_key="arcade:synthetic:contribution",
        )
        record_wallet_credit(ledger)
        record_wallet_credit(ledger)
        rounds = arcade.rounds_for(self.member).order_by("source__level")
        self.assertEqual([row.source for row in rounds],
                         [{"trigger": "level", "level": 1}, {"trigger": "level", "level": 2}])
        with patch.object(arcade, "draw_prize", return_value=("roo_points", 5)):
            arcade.spin(self.member, rounds[0].pk)
        self.assertEqual(contribution_total(self.member), 30_000_000)
        self.assertEqual(rounds.count(), 2)

    def test_existing_earned_credits_update_display_without_retroactive_plays(self):
        from community_chat import level_up
        from community_chat.volunteer.display_level import establish
        from community_chat.volunteer.services import state_for

        state_for(self.member)
        establish(self.member, 0, [])
        # A previously excluded badge is already in the ledger.
        Ledger.objects.create(user=self.member, kind="EARN", source="EVENT", delta=15,
                              reference_type="BADGE_REVEAL")
        initial = level_up.summary(self.member)
        self.assertEqual((initial["displayLevel"], initial["available"]), (1, 0))
        PointsService.award(user=self.member, delta=10, source="EVENT", description="Theme reward",
                            created_by_slack_id="system", reference_type="CHAT_THEME_ACCEPTED",
                            idempotency_key="arcade:test:theme")
        crossing = arcade.rounds_for(self.member).get()
        self.assertEqual(crossing.source, {"trigger": "level", "level": 2})
        self.assertEqual(level_up.summary(self.member)["displayLevel"], 1)
        self.assertEqual(level_up.claim(self.member, [crossing.pk])["displayLevel"], 2)

    def test_direct_rank_credit_crossing_also_grants_round(self):
        for i in range(3):
            PointsService.award(user=self.member, delta=4, source="EVENT",
                                description="First post in channel example", created_by_slack_id="system",
                                idempotency_key=f"arcade:test:post:{i}")
        self.assertEqual(arcade.rounds_for(self.member).get().source, {"trigger": "level", "level": 1})

    def test_round_ownership_replay_and_acknowledgement(self):
        row = arcade.earn_pulse_round(self.member, 123)
        other = arcade.earn_pulse_round(self.other, 456)
        listed, = self.client.get(API).data["rounds"]
        self.assertEqual({key: listed[key] for key in ("id", "trigger", "prize")},
                         {"id": str(row.pk), "trigger": "pulse", "prize": None})
        self.assertEqual(listed["policy"]["state"], "verification_needed")
        self.assertEqual(self.client.post(f"{API}{other.pk}/spin/").status_code, 404)
        self.assertEqual(self.client.post(f"{API}{row.pk}/acknowledge/").status_code, 409)
        with patch.object(arcade, "draw_prize", return_value=("roo_points", 5)) as draw:
            first = self.client.post(f"{API}{row.pk}/spin/", {"prize": "codex_credits"})
            again = self.client.post(f"{API}{row.pk}/spin/")
            self.assertEqual((first.status_code, again.data), (200, first.data))
            draw.assert_called_once()
        self.assertEqual(first.data["points"], 5)
        self.assertEqual(first["Cache-Control"], "private, no-store")
        self.assertEqual(self.client.get(API).data["rounds"], [first.data])
        self.assertEqual(PointsAccount.objects.get(user=self.member).balance, 5)
        for _ in range(2):
            self.assertEqual(self.client.post(f"{API}{row.pk}/acknowledge/").status_code, 204)
        self.assertEqual(self.client.get(API).data["rounds"], [])
        self.assertEqual(self.client.post(f"{API}{row.pk}/spin/").data, first.data)
        self.client.force_authenticate(user=None)
        self.assertIn(self.client.get(API).status_code, (401, 403))

    @override_settings(COMMUNITY_CHAT_VOLUNTEER_ENABLED=True)
    def test_profile_celebration_and_play_queue_have_independent_receipts(self):
        from community_chat import level_up

        endpoint = "/api/v1/community-chat/arcade/level-up/"
        for draft in range(51):
            arcade.earn_pulse_round(self.member, draft)
        arcade.earn_level_rounds(
            self.member, 106_000_000, 2_000_000, action="helpful_answer",
        )
        arcade.earn_level_rounds(self.other, 106_000_000, 2_000_000)
        crossing = arcade.rounds_for(self.member).get(source__trigger="level")
        foreign = arcade.rounds_for(self.other).get(source__trigger="level")
        with patch.object(level_up, "contribution_total", return_value=106_000_000):
            initial = self.client.get(endpoint).data
            self.assertEqual(initial["available"], 52)
            self.assertEqual(initial["unreadResults"], 0)
            self.assertEqual(initial["level"], 7)
            self.assertEqual(initial["displayLevel"], 6)
            self.assertEqual(initial["pendingCelebration"]["roundIds"], [str(crossing.pk)])
            self.assertEqual(initial["playable"], 51)
            self.assertEqual(initial["celebration"]["roundIds"], [str(crossing.pk)])
            self.assertEqual(initial["celebration"]["wardrobe"], [
                {"name": "Honey rounds", "price": 4},
            ])
            self.assertEqual(initial["celebration"]["reason"], "A member marked your answer as useful.")
            self.assertEqual(initial["celebration"]["nextPlay"]["id"], str(crossing.pk))
            self.assertEqual(len(self.client.get(f"{API}?trigger=pulse").data["rounds"]), 50)
            self.assertEqual(
                self.client.post(endpoint + "acknowledge/", {"round_ids": [foreign.pk]}, format="json").status_code,
                404,
            )
            for _ in range(2):
                self.assertEqual(
                    self.client.post(endpoint + "acknowledge/", {"round_ids": [crossing.pk]}, format="json").status_code,
                    204,
                )
            seen = self.client.get(endpoint).data
            self.assertIsNone(seen["celebration"])
            self.assertEqual(seen["available"], 52)
            self.assertEqual(seen["displayLevel"], 6)
            self.assertIsNotNone(seen["pendingCelebration"])
            self.assertEqual(
                self.client.post(endpoint + "claim/", {"round_ids": [foreign.pk]}, format="json").status_code, 404,
            )
            for _ in range(2):
                promoted = self.client.post(endpoint + "claim/", {"round_ids": [crossing.pk]}, format="json")
                self.assertEqual(promoted.status_code, 200)
                self.assertEqual(promoted.data["displayLevel"], 7)
                self.assertIsNone(promoted.data["pendingCelebration"])
                self.assertEqual(promoted.data["playable"], 52)
            with patch.object(arcade, "draw_prize", return_value=("roo_points", 5)):
                spin = arcade.spin(self.member, crossing.pk)
            recovered = self.client.get(endpoint).data
            self.assertEqual(recovered["available"], 51)
            self.assertEqual(recovered["unreadResults"], 1)
            self.assertEqual(recovered["nextResult"], spin)
            self.assertIsNone(recovered["celebration"])

    @override_settings(COMMUNITY_CHAT_VOLUNTEER_ENABLED=True)
    def test_level_up_read_skips_member_lock_once_history_exists(self):
        # Calls the summary directly: going through the endpoint would spend
        # this member's shared request budget, which later suites rely on.
        from community_chat import level_up
        from community_chat.volunteer import services
        from community_chat.volunteer.models import VolunteerMemberState

        real_lock = services.lock_member
        with patch.object(services, "lock_member", side_effect=real_lock) as lock:
            first = level_up.summary(self.member)
        # A member with no opening yet still creates it under the lock.
        self.assertTrue(lock.called)
        self.assertTrue(VolunteerMemberState.objects.filter(user=self.member).exists())
        self.assertIsNotNone(contribution_total(self.member))
        with patch.object(services, "lock_member", side_effect=real_lock) as lock:
            again = level_up.summary(self.member)
        lock.assert_not_called()
        self.assertEqual(again["level"], first["level"])
        self.assertIsNotNone(again["level"])

    def test_each_roo_prize_credits_its_exact_amount_and_replays(self):
        with patch.object(arcade.secrets, "randbelow", side_effect=[9, 16, 35]) as draw:
            for draft_id, points in enumerate((10, 5, 1)):
                row = arcade.earn_pulse_round(self.member, draft_id)
                path = f"{API}{row.pk}/spin/"
                result = self.client.post(path)
                self.assertEqual(result.status_code, 200)
                self.assertEqual((result.data["prize"], result.data["points"]), ("roo_points", points))
                self.assertEqual(self.client.post(path).data, result.data)
        self.assertEqual(draw.call_count, 3)
        self.assertEqual(PointsAccount.objects.get(user=self.member).balance, 16)
        self.assertEqual(contribution_total(self.member), 16_000_000)
        level = arcade.rounds_for(self.member).get(source__trigger="level")
        self.assertEqual((level.source["level"], level.status), (1, "ready"))

    def test_missing_stock_substitutes_wallet_credit_and_a_miss_pays_nothing(self):
        with patch.object(arcade, "draw_prize",
                          side_effect=[("codex_credits", 0), ("event_ticket", 0), ("none", 0)]):
            results = [arcade.spin(self.member, arcade.earn_pulse_round(self.member, i).pk) for i in range(3)]
        self.assertEqual([r["prize"] for r in results], ["roo_points", "roo_points", "none"])
        self.assertEqual([r.get("points") for r in results], [5, 5, None])
        self.assertEqual(PointsAccount.objects.get(user=self.member).balance, 10)

    @override_settings(SYSTEM_EMAIL_RESEND_API_KEY="synthetic-test-only",
                       MLAI_SYSTEM_FROM_EMAIL="MLAI <prizes@example.test>")
    def test_level_up_to_real_codex_reservation_and_rendered_email(self):
        from community_chat.arcade_inventory import import_stock
        from crm.arcade_delivery import run_arcade_prize_delivery
        from crm.models import CrmAuditEvent
        from system_email.models import SystemEmail

        self.other.is_superuser = True
        self.other.save(update_fields=["is_superuser"])
        self.member.email_verified_at = timezone.now()
        self.member.save(update_fields=["email_verified_at"])
        import_stock(self.other, {"prize": "codex", "codes": ["SYNTHETIC-WINNER-ONLY"]})
        ledger, _ = PointsService.award(
            user=self.member, delta=12, source="TASK", description="Reviewed contribution",
            created_by_slack_id="reviewer", reference_type="TASK_ASSIGNMENT",
            reference_id="synthetic-e2e", idempotency_key="arcade:e2e:threshold",
        )
        record_wallet_credit(ledger)
        earned, = self.client.get(API).data["rounds"]
        self.assertEqual((earned["trigger"], earned["level"], earned["prize"]), ("level", 1, None))
        earned.pop("policy")
        spin_url = f"{API}{earned['id']}/spin/"
        with patch.object(arcade, "draw_prize", return_value=("codex_credits", 0)) as draw, verified_sponsor():
            result = self.client.post(spin_url)
            self.assertEqual(result.data, {**earned, "prize": "codex_credits"})
            self.assertEqual(self.client.post(spin_url).data, result.data)
            self.assertEqual(self.client.get(API).data["rounds"], [result.data])
            draw.assert_called_once()
        with patch("system_email.transport_resend.send", return_value="synthetic-email-id") as provider:
            run_arcade_prize_delivery()
            run_arcade_prize_delivery()
            provider.assert_called_once()
        payload = provider.call_args.args[0]
        self.assertEqual(payload["to"], [self.member.email])
        for body in ("text", "html"):
            self.assertIn("SYNTHETIC-WINNER-ONLY", payload[body])
            self.assertIn("https://chatgpt.com/codex/p/", payload[body])
        self.assertEqual(SystemEmail.objects.get().provider_message_id, "synthetic-email-id")
        self.assertTrue(CrmAuditEvent.objects.filter(target_id=earned["id"], detail__state="sent").exists())

    def test_ticket_round_replays_the_same_members_reserved_coupon(self):
        from community_chat.arcade_inventory import import_stock

        self.other.is_superuser = True
        self.other.save(update_fields=["is_superuser"])
        import_stock(self.other, {"prize": "ticket", "codes": ["SYNTHETIC-HALF"],
                                  "eventName": "MLAI demo night", "eventUrl": "https://lu.ma/demo",
                                  "expiresAt": (timezone.now() + timedelta(days=7)).isoformat()})
        row = arcade.earn_pulse_round(self.member, 700)
        with patch.object(arcade, "draw_prize", return_value=("event_ticket", 0)), verified_sponsor():
            result = self.client.post(f"{API}{row.pk}/spin/")
            self.assertEqual(result.data["ticketCode"], "SYNTHETIC-HALF")
            self.assertEqual(result.data["eventUrl"], "https://lu.ma/demo")
            self.assertEqual(self.client.get(API).data["rounds"], [result.data])
            second = arcade.spin(self.other, arcade.earn_pulse_round(self.other, 701).pk)
        self.assertEqual(second["prize"], "roo_points")
        self.assertNotIn("ticketCode", second)
        row.refresh_from_db()
        self.assertNotIn("SYNTHETIC-HALF", str(row.metadata))

    def test_failed_wallet_write_preserves_entitlement(self):
        row = arcade.earn_pulse_round(self.member, 124)
        with patch.object(arcade, "draw_prize", return_value=("roo_points", 5)), \
             patch.object(PointsService, "award", side_effect=ValueError("Unavailable")), \
             self.assertRaises(ValueError):
            arcade.spin(self.member, row.pk)
        row.refresh_from_db()
        self.assertEqual((row.status, row.metadata), ("ready", {}))


@skipUnless(connection.vendor == "postgresql", "Requires database row locks")
@override_settings(**FLAGS)
class ConcurrentArcadeTests(TransactionTestCase):
    def test_simultaneous_pulls_credit_once(self):
        member = get_user_model().objects.create_user(email="arcade-race@example.test")
        row = arcade.earn_pulse_round(member, 99)
        barrier = Barrier(2, timeout=10)

        def pull():
            close_old_connections()
            try:
                barrier.wait()
                return arcade.spin(member, row.pk)
            finally:
                connections.close_all()

        with patch.object(arcade, "draw_prize", return_value=("roo_points", 5)), ThreadPoolExecutor(2) as pool:
            tickets = [pool.submit(pull) for _ in range(2)]
            self.assertEqual(tickets[0].result(timeout=15), tickets[1].result(timeout=15))
        self.assertEqual(Ledger.objects.filter(user=member, reference_type="MLAI_ARCADE").count(), 1)
        self.assertEqual(PointsAccount.objects.get(user=member).balance, 5)

    @override_settings(SYSTEM_EMAIL_RESEND_API_KEY="synthetic-test-only",
                       MLAI_SYSTEM_FROM_EMAIL="MLAI <prizes@example.test>")
    def test_two_members_can_only_reserve_one_codex_code_per_window(self):
        from community_chat.arcade_inventory import import_stock, stock_summary

        staff = get_user_model().objects.create_user(email="arcade-admin@example.test", is_superuser=True)
        import_stock(staff, {"prize": "codex", "codes": ["SYNTHETIC-RACE-A", "SYNTHETIC-RACE-B"]})
        entries = []
        for i in range(2):
            user = get_user_model().objects.create_user(
                email=f"arcade-race-{i}@example.test", email_verified_at=timezone.now())
            entries.append((user, arcade.earn_pulse_round(user, i)))
        barrier = Barrier(2, timeout=10)

        def pull(entry):
            close_old_connections()
            try:
                barrier.wait()
                return arcade.spin(entry[0], entry[1].pk)["prize"]
            finally:
                connections.close_all()

        with patch.object(arcade, "draw_prize", return_value=("codex_credits", 0)), verified_sponsor(), \
                ThreadPoolExecutor(2) as pool:
            draws = [pool.submit(pull, entry) for entry in entries]
            self.assertCountEqual([draw.result(timeout=15) for draw in draws], ["codex_credits", "roo_points"])
        self.assertEqual(stock_summary()["codex"], {"available": 1, "reserved": 1})
