"""Public relay fact API -> account evidence -> reviewed backfill / next-day awards."""

from datetime import timedelta
from hashlib import sha256
from uuid import uuid4
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from agent_runtime.models import AgentInstallation
from community_chat.models import CommunityChatDevice
from community_chat.tests.badge_rule_support import company_for, make_user
from community_chat.volunteer.badges import backfill, daily, relay_facts
from community_chat.volunteer.badges.rules import chat
from community_chat.volunteer.models import VolunteerSourceReceipt
from startup_updates.models import MonthlyUpdateDraft

COMMUNITY = "relay.example.test"
ROOM = "00000000-0000-4000-8000-000000000001"
SESSION = "00000000-0000-4000-8000-000000000002"
URL = "/api/v1/community-chat/volunteer/internal/badge-relay-facts/"
HEALTH = "/api/v1/community-chat/volunteer/internal/badge-relay-health/"
WITHDRAW = "/api/v1/community-chat/volunteer/internal/badge-relay-withdrawals/"
RELAY = "f" * 64


def identifier(label):
    return sha256(label.encode()).hexdigest()


@override_settings(COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY, COMMUNITY_CHAT_BADGE_RELAY_PUBKEY=RELAY,
                   COMMUNITY_CHAT_VOLUNTEER_RECEIPT_TOKEN="test-receipt-token", APPLE_IAP_SANDBOX_ACCOUNT_TOKENS=[])
class RelayFactTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.at = self.now - timedelta(days=70)
        self.users = [make_user() for _ in range(9)]
        self.keys = [identifier(f"user-{i}") for i in range(9)]
        self.alias = identifier("second-device")
        for user, key in [*zip(self.users, self.keys), (self.users[1], self.alias)]:
            device = CommunityChatDevice.objects.create(user=user, public_key=key, status="verified",
                                                        verified_at=self.at - timedelta(days=2))
            CommunityChatDevice.objects.filter(pk=device.pk).update(created_at=self.at - timedelta(days=2))
        company = company_for(self.users[8])
        self.draft = MonthlyUpdateDraft.objects.create(organization=company.organization, month=self.at.date(),
            audience_visibility=["public"], published_at=self.at - timedelta(days=1))
        self.repo = f"30617:{self.keys[7]}:community_project"
        self.root = identifier("pulse-root")
        self.binding = {"public_from": (self.at - timedelta(days=1)).isoformat(), "repo_coordinates": [self.repo],
                        "update_id": self.draft.pk, "update_root": self.root}
        patch = override_settings(COMMUNITY_CHAT_BADGE_RELAY_CHANNELS={ROOM: self.binding})
        patch.enable()
        self.addCleanup(patch.disable)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION="Bearer test-receipt-token")
        self.seq = 0

    def payload(self, action, actor, subject=None, *, second=None, event=None, **extra):
        self.seq += 1
        event = event or identifier(f"event-{self.seq}")
        key = self.keys[actor] if isinstance(actor, int) else actor
        data = dict(community=COMMUNITY, channel_id=ROOM, occurred_at=(self.at + timedelta(
            seconds=self.seq if second is None else second)).isoformat(), action=action,
            kind=relay_facts.KINDS[action][0], event_id=event, signer_pubkey=key, subject_id=subject or event)
        if action in relay_facts.RELAY_SIGNED:
            data.update(signer_pubkey=RELAY, actor_pubkey=key)
        if action.startswith("pr_"):
            data["repo_coordinate"] = self.repo
        data.update(extra)
        return data

    def send(self, action, actor, subject=None, **extra):
        data = self.payload(action, actor, subject, **extra)
        response = self.client.post(URL, data, format="json")
        self.assertEqual((response.status_code, response.data["outcome"]), (200, "recorded"), action)
        return data["event_id"]

    def retained(self, badge):
        rule = next(rule for rule in chat.RULES if rule.badge == badge)
        return {hit.user_id for hit in rule.scan(after=None, until=self.now, limit=500)[0]}

    def test_all_eight_rules_plan_apply_project_and_live_late_fact(self):
        self.send("huddle_join", 0, SESSION)
        self.send("huddle_join", 1, SESSION)
        self.send("huddle_leave", 0, SESSION)
        self.send("huddle_end", 1, SESSION)
        self.send("channel_create", 0, ROOM)
        thread = self.send("post", 0)
        for i in range(1, 6):
            self.send("channel_join", i, ROOM)
        for i in range(1, 4):
            self.send("reply", i, thread)
        forum = self.send("forum_post", 0)
        for i in (1, 2):
            self.send("forum_comment", i, forum)
        self.send("canvas_create", 0, ROOM)
        self.send("canvas_edit", 1, ROOM)
        self.send("pulse_comment", 0, self.root, update_id=self.draft.pk)
        self.send("workflow_create", 0, SESSION)
        for i in (1, 2, 3):
            self.send("workflow_trigger", i, SESSION)
        pr = self.send("pr_open", 0)
        self.send("pr_merge", 7, pr)
        cutoff = self.now - timedelta(days=5)
        plan, _, _ = backfill.build_plan(chat.RULES, until=cutoff)
        self.assertEqual({row["badge_id"] for row in plan["rows"] if row["member_id"] == self.users[0].pk},
                         {rule.badge for rule in chat.RULES})
        from roo.models import PointsAdmin
        PointsAdmin.objects.create(user=self.users[7], slack_user_id="URELAYADMIN", role="committee")
        data = backfill.canonical_bytes(plan)
        digest = sha256(data).hexdigest()
        report = backfill.apply_plan(data, sha256=digest, reviewer_id=self.users[7].pk)
        self.assertEqual(report["base_awards"], {"created": 9})
        self.assertEqual(report["tier_awards"], {"created": 2})
        self.assertEqual(backfill.apply_plan(data, sha256=digest, reviewer_id=self.users[7].pk)["created"], 0)
        from community_chat.volunteer.profile_progression import profile_progressions
        from community_chat.volunteer.badges.catalogue import badge_catalogue
        self.assertEqual(len(badge_catalogue()), 114)
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
                               COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True,
                               COMMUNITY_CHAT_VOLUNTEER_PROFILE_CONTRIBUTIONS_ENABLED=True):
            profile = profile_progressions({self.users[0].pk: self.users[0]}, viewer=self.users[0])
        self.assertEqual({row["id"] for row in profile[self.users[0].pk]["badges"]},
                         {rule.badge for rule in chat.RULES})
        # This occurred before the historical cutoff but arrived after it. A
        # real daily live pass uses ingestion changes and preserves earned date.
        missing = self.send("forum_post", 4)
        for i in (5, 6):
            self.send("forum_comment", i, missing)
        tomorrow = (self.now + timedelta(days=2)).astimezone(daily.MELBOURNE).replace(hour=8, minute=0)
        from django.core.cache import cache
        cache.clear()
        with override_settings(COMMUNITY_CHAT_BADGES_DAILY_ENABLED=True,
                               COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=True), mock.patch.object(
                                   daily, "delivery_enabled", return_value=False):
            later = daily.run_badge_daily(now=tomorrow)
            self.assertEqual((later["status"], later["counts"]["created"], later["rule_errors"]),
                             ("completed", 1, {}))
            self.assertEqual(daily.run_badge_daily(now=tomorrow)["status"], "already_ran")
        award = VolunteerSourceReceipt.objects.get(actor=self.users[4], kind="badge_grant", metadata__badge_id="chat.forum")
        self.assertEqual(award.metadata["awarded_on"], self.at.astimezone(daily.MELBOURNE).date().isoformat())
        self.assertEqual(backfill.build_plan(chat.RULES, until=self.now)[0]["rows"], [])

    def test_moderation_two_devices_late_root_and_creator_counts(self):
        thread = identifier("late-root")
        self.send("reply", 1, thread, second=30)
        self.send("reply", self.alias, thread, second=40)
        self.send("reply", 2, thread, second=50)
        self.send("reply", 0, thread, second=60)
        self.send("post", 0, event=thread, second=10)
        self.assertEqual(self.retained("chat.thread"), set())
        self.send("reply", 3, thread, second=70)
        self.assertEqual(self.retained("chat.thread"), {self.users[0].pk})
        self.send("retract", 2, thread, kind=5, second=71)
        self.assertEqual(self.retained("chat.thread"), {self.users[0].pk})
        self.send("retract", 7, thread, kind=9005, second=72)
        self.assertEqual(self.retained("chat.thread"), set())
        future = identifier("delivered-out-of-order")
        self.send("retract", identifier("retired-moderator"), future, kind=9005, second=90)
        self.send("forum_post", 0, event=future, second=20)
        for i in (1, 2):
            self.send("forum_comment", i, future, second=30)
        self.assertEqual(self.retained("chat.forum"), set())

    def test_huddle_boundaries_and_ten_distinct_instances(self):
        for person in (0, 1):
            self.send("huddle_join", person, SESSION, second=10 + 20 * person)
            self.send("huddle_leave", person, SESSION, second=20 + 20 * person)
        self.send("huddle_join", 2, SESSION, second=50)  # unclosed
        self.assertEqual(self.retained("chat.huddle"), set())
        for i in range(10):
            instance = str(uuid4())
            self.send("huddle_join", 0, instance, second=60 + i * 10)
            self.send("huddle_join", 1, instance, second=62 + i * 10)
            self.send("huddle_leave", 1, instance, second=65 + i * 10)
            self.send("huddle_end", 0, instance, second=66 + i * 10)
        hits, _, _ = chat.RULES[0].scan(after=None, until=self.now, limit=500)
        self.assertEqual(sorted((h.user_id, h.tier) for h in hits),
                         sorted((self.users[i].pk, n) for i in (0, 1) for n in (1, 10)))

    def test_archive_window_and_joined_posters(self):
        self.send("channel_create", 0, ROOM, second=1)
        for i in range(1, 6):
            self.send("channel_join", i, ROOM, second=10)
        for i in (0, 1, 2, 6, 7):
            self.send("post", i, second=40)
        self.assertEqual(self.retained("chat.channel"), set())
        self.send("post", 3, second=40)
        self.send("channel_archive", 7, ROOM, second=31 * 86400)
        self.assertEqual(self.retained("chat.channel"), {self.users[0].pk})
        self.send("channel_archive", identifier("retired-moderator"), ROOM, second=29 * 86400)
        self.assertEqual(self.retained("chat.channel"), set())

    def test_no_implicit_canvas_creation_or_unrelated_or_duplicate_workflow_uses(self):
        self.send("canvas_edit", 1, ROOM, second=10)
        self.send("canvas_edit", 2, ROOM, second=20)
        self.assertEqual(self.retained("chat.canvas"), set())
        self.send("canvas_create", 1, ROOM, second=15)
        self.assertEqual(self.retained("chat.canvas"), {self.users[1].pk})
        self.send("workflow_create", 0, SESSION)
        for i in (0, 1, 1, 2):
            self.send("workflow_trigger", i, SESSION)
        self.send("workflow_trigger", 3, str(uuid4()))
        self.assertEqual(self.retained("chat.workflow"), set())

    def test_pulse_update_and_maintainer_provenance_and_status_retraction(self):
        from founder_tools.models import StartupMembership
        from founder_tools.models import VibeRaisingCompany
        company = VibeRaisingCompany.objects.get(organization=self.draft.organization)
        StartupMembership.objects.create(company=company, user=self.users[3], joined_at=self.at,
                                         removed_at=self.at+timedelta(days=1), source="member")
        for who, root, update in [(8, self.root, self.draft.pk), (3, self.root, self.draft.pk),
                                  (1, identifier("unrelated"), self.draft.pk), (1, self.root, self.draft.pk + 1)]:
            response = self.client.post(URL, self.payload("pulse_comment", who, root, update_id=update), format="json")
            self.assertEqual(response.status_code, 202)
        self.send("pulse_comment", 3, self.root, update_id=self.draft.pk, second=2*86400)
        self.draft.audience_visibility = ["just_me"]
        self.draft.save(update_fields=("audience_visibility",))
        self.assertEqual(self.retained("chat.pulse"), set())
        pr = self.send("pr_open", 0)
        response = self.client.post(URL, self.payload("pr_merge", 1, pr), format="json")
        self.assertEqual(response.status_code, 202)
        merge = self.send("pr_merge", 7, pr)
        self.assertEqual(self.retained("chat.repo"), {self.users[0].pk})
        self.send("pr_reopen", 1, pr)
        self.assertEqual(self.retained("chat.repo"), {self.users[0].pk})
        self.send("pr_reopen", 0, pr)
        self.assertEqual(self.retained("chat.repo"), set())
        self.send("retract", 7, merge)
        self.assertEqual(self.retained("chat.repo"), set())
        self_pr = self.send("pr_open", 7)
        self.send("pr_merge", 7, self_pr)
        self.assertEqual(self.retained("chat.repo"), set())

    def test_metadata_only_privacy_withdrawal_reenrollment_and_cross_scope(self):
        rule = next(rule for rule in chat.RULES if rule.badge == "chat.forum")
        self.assertEqual(rule.shadow_source_status(daily.start_of_local_day(self.now)), "waiting")
        root = self.send("forum_post", 0)
        for i in (1, 2):
            self.send("forum_comment", i, root)
        self.assertTrue(self.retained("chat.forum"))
        self.assertEqual(rule.shadow_source_status(daily.start_of_local_day(self.now)), "waiting")
        body = {"community": COMMUNITY, "channel_id": ROOM, "withdrawn_at": (self.at+timedelta(days=1)).isoformat()}
        for _ in range(2):
            self.assertEqual(self.client.post(WITHDRAW, body, format="json").status_code, 200)
        self.assertEqual(self.retained("chat.forum"), set())
        self.assertEqual(rule.shadow_source_status(daily.start_of_local_day(self.now)), "unconfigured")
        self.assertEqual(self.client.post(URL, self.payload("post", 1), format="json").status_code, 202)
        binding = {**self.binding, "public_from": (self.at + timedelta(days=2)).isoformat()}
        with override_settings(COMMUNITY_CHAT_BADGE_RELAY_CHANNELS={ROOM: binding}):
            self.assertEqual(self.retained("chat.forum"), set())
            self.send("post", 1, second=3*86400)

    def test_erasing_or_merging_public_fact_owners_recomputes_distinct_members(self):
        from community_chat.deletion_account import BADGE_RECEIPTS, _reviewed_dispositions, finish_account
        from community_chat import deletion_tasks
        from community_chat.models import AccountDeletionRequest
        from community_chat.volunteer.badges.accounts import merge_badge_rows
        thread = self.send("post", 0)
        for who in (1, 2, 3):
            self.send("reply", who, thread)
        self.assertTrue(self.retained("chat.thread"))
        merge_badge_rows(self.users[1], self.users[2])
        self.assertFalse(relay_facts.relay_rows(self.users[1].pk).exists())
        self.assertEqual(self.retained("chat.thread"), set())
        self.send("reply", 4, thread)
        self.assertTrue(self.retained("chat.thread"))
        target = self.users[3]
        inventory = {BADGE_RECEIPTS: VolunteerSourceReceipt.objects.filter(actor=target).count()}
        allowed = _reviewed_dispositions(target, inventory)
        self.assertIn(BADGE_RECEIPTS, allowed)
        self.assertNotIn(BADGE_RECEIPTS, _reviewed_dispositions(target, {BADGE_RECEIPTS: inventory[BADGE_RECEIPTS]+1}))
        CommunityChatDevice.objects.filter(user=target).update(status="revoked", revoked_at=self.now)
        case = AccountDeletionRequest.objects.create(user=target, scope=AccountDeletionRequest.Scope.ACCOUNT,
                                                    policy_version="synthetic-relay-test")
        deletion_tasks.schedule_deletion(case)
        for subsystem in deletion_tasks.CHAT_TARGETS:
            task = deletion_tasks.claim_task(case.tasks.get(target=subsystem).pk)
            self.assertTrue(deletion_tasks.complete_task(task.pk, attempt=task.attempts,
                                                        verified_counts={"remaining_rows": 0, "verified_targets": 1}))
        self.assertEqual(finish_account(case.pk)["status"], "ready_for_review")
        self.assertEqual(finish_account(case.pk, apply=True)["status"], "completed")
        self.assertFalse(type(target).objects.filter(pk=target.pk).exists())
        self.assertFalse(relay_facts.relay_rows(target.pk).exists())
        self.assertEqual(self.retained("chat.thread"), set())

    def test_merged_identity_on_own_startup_can_no_longer_claim_the_pulse_comment(self):
        from community_chat.volunteer.badges.accounts import merge_badge_rows
        self.send("pulse_comment", 1, self.root, update_id=self.draft.pk)
        self.assertEqual(self.retained("chat.pulse"), {self.users[1].pk})
        merge_badge_rows(self.users[1], self.users[8])
        self.assertEqual(self.retained("chat.pulse"), set())
        self.assertFalse(relay_facts.relay_rows(self.users[1].pk).exists())

    def test_verified_link_recalculates_existing_peers_and_preserves_original_device_replay(self):
        from core.slack_founder_links import create_slack_founder_link_request, complete_slack_founder_link
        from core.models import SlackFounderAccountLink

        alias, founder = self.users[1:3]
        alias.slack_id = "USIGNEDALIAS"
        alias.save(update_fields=("slack_id",))
        root = self.send("post", 0)
        old = self.payload("reply", 1, root)
        self.assertEqual(self.client.post(URL, old, format="json").data["outcome"], "recorded")
        self.send("reply", 2, root)
        self.send("reply", 3, root)
        self.assertEqual(self.retained("chat.thread"), {self.users[0].pk})
        _, token = create_slack_founder_link_request(alias)
        complete_slack_founder_link(token, founder_user=founder)
        self.assertTrue(SlackFounderAccountLink.objects.filter(slack_user=alias, founder_user=founder).exists())
        self.assertEqual(self.retained("chat.thread"), set())
        self.assertEqual(self.client.post(URL, old, format="json").data["outcome"], "exists")
        self.assertFalse(relay_facts.relay_rows(alias.pk).exists())
        self.send("reply", 4, root)
        self.assertEqual(self.retained("chat.thread"), {self.users[0].pk})
        owner_root = self.send("forum_post", 1)
        self.send("forum_comment", 2, owner_root)
        self.send("forum_comment", 3, owner_root)
        self.assertEqual(self.retained("chat.forum"), set())
        self.send("forum_comment", 4, owner_root)
        self.assertEqual(self.retained("chat.forum"), {founder.pk})

    def test_retry_of_exact_prelink_fact_reassigns_only_its_verified_badge_owner(self):
        from core.models import SlackFounderAccountLink

        alias, founder = self.users[1:3]
        data = self.payload("post", 1)
        self.assertEqual(self.client.post(URL, data, format="json").data["outcome"], "recorded")
        row = VolunteerSourceReceipt.objects.get(source__event_id=data["event_id"])
        # Simulate an older committed raw row that predates the link callback.
        SlackFounderAccountLink.objects.create(slack_user=alias, founder_user=founder)
        type(alias).objects.filter(pk=alias.pk).update(email="legacyalias@slack.placeholder.com")
        self.assertEqual(self.client.post(URL, data, format="json").data["outcome"], "exists")
        row.refresh_from_db()
        self.assertEqual(row.actor_id, founder.pk)
        for actor in (2, 3, 4):
            self.send("reply", actor, data["event_id"])
        self.assertEqual(self.retained("chat.thread"), set())
        self.send("reply", 5, data["event_id"])
        self.assertEqual(self.retained("chat.thread"), {founder.pk})
        self.assertEqual(self.client.post(URL, {**data, "signer_pubkey": self.keys[6]}, format="json").status_code, 409)
        # A signed-in founder still cannot count a related alias as a teammate
        # on a public update from their own startup.
        SlackFounderAccountLink.objects.create(slack_user=self.users[8], founder_user=self.users[6])
        for actor in (6, 8):
            own_pulse = self.payload("pulse_comment", actor, self.root, update_id=self.draft.pk)
            self.assertEqual(self.client.post(URL, own_pulse, format="json").status_code, 202)

    def test_newly_linked_ownership_reassesses_existing_founder_pulse_evidence(self):
        from core.slack_founder_links import create_slack_founder_link_request, complete_slack_founder_link

        owner, commenter = self.users[8], self.users[1]
        owner.slack_id = "UPULSEOWNER"
        owner.save(update_fields=("slack_id",))
        self.send("pulse_comment", 1, self.root, update_id=self.draft.pk)
        self.assertEqual(self.retained("chat.pulse"), {commenter.pk})
        _, token = create_slack_founder_link_request(owner)
        complete_slack_founder_link(token, founder_user=commenter)
        self.assertEqual(self.retained("chat.pulse"), set())

    def test_grant_revalidation_refuses_a_legacy_qualification_still_on_the_alias(self):
        from core.models import SlackFounderAccountLink
        from community_chat.volunteer.badges.rules.base import local_date

        rule = next(rule for rule in chat.RULES if rule.badge == "chat.thread")
        root = self.send("post", 1)
        for peer in (2, 3, 4):
            self.send("reply", peer, root)
        qualified = rule.qualifying().get()
        alias = self.users[1]
        item = (alias.pk, rule.badge, None, f"community_chat.volunteersourcereceipt:{qualified.pk}",
                local_date(qualified.occurred_at))
        self.assertFalse(rule.stale_qualifications([item]))
        SlackFounderAccountLink.objects.create(slack_user=alias, founder_user=self.users[5])
        self.assertTrue(rule.qualifying().filter(pk=qualified.pk).exists())
        self.assertEqual(rule.stale_qualifications([item]), {item[:3]})

    def test_newly_revealed_staff_alias_withdraws_prior_peer_and_retraction_survives_retry(self):
        from core.slack_founder_links import create_slack_founder_link_request, complete_slack_founder_link

        alias, staff = self.users[1:3]
        alias.slack_id = "USTAFFALIAS"
        alias.save(update_fields=("slack_id",))
        staff.is_staff = True
        staff.save(update_fields=("is_staff",))
        root = self.send("post", 0)
        earlier = self.payload("reply", 1, root)
        self.client.post(URL, earlier, format="json")
        for peer in (3, 4):
            self.send("reply", peer, root)
        self.assertEqual(self.retained("chat.thread"), {self.users[0].pk})
        _, token = create_slack_founder_link_request(alias)
        complete_slack_founder_link(token, founder_user=staff)
        self.assertEqual(self.retained("chat.thread"), set())
        self.send("retract", 7, earlier["event_id"], kind=9005)
        staff.is_staff = False
        staff.save(update_fields=("is_staff",))
        self.assertEqual(self.client.post(URL, earlier, format="json").data["outcome"], "exists")
        self.assertEqual(self.retained("chat.thread"), set())
        self.assertEqual(VolunteerSourceReceipt.objects.get(source__event_id=earlier["event_id"]).status, "retracted")

    def test_moderator_erasure_preserves_late_target_withdrawal(self):
        from community_chat.deletion_account import BADGE_RECEIPTS, _erase_reviewed_rows
        subject = identifier("late moderated root")
        self.send("retract", 7, subject, kind=9005, second=100)
        self.assertGreater(_erase_reviewed_rows(self.users[7], {BADGE_RECEIPTS}), 0)
        self.send("forum_post", 0, event=subject, second=10)
        for i in (1, 2):
            self.send("forum_comment", i, subject, second=15+i)
        self.assertEqual(self.retained("chat.forum"), set())

    def test_drained_healthy_empty_scopes_count_once_after_digest_and_stale_sources_do_not(self):
        from community_chat.volunteer.models import BadgeDigestRun
        from django.core.cache import cache
        cache.clear()
        rule = next(rule for rule in chat.RULES if rule.badge == "chat.thread")
        midnight = daily.start_of_local_day(self.now)
        morning = midnight.replace(hour=8)
        second_room = str(uuid4())
        health = dict(community=COMMUNITY, channel_id=ROOM, channel_type="stream", public_from=self.binding["public_from"],
                      caught_up_through=midnight.isoformat())
        self.assertEqual(APIClient().post(HEALTH, health, format="json").status_code, 403)
        for body, expected in [
            ({**health, "channel_id": str(uuid4())}, 202),
            ({**health, "public_from": self.at.isoformat()}, 202),
            ({**health, "caught_up_through": (self.now + timedelta(days=1)).isoformat()}, 400),
            ({**health, "content": "unneeded"}, 400),
        ]:
            self.assertEqual(self.client.post(HEALTH, body, format="json").status_code, expected)
        with override_settings(COMMUNITY_CHAT_BADGE_RELAY_CHANNELS={ROOM: self.binding, second_room: self.binding},
                               COMMUNITY_CHAT_BADGES_DAILY_ENABLED=True), mock.patch.object(
                                   daily, "ordered_rules", return_value=[rule]), mock.patch.object(
                                       daily, "delivery_enabled", return_value=False):
            self.client.post(HEALTH, health, format="json")
            late = {**health, "channel_id": second_room,
                    "caught_up_through": (midnight - timedelta(seconds=1)).isoformat()}
            self.client.post(HEALTH, late, format="json")
            self.assertEqual(rule.shadow_source_status(midnight), "waiting")
            self.assertEqual(daily.run_badge_daily(now=morning)["digest"], "built")
            report = BadgeDigestRun.objects.get(local_date=midnight.date())
            self.assertEqual((report.payload["shadow_completed"], report.payload["shadow_waiting"]), ({}, [rule.id]))
            # The collector drained this room even though nobody posted.
            for delivery in ({**health, "channel_id": second_room}, late):
                self.assertEqual(self.client.post(HEALTH, delivery, format="json").status_code, 200)
            self.assertEqual(rule.shadow_source_status(midnight), "ready")
            forum = next(item for item in chat.RULES if item.badge == "chat.forum")
            self.assertEqual(forum.shadow_source_status(midnight), "unconfigured")
            self.assertEqual(backfill.shadow_status([forum], now=morning)[0]["source_status"], "unconfigured")
            with self.settings(COMMUNITY_CHAT_BADGE_RELAY_CHANNELS={ROOM: {**self.binding, "channel_type": "forum"}}):
                self.assertEqual(self.client.post(HEALTH, health, format="json").status_code, 202)
            self.assertEqual(daily.run_badge_daily(now=morning + timedelta(minutes=5))["digest"], "already_built")
            report.refresh_from_db()
            self.assertEqual((report.payload["shadow_completed"], report.payload["shadow_waiting"]),
                             ({rule.id: rule.version}, []))
            self.assertEqual(daily.run_badge_daily(now=morning + timedelta(minutes=10))["status"], "already_ran")
            daily.run_badge_daily(now=morning + timedelta(days=1))
            tomorrow = BadgeDigestRun.objects.get(local_date=(midnight + timedelta(days=1)).date())
            self.assertEqual(tomorrow.payload["shadow_completed"], {})
            self.assertEqual(backfill.shadow_status([rule], now=morning + timedelta(days=1))[0]["observed"], 1)

    def test_withdrawal_prevents_pending_grants_and_only_reverses_reversible_holdings(self):
        from roo.models import PointsAdmin
        PointsAdmin.objects.create(user=self.users[7], slack_user_id="URELAYADMIN", role="committee")
        self.send("canvas_create", 0, ROOM)
        self.send("canvas_edit", 1, ROOM)
        thread = self.send("post", 2)
        for actor in (1, 3, 4):
            self.send("reply", actor, thread)
        until = self.now - timedelta(days=3)
        selected = [rule for rule in chat.RULES if rule.badge in ("chat.canvas", "chat.thread")]
        plan, _, _ = backfill.build_plan(selected, until=until)
        data = backfill.canonical_bytes(plan)
        digest = sha256(data).hexdigest()
        from django.db import transaction
        with transaction.atomic():
            self.send("channel_private", 7, ROOM, second=86400)
            refused = backfill.apply_plan(data, sha256=digest, reviewer_id=self.users[7].pk)
            self.assertEqual((refused["created"], refused["evidence_changed"]), (0, 2))
            transaction.set_rollback(True)
        self.assertEqual(backfill.apply_plan(data, sha256=digest, reviewer_id=self.users[7].pk)["created"], 2)
        self.send("channel_private", 7, ROOM, second=86400)
        tally = daily._Tally()
        for rule in selected:
            daily.run_reversals(rule, now=self.now, tally=tally)
        held = VolunteerSourceReceipt.objects.filter(kind="badge_grant", status="awarded")
        self.assertEqual(list(held.values_list("metadata__badge_id", flat=True)), ["chat.canvas"])

    def test_auth_shape_provenance_identity_and_immutable_replay(self):
        data = self.payload("post", 1)
        self.assertEqual(APIClient().post(URL, data, format="json").status_code, 403)
        for changes, expected in [({"content": "text"}, 400), ({"kind": 40003}, 400), ({"community": "other"}, 202),
                                  ({"channel_id": str(uuid4())}, 202), ({"actor_pubkey": self.keys[2]}, 202),
                                  ({"signer_pubkey": identifier("unlinked")}, 202)]:
            self.assertEqual(self.client.post(URL, {**data, **changes}, format="json").status_code, expected)
        AgentInstallation.objects.create(owner=self.users[2], public_key=self.keys[2], name="Synthetic agent")
        self.assertEqual(self.client.post(URL, self.payload("post", 2), format="json").status_code, 202)
        fake_join = self.payload("huddle_join", 0, SESSION, signer_pubkey=self.keys[0])
        self.assertEqual(self.client.post(URL, fake_join, format="json").status_code, 202)
        for expected in ("recorded", "exists"):
            self.assertEqual(self.client.post(URL, data, format="json").data, {"outcome": expected})
        changed = {**data, "signer_pubkey": self.keys[3]}
        self.assertEqual(self.client.post(URL, changed, format="json").status_code, 409)
