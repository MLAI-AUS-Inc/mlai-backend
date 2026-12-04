"""Retired seven-level wallet bonuses stay readable as private history.

No API writes these rows any more, so each test seeds the milestone, its
``VOLUNTEER_LEVEL_BONUS`` ledger row and the reviewer's approval receipt
directly, the way the retired back-fill command left them.
"""

import json
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.models import CommunityChatDevice
from community_chat.volunteer.access import community_id
from community_chat.volunteer.models import (
    LEGACY_LEVEL_BONUS_KEYS,
    VolunteerMemberState,
    VolunteerMilestone,
    VolunteerRecognition,
    VolunteerSourceReceipt,
)
from community_chat.volunteer.policy import microroo
from community_chat.volunteer.services import (
    after_contribution,
    contribution_total,
    journey,
)
from roo.models import Ledger
from roo.services import PointsService

V5_BONUS = {"level_1": ("MLAI Connected", 2), "level_2": ("MLAI Contributor", 3)}


@override_settings(
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_AWARDS_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="legacy-bonus-tests",
)
class LegacyBonusHistoryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="historical@example.test"
        )
        self.reviewer = get_user_model().objects.create_user(
            email="reviewer@example.test", is_superuser=True
        )
        CommunityChatDevice.objects.create(
            user=self.user, public_key="a" * 64, status="verified"
        )
        self.state = VolunteerMemberState.objects.create(
            community=community_id(),
            user=self.user,
            historical_microroo=microroo("100"),
            historical_ledger_cutoff=0,
            reconciled_by=self.reviewer,
            reconciled_at=timezone.now(),
            reconciliation_note="Reviewed synthetic opening",
        )

    def paid_bonus(self, level_key, *, approved=True):
        """Seed one paid historical bonus exactly as the retired command wrote it."""
        name, amount = V5_BONUS[level_key]
        milestone = VolunteerMilestone.objects.create(
            community=community_id(),
            user=self.user,
            level_key=level_key,
            reached_at=self.state.reconciled_at,
        )
        ledger = Ledger.objects.create(
            user=self.user,
            delta=amount,
            delta_microroo=microroo(str(amount)),
            kind="EARN",
            source="MANUAL",
            reference_type="VOLUNTEER_LEVEL_BONUS",
            reference_id=str(milestone.pk),
            description=f"{name} — reviewed historical wallet-only bonus",
            created_by_slack_id="UREVIEWER",
            idempotency_key=(
                f"volunteer:bonus:{community_id()}:{self.user.pk}:{level_key}"
            ),
        )
        milestone.ledger = ledger
        milestone.save(update_fields=("ledger", "updated_at"))
        if approved:
            VolunteerSourceReceipt.objects.create(
                community=community_id(),
                source_key=f"historical_bonus:{self.user.pk}:{level_key}",
                origin="committee",
                kind="historical_bonus_backfill",
                actor=self.reviewer,
                target=self.user,
                source={"source_id": str(self.state.pk)},
                metadata=dict(
                    approval=dict(reason="Explicit synthetic approval"),
                    result=dict(
                        results=[
                            dict(
                                level_key=level_key,
                                milestone_id=str(milestone.pk),
                                ledger_id=str(ledger.pk),
                                bonus_roo=str(amount),
                                newly_credited=True,
                            )
                        ]
                    ),
                ),
                occurred_at=timezone.now(),
                status="processed",
            )
        return milestone

    def test_legacy_keys_are_the_six_retired_paid_levels(self):
        self.assertEqual(
            LEGACY_LEVEL_BONUS_KEYS,
            ("level_1", "level_2", "level_3", "level_4", "level_5", "level_6"),
        )

    @skipUnlessDBFeature("supports_json_field_contains")
    def test_paid_historical_bonus_has_private_read_only_history_and_reviewer(self):
        milestone_id = str(self.paid_bonus("level_1").pk)
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.get(
            "/api/v1/community-chat/volunteer/contributions/", {"filter": "recognised"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 1)
        receipt = response.data["results"][0]
        self.assertEqual(receipt["id"], milestone_id)
        self.assertEqual(receipt["record_type"], "level_bonus")
        self.assertEqual(receipt["reward_roo"], "0")
        self.assertEqual(receipt["bonus_roo"], "2")
        self.assertEqual(receipt["reviewer"]["id"], str(self.reviewer.pk))
        self.assertFalse(
            any(receipt[key] for key in ("can_review", "can_withdraw", "can_resubmit"))
        )
        detail_url = f"/api/v1/community-chat/volunteer/contributions/{milestone_id}/"
        self.assertEqual(client.get(detail_url).status_code, 200)
        client.force_authenticate(self.reviewer)
        self.assertEqual(client.get(detail_url).status_code, 404)
        self.assertEqual(
            client.get(
                f"/api/v1/community-chat/volunteer/manage/contributions/{milestone_id}/"
            ).status_code,
            200,
        )

    def test_bonus_linked_to_recognition_is_not_duplicated_in_history(self):
        milestone = self.paid_bonus("level_1")
        record = VolunteerRecognition.objects.create(
            community=community_id(),
            user=self.user,
            action_key="first_channel_contribution",
            outcome_key="linked-test",
            source={},
            policy_snapshot={
                "title": "Source contribution",
                "reward_roo": "1",
                "reward_max_roo": "1",
            },
            reward_microroo=microroo("1"),
            status="approved",
            occurred_at=timezone.now(),
        )
        VolunteerMilestone.objects.filter(pk=milestone.pk).update(recognition=record)
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.get(
            "/api/v1/community-chat/volunteer/contributions/", {"filter": "recognised"}
        )
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(response.data["results"][0]["record_type"], "contribution")
        self.assertEqual(response.data["results"][0]["bonus_roo"], "2")

    @skipUnlessDBFeature("supports_json_field_contains")
    def test_merged_bonus_history_pagination_reaches_every_record_once(self):
        self.paid_bonus("level_1")
        self.paid_bonus("level_2")
        for index in range(9):
            VolunteerRecognition.objects.create(
                community=community_id(),
                user=self.user,
                action_key="first_channel_contribution",
                outcome_key=f"page-{index}",
                source={},
                policy_snapshot={
                    "title": f"Receipt {index}",
                    "reward_roo": "0",
                    "reward_max_roo": "0",
                },
                status="withdrawn",
                occurred_at=timezone.now(),
            )
        client = APIClient()
        client.force_authenticate(self.user)
        endpoint = "/api/v1/community-chat/volunteer/contributions/"
        url = endpoint + "?filter=recognised&limit=3"
        seen = []
        while url:
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            seen.extend(row["id"] for row in response.data["results"])
            continuation = response.data["next"]
            if continuation:
                self.assertIn("filter=recognised", continuation)
            url = endpoint + continuation if continuation else None
        self.assertEqual(len(seen), 11)
        self.assertEqual(len(set(seen)), 11)

    def test_historical_bonus_is_excluded_from_contribution_total(self):
        self.paid_bonus("level_1")
        self.paid_bonus("level_2")
        self.assertEqual(contribution_total(self.user, self.state), microroo("100"))
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True):
            self.assertEqual(
                contribution_total(self.user, self.state), microroo("100")
            )
        result = journey(self.user)
        # 100 Roo is Level 6 on the 200-level ladder; the 5 bonus Roo never count.
        self.assertEqual(result["contribution_roo"], "100")
        self.assertEqual(result["profile_rank"]["level"], 6)

    def test_a_new_contribution_never_writes_another_milestone(self):
        self.paid_bonus("level_1")
        record = VolunteerRecognition.objects.create(
            community=community_id(),
            user=self.user,
            action_key="fix_bug",
            outcome_key="crosses-old-thresholds",
            source={},
            policy_snapshot={"title": "Fix", "reward_roo": "200", "reward_max_roo": "200"},
            reward_microroo=microroo("200"),
            status="approved",
            occurred_at=timezone.now(),
        )
        after_contribution(self.user, record)
        self.assertEqual(contribution_total(self.user, self.state), microroo("300"))
        self.assertEqual(
            list(VolunteerMilestone.objects.values_list("level_key", flat=True)),
            ["level_1"],
        )
        self.assertEqual(
            Ledger.objects.filter(reference_type="VOLUNTEER_LEVEL_BONUS").count(), 1
        )

    def test_audit_reports_legacy_bonuses_and_v6_histogram_read_only(self):
        self.paid_bonus("level_1")
        self.paid_bonus("level_2", approved=False)
        other = get_user_model().objects.create_user(email="unknown@example.test")
        CommunityChatDevice.objects.create(
            user=other, public_key="b" * 64, status="verified"
        )
        PointsService.award(
            other, 1, "MANUAL", "Unknown historical source", "system", "unknown-opening"
        )
        fresh = get_user_model().objects.create_user(email="fresh@example.test")
        CommunityChatDevice.objects.create(
            user=fresh, public_key="c" * 64, status="verified"
        )
        output = StringIO()
        call_command("audit_volunteer_journey", stdout=output)
        report = json.loads(output.getvalue())
        self.assertEqual(report["policy"], "mlai-volunteer-v6")
        self.assertEqual(report["members"], 3)
        self.assertEqual(report["unreconciled"], 1)
        self.assertEqual(report["unknown_members"], 1)
        # 100 Roo is Level 6; a member with no history is Level 0.
        self.assertEqual(report["levels"], {"0": 1, "6": 1})
        self.assertEqual(
            report["ranks"], {"MLAI Curious": 1, "Artificial General Intern": 1}
        )
        self.assertEqual(report["frames"], {"none": 1, "creek": 1})
        self.assertEqual(
            report["legacy_level_bonuses"],
            {"milestones": 2, "ledger_rows": 2, "roo": "5"},
        )
        for retired in (
            "unpaid_bonus_liability_roo",
            "historical_potential_bonus_liability_roo",
            "prospective_pending_bonus_liability_roo",
        ):
            self.assertNotIn(retired, report)
        self.assertFalse(VolunteerMemberState.objects.filter(user=other).exists())
        self.assertFalse(VolunteerMemberState.objects.filter(user=fresh).exists())
